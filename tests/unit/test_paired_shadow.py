"""M5-805: the shadow lens pair -- the live control against its shadow forecast (AC6, D62, D65).

Driven through the real worker pass with the M1-358 lens harness and M1-359's shadow arm, as
``test_shadow_forecast.py`` is: one control posted, one shadow written, one lens checkpoint. The
control is then resolved through the production writer, and the report is read from that ledger.

What is asserted: the pair is scored like any other; it is labelled as **not** a D62 comparison,
with its confounds, and the verdict attributes nothing to the lens; AC6's lens facts are carried
and say they count what the lens collected; a shadow whose stored record does not match its hash
is refused; and controls whose shadow was never written are excluded by the checkpoint's reason.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from score_rows import resolve
from test_local_lens_worker import ExaTransport, _build, _poll  # type: ignore[import-not-found]
from test_paired_report import (  # type: ignore[import-not-found]
    CONTROLS,
    _seed,
    report,
    template,  # noqa: F401 -- a fixture, used by `world`
    two_arms,  # noqa: F401 -- a fixture
    world,  # noqa: F401 -- a fixture
)
from test_schema_doc import _field_rows, _paths, _section  # type: ignore[import-not-found]
from test_shadow_forecast import SHADOW_ON  # type: ignore[import-not-found]

from whiskeyjack_bot import report as report_module
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.paired_read import (
    PAIRED_FILENAME,
    PAIRS_FILENAME,
    read_shadow,
    write_shadow_report,
)
from whiskeyjack_bot.forecast.shadow import SHADOW_CHECKPOINT_KIND
from whiskeyjack_bot.ledger import connect_readonly
from whiskeyjack_bot.tournament_state import append


@pytest.fixture
def shadow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """One control and its shadow, resolved, from a real worker pass.

    The harness can only forecast in the testing area (project 32977): a test profile may
    activate nothing else, and its fake platform serves only that project. The report excludes
    the testing area, so for this fixture the numeric id is lifted from the exclusion list,
    standing in for a shadow pair recorded in a live tournament -- the only place one is ever
    made. ``test_the_testing_area_shadow_is_excluded_unpatched`` checks the real list.
    """
    monkeypatch.setattr(
        report_module,
        "TEST_TOURNAMENTS",
        tuple(t for t in report_module.TEST_TOURNAMENTS if t != "32977"),
    )
    case = _build(tmp_path, enabled=True, shadow=SHADOW_ON)
    result = _poll(case, ExaTransport())
    assert result["forecast_confirmed"] == 1
    conn = case[0]
    (control_id,) = [row[0] for row in conn.execute("SELECT record_id FROM forecast_records")]
    resolve(conn, str(control_id))
    yield case, str(control_id)
    conn.close()


def test_the_testing_area_shadow_is_excluded_unpatched(tmp_path: Path) -> None:
    """Under the real exclusion list the harness's testing-area pair never enters (round 1, B1)."""
    case = _build(tmp_path, enabled=True, shadow=SHADOW_ON)
    try:
        assert _poll(case, ExaTransport())["forecast_confirmed"] == 1
        (control_id,) = [
            row[0] for row in case[0].execute("SELECT record_id FROM forecast_records")
        ]
        resolve(case[0], str(control_id))
        paired, pairs = _report(case, tmp_path)
    finally:
        case[0].close()
    (row,) = pairs
    assert row["exclusions"] == [{"side": "both", "reason": "not_in_population"}]
    assert paired["population"]["paired_questions"] == 0


def _report(case: Any, tmp_path: Path, name: str = "shadow-out") -> tuple[dict[str, Any], Any]:
    _, config, *_ = case
    out = tmp_path / name
    write_shadow_report(config.storage.sqlite_path, out, config=config)
    paired = json.loads((out / PAIRED_FILENAME).read_text())
    pairs = [json.loads(line) for line in (out / PAIRS_FILENAME).read_text().splitlines()]
    return paired, pairs


def test_the_shadow_pair_is_scored_and_labelled_not_a_d62_comparison(
    shadow: Any, tmp_path: Path
) -> None:
    case, control_id = shadow
    paired, pairs = _report(case, tmp_path)
    assert paired["source"] == "shadow"
    assert paired["d62_comparison"] is False
    assert paired["confounds"] == ["control_not_rerun", "prompt", "evidence"]
    assert "no difference is attributed to the lens" in paired["verdict"]["text"]
    (row,) = pairs
    assert row["included"] is True and row["control_record_id"] == control_id
    shadow_row = (
        case[0].execute("SELECT shadow_forecast_id, record_sha256 FROM shadow_forecasts").fetchone()
    )
    assert [(s["sample_id"], s["forecast_sha256"]) for s in row["b"]] == [tuple(shadow_row)]
    arm_a, arm_b = paired["arms"]
    assert (arm_a["arm_id"], arm_b["arm_id"]) == ("forecast_records", "shadow_forecasts")
    assert {w["code"] for w in paired["warnings"]} >= {"prompts_differ"}


def test_the_lens_block_counts_what_the_lens_collected(shadow: Any, tmp_path: Path) -> None:
    case, _ = shadow
    paired, _ = _report(case, tmp_path)
    lens = paired["lens"]
    assert "not the subset the shadow's model was shown" in lens["counts_what"]
    assert lens["paired_questions"] == 1
    assert lens["lens_documents"] == sum(row["documents"] for row in lens["origins"])
    assert lens["lens_documents"] == sum(row["documents"] for row in lens["overlap"])
    for key in (
        "reports",
        "independent_reports",
        "local_independent_reports",
        "questions_gaining_a_local_report",
        "lens_cost_usd_floor",
        "lens_cost_unknown_calls",
    ):
        assert key in lens


def test_a_second_shadow_report_is_byte_identical(shadow: Any, tmp_path: Path) -> None:
    case, _ = shadow
    _report(case, tmp_path, "one")
    _report(case, tmp_path, "two")
    for name in (PAIRED_FILENAME, PAIRS_FILENAME, "manifest.json"):
        assert (tmp_path / "one" / name).read_bytes() == (tmp_path / "two" / name).read_bytes()


def test_a_shadow_whose_record_does_not_match_its_hash_is_refused(
    shadow: Any, tmp_path: Path
) -> None:
    case, _ = shadow
    conn: sqlite3.Connection = case[0]
    conn.execute("DROP TRIGGER shadow_forecasts_no_update")
    conn.execute(
        "UPDATE shadow_forecasts SET record_json = replace(record_json, '\"draft\"', '\"draft\"  ')"
    )
    conn.execute("UPDATE shadow_forecasts SET record_sha256 = '" + "0" * 64 + "'")
    conn.commit()
    with pytest.raises(ExperimentError, match="shadow forecast could not be read back"):
        _report(case, tmp_path)


def test_a_control_whose_shadow_was_not_written_is_excluded_by_the_checkpoints_reason(
    shadow: Any, tmp_path: Path
) -> None:
    case, _ = shadow
    conn: sqlite3.Connection = case[0]
    first, second = CONTROLS[0], CONTROLS[1]
    for control in (first, second):
        _seed(conn, control)
    append(
        conn,
        SHADOW_CHECKPOINT_KIND,
        "scope-one",
        {"control_record_id": first.record_id, "outcome": "no_lens_evidence"},
    )
    append(
        conn,
        SHADOW_CHECKPOINT_KIND,
        "scope-two",
        {"control_record_id": second.record_id, "error_type": "TimeoutError"},
    )
    conn.commit()
    _, pairs = _report(case, tmp_path)
    reasons = {row["control_record_id"]: row["exclusions"] for row in pairs if not row["included"]}
    assert reasons == {
        first.record_id: [{"side": "b", "reason": "shadow_no_lens_evidence"}],
        second.record_id: [{"side": "b", "reason": "shadow_attempt_failed"}],
    }


def test_a_checkpoint_claiming_a_shadow_that_is_not_stored_is_refused(
    shadow: Any, tmp_path: Path
) -> None:
    case, _ = shadow
    conn: sqlite3.Connection = case[0]
    _seed(conn, CONTROLS[0])
    append(
        conn,
        SHADOW_CHECKPOINT_KIND,
        "scope-written",
        {"control_record_id": CONTROLS[0].record_id, "outcome": "written"},
    )
    conn.commit()
    live = connect_readonly(case[1].storage.sqlite_path)
    try:
        with pytest.raises(ExperimentError, match="none is stored"):
            read_shadow(live, config=case[1])
    finally:
        live.close()


def test_a_lens_checkpoint_id_that_names_no_checkpoint_is_refused(shadow: Any) -> None:
    from whiskeyjack_bot.research.lens_report import LensReportError, summarize_checkpoint

    case, _ = shadow
    live = connect_readonly(case[1].storage.sqlite_path)
    try:
        with pytest.raises(LensReportError, match="no lens checkpoint has that event id"):
            summarize_checkpoint(live, "zqx-not-a-checkpoint")
    finally:
        live.close()


def test_the_documented_paired_fields_are_what_the_two_sources_write_and_nothing_else(
    shadow: Any,
    tmp_path: Path,
    world: Any,  # noqa: F811 -- the fixture imported above
    two_arms: Any,  # noqa: F811 -- the fixture imported above
) -> None:
    """``docs/SCHEMA.md``'s three paired tables are a total partition of what is written.

    The two sources between them write every documented path: replay adds the noise floor and
    exclusions, shadow adds ``lens`` and the warnings. Each file's observed paths must be a
    subset of its table, and their union must be the whole table.
    """
    case, _ = shadow
    paired_shadow, pairs_shadow = _report(case, tmp_path)
    manifest_shadow = json.loads((tmp_path / "shadow-out" / "manifest.json").read_text())
    paired_replay, pairs_replay, manifest_replay, _ = report(world, *two_arms)
    observed = {
        "Paired `pairs.jsonl`": set().union(*(_paths(row) for row in pairs_replay + pairs_shadow)),
        "Paired `paired.json`": _paths(paired_replay) | _paths(paired_shadow),
        "Paired `manifest.json`": _paths(manifest_replay) | _paths(manifest_shadow),
    }
    for heading, paths in observed.items():
        assert _field_rows(_section(heading)) == paths, heading


# --- found by the mutation pass: each pins a value the earlier tests only exercised ------------


def test_a_control_with_two_shadows_is_excluded_as_a_duplicate(shadow: Any, tmp_path: Path) -> None:
    """Killed the surviving mutant that dropped the duplicate check (020 allows one per lens
    checkpoint, not one per control, so a second checkpoint can carry a second shadow)."""
    from whiskeyjack_bot.forecast.record import (
        canonical_record_json,
        record_from_json,
        record_sha256,
    )

    case, control_id = shadow
    conn: sqlite3.Connection = case[0]
    (data,) = conn.execute(
        "SELECT data FROM tournament_events WHERE kind = 'local_lens_checkpoint'"
    ).fetchone()
    second_checkpoint = append(conn, "local_lens_checkpoint", "scope-again", json.loads(data))
    columns = [row[1] for row in conn.execute("PRAGMA table_info(shadow_forecasts)")]
    row = dict(zip(columns, conn.execute("SELECT * FROM shadow_forecasts").fetchone(), strict=True))
    record = record_from_json(row["record_json"]).model_copy(update={"record_id": "shadow-two"})
    row.update(
        shadow_forecast_id="shadow-two",
        local_lens_checkpoint_id=second_checkpoint,
        record_json=canonical_record_json(record),
        record_sha256=record_sha256(record),
    )
    conn.execute(
        f"INSERT INTO shadow_forecasts ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )
    conn.commit()
    _, pairs = _report(case, tmp_path)
    (only,) = pairs
    assert only["control_record_id"] == control_id and only["included"] is False
    assert only["exclusions"] == [{"side": "b", "reason": "shadow_duplicate"}]


def test_the_lens_block_carries_the_checkpoints_own_counts(shadow: Any, tmp_path: Path) -> None:
    """Killed the surviving mutant that zeroed ``local_independent_reports``: each count is
    compared with the one checkpoint's own summary, read independently through lens_report."""
    from whiskeyjack_bot.research.lens_report import lens_report

    case, _ = shadow
    paired, _ = _report(case, tmp_path)
    (question,) = lens_report(case[0]).questions
    lens = paired["lens"]
    assert lens["lens_documents"] == question.lens_documents
    assert lens["reports"] == question.reports
    assert lens["independent_reports"] == question.independent_reports
    assert lens["local_independent_reports"] == question.local_independent_reports
    assert lens["questions_gaining_a_local_report"] == int(question.local_independent_reports > 0)
    assert {row["origin"]: row["documents"] for row in lens["origins"]} == question.origins
    assert {row["overlap_class"]: row["documents"] for row in lens["overlap"]} == question.overlap


def test_the_lens_block_sums_its_checkpoints_with_nonzero_local_gains() -> None:
    """The harness's one checkpoint gains no local report (0 = 0 under a zeroing mutant, which
    survived the test above). Two summaries with different, non-zero counts pin every sum."""
    from whiskeyjack_bot.experiment.paired_read import _lens_block
    from whiskeyjack_bot.research.lens_report import QuestionLens

    def lens(gained: int, independent: int, cost: float, unknown: int, **origins: int) -> Any:
        return QuestionLens(
            question_id=1,
            at="",
            error_type=None,
            triggered=True,
            calls=2,
            requests=2,
            cost_usd=cost,
            cost_unknown_calls=unknown,
            elapsed_seconds=None,
            lens_documents=sum(origins.values()),
            origins=origins,
            overlap={"novel": sum(origins.values())},
            reports=independent + 1,
            independent_reports=independent,
            local_independent_reports=gained,
        )

    block = _lens_block([lens(2, 3, 0.25, 0, local=3, external=1), lens(0, 1, 0.5, 1, local=1)])
    assert block["local_independent_reports"] == 2
    assert block["questions_gaining_a_local_report"] == 1
    assert block["independent_reports"] == 4 and block["reports"] == 6
    assert block["lens_documents"] == 5
    assert block["origins"] == [
        {"origin": "external", "documents": 1},
        {"origin": "local", "documents": 4},
    ]
    assert block["overlap"] == [{"overlap_class": "novel", "documents": 5}]
    assert block["lens_cost_usd_floor"] == 0.75 and block["lens_cost_unknown_calls"] == 1


def test_an_annulled_question_keeps_its_stored_rows_in_the_arm_totals(
    shadow: Any, tmp_path: Path
) -> None:
    """B3 (review round 1): annulling the question made the stored shadow and its control vanish
    from ``all_samples`` and ``all_cost_microusd``. They count; only the paired subtotals drop."""
    case, control_id = shadow
    conn: sqlite3.Connection = case[0]
    (shadow_cost,) = conn.execute("SELECT cost_usd FROM shadow_forecasts").fetchone()
    (control_cost,) = conn.execute("SELECT cost_usd FROM forecast_records").fetchone()
    resolve(conn, control_id, resolution="annulled")
    paired, pairs = _report(case, tmp_path)
    (row,) = pairs
    assert row["exclusions"] == [{"side": "both", "reason": "not_in_population"}]
    cost = {cell["side"]: cell for cell in paired["cost"]}
    for side, value in (("a", control_cost), ("b", shadow_cost)):
        assert cost[side]["all_samples"] == 1
        assert cost[side]["all_cost_microusd"] == (0 if value is None else round(value * 1e6))
        assert cost[side]["all_cost_unknown_samples"] == (1 if value is None else 0)
        assert cost[side]["paired_samples"] == 0
    # Not vacuous although the harness's fake model reports no cost: before the fix both
    # all_samples were 0; now each arm counts its one stored row (unknown cost or not).
