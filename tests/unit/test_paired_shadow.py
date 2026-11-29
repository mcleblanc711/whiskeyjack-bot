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
def shadow(tmp_path: Path) -> Iterator[Any]:
    case = _build(tmp_path, enabled=True, shadow=SHADOW_ON)
    result = _poll(case, ExaTransport())
    assert result["forecast_confirmed"] == 1
    conn = case[0]
    (control_id,) = [row[0] for row in conn.execute("SELECT record_id FROM forecast_records")]
    resolve(conn, str(control_id))
    yield case, str(control_id)
    conn.close()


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
