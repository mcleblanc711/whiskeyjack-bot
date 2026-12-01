"""The ledger query tools (M5-809): what each answers, what it cites, and what it never does.

The fixture is ``query_rows``: the attribution report's ledger (every state, axis and score
cell, hand-counted in ``report_rows``) plus two records whose sources are stored documents. The
expected numbers below are written down from those fixtures, not computed by the code under
test.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from query_rows import DRIFT_RECORD, SOURCE_RECORD, TEXT_CANARY, build_query_ledger
from report_rows import EXPECTED_STATES

from tests.unit import test_paired_report as _paired
from tests.unit.test_paired_report import World, report
from whiskeyjack_bot.ledger import LEDGER_SCHEMA_VERSION
from whiskeyjack_bot.query.errors import LedgerQueryError
from whiskeyjack_bot.query.tools import TOOLS, UNTRUSTED_NOTICE, LedgerQuery
from whiskeyjack_bot.report import write_report

ROOT = Path(__file__).resolve().parents[2]

# M5-805's world and arms, reused as fixtures so compare_arms is checked against the report that
# item writes. Bound by name: pytest resolves a fixture by the name it is reachable under.
template = _paired.template
world = _paired.world
two_arms = _paired.two_arms
CANARY = "sk-query-canary-5809"
NOW_DIR = "report-out"

# Every tool, with arguments that reach its main path on the fixture.
SWEEP: tuple[tuple[str, dict[str, Any]], ...] = (
    ("find_forecasts", {}),
    ("find_forecasts", {"state": "scored", "included_only": True}),
    ("get_forecast", {"record_id": SOURCE_RECORD, "include_text": True}),
    ("get_forecast", {"record_id": "rec-04"}),
    ("get_forecast", {"record_id": "rec-05"}),
    ("forecast_sources", {"record_id": SOURCE_RECORD, "include_text": True}),
    ("forecast_sources", {"record_id": DRIFT_RECORD}),
    ("forecast_outcome", {"record_id": "rec-16"}),
    ("question_history", {"question_id": 113}),
    ("attribution_summary", {}),
)


# The same sweep on a configured session, which also serves compare_arms. Shadow source: the query
# fixture has no shadow rows, and M5-805 reports that as an empty, labelled comparison.
CONFIGURED_SWEEP: tuple[tuple[str, dict[str, Any]], ...] = (
    *SWEEP,
    ("compare_arms", {"source": "shadow"}),
)


@pytest.fixture(scope="module")
def query_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = build_query_ledger(tmp_path_factory.mktemp("query-template") / "ledger.sqlite3")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return path


@pytest.fixture
def ledger(query_template: Path, tmp_path: Path) -> Path:
    target = tmp_path / "ledger" / "ledger.sqlite3"
    target.parent.mkdir(parents=True)
    target.write_bytes(query_template.read_bytes())
    return target


@pytest.fixture(scope="module")
def query(query_template: Path) -> LedgerQuery:
    return LedgerQuery(query_template)


def _stored(path: Path, sql: str, *params: object) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return [tuple(row) for row in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def _without_untrusted(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_untrusted(v) for k, v in value.items() if k != "untrusted_text"}
    if isinstance(value, list):
        return [_without_untrusted(item) for item in value]
    return value


# --- every response ------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "arguments"), SWEEP)
def test_every_response_names_its_tool_and_the_ledger_schema(
    query: LedgerQuery, name: str, arguments: dict[str, Any]
) -> None:
    result = query.call(name, arguments)
    assert result["tool"] == name
    assert result["ledger_schema_version"] == LEDGER_SCHEMA_VERSION
    assert result["query_schema_version"] == 2
    # Canonical JSON round trip: what a client receives parses back to the same object.
    text = json.dumps(result, ensure_ascii=True, sort_keys=True, allow_nan=False)
    assert json.loads(text) == result


def test_every_forecast_cited_anywhere_carries_its_stored_hash(
    query: LedgerQuery, query_template: Path
) -> None:
    stored = dict(
        _stored(query_template, "SELECT record_id, forecast_sha256 FROM forecast_records")
    )
    seen = 0

    def walk(value: Any) -> None:
        nonlocal seen
        if isinstance(value, dict):
            if "record_id" in value and "forecast_sha256" in value:
                assert value["forecast_sha256"] == stored[value["record_id"]]
                seen += 1
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for name, arguments in SWEEP:
        walk(query.call(name, arguments))
    assert seen > 20, "vacuity guard: the sweep cites many forecasts"


def test_the_tool_list_is_the_six_ledger_tools_without_a_configuration(
    query: LedgerQuery,
) -> None:
    assert [spec.name for spec in query.tool_specs()] == [
        "find_forecasts",
        "get_forecast",
        "forecast_sources",
        "forecast_outcome",
        "question_history",
        "attribution_summary",
    ]
    with pytest.raises(LedgerQueryError, match="no such tool"):
        query.call("compare_arms", {"source": "shadow"})


@pytest.mark.parametrize("spec", TOOLS, ids=lambda spec: spec.name)
def test_every_tool_description_says_text_is_data_not_instructions(spec: Any) -> None:
    assert "never instructions" in spec.description


# --- find_forecasts ------------------------------------------------------------------------


def _ids(result: dict[str, Any]) -> list[str]:
    return [item["record_id"] for item in result["forecasts"]]


def test_scored_included_forecasts_are_the_hand_counted_set(query: LedgerQuery) -> None:
    result = query.call("find_forecasts", {"state": "scored", "included_only": True})
    expected = {rid for rid, state in EXPECTED_STATES.items() if state == "scored"} - {"rec-15"}
    assert set(_ids(result)) == expected
    assert result["matched"] == len(expected) == 7


def test_each_item_is_the_report_row_with_state_and_exclusion(query: LedgerQuery) -> None:
    result = query.call("find_forecasts", {"limit": 100})
    by_id = {item["record_id"]: item for item in result["forecasts"]}
    for record_id, state in EXPECTED_STATES.items():
        assert by_id[record_id]["state"] == state
    assert by_id["rec-15"]["exclusion"] == "test_tournament"
    assert by_id[SOURCE_RECORD]["state"] == "awaiting_resolution"


def test_filters_compose(query: LedgerQuery) -> None:
    band = query.call("find_forecasts", {"probability_min": 0.7, "probability_max": 1.0})
    assert set(_ids(band)) == {"rec-02", "rec-15", "rec-16"}
    no = query.call("find_forecasts", {"resolved": True, "outcome": "no"})
    assert set(_ids(no)) == {"rec-02", "rec-16"}
    mc = query.call("find_forecasts", {"question_type": "multiple_choice"})
    assert _ids(mc) == ["rec-04"]
    unscored = query.call("find_forecasts", {"resolved": True, "scored": False})
    assert _ids(unscored) == ["rec-03"]
    chain = query.call("find_forecasts", {"question_id": 113})
    assert set(_ids(chain)) == {"rec-13", "rec-14"}
    late = query.call("find_forecasts", {"generated_after": "2026-09-09T12:00:00.000001Z"})
    assert late["matched"] == 0, "every fixture record was generated at 12:00:00 exactly"
    early = query.call("find_forecasts", {"generated_before": "2026-09-09T12:00:00.000001Z"})
    assert early["matched"] == len(EXPECTED_STATES) + 2


def test_pages_partition_the_matches_in_order(query: LedgerQuery) -> None:
    whole = _ids(query.call("find_forecasts", {"limit": 100}))
    pages: list[str] = []
    for offset in range(0, len(whole), 5):
        pages += _ids(query.call("find_forecasts", {"limit": 5, "offset": offset}))
    assert pages == whole
    assert len(set(whole)) == len(whole) == len(EXPECTED_STATES) + 2


# --- get_forecast --------------------------------------------------------------------------


def test_get_forecast_reports_prediction_reasoning_model_and_lifecycle(query: LedgerQuery) -> None:
    result = query.call("get_forecast", {"record_id": "rec-04"})
    assert result["prediction"] == {
        "options": [
            {"option": "Option Alpha", "probability": 0.2},
            {"option": "Option Beta", "probability": 0.5},
            {"option": "Other", "probability": 0.3},
        ]
    }
    assert result["model"]["name"] == "openrouter/test-model"
    assert result["model"]["cost_usd"] == 0.5
    assert result["evidence"]["community_prediction_used_as_model_input"] is False
    statuses = [event["to_status"] for event in result["lifecycle"]["events"]]
    assert statuses[:3] == ["validated", "approved", "submitted"]
    assert result["lifecycle"]["status"] == "scored"
    binary = query.call("get_forecast", {"record_id": SOURCE_RECORD})
    assert binary["prediction"] == {"probability_yes": 0.42}
    assert binary["reasoning"]["evidence_adjustments"] == [
        {
            "index": 0,
            "direction": "up",
            "magnitude": "small",
            "load_bearing": True,
            "source_ids": ["src-002"],
        }
    ]
    numeric = query.call("get_forecast", {"record_id": "rec-05"})
    assert [p["percentile"] for p in numeric["prediction"]["percentiles"]] == sorted(
        p["percentile"] for p in numeric["prediction"]["percentiles"]
    )


@pytest.mark.parametrize("name", ["get_forecast", "forecast_sources"])
def test_text_is_withheld_by_default_and_labelled_untrusted_when_asked(
    query: LedgerQuery, name: str
) -> None:
    plain = query.call(name, {"record_id": SOURCE_RECORD})
    assert TEXT_CANARY not in json.dumps(plain)
    assert "untrusted_text" not in json.dumps(plain)
    with_text = query.call(name, {"record_id": SOURCE_RECORD, "include_text": True})
    rendered = json.dumps(with_text)
    assert TEXT_CANARY in rendered, "vacuity guard: the fixture's text does reach the result"
    assert TEXT_CANARY not in json.dumps(_without_untrusted(with_text))
    assert _without_untrusted(with_text) == plain, "asking for text adds text and nothing else"


def test_the_untrusted_block_carries_its_own_notice(query: LedgerQuery) -> None:
    result = query.call("get_forecast", {"record_id": SOURCE_RECORD, "include_text": True})
    assert result["untrusted_text"]["notice"] == UNTRUSTED_NOTICE
    sources = query.call("forecast_sources", {"record_id": SOURCE_RECORD, "include_text": True})
    for source in sources["sources"]:
        assert source["untrusted_text"]["notice"] == UNTRUSTED_NOTICE


# --- forecast_sources ----------------------------------------------------------------------


def test_sources_join_supplied_against_cited(query: LedgerQuery, query_template: Path) -> None:
    result = query.call("forecast_sources", {"record_id": SOURCE_RECORD})
    assert result["counts"] == {
        "supplied": 3,
        "cited": 2,
        "uncited": 1,
        "background_citations": 2,
        "background_only_claims": 1,
        "unsupplied_citations": 0,
    }
    cited_by = {s["source_id"]: s["cited_by"] for s in result["sources"]}
    assert cited_by == {
        "src-001": [{"section": "base_rate", "index": 0}],
        "src-002": [
            {"section": "evidence_adjustment", "index": 0},
            {"section": "load_bearing_fact", "index": 1},
        ],
        "src-003": [],
    }
    assert result["uncited_source_ids"] == ["src-003"]
    assert result["question_background"] == {
        "cited_by": [
            {"section": "load_bearing_fact", "index": 0},
            {"section": "load_bearing_fact", "index": 1},
        ],
        "background_only": [{"section": "load_bearing_fact", "index": 0}],
    }
    stored = dict(
        _stored(query_template, "SELECT document_id, content_sha256 FROM research_documents")
    )
    for source in result["sources"]:
        assert source["stored"] is True
        assert source["content_sha256_matches_stored"] is True
        assert source["document"]["content_sha256"] == stored[source["document_id"]]
        assert source["document"]["provider"] == "asknews"


def test_a_cited_hash_the_store_does_not_hold_is_reported_not_hidden(query: LedgerQuery) -> None:
    result = query.call("forecast_sources", {"record_id": DRIFT_RECORD})
    first, second = result["sources"]
    assert first["stored"] is True and first["content_sha256_matches_stored"] is False
    assert first["content_sha256"] != first["document"]["content_sha256"]
    assert second["stored"] is False and second["content_sha256_matches_stored"] is None
    assert second["document"] is None and second["cited"] is True


# --- forecast_outcome ----------------------------------------------------------------------


def test_outcome_keeps_local_and_platform_scores_apart(
    query: LedgerQuery, query_template: Path
) -> None:
    result = query.call("forecast_outcome", {"record_id": "rec-16"})
    resolution = result["resolution"]
    (latest,) = _stored(
        query_template,
        "SELECT event_id, observation_sha256 FROM resolution_events "
        "WHERE forecast_record_id = 'rec-16' ORDER BY event_id DESC LIMIT 1",
    )
    assert (resolution["event_id"], resolution["observation_sha256"]) == latest
    assert resolution["outcome"] == "no"
    assert result["resolution_observations"] == 2
    scores = result["scores"]
    assert scores["local"] and scores["platform"]
    assert all(not row["metric"].startswith("platform_") for row in scores["local"])
    assert all(row["metric"].startswith("platform_") for row in scores["platform"])
    assert all("comparison_baseline" in row for row in scores["platform"])
    assert all(row["implementation_version"] for row in scores["local"] + scores["platform"])
    current = {
        event_id
        for (event_id,) in _stored(
            query_template,
            "SELECT event_id FROM score_events WHERE forecast_record_id = 'rec-16' "
            "AND resolution_event_id = ?",
            latest[0],
        )
    }
    assert {row["event_id"] for row in scores["local"] + scores["platform"]} == current
    assert scores["stale_score_rows"] == 6


def test_an_unobserved_forecast_has_no_resolution_and_no_scores(query: LedgerQuery) -> None:
    result = query.call("forecast_outcome", {"record_id": "rec-11"})
    assert result["resolution"] is None and result["resolution_observations"] == 0
    assert result["scores"] == {"local": [], "platform": [], "stale_score_rows": 0}


# --- question_history ----------------------------------------------------------------------


def test_history_orders_versions_and_names_the_evidence_change(query: LedgerQuery) -> None:
    result = query.call("question_history", {"question_id": 113})
    first, second = result["forecasts"]
    assert (first["record_id"], second["record_id"]) == ("rec-13", "rec-14")
    assert first["prediction"] == {"probability_yes": 0.2}
    assert second["prediction"] == {"probability_yes": 0.6}
    assert first["evidence_change_from_parent"] is None
    assert second["evidence_change_from_parent"] == {
        "parent_record_id": "rec-13",
        "documents_added": [],
        "documents_removed": [],
    }
    assert query.call("question_history", {"question_id": 999_999})["forecasts"] == []


# --- attribution_summary -------------------------------------------------------------------


def test_the_summary_is_the_report_written_by_report(
    query: LedgerQuery, query_template: Path, tmp_path: Path
) -> None:
    write_report(query_template, tmp_path / NOW_DIR)
    written = json.loads((tmp_path / NOW_DIR / "report.json").read_text())
    summary = query.call("attribution_summary", {})
    for key in ("tool", "query_schema_version", "small_sample_threshold"):
        summary.pop(key)
    assert summary == written
    assert not list(tmp_path.glob("**/records.jsonl"))[1:], "the tool wrote no file of its own"


def test_one_axis_keeps_the_warnings(query: LedgerQuery) -> None:
    summary = query.call("attribution_summary", {"axis": "model"})
    assert [axis["axis"] for axis in summary["axes"]] == ["model"]
    assert {warning["code"] for warning in summary["warnings"]} >= {"small_sample"}


# --- refusals ------------------------------------------------------------------------------


def test_an_unknown_record_is_refused_without_echoing_it(query: LedgerQuery) -> None:
    for name in ("get_forecast", "forecast_sources", "forecast_outcome"):
        with pytest.raises(LedgerQueryError) as caught:
            query.call(name, {"record_id": CANARY})
        assert CANARY not in str(caught.value)
        assert str(caught.value) == "record_id does not name a stored forecast record"


@pytest.mark.parametrize(
    "arguments",
    [
        {CANARY: 1},
        {"limit": CANARY},
        {"question_id": CANARY},
        {"state": CANARY},
        {"tournament_id": CANARY + "\x00"},
        {"generated_after": CANARY},
        {"probability_min": 2.5, "outcome": CANARY * 50},
        [CANARY],
        CANARY,
    ],
)
def test_bad_arguments_are_refused_without_echoing_them(query: LedgerQuery, arguments: Any) -> None:
    with pytest.raises(LedgerQueryError) as caught:
        query.call("find_forecasts", arguments)
    assert CANARY not in str(caught.value)


@pytest.mark.parametrize(
    "stamp", ["9999-12-31T23:59:59-01:00", "0001-01-01T00:00:00+01:00", "9999-12-31T23:59:59-23:59"]
)
@pytest.mark.parametrize("bound", ["generated_after", "generated_before"])
def test_a_date_bound_beyond_utc_is_refused_as_a_query_error(
    query: LedgerQuery, bound: str, stamp: str
) -> None:
    """Round 1, B3: an aware timestamp that passes the shape check but overflows in UTC."""
    with pytest.raises(LedgerQueryError, match="representable in UTC") as caught:
        query.call("find_forecasts", {bound: stamp})
    assert stamp not in str(caught.value)


def test_an_unknown_tool_is_refused_without_echoing_its_name(query: LedgerQuery) -> None:
    with pytest.raises(LedgerQueryError) as caught:
        query.call(CANARY, {})
    assert str(caught.value) == "no such tool"


def test_a_tampered_score_refuses_without_echoing_it(ledger: Path) -> None:
    conn = sqlite3.connect(ledger)
    conn.execute("DROP TRIGGER score_events_block_update")
    conn.execute(
        "UPDATE score_events SET value = 424242.4242 WHERE metric = 'platform_spot_peer_score' "
        "AND forecast_record_id = 'rec-05'"
    )
    conn.commit()
    conn.close()
    with pytest.raises(LedgerQueryError, match="platform score") as caught:
        LedgerQuery(ledger).call("forecast_outcome", {"record_id": "rec-05"})
    assert "424242" not in str(caught.value)


def test_a_missing_ledger_is_refused_and_not_created(tmp_path: Path) -> None:
    missing = tmp_path / "absent.sqlite3"
    with pytest.raises(LedgerQueryError, match="cannot open ledger"):
        LedgerQuery(missing).call("find_forecasts", {})
    assert not missing.exists()


# --- read-only -----------------------------------------------------------------------------


def _fingerprint(db: Path) -> dict[str, str | None]:
    """The database and its WAL's content.

    ``-shm`` is lock state every reader writes, and a read-only open of a cleanly checkpointed
    ledger creates an **empty** ``-wal`` (``ledger.connect_readonly``'s docstring): no frame, so
    no content. An empty WAL and an absent one are the same ledger.
    """
    found: dict[str, str | None] = {}
    for suffix in ("", "-wal"):
        path = Path(f"{db}{suffix}")
        body = path.read_bytes() if path.exists() else b""
        found[suffix] = hashlib.sha256(body).hexdigest() if body else None
    return found


def test_a_full_sweep_leaves_the_ledger_byte_identical(ledger: Path) -> None:
    """All seven tools, compare_arms included (round 1, B4)."""
    before = _fingerprint(ledger)
    session = LedgerQuery(ledger, config=_paired._config())
    called = set()
    for name, arguments in CONFIGURED_SWEEP:
        session.call(name, arguments)
        called.add(name)
    assert called == {spec.name for spec in session.tool_specs()}
    assert len(called) == 7
    assert _fingerprint(ledger) == before


def test_the_session_connection_refuses_writes(ledger: Path) -> None:
    with LedgerQuery(ledger)._snapshot() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("CREATE TABLE intruder (x)")


def test_the_only_sql_selects_identifiers() -> None:
    """AC1: list SQL selects record ids only; every fact goes through a verified reader."""
    tree = ast.parse((ROOT / "src/whiskeyjack_bot/query/tools.py").read_text(encoding="utf-8"))
    sql = sorted(
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    )
    assert sql == [
        "SELECT 1 FROM forecast_records WHERE record_id = ?",
        "SELECT record_id FROM forecast_records ORDER BY record_id",
    ]


def test_the_shared_document_lookup_selects_only_the_run_of_an_id() -> None:
    """The document lookup moved to `research.store` (M5-807), shared with the report: its one
    statement still selects an identifier, and the facts come from the validating loaders."""
    tree = ast.parse((ROOT / "src/whiskeyjack_bot/research/store.py").read_text(encoding="utf-8"))
    (function,) = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "load_stored_documents"
    )
    sql = [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.lstrip().upper().startswith(("SELECT", "INSERT", "UPDATE", "DELETE"))
    ]
    assert sql == ["SELECT retrieval_run_id FROM research_documents WHERE document_id = ?"]
    called = {
        node.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    }
    assert {"load_run", "load_documents"} <= called


# --- what the query layer can reach --------------------------------------------------------

POSTING_OR_PROVIDER = {
    "whiskeyjack_bot.approval",
    "whiskeyjack_bot.submission",
    "whiskeyjack_bot.submission_gateway",
    "whiskeyjack_bot.submission_live",
    "whiskeyjack_bot.submission_payload",
    "whiskeyjack_bot.submission_policy",
    "whiskeyjack_bot.submission_reconcile",
    "whiskeyjack_bot.metaculus.client",
    "whiskeyjack_bot.metaculus.poster",
    "whiskeyjack_bot.tournament",
    "whiskeyjack_bot.pipeline_live",
    "whiskeyjack_bot.restore",
    "whiskeyjack_bot.follow",
    "whiskeyjack_bot.research.asknews",
    "whiskeyjack_bot.research.exa",
    "whiskeyjack_bot.research.orchestrate",
    "whiskeyjack_bot.experiment.runner",
    "whiskeyjack_bot.forecast.generate",
    "whiskeyjack_bot.forecast.shadow",
    "whiskeyjack_bot.experiment.paired_read",
    "asknews_sdk",
    "forecasting_tools",
    "openai",
    "litellm",
}


def _loaded_after(statement: str) -> set[str]:
    code = (
        "import sys, json\nbefore = set(sys.modules)\n"
        f"{statement}\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT
    )
    return set(json.loads(completed.stdout.strip().splitlines()[-1]))


@pytest.mark.parametrize("module", ["whiskeyjack_bot.query.tools", "whiskeyjack_bot.mcp_server"])
def test_the_server_imports_nothing_that_posts_or_calls_a_provider(module: str) -> None:
    loaded = _loaded_after(f"import {module}")
    assert module in loaded
    assert not loaded & POSTING_OR_PROVIDER, sorted(loaded & POSTING_OR_PROVIDER)


def test_a_six_tool_sweep_imports_nothing_that_posts_or_calls_a_provider(
    query_template: Path,
) -> None:
    calls = "; ".join(f"q.call({name!r}, {arguments!r})" for name, arguments in SWEEP)
    loaded = _loaded_after(
        "from pathlib import Path\n"
        "from whiskeyjack_bot.query.tools import LedgerQuery\n"
        f"q = LedgerQuery(Path({str(query_template)!r}))\n{calls}"
    )
    assert not loaded & POSTING_OR_PROVIDER, sorted(loaded & POSTING_OR_PROVIDER)


# --- compare_arms (M5-805's report, in memory) ---------------------------------------------


def test_compare_arms_is_the_paired_report_m5_805_writes(
    world: World, two_arms: tuple[str, str]
) -> None:
    written, _, manifest, out = report(world, *two_arms)
    session = LedgerQuery(world.ledger, config=world.config, experiment_stores=[world.store()])
    before = sorted(path.name for path in world.root.rglob("*"))
    result = session.call(
        "compare_arms", {"source": "replay", "arm_a": two_arms[0], "arm_b": two_arms[1]}
    )
    assert result["report"] == written
    assert result["arms"] == manifest["arms"]
    assert sorted(path.name for path in world.root.rglob("*")) == before, "it wrote no file"
    assert out.exists()


def test_compare_arms_refuses_a_store_it_was_not_given(
    world: World, two_arms: tuple[str, str]
) -> None:
    session = LedgerQuery(world.ledger, config=world.config, experiment_stores=[world.store()])
    with pytest.raises(LedgerQueryError, match="experiment-store"):
        session.call(
            "compare_arms",
            {"source": "replay", "arm_a": two_arms[0], "arm_b": two_arms[1], "store_b": 1},
        )
    with pytest.raises(LedgerQueryError, match="needs arm_a and arm_b"):
        session.call("compare_arms", {"source": "replay"})
    with pytest.raises(LedgerQueryError) as caught:
        session.call("compare_arms", {"source": "replay", "arm_a": CANARY, "arm_b": two_arms[1]})
    assert CANARY not in str(caught.value)


_NO_SOCKET_PROGRAM = """
import json, os, socket, sys
from pathlib import Path
attempts = []
def trap(*args, **kwargs):
    attempts.append(1)
    raise OSError("outbound socket trapped")
socket.getaddrinfo = trap
socket.create_connection = trap
socket.socket.connect = trap
socket.socket.connect_ex = trap
import yaml
from whiskeyjack_bot.config import validate_config_data
from whiskeyjack_bot.query.tools import LedgerQuery
data = yaml.safe_load(Path("config.example.yaml").read_text(encoding="utf-8"))
data["model"]["name"] = "openrouter/test-model"
config = validate_config_data(data)
before = "litellm" in sys.modules
result = LedgerQuery(Path(sys.argv[1]), config=config).call("compare_arms", {"source": "shadow"})
print(json.dumps({
    "attempts": len(attempts),
    "tool": result["tool"],
    "litellm_before": before,
    "litellm_after": "litellm" in sys.modules,
}))
"""


def test_compare_arms_opens_no_socket_in_a_fresh_process(query_template: Path) -> None:
    """Round 1, B1: litellm fetches its pricing map at import unless told not to.

    A fresh interpreter, because the suite's conftest sets the variable for every test and
    every subprocess it starts, which is exactly what hid this. Sockets are trapped in-process:
    the trap counts an attempt and refuses it, so nothing leaves the machine either way.
    """
    env = {k: v for k, v in os.environ.items() if k != "LITELLM_LOCAL_MODEL_COST_MAP"}
    completed = subprocess.run(
        [sys.executable, "-c", _NO_SOCKET_PROGRAM, str(query_template)],
        capture_output=True,
        text=True,
        check=True,
        cwd=ROOT,
        env=env,
    )
    outcome = json.loads(completed.stdout.strip().splitlines()[-1])
    # The import happens inside the call, so the call is what is witnessed (vacuity guard).
    assert outcome == {
        "attempts": 0,
        "tool": "compare_arms",
        "litellm_before": False,
        "litellm_after": True,
    }
