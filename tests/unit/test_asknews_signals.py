"""Keeping AskNews's own per-article signals as document labels (M1-368)."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from label_rows import existing_state
from source_rows import build_source_ledger

from whiskeyjack_bot.cli import main
from whiskeyjack_bot.env_verify import EXIT_OK
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.labels import (
    ASKNEWS_SIGNALS_SET,
    LabelError,
    LabelSetVersion,
    append_document_labels,
    label_set_version,
    read_document_labels,
)
from whiskeyjack_bot.ledger import connect, connect_readonly
from whiskeyjack_bot.research import asknews_signals, document_labels
from whiskeyjack_bot.research.artifacts import write_raw_responses
from whiskeyjack_bot.research.asknews_signals import backfill, label_runs, signal_labels
from whiskeyjack_bot.research.document_labels import DocumentLabellingError
from whiskeyjack_bot.research.hashing import content_sha256
from whiskeyjack_bot.research.model import validate_document, validate_run
from whiskeyjack_bot.research.store import persist_retrieval

REPO_ROOT = Path(__file__).resolve().parents[2]
WHEN = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
SECRET = "zq-secret-value"
FIELDS = ("bias", "country", "language", "page_rank", "reporting_voice", "sentiment")


def article(index: int, **changes: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "article_url": f"https://news.example.org/{index}",
        "full_text": None,
        "summary": f"summary {index}",
        "eng_title": f"title {index}",
        "title": f"title {index}",
        "language": "en-US",
        "country": "Unknown",
        "page_rank": 10000000,
        "reporting_voice": "Objective",
        "sentiment": -1,
        "bias": "Source Selection",
    }
    value.update(changes)
    return {key: item for key, item in value.items() if item is not ...}


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_source_ledger(tmp_path_factory.mktemp("signals-template") / "ledger.sqlite3")


@pytest.fixture
def ledger_path(template: Path, tmp_path: Path) -> Path:
    target = tmp_path / "ledger.sqlite3"
    source = sqlite3.connect(f"{template.resolve().as_uri()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target


@pytest.fixture
def conn(ledger_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(ledger_path)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "artifacts"


def store(
    conn: sqlite3.Connection,
    root: Path | None,
    run_id: str,
    stored: list[dict[str, Any]],
    *,
    raw: list[dict[str, Any]] | None = None,
    provider: str = "asknews",
) -> list[str]:
    """Persist a run holding ``stored`` as documents and ``raw`` (default: the same) as its body."""
    path = None
    if root is not None:
        path = write_raw_responses(
            root,
            retrieval_run_id=run_id,
            question_id=201,
            provider=provider,
            raw_responses=[{"as_dicts": stored if raw is None else raw}],
            written_at_utc=WHEN,
            retain=True,
        )
    run = validate_run(
        {
            "retrieval_run_id": run_id,
            "question_id": 201,
            "provider": provider,
            "provider_config": {},
            "queries": ["q"],
            "started_at_utc": WHEN,
            "completed_at_utc": WHEN,
            "freshness_cutoff_utc": None,
            "cost_usd": None,
        }
    )
    documents = [
        validate_document(
            {
                "retrieval_run_id": run_id,
                "original_url": item["article_url"],
                "canonical_url": item["article_url"],
                "title": item["title"],
                "snippet": item["summary"],
                "published_at_utc": WHEN,
                "retrieved_at_utc": WHEN,
                "source_type": "news",
                "provenance": "direct_api",
                "content_sha256": content_sha256(item["summary"]),
            }
        )
        for item in stored
    ]
    return list(persist_retrieval(conn, run, documents, raw_response_path=path))


def labels(conn: sqlite3.Connection, document_id: str) -> dict[str, str] | None:
    labelling = read_document_labels(conn, document_id, ASKNEWS_SIGNALS_SET)
    return None if labelling is None else labelling.as_dict()


# ── the stored form (AC2) ────────────────────────────────────────────────────


def test_the_provider_s_values_are_kept_exactly_as_written() -> None:
    assert signal_labels(article(1)) == {
        "bias": '"Source Selection"',
        "country": '"Unknown"',
        "language": '"en-US"',
        "page_rank": "10000000",
        "reporting_voice": '"Objective"',
        "sentiment": "-1",
    }


@pytest.mark.parametrize(
    ("changes", "key", "expected"),
    [
        ({"language": ...}, "language", "missing"),
        ({"language": None}, "language", "missing"),
        ({"bias": "missing"}, "bias", '"missing"'),
        ({"bias": "malformed"}, "bias", '"malformed"'),
        ({"bias": " Slant "}, "bias", '" Slant "'),
        ({"country": ""}, "country", "malformed"),
        ({"country": " \t"}, "country", "malformed"),
        ({"country": 7}, "country", "malformed"),
        ({"country": ["US"]}, "country", "malformed"),
        ({"country": "x" * 200}, "country", json.dumps("x" * 200)),
        ({"country": "x" * 201}, "country", "malformed"),
        ({"country": "a\x00b"}, "country", "malformed"),
        ({"country": chr(0xD800)}, "country", "malformed"),
        ({"page_rank": "10"}, "page_rank", "malformed"),
        ({"page_rank": 10.0}, "page_rank", "malformed"),
        ({"page_rank": True}, "page_rank", "malformed"),
        ({"page_rank": 2**63}, "page_rank", "malformed"),
        ({"page_rank": 2**63 - 1}, "page_rank", str(2**63 - 1)),
        ({"sentiment": 0}, "sentiment", "0"),
    ],
)
def test_missing_and_malformed_values_say_so_and_are_never_coerced(
    changes: dict[str, Any], key: str, expected: str
) -> None:
    result = signal_labels(article(1, **changes))
    assert tuple(sorted(result)) == FIELDS
    assert result[key] == expected


# ── a key closed by shape (labels.py) ────────────────────────────────────────


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("language", "en-US"),  # a bare word that is not ours
        ("language", '"\\u0065n"'),  # a second spelling of "en"
        ("language", ' "en"'),
        ("language", "Missing"),
        ("language", "3"),
        ("language", "[" * 5000),
        ("language", '"unterminated'),
        ("sentiment", '"1"'),
        ("sentiment", "01"),
        ("sentiment", "-0"),
        ("sentiment", "1.0"),
        ("sentiment", "\u0661"),  # a digit, not an ASCII one
        ("sentiment", str(2**63)),
        ("sentiment", "9" * 5000),
        ("sentiment", "null"),
    ],
    ids=lambda value: ascii(value)[:24],
)
def test_the_writer_refuses_any_other_spelling(
    conn: sqlite3.Connection, root: Path, key: str, value: str
) -> None:
    (document_id,) = store(conn, root, "run-a", [article(1)])
    with pytest.raises(LabelError) as caught:
        append_document_labels(
            conn,
            document_id=document_id,
            label_set=ASKNEWS_SIGNALS_SET,
            label_set_version=1,
            labels={key: value},
            labeller=asknews_signals._LABELLER,
        )
    assert str(caught.value) == "a label value is not in its key's vocabulary"


def test_the_reader_refuses_a_stored_value_the_writer_could_not_have_written(
    conn: sqlite3.Connection, root: Path
) -> None:
    (document_id,) = store(conn, root, "run-a", [article(1)])
    backfill(conn, root)
    conn.execute("DROP TRIGGER document_labels_no_update")
    conn.execute(
        "UPDATE document_labels SET label_value = ? WHERE label_key = 'bias'", (f"{SECRET}",)
    )
    with pytest.raises(LabelError) as caught:
        labels(conn, document_id)
    assert SECRET not in str(caught.value)


@pytest.mark.parametrize(
    "shapes",
    [
        {"k": "provider_float"},
        {"K": "provider_text"},
        {1: "provider_text"},
        {"listed": "provider_text"},
        [("k", "provider_text")],
        {"k": None},
        {"k": ["provider_text"]},
    ],
)
def test_a_malformed_shape_is_refused(shapes: Any) -> None:
    with pytest.raises(LabelError):
        label_set_version("fixture", 1, "document", {"listed": ("a",)}, shapes)


def test_shapes_built_directly_must_be_canonical_and_move_the_digest() -> None:
    with pytest.raises(LabelError):
        LabelSetVersion(
            "fixture", 1, "document", (), (("b", "provider_text"), ("a", "provider_text"))
        )
    for bad in ([("a", "provider_text")], (("a",),), ("a",)):
        with pytest.raises(LabelError):
            LabelSetVersion("fixture", 1, "document", (), bad)  # type: ignore[arg-type]
    plain = label_set_version("fixture", 1, "document", {"a": ("x",)})
    text = label_set_version("fixture", 1, "document", {"a": ("x",)}, {"b": "provider_text"})
    integer = label_set_version("fixture", 1, "document", {"a": ("x",)}, {"b": "provider_integer"})
    assert len({plain.sha256, text.sha256, integer.sha256}) == 3
    assert plain == label_set_version("fixture", 1, "document", {"a": ("x",)}, {})


# ── the back-fill (AC2) ──────────────────────────────────────────────────────


def test_the_backfill_labels_from_the_artifact_and_a_rerun_writes_nothing(
    conn: sqlite3.Connection, root: Path
) -> None:
    first, second = store(conn, root, "run-a", [article(1), article(2, language=None, bias=3)])
    dry = backfill(conn, root, dry_run=True)
    assert labels(conn, first) is None
    counts = backfill(conn, root)
    assert dry == counts
    assert counts.written == 2 and counts.unmatched == 0
    assert dict(counts.missing) == {"language": 1} and dict(counts.malformed) == {"bias": 1}
    assert labels(conn, first) == signal_labels(article(1))
    assert labels(conn, second) == signal_labels(article(2, language=None, bias=3))
    # The template's own asknews documents have no artifact: counted, not labelled, not fatal.
    assert counts.artifact_unreadable > 0
    assert counts.documents == 2 + counts.artifact_unreadable
    rows = conn.execute("SELECT COUNT(*) FROM document_labels").fetchone()
    again = backfill(conn, root)
    assert again.written == 0 and again.skipped == 2
    assert conn.execute("SELECT COUNT(*) FROM document_labels").fetchone() == rows


def test_the_first_article_with_the_pair_wins_and_the_hash_must_match(
    conn: sqlite3.Connection, root: Path
) -> None:
    """The adapter keeps the first (URL, hash). The same URL with other text is another article."""
    raw = [
        article(1, summary="revised text", country="FR"),
        article(1, country="US"),
        article(1, country="GB"),
    ]
    (document_id,) = store(conn, root, "run-a", [article(1)], raw=raw)
    backfill(conn, root)
    found = labels(conn, document_id)
    assert found is not None and found["country"] == '"US"'


def test_a_document_with_no_matching_article_is_counted_and_not_labelled(
    conn: sqlite3.Connection, root: Path
) -> None:
    raw: list[Any] = [
        article(2),
        "not an article",
        article(1, article_url=7),
        article(1, summary=["x"]),
        article(1, summary=chr(0xDC00)),
    ]
    (document_id,) = store(conn, root, "run-a", [article(1)], raw=raw[:4])
    counts = backfill(conn, root)
    assert (counts.written, counts.unmatched) == (0, 1)
    assert labels(conn, document_id) is None
    assert asknews_signals.articles_by_identity([{"as_dicts": raw}, {"as_dicts": None}, {}]).keys()
    assert len(asknews_signals.articles_by_identity([{"as_dicts": raw}])) == 1


def test_another_provider_s_run_is_never_read(conn: sqlite3.Connection, root: Path) -> None:
    (document_id,) = store(conn, root, "run-web", [article(1)], provider="exa")
    assert backfill(conn, root).written == 0
    assert label_runs(conn, root, ["run-web"]).documents == 0
    assert labels(conn, document_id) is None


@pytest.mark.parametrize("damage", ["deleted", "not-json", "no-path"])
def test_a_lost_artifact_does_not_stop_the_rest_and_a_later_run_repairs_it(
    conn: sqlite3.Connection, root: Path, damage: str
) -> None:
    (lost,) = store(conn, None if damage == "no-path" else root, "run-a", [article(1)])
    (kept,) = store(conn, root, "run-b", [article(2)])
    path = root / "research" / "201" / "run-a.json"
    body = path.read_bytes() if path.exists() else b""
    before = backfill(conn, root, dry_run=True).artifact_unreadable
    if damage == "deleted":
        path.unlink()
    elif damage == "not-json":
        path.write_text(SECRET, encoding="utf-8")
    counts = backfill(conn, root)
    assert counts.written == 1
    assert counts.artifact_unreadable == before + (damage != "no-path")
    assert labels(conn, lost) is None and labels(conn, kept) is not None
    if damage != "no-path":
        path.write_bytes(body)
        assert backfill(conn, root).written == 1
        assert labels(conn, lost) is not None


@pytest.mark.parametrize("wrong", ["retrieval_run_id", "question_id", "provider"])
def test_an_artifact_of_another_run_is_never_read_as_this_one_s(
    conn: sqlite3.Connection, root: Path, wrong: str
) -> None:
    """Review r1, B1. The article matches by URL and text, so only the envelope can tell that
    these signals were sent to another run. Refused, and the document stays eligible for repair."""
    (document_id,) = store(conn, root, "run-a", [article(1, country="US")])
    path = root / "research" / "201" / "run-a.json"
    body = path.read_text(encoding="utf-8")
    envelope = json.loads(body)
    envelope["raw_responses"][0]["as_dicts"][0]["country"] = "GB"
    envelope[wrong] = {"retrieval_run_id": "run-b", "question_id": 202, "provider": "exa"}[wrong]
    path.write_text(json.dumps(envelope), encoding="utf-8")
    before = backfill(conn, root, dry_run=True)
    assert backfill(conn, root).written == 0
    assert before.unmatched == 0 and before.artifact_unreadable > 0
    assert labels(conn, document_id) is None
    path.write_text(body, encoding="utf-8")
    assert backfill(conn, root).written == 1
    assert (labels(conn, document_id) or {})["country"] == '"US"'


def test_an_artifact_nested_past_the_parser_s_depth_is_counted_and_passed_over(
    conn: sqlite3.Connection, root: Path
) -> None:
    """Review r1, B2. The decoder raises ``RecursionError``, which is not a ``ValueError``."""
    (deep,) = store(conn, root, "run-a", [article(1)])
    (kept,) = store(conn, root, "run-b", [article(2)])
    path = root / "research" / "201" / "run-a.json"
    text = path.read_text(encoding="utf-8")
    assert text.count('"Unknown"') == 1
    path.write_text(text.replace('"Unknown"', "[" * 100_000 + "]" * 100_000), encoding="utf-8")
    with pytest.raises(RecursionError):
        json.loads(path.read_text(encoding="utf-8"))
    counts = backfill(conn, root)
    assert counts.written == 1 and counts.artifact_unreadable > 0
    assert labels(conn, deep) is None and labels(conn, kept) is not None


def test_a_ledger_read_that_fails_is_this_module_s_error_on_every_query(
    conn: sqlite3.Connection, root: Path
) -> None:
    """Review r1, B3. Each read of the ledger is refused in turn, the recovery path's included."""
    store(conn, None, "run-a", [article(1)])
    (root / "research").mkdir(parents=True)
    conn.execute(
        "UPDATE research_runs SET raw_response_path = 'research/201/gone.json' "
        "WHERE retrieval_run_id = 'run-a'"
    )
    refused, statement = 0, 0
    while True:
        seen = 0

        def refuse(action: int, *_: Any, target: int = statement) -> int:
            nonlocal seen
            if action == sqlite3.SQLITE_SELECT:
                seen += 1
                if seen == target + 1:
                    return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        # A fresh connection each time: a cached statement is not authorized again.
        fresh = sqlite3.connect(conn.execute("PRAGMA database_list").fetchone()[2])
        fresh.set_authorizer(refuse)
        try:
            backfill(fresh, root)
        except DocumentLabellingError as exc:
            assert exc.__suppress_context__
            refused += 1
        else:
            break
        finally:
            fresh.close()
        statement += 1
    assert refused >= 3


def test_the_worker_is_told_when_an_artifact_it_just_stored_cannot_be_read(
    conn: sqlite3.Connection, root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The other runs are still labelled, and the poll logs one line."""
    store(conn, root, "run-a", [article(1)])
    (kept,) = store(conn, root, "run-b", [article(2)])
    (root / "research" / "201" / "run-a.json").unlink()
    question = checkpoint(conn, ["run-a", "run-b"])
    with caplog.at_level(logging.WARNING):
        document_labels.label_checkpointed_runs(conn, question, WHEN, artifact_root=root)
    assert caplog.text.count("SignalArtifactError") == 1
    assert labels(conn, kept) is not None


def test_the_backfill_moves_no_packet_hash_record_hash_or_row(
    conn: sqlite3.Connection, root: Path
) -> None:
    """AC4."""
    store(conn, root, "run-a", [article(1), article(2)])
    before = existing_state(conn)
    assert len(before["packets"]) >= 5 and len(before["records"]) >= 5
    assert backfill(conn, root).written == 2
    assert existing_state(conn) == before


def test_a_refused_write_labels_nothing_of_its_run(
    conn: sqlite3.Connection, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = store(conn, root, "run-a", [article(1), article(2)])
    real, calls = append_document_labels, []

    def second_fails(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) == 2:
            raise LabelError(SECRET)
        return real(*args, **kwargs)

    monkeypatch.setattr(asknews_signals, "append_document_labels", second_fails)
    with pytest.raises(DocumentLabellingError) as caught:
        backfill(conn, root)
    assert SECRET not in str(caught.value) and caught.value.__suppress_context__
    assert [labels(conn, document_id) for document_id in ids] == [None, None]


def test_the_backfill_refuses_a_connection_that_is_not_one(root: Path) -> None:
    with pytest.raises(DocumentLabellingError):
        backfill(object(), root)  # type: ignore[arg-type]


# ── the persist path (AC3) ───────────────────────────────────────────────────


def checkpoint(conn: sqlite3.Connection, run_ids: list[str]) -> Any:
    from whiskeyjack_bot.tournament_state import append, question_fingerprint

    record_id = conn.execute(
        "SELECT record_id FROM forecast_records WHERE question_id = 201"
    ).fetchone()[0]
    question = read_forecast_record(conn, record_id).question
    append(
        conn,
        "research_checkpoint",
        question_fingerprint(question),
        {"at": WHEN.isoformat(), "run_ids": run_ids},
    )
    return question


def test_an_attempt_labels_only_its_own_runs(conn: sqlite3.Connection, root: Path) -> None:
    (mine,) = store(conn, root, "run-a", [article(1)])
    (other,) = store(conn, root, "run-b", [article(2)])
    question = checkpoint(conn, ["run-a"])
    document_labels.label_checkpointed_runs(conn, question, WHEN, artifact_root=root)
    assert labels(conn, mine) == signal_labels(article(1))
    assert labels(conn, other) is None
    # A back-fill finds the live labelling and leaves it: one labeller, one rule.
    assert backfill(conn, root).skipped == 1


def test_a_run_kept_without_its_artifact_is_counted_quietly(
    conn: sqlite3.Connection, root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Retention switched off is a configuration, so a poll must not warn about it every time."""
    (document_id,) = store(conn, None, "run-a", [article(1)])
    question = checkpoint(conn, ["run-a"])
    with caplog.at_level(logging.WARNING):
        document_labels.label_checkpointed_runs(conn, question, WHEN, artifact_root=root)
    assert caplog.text == ""
    assert labels(conn, document_id) is None
    assert label_runs(conn, root, ["run-a"]).artifact_unreadable == 1


@pytest.mark.parametrize("broken", ["signals", "publisher"])
def test_neither_pass_can_fail_the_attempt_or_stop_the_other(
    conn: sqlite3.Connection,
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    broken: str,
) -> None:
    (document_id,) = store(conn, root, "run-a", [article(1)])
    question = checkpoint(conn, ["run-a"])

    def fail(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(SECRET)

    if broken == "signals":
        monkeypatch.setattr(asknews_signals, "read_raw_responses", fail)
    else:
        monkeypatch.setattr(document_labels, "load_registry", fail)
    with caplog.at_level(logging.WARNING):
        document_labels.label_checkpointed_runs(conn, question, WHEN, artifact_root=root)
    assert not conn.in_transaction
    publisher = read_document_labels(conn, document_id, "publisher_class")
    assert (labels(conn, document_id) is None) == (broken == "signals")
    assert (publisher is None) == (broken == "publisher")
    assert "RuntimeError" in caplog.text and SECRET not in caplog.text


# ── the command ──────────────────────────────────────────────────────────────


def test_the_command_writes_the_signals_beside_the_other_labels(
    ledger_path: Path,
    conn: sqlite3.Connection,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in (
        "METACULUS_TOKEN",
        "OPENROUTER_API_KEY",
        "ASKNEWS_CLIENT_ID",
        "ASKNEWS_CLIENT_SECRET",
        "EXA_API_KEY",
    ):
        monkeypatch.setenv(name, "fakeFAKE1234")
    root = tmp_path / "data" / "artifacts"
    data = yaml.safe_load((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    data["model"]["name"] = "openrouter/test-model"
    data["storage"]["sqlite_path"] = str(ledger_path)
    data["storage"]["artifact_root"] = str(root)
    data["storage"]["export_root"] = str(tmp_path / "data" / "exports")
    data["logging"]["file"] = str(tmp_path / "data" / "logs" / "bot.jsonl")
    data["forecast"]["prompt_path"] = str(REPO_ROOT / "prompts" / "forecaster.md")
    data["retrieval"]["social"]["account_allowlist_path"] = str(
        REPO_ROOT / "config" / "x_accounts.yaml"
    )
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    store(conn, root, "run-a", [article(1, bias=SECRET, page_rank=None)])
    argv = ["label-documents", "--config", str(path)]
    outputs = []
    for extra in (["--dry-run"], [], []):
        assert main([*argv, *extra]) == EXIT_OK
        out = capsys.readouterr().out
        assert SECRET not in out
        outputs.append(json.loads(out)["asknews_signals"])
    dry, wrote, again = outputs
    assert dry == wrote and wrote["written"] == 1 and wrote["missing"] == {"page_rank": 1}
    assert again["written"] == 0 and again["skipped"] == 1
    check = connect_readonly(ledger_path)
    try:
        rows = check.execute(
            "SELECT COUNT(*) FROM document_labels WHERE label_set = ?", (ASKNEWS_SIGNALS_SET,)
        ).fetchone()
        assert tuple(rows) == (6,)
    finally:
        check.close()
