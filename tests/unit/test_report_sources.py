"""M5-807: the source axis on the attribution report, derived from a real ledger.

The fixture (``tests/source_rows.py``) reaches two providers, both reserved buckets, a cited and
an uncited document of each provider, a repeated content hash, a scored record supplied nothing,
and every background reading. Every expected number below is **hand arithmetic over that
fixture** (written out beside each assertion), not a second run of the code under test, and the
reconciliation tests recount from ``records.jsonl`` itself.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from query_rows import DRIFT_RECORD, SOURCE_RECORD, TEXT_CANARY, _response, _seed_sourced
from source_rows import (
    BARE_RECORD,
    EXA_RECORD,
    MIXED_RECORD,
    _hash,
    _persist,
    build_source_ledger,
)

from whiskeyjack_bot.labels import Labeller, append_document_labels
from whiskeyjack_bot.forecast.inputs import SourceReference
from whiskeyjack_bot.ledger import connect, connect_readonly
from whiskeyjack_bot.query.tools import LedgerQuery
from whiskeyjack_bot.report import (
    HASH_MISMATCH,
    MANIFEST_FILENAME,
    RECORDS_FILENAME,
    REPORT_FILENAME,
    RESERVED_PROVIDER_BUCKETS,
    SMALL_SAMPLE_THRESHOLD,
    SOURCES_STATEMENT,
    UNLABELLED,
    UNSTORED,
    ReportError,
    write_report,
)
from whiskeyjack_bot.research.model import RetrievalProvider
from whiskeyjack_bot.research.store import canonical_sha256, load_stored_documents

_PROVIDERS = ("asknews", "exa", HASH_MISMATCH, UNSTORED)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_source_ledger(tmp_path_factory.mktemp("sources-template") / "ledger.sqlite3")


@pytest.fixture
def ledger(template: Path, tmp_path: Path) -> Path:
    target = tmp_path / "ledger" / "ledger.sqlite3"
    target.parent.mkdir(parents=True)
    source = sqlite3.connect(f"{template.resolve().as_uri()}?mode=ro", uri=True)
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    return target


@pytest.fixture(scope="module")
def generated(template: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    destination = tmp_path_factory.mktemp("sources-out") / "report"
    write_report(template, destination)
    return destination


def _report(destination: Path) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads((destination / REPORT_FILENAME).read_text("utf-8"))
    return loaded


def _records(destination: Path) -> list[dict[str, Any]]:
    text = (destination / RECORDS_FILENAME).read_text("utf-8")
    return [json.loads(line) for line in text.splitlines()]


def _row(block: dict[str, Any], dimension: str, bucket: str) -> dict[str, Any]:
    field = "provider" if dimension == "providers" else "publisher_class"
    (row,) = [row for row in block[dimension] if row["key"] == {field: bucket}]
    return row


def _line(destination: Path, record_id: str) -> dict[str, Any]:
    (line,) = [line for line in _records(destination) if line["record_id"] == record_id]
    return line


# ── AC3: the partition, and reconciliation with records.jsonl ────────────────


def test_the_reserved_buckets_cannot_collide_with_a_provider() -> None:
    assert not set(RESERVED_PROVIDER_BUCKETS) & set(RetrievalProvider.__args__)  # type: ignore[attr-defined]
    assert UNLABELLED not in RESERVED_PROVIDER_BUCKETS


def test_every_supplied_document_is_in_exactly_one_provider_row_and_one_class_row(
    generated: Path,
) -> None:
    """Recount every included entry of records.jsonl by its bucket and compare row by row.

    Non-vacuity first: the fixture reaches two providers, both reserved buckets, and a cited and
    an uncited document of each provider -- a partition over one bucket proves nothing.
    """
    block = _report(generated)["sources"]
    entries = [
        entry
        for line in _records(generated)
        if line["included"]
        for entry in line["supplied_sources"]
    ]
    by_provider = Counter(entry["provider"] for entry in entries)
    by_class = Counter(entry["publisher_class"] for entry in entries)
    assert set(by_provider) == set(_PROVIDERS)
    for provider in ("asknews", "exa"):
        cited = {entry["cited"] for entry in entries if entry["provider"] == provider}
        assert cited == {True, False}, provider
    assert {row["key"]["provider"] for row in block["providers"]} == set(by_provider)
    assert {row["key"]["publisher_class"] for row in block["publisher_classes"]} == set(by_class)
    for dimension, field, counts in (
        ("providers", "provider", by_provider),
        ("publisher_classes", "publisher_class", by_class),
    ):
        for row in block[dimension]:
            bucket = row["key"][field]
            assert row["supplied"] == counts[bucket], bucket
            assert row["cited"] == sum(
                1 for entry in entries if entry[field] == bucket and entry["cited"]
            )
        # Each entry is in exactly one row: the rows sum to the totals, no more and no less.
        assert sum(row["supplied"] for row in block[dimension]) == block["totals"]["supplied"]
        assert sum(row["cited"] for row in block[dimension]) == block["totals"]["cited"]
    assert block["totals"]["supplied"] == len(entries)


def test_the_rows_are_hand_counted(generated: Path) -> None:
    block = _report(generated)["sources"]
    # asknews: rec-src 3 (2 cited) + rec-mixed 1 (cited) + rec-exa 1 (uncited).
    asknews = _row(block, "providers", "asknews")
    assert (asknews["n"], asknews["supplied"], asknews["cited"], asknews["distinct_cited"]) == (
        3,
        5,
        3,
        3,
    )
    assert asknews["citation_rate"] == 3 / 5
    # exa: rec-mixed 2 (1 cited) + rec-exa 2 (both cited); rec-exa's first carries the same
    # bytes as rec-mixed's cited one, so three cited entries are two distinct documents.
    exa = _row(block, "providers", "exa")
    assert (exa["n"], exa["supplied"], exa["cited"], exa["distinct_cited"]) == (2, 4, 3, 2)
    # hash_mismatch: rec-drift's src-001 only.
    drift = _row(block, "providers", HASH_MISMATCH)
    assert (drift["n"], drift["supplied"], drift["cited"]) == (1, 1, 1)
    # unstored: 15 included report_rows records x 2 (all cited, one shared hash), rec-drift's
    # never-stored src-002 (cited), rec-mixed's id the store does not hold (uncited).
    unstored = _row(block, "providers", UNSTORED)
    assert (unstored["n"], unstored["supplied"], unstored["cited"]) == (17, 32, 31)
    assert unstored["distinct_cited"] == 2
    # One class: the fixture ledger carries no labels, so every document is unlabelled.
    (only,) = block["publisher_classes"]
    assert only["key"] == {"publisher_class": UNLABELLED}
    assert (only["n"], only["supplied"], only["cited"]) == (19, 42, 38)


def test_the_totals_reconcile_with_records_jsonl(generated: Path) -> None:
    totals = _report(generated)["sources"]["totals"]
    included = [line for line in _records(generated) if line["included"]]
    excluded = [line for line in _records(generated) if not line["included"]]
    # Non-vacuity: an excluded record carries sources too, and they are not counted.
    assert any(line["supplied_sources"] for line in excluded)
    cited = [e for line in included for e in line["supplied_sources"] if e["cited"]]
    readings = Counter(line["load_bearing_background_only"] for line in included)
    assert totals == {
        "forecasts": len(included),
        "supplied": sum(len(line["supplied_sources"]) for line in included),
        "cited": len(cited),
        "distinct_cited": len({entry["content_sha256"] for entry in cited}),
        "unsupplied_citations": sum(line["unsupplied_citations"] for line in included),
        "background_only_all": readings["all"],
        "background_only_any": readings["all"] + readings["some"],
        "evidence_gap_forecasts": sum(1 for line in included if line["evidence_gaps"]),
    }
    # And by hand: 15 + 4 sourced + rec-bare; 42 supplied; 38 cited; the eight cited hashes.
    assert (totals["forecasts"], totals["supplied"], totals["cited"]) == (20, 42, 38)
    assert totals["distinct_cited"] == 8
    assert totals["evidence_gap_forecasts"] == 3


def test_with_and_without_split_the_included_forecasts(generated: Path) -> None:
    report = _report(generated)
    block = report["sources"]
    forecasts = block["totals"]["forecasts"]
    (everything,) = [axis for axis in report["axes"] if axis["axis"] == "all"]
    (group,) = everything["groups"]
    all_cells = {(c["metric"], c["implementation_version"]): c["n"] for c in group["scores"]}
    for dimension in ("providers", "publisher_classes"):
        for row in block[dimension]:
            assert row["with_cited"]["records"] + row["without_cited"]["records"] == forecasts
            halves = Counter[tuple[str, str]]()
            for half in ("with_cited", "without_cited"):
                for cell in row[half]["scores"]:
                    halves[(cell["metric"], cell["implementation_version"])] += cell["n"]
            # Every scored subject's score lands on exactly one side.
            assert dict(halves) == all_cells, row["key"]
    # rec-src and rec-mixed cite asknews; rec-mixed and rec-exa cite exa.
    assert _row(block, "providers", "asknews")["with_cited"]["records"] == 2
    assert _row(block, "providers", "exa")["with_cited"]["records"] == 2
    # rec-bare (scored, supplied nothing) is the one included forecast without an unlabelled one.
    (only,) = block["publisher_classes"]
    assert only["without_cited"]["records"] == 1
    assert {cell["n"] for cell in only["without_cited"]["scores"]} == {1}


def test_every_source_cell_carries_its_small_sample_flag(generated: Path) -> None:
    block = _report(generated)["sources"]
    for dimension in ("providers", "publisher_classes"):
        for row in block[dimension]:
            assert row["small_sample"] is (row["n"] < SMALL_SAMPLE_THRESHOLD)
            for half in ("with_cited", "without_cited"):
                for cell in row[half]["scores"]:
                    assert cell["small_sample"] is (cell["n"] < SMALL_SAMPLE_THRESHOLD)


def test_the_unattributed_warning_counts_the_reserved_buckets(generated: Path) -> None:
    warnings = {w["code"]: w for w in _report(generated)["warnings"]}
    # 32 unstored + 1 hash_mismatch.
    assert warnings["unattributed_sources"]["count"] == 33


# ── AC2: background-only and evidence gaps ───────────────────────────────────


def test_the_background_reading_takes_the_stricter_edge(generated: Path) -> None:
    """``all`` needs every load-bearing fact background-only and at least one fact."""
    # Both facts cite only the background.
    assert _line(generated, MIXED_RECORD)["load_bearing_background_only"] == "all"
    # One background-only fact and one citing a document and the background.
    assert _line(generated, SOURCE_RECORD)["load_bearing_background_only"] == "some"
    # Its one fact cites a document.
    assert _line(generated, EXA_RECORD)["load_bearing_background_only"] == "none"
    # No load-bearing fact at all is not "every fact is background-only".
    assert _line(generated, BARE_RECORD)["load_bearing_background_only"] == "none"
    totals = _report(generated)["sources"]["totals"]
    assert (totals["background_only_all"], totals["background_only_any"]) == (1, 2)


def test_the_hash_mismatch_and_unstored_entries_are_named_per_record(generated: Path) -> None:
    entries = _line(generated, DRIFT_RECORD)["supplied_sources"]
    assert [(e["source_id"], e["provider"], e["publisher_class"]) for e in entries] == [
        ("src-001", HASH_MISMATCH, UNLABELLED),
        ("src-002", UNSTORED, UNLABELLED),
    ]
    mixed = _line(generated, MIXED_RECORD)["supplied_sources"]
    assert [e["provider"] for e in mixed] == ["asknews", "exa", "exa", UNSTORED]
    assert [e["cited"] for e in mixed] == [True, True, False, False]


# ── AC4 and AC5: no text, and the block's own reading ────────────────────────


def test_no_document_text_title_url_or_publisher_reaches_any_output_file(
    generated: Path,
) -> None:
    """Every provider-written field and every recorded URL in the fixture carries the canary."""
    files = sorted(path.name for path in generated.iterdir())
    assert files == sorted([MANIFEST_FILENAME, RECORDS_FILENAME, REPORT_FILENAME])
    for name in files:
        assert TEXT_CANARY not in (generated / name).read_text("utf-8"), name
    entry_fields = {
        field for line in _records(generated) for e in line["supplied_sources"] for field in e
    }
    assert entry_fields == {
        "source_id",
        "content_sha256",
        "provider",
        "publisher_class",
        "publisher_class_registry",
        "cited",
    }


def test_the_block_states_associations_not_effects(generated: Path) -> None:
    block = _report(generated)["sources"]
    assert block["statement"] == SOURCES_STATEMENT
    assert block["statement"].startswith("associations, not effects")
    assert "D63" in block["statement"]


# ── the publisher-class labels (M1-369) ──────────────────────────────────────

REGISTRY_V1 = "publisher-class-registry/v1/sha256:" + "a" * 64
REGISTRY_V2 = "publisher-class-registry/v2/sha256:" + "b" * 64


def _label_every_stored_document(path: Path, value: str, labeller: str) -> int:
    """Label every stored document through the production writer; return how many."""
    conn = connect(path)
    try:
        ids = [row[0] for row in conn.execute("SELECT document_id FROM research_documents")]
        for document_id in ids:
            append_document_labels(
                conn,
                document_id=document_id,
                label_set="publisher_class",
                label_set_version=1,
                labels={"class": value},
                labeller=Labeller.program(labeller),
            )
    finally:
        conn.close()
    return len(ids)


def test_stored_labels_fill_the_class_rows_without_a_shape_change(
    ledger: Path, tmp_path: Path
) -> None:
    write_report(ledger, tmp_path / "before")
    assert _label_every_stored_document(ledger, "wire", REGISTRY_V1) >= 9
    write_report(ledger, tmp_path / "after")
    before, after = _report(tmp_path / "before"), _report(tmp_path / "after")
    classes = {row["key"]["publisher_class"]: row for row in after["sources"]["publisher_classes"]}
    # Stored, hash-matched documents take the label; the reserved buckets never do, even
    # though the hash_mismatch document is stored and labelled.
    assert classes["wire"]["supplied"] == 9  # asknews 5 + exa 4
    assert classes[UNLABELLED]["supplied"] == 33  # unstored 32 + hash_mismatch 1
    assert after["sources"]["providers"] == before["sources"]["providers"]
    assert before["sources"]["parameters"]["publisher_class_registries"] == []
    assert after["sources"]["parameters"]["publisher_class_registries"] == [REGISTRY_V1]
    assert after["sources"]["parameters"]["publisher_class_labeller"] == "publisher_class/v1"
    named = {
        (entry["provider"], entry["publisher_class_registry"])
        for line in _records(tmp_path / "after")
        for entry in line["supplied_sources"]
    }
    assert named == {
        ("asknews", REGISTRY_V1),
        ("exa", REGISTRY_V1),
        (UNSTORED, None),
        (HASH_MISMATCH, None),
    }

    def keys(value: Any, prefix: str = "") -> set[str]:
        if isinstance(value, dict):
            return {f"{prefix}.{k}" for k in value} | {
                path for k, v in value.items() for path in keys(v, f"{prefix}.{k}")
            }
        if isinstance(value, list):
            return {path for item in value for path in keys(item, f"{prefix}[]")}
        return set()

    assert keys(after) == keys(before)


def test_a_registry_unlabelled_domain_shares_the_unlabelled_row_and_names_its_registry(
    ledger: Path, tmp_path: Path
) -> None:
    _label_every_stored_document(ledger, "unlabelled", REGISTRY_V1)
    write_report(ledger, tmp_path / "out")
    block = _report(tmp_path / "out")["sources"]
    (only,) = block["publisher_classes"]
    assert only["key"] == {"publisher_class": UNLABELLED} and only["supplied"] == 42
    assert block["parameters"]["publisher_class_registries"] == [REGISTRY_V1]


def test_the_newest_registry_s_labelling_is_the_one_the_report_reads(
    ledger: Path, tmp_path: Path
) -> None:
    _label_every_stored_document(ledger, "wire", REGISTRY_V1)
    _label_every_stored_document(ledger, "official", REGISTRY_V2)
    write_report(ledger, tmp_path / "out")
    block = _report(tmp_path / "out")["sources"]
    classes = {row["key"]["publisher_class"] for row in block["publisher_classes"]}
    assert classes == {"official", UNLABELLED}
    assert block["parameters"]["publisher_class_registries"] == [REGISTRY_V2]


def test_a_stored_label_outside_the_vocabulary_refuses_the_report_without_echoing_it(
    ledger: Path, tmp_path: Path
) -> None:
    """A value read back out of the ledger is untrusted: the verified reader refuses it."""
    _label_every_stored_document(ledger, "wire", REGISTRY_V1)
    conn = sqlite3.connect(ledger)
    conn.isolation_level = None
    conn.execute("DROP TRIGGER document_labels_no_update")
    conn.execute("UPDATE document_labels SET label_value = ?", (TEXT_CANARY.lower()[:60],))
    conn.close()
    with pytest.raises(ReportError, match="a document label") as caught:
        write_report(ledger, tmp_path / "out")
    assert TEXT_CANARY.lower()[:60] not in str(caught.value)
    assert not (tmp_path / "out").exists()


def test_the_report_s_unlabelled_bucket_is_the_vocabulary_s_value() -> None:
    from whiskeyjack_bot.labels import PUBLISHER_CLASS_V1

    assert UNLABELLED in (PUBLISHER_CLASS_V1.values_for("class") or ())


# ── refusals and the shared lookup ───────────────────────────────────────────


def test_a_tampered_stored_document_refuses_the_report_without_echoing_it(
    ledger: Path, tmp_path: Path
) -> None:
    conn = sqlite3.connect(ledger)
    conn.isolation_level = None
    for name in (
        "research_documents_require_provenance_on_update",
        "research_documents_block_identity_update",
    ):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute(
        "UPDATE research_documents SET source_type = ? WHERE retrieval_run_id = 'run-exa'",
        (TEXT_CANARY,),
    )
    conn.close()
    with pytest.raises(ReportError, match="research document") as caught:
        write_report(ledger, tmp_path / "out")
    assert TEXT_CANARY not in str(caught.value)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("document_id", ["", "  \t", "nul\x00id", "lone\ud800surrogate"])
def test_an_id_that_cannot_name_a_stored_row_is_absent_not_an_error(
    template: Path, document_id: str
) -> None:
    conn = connect_readonly(template)
    try:
        assert load_stored_documents(conn, [document_id]) == {}
    finally:
        conn.close()


# ── review round 1: a digest recorded in upper case (B1) ─────────────────────


def _seed_with_digest(ledger: Path, record_id: str, question_id: int, recorded: str) -> None:
    """One submitted record citing one stored asknews document, its digest recorded as given."""
    conn = connect(ledger)
    try:
        (document_id,) = _persist(conn, f"run-{record_id}", question_id, "asknews", [7])
        sources = [
            SourceReference(
                source_id="src-001",
                document_id=document_id,
                canonical_url="https://asknews.example.org/upper",
                content_sha256=recorded,
            )
        ]
        facts = [{"claim": "Fact", "source_ids": ["src-001"]}]
        response = _response(question_id, facts, ["src-001"])
        response = response.model_copy(update={"evidence_adjustments": []})
        _seed_sourced(conn, record_id, question_id, sources, response, f"run-{record_id}")
    finally:
        conn.close()


def test_a_digest_recorded_in_upper_case_is_the_same_document(ledger: Path, tmp_path: Path) -> None:
    """The record schema length-checks ``content_sha256`` only, so the public writer accepts an
    upper-case digest. Hex is case-insensitive: the document is attributed to its provider, not
    to ``hash_mismatch``, and the canonical lowercase digest is what is rendered."""
    _seed_with_digest(ledger, "rec-upper", 301, _hash(7).upper())
    write_report(ledger, tmp_path / "out")
    (entry,) = _line(tmp_path / "out", "rec-upper")["supplied_sources"]
    assert (entry["provider"], entry["content_sha256"]) == ("asknews", _hash(7))
    # The query tool's per-record view gives the same answer (one canonical form).
    query = LedgerQuery(ledger)
    (source,) = query.call("forecast_sources", {"record_id": "rec-upper"})["sources"]
    assert source["content_sha256_matches_stored"] is True


def test_a_recorded_digest_that_is_not_hex_is_refused_without_echoing_it(
    ledger: Path, tmp_path: Path
) -> None:
    planted = (TEXT_CANARY + "-" * 64)[:64]
    _seed_with_digest(ledger, "rec-not-hex", 302, planted)
    with pytest.raises(ReportError, match="not a sha256 digest") as caught:
        write_report(ledger, tmp_path / "out")
    assert TEXT_CANARY not in str(caught.value)
    assert not (tmp_path / "out").exists()


@given(value=st.one_of(st.text(max_size=70), st.binary(max_size=70), st.integers(), st.none()))
def test_canonical_sha256_is_total_and_case_insensitive(value: object) -> None:
    canonical = canonical_sha256(value)
    if canonical is not None:
        assert canonical_sha256(canonical) == canonical
        assert canonical_sha256(canonical.upper()) == canonical
        assert type(value) is str and value.lower() == canonical
