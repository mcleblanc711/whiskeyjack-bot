"""Writing publisher-class and resolution-source-match labels (M1-369, AC2, AC5, AC6).

The fixture is ``source_rows``'s ledger (ten stored documents across four questions, every one
with a forecast record) plus, per test, runs stored here with URLs chosen for the case: a
registry domain, an unlisted one, and a question with no forecast record.
"""

from __future__ import annotations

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

import whiskeyjack_bot.research.document_labels as document_labels
from whiskeyjack_bot.cli import EXIT_REFUSED, main
from whiskeyjack_bot.env_verify import EXIT_OK
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.labels import LabelError, read_document_labels
from whiskeyjack_bot.ledger import connect, connect_readonly
from whiskeyjack_bot.questions.model import CanonicalQuestion
from whiskeyjack_bot.research.document_labels import (
    RESOLUTION_SOURCE_MATCH_PROGRAM,
    DocumentLabellingError,
    LabellingItem,
    backfill,
    label_documents,
    label_new_documents,
    match_value,
)
from whiskeyjack_bot.research.model import validate_document, validate_run
from whiskeyjack_bot.research.publishers import PublisherRegistry, load_registry
from whiskeyjack_bot.research.store import persist_retrieval

REPO_ROOT = Path(__file__).resolve().parents[2]
_WHEN = "2026-12-01T12:00:00+00:00"
_LATER = "2026-12-01T12:05:00+00:00"
# A question no forecast record names: its text is not in the ledger.
ORPHAN_QUESTION = 990
# A host no log line or error may carry.
SECRET_HOST = "zq-secret-host.example.net"


def _registry_file(tmp_path: Path, version: int, entries: dict[str, str], name: str) -> Path:
    path = tmp_path / name
    path.write_text(
        yaml.safe_dump(
            {
                "schema_version": 1,
                "registry_version": version,
                "label_set_version": 1,
                "entries": [
                    {"domain": domain, "publisher_class": value}
                    for domain, value in sorted(entries.items())
                ],
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def registry_path(tmp_path: Path) -> Path:
    return _registry_file(
        tmp_path, 1, {"example.org": "specialist", "apnews.com": "wire"}, "registry-v1.yaml"
    )


@pytest.fixture
def registry(registry_path: Path) -> PublisherRegistry:
    return load_registry(registry_path)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_source_ledger(tmp_path_factory.mktemp("labels-template") / "ledger.sqlite3")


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


def _store(conn: sqlite3.Connection, run_id: str, question_id: int, urls: list[str]) -> list[str]:
    """Persist one completed run with a document per URL; return the minted ids."""
    run = validate_run(
        {
            "retrieval_run_id": run_id,
            "question_id": question_id,
            "provider": "asknews",
            "provider_config": {},
            "queries": ["q"],
            "started_at_utc": _WHEN,
            "completed_at_utc": _LATER,
            "freshness_cutoff_utc": None,
            "cost_usd": None,
        }
    )
    documents = [
        validate_document(
            {
                "retrieval_run_id": run_id,
                "original_url": url,
                "canonical_url": url,
                "title": f"t{index}",
                "snippet": f"s{index}",
                "published_at_utc": _WHEN,
                "retrieved_at_utc": _LATER,
                "source_type": "news",
                "provenance": "direct_api",
                "content_sha256": f"{index + 0xC000 + len(run_id):064x}",
            }
        )
        for index, url in enumerate(urls)
    ]
    return list(persist_retrieval(conn, run, documents))


def _question(conn: sqlite3.Connection, criteria: str) -> CanonicalQuestion:
    """A real stored question, with resolution criteria naming what the test needs."""
    question = read_forecast_record(conn, "rec-src").question
    return question.model_copy(update={"resolution_criteria": criteria, "fine_print": None})


def _labels(conn: sqlite3.Connection, document_id: str, label_set: str) -> dict[str, str] | None:
    labelling = read_document_labels(conn, document_id, label_set)
    return None if labelling is None else labelling.as_dict()


def _count(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM document_labels").fetchone()[0])


# ── the match rule (AC5) ─────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("url", "domains", "expected"),
    [
        ("https://results.cik.bg/x", ("results.cik.bg",), "match"),
        ("https://www.results.cik.bg/x", ("results.cik.bg.",), "match"),
        ("https://RESULTS.CIK.BG./x", ("results.cik.bg",), "match"),
        ("https://cik.bg/x", ("results.cik.bg",), "no_match"),
        ("https://sub.results.cik.bg/x", ("results.cik.bg",), "no_match"),
        ("https://[abc/x", ("results.cik.bg",), "no_match"),
        ("https://results.cik.bg/x", (), "no_named_source"),
    ],
)
def test_match_value_is_the_quality_rule(url: str, domains: tuple[str, ...], expected: str) -> None:
    assert match_value(url, domains) == expected


# ── the back-fill (AC2) ──────────────────────────────────────────────────────


def test_the_backfill_labels_every_stored_document_and_a_rerun_writes_nothing(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    stored = [row[0] for row in conn.execute("SELECT document_id FROM research_documents")]
    assert len(stored) == 10  # the witness that the fixture is not empty
    first = backfill(conn, registry)
    assert first.documents == 10
    assert first.publisher_class_written == 10 and first.publisher_class_skipped == 0
    assert first.classes == {"specialist": 10}
    # Every fixture question has a record and names no source.
    assert first.resolution_source_match_written == 10
    assert first.matches == {"no_named_source": 10}
    for document_id in stored:
        assert _labels(conn, document_id, "publisher_class") == {"class": "specialist"}
        assert _labels(conn, document_id, "resolution_source_match") == {"match": "no_named_source"}
        labelling = read_document_labels(conn, document_id, "publisher_class")
        assert labelling is not None
        assert labelling.labeller.program_version == registry.labeller_program_version
    rows = _count(conn)

    second = backfill(conn, registry)
    assert _count(conn) == rows
    assert second.publisher_class_written == 0 and second.publisher_class_skipped == 10
    assert second.resolution_source_match_written == 0
    assert second.resolution_source_match_skipped == 10


def test_an_unlisted_domain_is_labelled_unlabelled_never_guessed(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    (listed, unlisted, wwwed) = _store(
        conn,
        "run-orphan",
        ORPHAN_QUESTION,
        ["https://apnews.com/a", f"https://{SECRET_HOST}/b", "https://www.apnews.com/c"],
    )
    summary = backfill(conn, registry)
    assert _labels(conn, listed, "publisher_class") == {"class": "wire"}
    assert _labels(conn, wwwed, "publisher_class") == {"class": "wire"}
    assert _labels(conn, unlisted, "publisher_class") == {"class": "unlabelled"}
    assert summary.classes == {"specialist": 10, "unlabelled": 1, "wire": 2}


def test_a_question_with_no_stored_text_gets_a_class_and_no_match_label(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    (document_id,) = _store(conn, "run-orphan", ORPHAN_QUESTION, ["https://apnews.com/a"])
    summary = backfill(conn, registry)
    assert summary.resolution_source_match_unavailable == 1
    assert _labels(conn, document_id, "publisher_class") == {"class": "wire"}
    assert _labels(conn, document_id, "resolution_source_match") is None


def test_the_backfill_matches_against_each_question_s_recorded_criteria(
    conn: sqlite3.Connection, registry: PublisherRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Question 201's record names its documents' host, 203's names another host."""
    real = document_labels.source_domains

    def named(question: CanonicalQuestion) -> tuple[str, ...]:
        return {201: ("news.example.org",), 203: ("other.example.org",)}.get(
            question.question_id, real(question)
        )

    monkeypatch.setattr(document_labels, "source_domains", named)
    summary = backfill(conn, registry)
    assert summary.matches == {"match": 3, "no_match": 3, "no_named_source": 4}
    for document_id, question_id in conn.execute(
        "SELECT d.document_id, r.question_id FROM research_documents d "
        "JOIN research_runs r USING (retrieval_run_id)"
    ).fetchall():
        expected = {201: "match", 203: "no_match"}.get(question_id, "no_named_source")
        assert _labels(conn, document_id, "resolution_source_match") == {"match": expected}


def test_records_that_disagree_on_the_named_domains_give_no_answer(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Question 113 has two records; if their criteria named different hosts, no guess."""
    answers = iter([("a.example",), ("b.example",)])
    monkeypatch.setattr(document_labels, "source_domains", lambda question: next(answers))
    assert document_labels._question_domains(conn, [113]) == {113: None}


def test_records_that_agree_give_their_answer(conn: sqlite3.Connection) -> None:
    assert document_labels._question_domains(conn, [113, 201, ORPHAN_QUESTION]) == {
        113: (),
        201: (),
        ORPHAN_QUESTION: None,
    }


def test_a_new_registry_writes_a_new_labelling_and_an_older_one_rerun_writes_nothing(
    conn: sqlite3.Connection, registry: PublisherRegistry, tmp_path: Path
) -> None:
    backfill(conn, registry)
    newer = load_registry(
        _registry_file(tmp_path, 2, {"example.org": "national_news"}, "registry-v2.yaml")
    )
    summary = backfill(conn, newer)
    assert summary.publisher_class_written == 10
    # The match rule did not change, so its labels are not rewritten.
    assert summary.resolution_source_match_written == 0
    (document_id,) = conn.execute("SELECT document_id FROM research_documents LIMIT 1").fetchone()
    assert _labels(conn, document_id, "publisher_class") == {"class": "national_news"}
    rows = _count(conn)
    # A stale checkout rerunning the older registry cannot win back by timestamp.
    stale = backfill(conn, registry)
    assert stale.publisher_class_written == 0 and _count(conn) == rows
    assert _labels(conn, document_id, "publisher_class") == {"class": "national_news"}


def test_a_dry_run_on_a_read_only_connection_writes_nothing_and_counts_the_same(
    ledger_path: Path, registry: PublisherRegistry
) -> None:
    readonly = connect_readonly(ledger_path)
    try:
        dry = backfill(readonly, registry, dry_run=True)
        assert int(readonly.execute("SELECT COUNT(*) FROM document_labels").fetchone()[0]) == 0
    finally:
        readonly.close()
    writer = connect(ledger_path)
    try:
        real = backfill(writer, registry)
    finally:
        writer.close()
    assert dry.dry_run and not real.dry_run
    assert (dry.publisher_class_written, dry.classes, dry.matches) == (
        real.publisher_class_written,
        real.classes,
        real.matches,
    )


def test_a_batch_that_fails_writes_nothing_of_itself(
    conn: sqlite3.Connection, registry: PublisherRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = document_labels.append_document_labels
    calls = {"n": 0}

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 7:  # inside the second batch of three documents
            raise LabelError("the labelling was refused by the ledger")
        return real(*args, **kwargs)

    monkeypatch.setattr(document_labels, "append_document_labels", flaky)
    with pytest.raises(DocumentLabellingError, match="could not be labelled"):
        backfill(conn, registry, batch_size=3)
    # The first batch (three documents, two sets each) committed; the second wrote nothing.
    assert _count(conn) == 6
    monkeypatch.setattr(document_labels, "append_document_labels", real)
    completed = backfill(conn, registry, batch_size=3)
    assert completed.publisher_class_skipped == 3 and completed.publisher_class_written == 7


@pytest.mark.parametrize("batch_size", [0, -1, True, 1.5])
def test_a_bad_batch_size_is_refused(
    conn: sqlite3.Connection, registry: PublisherRegistry, batch_size: Any
) -> None:
    with pytest.raises(DocumentLabellingError, match="batch_size"):
        backfill(conn, registry, batch_size=batch_size)


def test_label_documents_refuses_wrong_shapes_as_its_own_error(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    item = LabellingItem("x", "https://apnews.com/", ())
    with pytest.raises(DocumentLabellingError):
        label_documents(object(), [item], registry)  # type: ignore[arg-type]
    with pytest.raises(DocumentLabellingError):
        label_documents(conn, [item], {"apnews.com": "wire"})  # type: ignore[arg-type]
    with pytest.raises(DocumentLabellingError):
        label_documents(conn, [{"document_id": "x"}], registry)  # type: ignore[list-item]
    with pytest.raises(DocumentLabellingError):
        label_documents(conn, [item], registry, dry_run=1)  # type: ignore[arg-type]
    # A document the ledger does not hold: the writer's refusal, as this module's error.
    with pytest.raises(DocumentLabellingError):
        label_documents(conn, [item], registry)
    assert _count(conn) == 0


def test_a_malformed_stored_row_is_refused_without_echoing_it(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    conn.execute("DROP TRIGGER IF EXISTS research_runs_validate_on_update")
    for (name,) in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'research_runs'"
    ).fetchall():
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("UPDATE research_runs SET question_id = ? WHERE question_id = 201", (SECRET_HOST,))
    with pytest.raises(DocumentLabellingError) as caught:
        backfill(conn, registry)
    assert SECRET_HOST not in str(caught.value)


# ── AC6: nothing stored moves ────────────────────────────────────────────────


def test_the_backfill_moves_no_packet_hash_record_hash_or_row(
    conn: sqlite3.Connection, registry: PublisherRegistry
) -> None:
    before = existing_state(conn)
    # The witness that the comparison is not vacuous.
    assert len(before["packets"]) >= 5 and len(before["records"]) >= 5
    backfill(conn, registry)
    assert _count(conn) == 20
    assert existing_state(conn) == before


# ── the persist path ─────────────────────────────────────────────────────────


def test_the_persist_path_labels_a_run_s_documents_with_the_question_in_hand(
    conn: sqlite3.Connection, registry_path: Path
) -> None:
    ids = _store(
        conn,
        "run-new",
        201,
        ["https://www.apnews.com/a", "https://results.cik.bg/b", f"https://{SECRET_HOST}/c"],
    )
    question = _question(conn, "Resolves per https://results.cik.bg./2026/ and nothing else.")
    counts = label_new_documents(conn, ids, question, registry_path=registry_path)
    assert counts is not None and counts.publisher_written == 3 and counts.match_written == 3
    assert [_labels(conn, i, "publisher_class") for i in ids] == [
        {"class": "wire"},
        {"class": "unlabelled"},
        {"class": "unlabelled"},
    ]
    assert [_labels(conn, i, "resolution_source_match") for i in ids] == [
        {"match": "no_match"},
        {"match": "match"},
        {"match": "no_match"},
    ]
    match = read_document_labels(conn, ids[1], "resolution_source_match")
    assert match is not None
    assert match.labeller.program_version == RESOLUTION_SOURCE_MATCH_PROGRAM
    # The back-fill then finds them done.
    summary = backfill(conn, load_registry(registry_path))
    assert summary.publisher_class_written == 10  # the fixture's, not these three


def test_the_persist_path_survives_a_missing_registry(
    conn: sqlite3.Connection, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    ids = _store(conn, "run-new", 201, [f"https://{SECRET_HOST}/a"])
    with caplog.at_level(logging.WARNING, logger=document_labels.__name__):
        result = label_new_documents(
            conn, ids, _question(conn, "x"), registry_path=tmp_path / "absent.yaml"
        )
    assert result is None and _count(conn) == 0
    assert "PublisherRegistryError" in caplog.text and SECRET_HOST not in caplog.text
    # The documents the run stored are untouched, and the connection is still usable.
    assert tuple(
        conn.execute(
            "SELECT COUNT(*) FROM research_documents WHERE retrieval_run_id = 'run-new'"
        ).fetchone()
    ) == (1,)
    assert not conn.in_transaction


def test_the_persist_path_survives_a_ledger_refusal_mid_run(
    conn: sqlite3.Connection,
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = _store(conn, "run-new", 201, ["https://apnews.com/a", "https://apnews.com/b"])
    real = document_labels.append_document_labels
    calls = {"n": 0}

    def refuse_third(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            raise LabelError("the labelling was refused by the ledger")
        return real(*args, **kwargs)

    monkeypatch.setattr(document_labels, "append_document_labels", refuse_third)
    with caplog.at_level(logging.WARNING, logger=document_labels.__name__):
        assert (
            label_new_documents(conn, ids, _question(conn, "x"), registry_path=registry_path)
            is None
        )
    # One transaction: the two labels written before the refusal are rolled back with it.
    assert _count(conn) == 0 and not conn.in_transaction
    assert "DocumentLabellingError" in caplog.text


def test_the_persist_path_survives_a_bug(
    conn: sqlite3.Connection,
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The breadth of the catch is the contract: a sidecar must not be able to fail a poll."""
    ids = _store(conn, "run-new", 201, ["https://apnews.com/a"])

    def broken(url: object, registry: object) -> str:
        raise TypeError(SECRET_HOST)

    monkeypatch.setattr(document_labels, "publisher_class", broken)
    with caplog.at_level(logging.WARNING, logger=document_labels.__name__):
        assert (
            label_new_documents(conn, ids, _question(conn, "x"), registry_path=registry_path)
            is None
        )
    assert "TypeError" in caplog.text and SECRET_HOST not in caplog.text
    assert not conn.in_transaction


def test_the_persist_path_uses_the_committed_registry_by_default(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(REPO_ROOT)
    ids = _store(conn, "run-new", 201, ["https://apnews.com/a"])
    assert label_new_documents(conn, ids, _question(conn, "x")) is not None
    labelling = read_document_labels(conn, ids[0], "publisher_class")
    assert labelling is not None and labelling.as_dict() == {"class": "wire"}
    assert labelling.labeller.program_version == load_registry().labeller_program_version


# ── the command ──────────────────────────────────────────────────────────────


@pytest.fixture
def config_file(tmp_path: Path, ledger_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in (
        "METACULUS_TOKEN",
        "OPENROUTER_API_KEY",
        "ASKNEWS_CLIENT_ID",
        "ASKNEWS_CLIENT_SECRET",
        "EXA_API_KEY",
    ):
        monkeypatch.setenv(name, "fakeFAKE1234")
    data = yaml.safe_load((REPO_ROOT / "config.example.yaml").read_text(encoding="utf-8"))
    data["model"]["name"] = "openrouter/test-model"
    data["storage"]["sqlite_path"] = str(ledger_path)
    data["storage"]["artifact_root"] = str(tmp_path / "data" / "artifacts")
    data["storage"]["export_root"] = str(tmp_path / "data" / "exports")
    data["logging"]["file"] = str(tmp_path / "data" / "logs" / "bot.jsonl")
    data["forecast"]["prompt_path"] = str(REPO_ROOT / "prompts" / "forecaster.md")
    data["retrieval"]["social"]["account_allowlist_path"] = str(
        REPO_ROOT / "config" / "x_accounts.yaml"
    )
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_the_command_dry_runs_then_writes_then_writes_nothing(
    config_file: Path,
    registry_path: Path,
    ledger_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    argv = ["label-documents", "--config", str(config_file), "--registry", str(registry_path)]
    assert main([*argv, "--dry-run"]) == EXIT_OK
    dry = json.loads(capsys.readouterr().out)
    assert dry["dry_run"] is True and dry["publisher_class_written"] == 10
    assert main(argv) == EXIT_OK
    wrote = json.loads(capsys.readouterr().out)
    assert wrote["publisher_class_written"] == 10 and wrote["classes"] == {"specialist": 10}
    assert main(argv) == EXIT_OK
    again = json.loads(capsys.readouterr().out)
    assert again["publisher_class_written"] == 0 and again["publisher_class_skipped"] == 10
    check = connect_readonly(ledger_path)
    try:
        assert int(check.execute("SELECT COUNT(*) FROM document_labels").fetchone()[0]) == 20
    finally:
        check.close()


def test_the_command_refuses_a_bad_registry_without_touching_the_ledger(
    config_file: Path, tmp_path: Path, ledger_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("schema_version: 1\nentries: []\n", encoding="utf-8")
    code = main(["label-documents", "--config", str(config_file), "--registry", str(bad)])
    assert code not in (EXIT_OK, EXIT_REFUSED)
    assert "invalid publisher registry" in capsys.readouterr().out
    check = connect_readonly(ledger_path)
    try:
        assert int(check.execute("SELECT COUNT(*) FROM document_labels").fetchone()[0]) == 0
    finally:
        check.close()


# ── review round 1: which publisher_class labelling is current (B3), and its provenance (B4) ──


class _FixedClock(datetime):
    """``labels``' clock, held at one instant: an ordinary backward step of the wall clock."""

    instant = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return cls.instant


def _label_at(
    monkeypatch: pytest.MonkeyPatch,
    conn: sqlite3.Connection,
    ids: list[str],
    registry: PublisherRegistry,
    instant: datetime,
) -> None:
    import whiskeyjack_bot.labels as labels_module

    monkeypatch.setattr(_FixedClock, "instant", instant)
    monkeypatch.setattr(labels_module, "datetime", _FixedClock)
    items = [
        document_labels.LabellingItem(document_id, "https://apnews.com/a", ())
        for document_id in ids
    ]
    document_labels.label_documents(conn, items, registry)
    monkeypatch.undo()


def test_a_newer_registry_is_current_even_after_the_clock_stepped_back(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    registry: PublisherRegistry,
) -> None:
    """Round 1, B3. v1 labelled at 12:00:00, then v2 at 11:59:59 after a clock correction.
    By timestamp v1 was still the latest, so the report kept the old class, and rerunning v2
    wrote nothing. The registry version decides, not the clock."""
    from whiskeyjack_bot.report import _publisher_class

    ids = _store(conn, "run-clock", ORPHAN_QUESTION, ["https://apnews.com/a"])
    v2 = load_registry(_registry_file(tmp_path, 2, {"apnews.com": "official"}, "registry-v2.yaml"))
    _label_at(
        monkeypatch, conn, ids, registry, datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
    )
    _label_at(monkeypatch, conn, ids, v2, datetime(2026, 12, 1, 11, 59, 59, tzinfo=timezone.utc))
    assert _publisher_class(conn, ids[0]) == ("official", v2.labeller_program_version)


def test_an_older_registry_rerun_later_does_not_become_current(
    conn: sqlite3.Connection,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    registry: PublisherRegistry,
) -> None:
    """The other order: v2 first, then a stale checkout's v1 on a document v1 never labelled.
    v1 is later by the clock and still not current."""
    from whiskeyjack_bot.report import _publisher_class

    ids = _store(conn, "run-stale", ORPHAN_QUESTION, ["https://apnews.com/a"])
    v2 = load_registry(_registry_file(tmp_path, 2, {"apnews.com": "official"}, "registry-v2.yaml"))
    _label_at(monkeypatch, conn, ids, v2, datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc))
    _label_at(
        monkeypatch, conn, ids, registry, datetime(2026, 12, 1, 12, 5, 0, tzinfo=timezone.utc)
    )
    assert _publisher_class(conn, ids[0]) == ("official", v2.labeller_program_version)


@pytest.mark.parametrize(
    "labeller",
    [
        "program:fixture-provenance-canary",
        "program:publisher-class-registry/v1/sha256:" + "A" * 64,
        "program:publisher-class-registry/v0/sha256:" + "a" * 64,
        "program:publisher-class-registry/v1/sha256:" + "a" * 63,
        "model",
    ],
    ids=["canary", "upper-hex", "v0", "short-sha", "model"],
)
def test_a_publisher_class_labelling_not_written_from_a_registry_is_refused_by_the_report(
    conn: sqlite3.Connection, labeller: str
) -> None:
    """Round 1, B4. The public writer accepts any program or model labeller for the set, and
    the report rendered whatever it found as the registry. Now a labelling whose labeller is
    not a registry's is refused as ReportError, without echoing it."""
    from whiskeyjack_bot.labels import Labeller, append_document_labels
    from whiskeyjack_bot.report import ReportError, _publisher_class

    ids = _store(conn, "run-canary", ORPHAN_QUESTION, ["https://apnews.com/a"])
    who = (
        Labeller.model("fixture-model", "b" * 64)
        if labeller == "model"
        else Labeller.program(labeller.removeprefix("program:"))
    )
    append_document_labels(
        conn,
        document_id=ids[0],
        label_set="publisher_class",
        label_set_version=1,
        labels={"class": "wire"},
        labeller=who,
    )
    with pytest.raises(ReportError) as raised:
        _publisher_class(conn, ids[0])
    assert "canary" not in str(raised.value) and "fixture-model" not in str(raised.value)
    assert raised.value.__cause__ is None


# ── review round 1, B1: the labeller's own deadline, outside the question's ───────────────


def test_the_labeller_s_own_deadline_is_caught_and_writes_nothing(
    conn: sqlite3.Connection,
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The deadline's ``_PhaseExpired`` is a ``BaseException``; an ``except Exception`` alone let
    it out. A slow registry read stands in for ordinary local I/O using up the bound."""
    import time

    ids = _store(conn, "run-slow", 201, ["https://apnews.com/a"])
    real = document_labels.load_registry

    def slow(path: Any) -> PublisherRegistry:
        time.sleep(0.5)
        return real(path)

    monkeypatch.setattr(document_labels, "load_registry", slow)
    with caplog.at_level(logging.WARNING, logger=document_labels.__name__):
        result = document_labels.label_run_documents(
            conn,
            ["run-slow"],
            _question(conn, "x"),
            registry_path=registry_path,
            timeout_seconds=0.05,
        )
    assert result is None
    assert "TournamentError" in caplog.text or "_PhaseExpired" in caplog.text
    assert _labels(conn, ids[0], "publisher_class") is None
    assert not conn.in_transaction


def test_the_labeller_will_not_arm_its_deadline_inside_another_phase(
    conn: sqlite3.Connection, registry_path: Path
) -> None:
    """Arming its own timer would cancel the enclosing phase's. It refuses instead, and the
    enclosing deadline is still armed afterwards."""
    import signal

    from whiskeyjack_bot.timeouts import phase_timeout

    ids = _store(conn, "run-nested", 201, ["https://apnews.com/a"])
    with phase_timeout(30):
        result = document_labels.label_run_documents(
            conn, ["run-nested"], _question(conn, "x"), registry_path=registry_path
        )
        remaining = signal.getitimer(signal.ITIMER_REAL)[0]
    assert result is None
    assert remaining > 25
    assert _labels(conn, ids[0], "publisher_class") is None


def test_label_run_documents_labels_exactly_the_named_runs(
    conn: sqlite3.Connection, registry_path: Path
) -> None:
    named = _store(conn, "run-named", 201, ["https://apnews.com/a", "https://example.org/b"])
    other = _store(conn, "run-other", 201, ["https://apnews.com/c"])
    counts = document_labels.label_run_documents(
        conn, ["run-named"], _question(conn, "x"), registry_path=registry_path
    )
    assert counts is not None and counts.publisher_written == 2
    assert _labels(conn, named[0], "publisher_class") == {"class": "wire"}
    assert _labels(conn, other[0], "publisher_class") is None


@pytest.mark.parametrize("run_ids", [[7], [None], ["run-x", b"run-y"]])
def test_label_run_documents_refuses_a_malformed_run_id_quietly(
    conn: sqlite3.Connection, registry_path: Path, run_ids: list[Any]
) -> None:
    assert (
        document_labels.label_run_documents(
            conn, run_ids, _question(conn, "x"), registry_path=registry_path
        )
        is None
    )


# ── review round 2 ────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("statement", ["BEGIN IMMEDIATE", "COMMIT"])
def test_a_deadline_at_a_transaction_boundary_leaves_no_transaction_open(
    conn: sqlite3.Connection,
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    statement: str,
) -> None:
    """Round 2, finding 1. ``transaction`` runs BEGIN before its ``try`` and COMMIT after it, so
    the deadline's signal landing just after BEGIN, or just before COMMIT (ordinary lock or I/O
    latency), left the worker's connection inside a transaction, and the heartbeat written next
    was lost with it. Simulated by raising what the signal handler raises at that point."""
    import whiskeyjack_bot.lifecycle as lifecycle
    from whiskeyjack_bot.timeouts import _PhaseExpired

    _store(conn, "run-edge", 201, ["https://apnews.com/a"])
    real = lifecycle._control

    def late(connection: sqlite3.Connection, sql: str, **kwargs: Any) -> None:
        # BEGIN: the signal lands as BEGIN returns, before the block's ``try``. COMMIT: it
        # lands after the block's last write, before COMMIT runs, outside the ``try`` too.
        if sql == statement == "COMMIT":
            raise _PhaseExpired
        real(connection, sql, **kwargs)
        if sql == statement:
            raise _PhaseExpired

    monkeypatch.setattr(lifecycle, "_control", late)
    assert (
        document_labels.label_run_documents(
            conn, ["run-edge"], _question(conn, "x"), registry_path=registry_path
        )
        is None
    )
    assert not conn.in_transaction
    monkeypatch.undo()
    # The connection is usable, and what the worker writes next is durable.
    with document_labels.transaction(conn):
        conn.execute("SELECT 1")
    assert not conn.in_transaction


def test_the_labeller_refuses_to_start_inside_a_caller_s_transaction(
    conn: sqlite3.Connection, registry_path: Path
) -> None:
    """Its rollback-on-failure is only safe when the transaction is its own."""
    ids = _store(conn, "run-held", 201, ["https://apnews.com/a"])
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert (
            document_labels.label_run_documents(
                conn, ["run-held"], _question(conn, "x"), registry_path=registry_path
            )
            is None
        )
        assert conn.in_transaction
    finally:
        conn.execute("ROLLBACK")
    assert _labels(conn, ids[0], "publisher_class") is None


def test_a_registry_version_past_eighteen_digits_is_read_back_and_ordered(
    conn: sqlite3.Connection, tmp_path: Path
) -> None:
    """Round 2, finding 3. The schema takes any positive integer, and a timestamp-shaped
    version has 19 digits; the reader's pattern stopped at 18. Order stays numeric."""
    from whiskeyjack_bot.report import _publisher_class

    ids = _store(conn, "run-big", ORPHAN_QUESTION, ["https://apnews.com/a"])
    small = load_registry(_registry_file(tmp_path, 9, {"apnews.com": "wire"}, "r9.yaml"))
    big = load_registry(
        _registry_file(tmp_path, 1796990400000000000, {"apnews.com": "official"}, "rbig.yaml")
    )
    items = [document_labels.LabellingItem(ids[0], "https://apnews.com/a", ())]
    document_labels.label_documents(conn, items, big)
    document_labels.label_documents(conn, items, small)
    assert _publisher_class(conn, ids[0]) == ("official", big.labeller_program_version)


def test_label_checkpointed_runs_labels_only_this_attempt_s_checkpoints(
    conn: sqlite3.Connection, registry_path: Path, tmp_path: Path
) -> None:
    """The runs are the ones named by checkpoints at this attempt's ``now``: research and lens
    both, and nothing an earlier attempt checkpointed."""
    from whiskeyjack_bot.tournament_state import append, question_fingerprint

    question = _question(conn, "x")
    fingerprint = question_fingerprint(question)
    now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
    earlier = datetime(2026, 12, 11, 11, 0, tzinfo=timezone.utc)
    this_research = _store(conn, "run-now", 201, ["https://apnews.com/a"])
    this_lens = _store(conn, "run-lens", 201, ["https://apnews.com/b"])
    before = _store(conn, "run-before", 201, ["https://apnews.com/c"])
    append(
        conn,
        "research_checkpoint",
        fingerprint,
        {"at": earlier.isoformat(), "run_ids": ["run-before"]},
    )
    append(
        conn, "research_checkpoint", fingerprint, {"at": now.isoformat(), "run_ids": ["run-now"]}
    )
    append(
        conn,
        "local_lens_checkpoint",
        fingerprint,
        {"at": now.isoformat(), "lens_run_ids": ["run-lens"]},
    )
    counts = document_labels.label_checkpointed_runs(
        conn, question, now, artifact_root=tmp_path / "artifacts", registry_path=registry_path
    )
    assert counts is not None and counts.publisher_written == 2
    assert _labels(conn, this_research[0], "publisher_class") is not None
    assert _labels(conn, this_lens[0], "publisher_class") is not None
    assert _labels(conn, before[0], "publisher_class") is None
