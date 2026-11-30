"""M5-805: the paired arm report, end to end over a real ledger and real experiment stores.

Every control here is a real ``ForecastRecord`` carried to ``submitted`` and resolved through the
production writers (``score_rows``), in a real (non-test) tournament, one of each question type,
two of them sharing a post. Arm samples are written through ``arm_store.append_arm_sample``, which
re-reads each control in the ledger; the corrupt rows the refusal tests need are inserted with
raw SQL, because the production writer refuses to write them (append-only triggers forbid only
UPDATE and DELETE).

What is asserted is the acceptance criterion, clause by clause, plus the refusals the design
names (``docs/M5-NOTES.md`` § M5-805): each refusal by the rule it must hit (``match=``), so a
later check that also refuses cannot make a test pass for the wrong reason (M5-806's lesson).
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import random
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml
from score_rows import _generation, resolve, walk_to_submitted

from whiskeyjack_bot import cli
from whiskeyjack_bot.config import AppConfig, validate_config_data
from whiskeyjack_bot.experiment.arm_store import (
    ArmSample,
    append_arm_sample,
    begin_run,
    bind_arm,
    open_store,
    open_store_readonly,
    read_arm,
)
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.paired import (
    ArmSummary,
    QuestionPair,
    SampleScore,
    build_paired_report,
)
from whiskeyjack_bot.experiment.paired_read import (
    PAIRED_FILENAME,
    PAIRED_MANIFEST_FILENAME,
    PAIRS_FILENAME,
    write_replay_report,
)
from whiskeyjack_bot.experiment.population import settings_sha256
from whiskeyjack_bot.experiment.spec import arm_sha256, canonical_spec_json, parse_arm_spec
from whiskeyjack_bot.forecast.record import (
    ForecastRecord,
    build_forecast_record_draft,
    canonical_record_json,
    record_sha256,
)
from whiskeyjack_bot.forecast.schema import response_model_for, validate_forecast_response
from whiskeyjack_bot.forecast.store import _projection, read_forecast_record
from whiskeyjack_bot.ledger import connect, connect_readonly, initialize_ledger
from whiskeyjack_bot.questions.model import (
    CanonicalBinaryQuestion,
    CanonicalDiscreteQuestion,
    CanonicalMultipleChoiceQuestion,
    CanonicalNumericQuestion,
)

ROOT = Path(__file__).resolve().parents[2]
PROMPT = (ROOT / "prompts" / "forecaster.md").read_text(encoding="utf-8")
ASTRA = "openrouter/openai/gpt-6-astra"
TOURNAMENT = "33125"
CREATED = "2026-09-10T00:00:00.000000+00:00"
SAMPLE_AT = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
LEVELS = (0.01, 0.05, 0.1, 0.25, 0.5, 0.75, 0.9, 0.95, 0.99)
MC_LABELS = ("Option Alpha", "Option Beta", "Other")


# --- building a world -------------------------------------------------------------------------


def _config() -> AppConfig:
    data = copy.deepcopy(yaml.safe_load((ROOT / "config.example.yaml").read_text("utf-8")))
    data["model"]["name"] = ASTRA
    return validate_config_data(data)


def _block(heading: str) -> str:
    body = PROMPT.split(f"\n## {heading}\n", 1)[1]
    return body.split("```json\n", 1)[1].split("\n```", 1)[0]


def _question(kind: str, question_id: int, post_id: int) -> Any:
    common = {"question_id": question_id, "post_id": post_id, "title": "Will the thing happen?"}
    if kind == "binary":
        return CanonicalBinaryQuestion(**common)
    if kind == "multiple_choice":
        return CanonicalMultipleChoiceQuestion(**common, options=list(MC_LABELS))
    bounded = {"open_lower_bound": False, "open_upper_bound": True}
    if kind == "numeric":
        return CanonicalNumericQuestion(
            **common, lower_bound=0.0, upper_bound=500.0, cdf_size=201, **bounded
        )
    return CanonicalDiscreteQuestion(
        **common, lower_bound=-0.5, upper_bound=15.5, cdf_size=17, **bounded
    )


def _forecast(kind: str, question_id: int, prediction: Any) -> Any:
    heading = {
        "binary": "Binary schema",
        "multiple_choice": "Multiple-choice schema",
        "numeric": "Numeric schema",
        "discrete": "Numeric schema",
    }[kind]
    payload: dict[str, Any] = {
        **json.loads(_block("Shared fields")),
        **json.loads("{" + _block(heading) + "}"),
    }
    payload["question_id"] = question_id
    payload["question_type"] = kind
    if kind != "binary":
        payload["model_prior"] = None
        payload["base_rate"] = {**payload["base_rate"], "prior_probability": None}
    if kind == "binary":
        payload["final_prediction"] = {"probability_yes": prediction}
    elif kind == "multiple_choice":
        payload["final_prediction"] = {
            "options": [{"option": label, "probability": p} for label, p in prediction]
        }
    else:
        payload["final_prediction"] = {
            "percentiles": [
                {"percentile": level, "value": value}
                for level, value in zip(LEVELS, prediction, strict=True)
            ]
        }
    return validate_forecast_response(payload, response_model_for(kind))


def _record(
    question: Any, kind: str, prediction: Any, *, record_id: str, tournament: str
) -> ForecastRecord:
    draft = build_forecast_record_draft(
        question=question,
        generation=_generation(_forecast(kind, question.question_id, prediction)),
        tournament_id=tournament,
        attempt_id=f"att-{record_id}",
        retrieval_run_id="run-score",
        research_packet_sha256="d" * 64,
        generated_at=datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc),
    )
    return ForecastRecord(
        **draft.model_dump(), record_id=record_id, forecast_version=1, parent_record_id=None
    )


@dataclass(frozen=True)
class Control:
    record_id: str
    kind: str
    question_id: int
    post_id: int
    prediction: Any
    tournament: str = TOURNAMENT
    resolution: str = "__scorable__"


# Two binaries share post 103 (a group); the last record is in a test tournament.
CONTROLS = (
    Control("rec-01-binary", "binary", 1001, 101, 0.7),
    Control("rec-02-binary-no", "binary", 1002, 102, 0.4, resolution="no"),
    Control("rec-03-group-a", "binary", 1003, 103, 0.6),
    Control("rec-04-group-b", "binary", 1004, 103, 0.3, resolution="no"),
    Control(
        "rec-05-mc",
        "multiple_choice",
        1005,
        104,
        (("Option Alpha", 0.2), ("Option Beta", 0.5), ("Other", 0.3)),
    ),
    Control(
        "rec-06-numeric",
        "numeric",
        1006,
        105,
        (60, 80, 95, 110, 125, 140, 160, 175, 200),
        resolution="123.5",
    ),
    Control(
        "rec-07-discrete", "discrete", 1007, 106, (0, 1, 1, 2, 3, 4, 6, 7, 9), resolution="3.0"
    ),
    Control("rec-08-test-area", "binary", 1008, 107, 0.5, tournament="bot-testing-area"),
    # The testing area under its numeric project id, as the worker persists it (review round 1).
    Control("rec-09-test-area-id", "binary", 1009, 108, 0.5, tournament="32977"),
)


def _seed(conn: sqlite3.Connection, control: Control) -> None:
    question = _question(control.kind, control.question_id, control.post_id)
    record = _record(
        question,
        control.kind,
        control.prediction,
        record_id=control.record_id,
        tournament=control.tournament,
    )
    conn.execute(
        "INSERT OR IGNORE INTO research_runs (retrieval_run_id, provider, question_id, "
        "started_at_utc, created_at_utc) VALUES ('run-score', 'asknews', ?, ?, ?)",
        (control.question_id, CREATED, CREATED),
    )
    projected = _projection(record)
    columns = ", ".join((*projected, "status", "created_at_utc"))
    conn.execute(
        f"INSERT INTO forecast_records ({columns}) VALUES "
        f"({', '.join('?' for _ in range(len(projected) + 2))})",
        (*projected.values(), "draft", CREATED),
    )
    walk_to_submitted(conn, control.record_id, str(projected["forecast_sha256"]))
    resolve(conn, control.record_id, resolution=control.resolution)


@dataclass
class World:
    root: Path
    ledger: Path
    config: AppConfig

    def store(self, name: str = "arms") -> Path:
        return self.root / "experiments" / f"{name}.sqlite3"

    def control(self, record_id: str) -> ForecastRecord:
        conn = connect_readonly(self.ledger)
        try:
            return read_forecast_record(conn, record_id)
        finally:
            conn.close()


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    ledger = tmp_path_factory.mktemp("paired-template") / "ledger.sqlite3"
    initialize_ledger(ledger)
    conn = connect(ledger)
    try:
        for control in CONTROLS:
            _seed(conn, control)
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
    return ledger


@pytest.fixture
def world(template: Path, tmp_path: Path) -> World:
    ledger = tmp_path / "live" / "ledger.sqlite3"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(template.read_bytes())
    return World(tmp_path, ledger, _config())


# Shift a control's prediction to make an arm's sample of it.
def _shifted(control: Control, step: int) -> Any:
    if control.kind == "binary":
        return min(0.95, max(0.05, control.prediction + 0.05 * step))
    if control.kind == "multiple_choice":
        alpha, beta, other = (p for _, p in control.prediction)
        moved = min(0.3, 0.05 * step)
        return (("Other", other), ("Option Beta", beta + moved), ("Option Alpha", alpha - moved))
    return tuple(value + step for value in control.prediction)


def _arm_record(world: World, control: Control, step: int) -> ForecastRecord:
    stored = world.control(control.record_id)
    return _record(
        stored.question,
        control.kind,
        _shifted(control, step),
        record_id=f"arm-{uuid4().hex}",
        tournament=control.tournament,
    )


def _spec(name: str, samples: int, selection: list[str]) -> dict[str, Any]:
    return {
        "spec_schema_version": "1.0.0",
        "name": name,
        "model": ASTRA,
        "reasoning_effort": "high",
        "prompt": {"path": "../prompts/forecaster.md", "version": "1.5.0", "sha256": "a" * 64},
        "transform": {"kind": "identity"},
        "samples": samples,
        "selection": {"record_ids": sorted(selection)},
    }


def _sample(
    arm: str,
    run_id: str,
    control: ForecastRecord,
    index: int,
    record: ForecastRecord | None,
    outcome: str = "forecast",
) -> ArmSample:
    return ArmSample(
        sample_id=f"sample-{uuid4().hex}",
        arm_sha256=arm,
        run_id=run_id,
        control_record_id=control.record_id,
        control_forecast_sha256=record_sha256(control),
        sample_index=index,
        attempt_id=f"attempt-{uuid4().hex}",
        outcome=outcome,  # type: ignore[arg-type]
        failure_code=None if outcome != "generation_failed" else "schema_invalid",
        kept_packet_sha256=control.research_packet_sha256,
        request_sha256="e" * 64,
        record=record,
        raw_output_path=None,
        cost_microusd=None if outcome == "outcome_unknown" else 2000 + index,
        held_microusd=0,
        billed_calls=1,
        model_invocations=1,
        reported_models=("openai/gpt-6-astra",),
        reasoning_effort_sent="high",
        created_at_utc=SAMPLE_AT,
    )


def make_arm(
    world: World,
    name: str,
    samples: int,
    steps: dict[str, list[int | str | None]],
    *,
    store: Path | None = None,
    selection: list[str] | None = None,
    settings: str | None = None,
) -> str:
    """Write one arm: ``steps[record_id][index]`` is a shift, ``failed``/``unknown``, or None."""
    chosen = sorted(selection if selection is not None else steps)
    spec = parse_arm_spec(_spec(name, samples, chosen))
    arm = arm_sha256(spec)
    path = store or world.store()
    conn = open_store(path)
    live = connect_readonly(world.ledger)
    try:
        bind_arm(
            conn,
            arm_sha256=arm,
            spec_json=canonical_spec_json(spec),
            settings_sha256=settings or settings_sha256(world.config),
            selection=chosen,
        )
        run_id = f"run-{uuid4().hex}"
        begin_run(
            conn,
            run_id=run_id,
            arm_sha256=arm,
            live_ledger_path=world.ledger,
            live_schema_version=20,
            ceiling_microusd=5_000_000,
        )
        by_id = {control.record_id: control for control in CONTROLS}
        for record_id, plan in steps.items():
            control = read_forecast_record(live, record_id)
            for index, step in enumerate(plan):
                if step is None:
                    continue
                if step in ("failed", "unknown"):
                    outcome = "generation_failed" if step == "failed" else "outcome_unknown"
                    sample = _sample(arm, run_id, control, index, None, outcome)
                else:
                    record = _arm_record(world, by_id[record_id], int(step))
                    sample = _sample(arm, run_id, control, index, record)
                append_arm_sample(conn, live, sample)
    finally:
        live.close()
        conn.close()
    return arm


ELIGIBLE = [control.record_id for control in CONTROLS if control.tournament == TOURNAMENT]
TEST_AREA = [control.record_id for control in CONTROLS if control.tournament != TOURNAMENT]


def report(
    world: World, arm_a: str, arm_b: str, name: str = "out", store_b: Path | None = None
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any], Path]:
    out = world.root / name
    write_replay_report(
        world.ledger,
        out,
        config=world.config,
        store_a=world.store(),
        store_b=store_b,
        arm_a=arm_a,
        arm_b=arm_b,
    )
    paired = json.loads((out / PAIRED_FILENAME).read_text())
    pairs = [json.loads(line) for line in (out / PAIRS_FILENAME).read_text().splitlines()]
    manifest = json.loads((out / PAIRED_MANIFEST_FILENAME).read_text())
    return paired, pairs, manifest, out


@pytest.fixture
def two_arms(world: World) -> tuple[str, str]:
    a = make_arm(world, "control", 2, {rid: [0, 1] for rid in ELIGIBLE + TEST_AREA})
    b = make_arm(world, "treatment", 1, {rid: [2] for rid in ELIGIBLE + TEST_AREA})
    return a, b


def _fingerprint(path: Path) -> dict[str, str]:
    wal = path.with_name(path.name + "-wal")
    found = {path.name: hashlib.sha256(path.read_bytes()).hexdigest()}
    if wal.exists() and wal.stat().st_size:
        found[wal.name] = hashlib.sha256(wal.read_bytes()).hexdigest()
    return found


# --- AC1: what the report says --------------------------------------------------------------


def test_every_complete_question_is_paired_and_scored_in_peer_points(
    world: World, two_arms: tuple[str, str]
) -> None:
    paired, pairs, _, _ = report(world, *two_arms)
    included = [row for row in pairs if row["included"]]
    assert sorted(row["control_record_id"] for row in included) == sorted(ELIGIBLE)
    assert paired["population"]["paired_questions"] == 7
    assert paired["population"]["paired_posts"] == 6, "the two group members share a post"
    assert [t["question_type"] for t in paired["by_question_type"]] == [
        "binary",
        "multiple_choice",
        "numeric",
        "discrete",
    ]
    # Recomputed here from the forecast, not read back from the module: a binary resolving yes,
    # arm A's samples at 0.7 and 0.75, arm B's at 0.8.
    (row,) = [r for r in included if r["control_record_id"] == "rec-01-binary"]
    expected = 100 * (math.log(0.8) - (math.log(0.7) + math.log(0.75)) / 2)
    assert row["difference_points"] == pytest.approx(expected, abs=1e-9)
    (row,) = [r for r in included if r["control_record_id"] == "rec-02-binary-no"]
    expected = 100 * (math.log(1 - 0.5) - (math.log(1 - 0.4) + math.log(1 - 0.45)) / 2)
    assert row["difference_points"] == pytest.approx(expected, abs=1e-9)
    assert paired["d62_comparison"] is True and paired["confounds"] == []
    assert paired["method"]["bootstrap"] == {
        "cluster": "post_id",
        "level": 0.95,
        "randomness": "shake_256 over seed, table and resample index",
        "resamples": 10000,
        "seed": "M5-805/1",
        "statistic": "sum of drawn posts' differences over questions drawn",
    }
    assert paired["sign_test"]["by_question"]["ignores_clustering"] is True
    assert {cell["side"] for cell in paired["calibration"]} == {"a", "b"}
    (calibration_a,) = [c for c in paired["calibration"] if c["side"] == "a"]
    assert (calibration_a["n_questions"], calibration_a["n_samples"]) == (4, 8)
    (noise,) = paired["noise_floor"]
    assert noise["side"] == "a", "only the two-sample arm has a within-question spread"


def test_every_row_cites_what_it_was_computed_from(world: World, two_arms: tuple[str, str]) -> None:
    _, pairs, manifest, _ = report(world, *two_arms)
    store = open_store_readonly(world.store())
    try:
        rows = {
            row[0]: row[1]
            for row in store.execute("SELECT sample_id, forecast_sha256 FROM arm_samples")
        }
    finally:
        store.close()
    for row in pairs:
        if not row["included"]:
            continue
        control = world.control(row["control_record_id"])
        assert row["control_forecast_sha256"] == record_sha256(control)
        assert len(row["observation_sha256"]) == 64
        for sample in row["a"] + row["b"]:
            assert rows[sample["sample_id"]] == sample["forecast_sha256"]
    assert [arm["arm_id"] for arm in manifest["arms"]] == list(two_arms)


def test_multiple_choice_is_scored_by_label_and_discrete_at_half_a_point_per_nat(
    world: World, two_arms: tuple[str, str]
) -> None:
    _, pairs, _, _ = report(world, *two_arms)
    by_id = {row["control_record_id"]: row for row in pairs}
    mc = by_id["rec-05-mc"]
    # Arm samples list the options in another order; the resolved option is Option Beta.
    assert [s["log_score"] for s in mc["a"]] == pytest.approx([math.log(0.5), math.log(0.55)])
    discrete = by_id["rec-07-discrete"]
    mean_a = (discrete["a"][0]["log_score"] + discrete["a"][1]["log_score"]) / 2
    expected = 50 * (discrete["b"][0]["log_score"] - mean_a)
    assert discrete["difference_points"] == pytest.approx(expected, abs=1e-9)


# --- AC2: no claim while the interval includes zero ------------------------------------------


def test_a_small_pair_claims_nothing(world: World, two_arms: tuple[str, str]) -> None:
    paired, _, _, _ = report(world, *two_arms)
    assert paired["overall"]["small_sample"] is True
    assert paired["verdict"]["code"] == "no_difference_claimed"


# --- AC3: read-only, verified, byte-identical -------------------------------------------------


def test_a_second_run_is_byte_identical_and_names_no_time_or_path(
    world: World, two_arms: tuple[str, str]
) -> None:
    *_, first = report(world, *two_arms, name="first")
    *_, second = report(world, *two_arms, name="second")
    for name in (PAIRS_FILENAME, PAIRED_FILENAME, PAIRED_MANIFEST_FILENAME):
        body = (first / name).read_bytes()
        assert body == (second / name).read_bytes(), name
        assert str(world.root).encode() not in body
        assert b"2026-" not in body, "no timestamp in a derived file"


def test_the_ledger_and_the_store_are_opened_read_only_and_unchanged(
    world: World, two_arms: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (_fingerprint(world.ledger), _fingerprint(world.store()))
    opened: list[str] = []
    real = sqlite3.connect

    def spy(target: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append(str(target))
        return real(target, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", spy)
    report(world, *two_arms)
    monkeypatch.setattr(sqlite3, "connect", real)
    assert opened and all(target.endswith("?mode=ro") for target in opened), opened
    assert (_fingerprint(world.ledger), _fingerprint(world.store())) == before


def test_a_report_never_overwrites(world: World, two_arms: tuple[str, str]) -> None:
    report(world, *two_arms)
    with pytest.raises(ExperimentError):
        report(world, *two_arms)


def test_two_arms_in_two_stores_pair_like_one(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(world, "treatment", 1, {rid: [3] for rid in ELIGIBLE}, store=world.store("b"))
    paired, _, _, _ = report(world, a, b, store_b=world.store("b"))
    assert paired["population"]["paired_questions"] == 7


# --- AC4 and complete sets: exclusions, each listed with its side and reason ------------------


def test_every_incomplete_question_is_excluded_with_its_reason_and_side(world: World) -> None:
    eligible = list(ELIGIBLE)
    a = make_arm(
        world,
        "control",
        2,
        {
            "rec-01-binary": [0, "failed"],
            "rec-02-binary-no": [0, "unknown"],
            "rec-03-group-a": [0, None],
            "rec-04-group-b": [0, 1],
            "rec-05-mc": [0, 1],
            "rec-06-numeric": [0, 1],
            "rec-08-test-area": [0, 1],
        },
        selection=eligible + ["rec-08-test-area"],
    )
    b = make_arm(
        world,
        "treatment",
        1,
        {rid: [2] for rid in eligible if rid != "rec-04-group-b"} | {"rec-08-test-area": [2]},
        selection=[rid for rid in eligible if rid != "rec-04-group-b"] + ["rec-08-test-area"],
    )
    paired, pairs, _, _ = report(world, a, b)
    reasons = {row["control_record_id"]: row["exclusions"] for row in pairs if not row["included"]}
    assert reasons == {
        "rec-01-binary": [{"side": "a", "reason": "generation_failed"}],
        "rec-02-binary-no": [{"side": "a", "reason": "outcome_unknown"}],
        "rec-03-group-a": [{"side": "a", "reason": "sample_missing"}],
        "rec-04-group-b": [{"side": "b", "reason": "only_in_a"}],
        # Selected by arm A, never sampled: every index is missing.
        "rec-07-discrete": [{"side": "a", "reason": "sample_missing"}],
        "rec-08-test-area": [{"side": "both", "reason": "not_in_population"}],
    }
    assert {row["control_record_id"] for row in pairs if row["included"]} == {
        "rec-05-mc",
        "rec-06-numeric",
    }
    assert paired["population"]["excluded_questions"] == 6


def test_a_question_annulled_after_the_arms_ran_leaves_the_comparison(
    world: World, two_arms: tuple[str, str]
) -> None:
    conn = connect(world.ledger)
    try:
        resolve(conn, "rec-01-binary", status="resolved", resolution="annulled")
    finally:
        conn.close()
    _, pairs, _, _ = report(world, *two_arms)
    (row,) = [r for r in pairs if r["control_record_id"] == "rec-01-binary"]
    assert row["exclusions"] == [{"side": "both", "reason": "not_in_population"}]


# --- refusals: the inputs are not what they claim --------------------------------------------


def _raw_insert(store: Path, sample: ArmSample, **columns: Any) -> None:
    values = {
        "sample_id": sample.sample_id,
        "arm_sha256": sample.arm_sha256,
        "run_id": sample.run_id,
        "control_record_id": sample.control_record_id,
        "control_forecast_sha256": sample.control_forecast_sha256,
        "sample_index": sample.sample_index,
        "attempt_id": sample.attempt_id,
        "outcome": sample.outcome,
        "failure_code": sample.failure_code,
        "kept_packet_sha256": sample.kept_packet_sha256,
        "request_sha256": sample.request_sha256,
        "record_json": None if sample.record is None else canonical_record_json(sample.record),
        "forecast_sha256": sample.forecast_sha256,
        "raw_output_path": None,
        "cost_microusd": sample.cost_microusd,
        "held_microusd": 0,
        "billed_calls": 1,
        "model_invocations": 1,
        "reported_models_json": '["openai/gpt-6-astra"]',
        "reasoning_effort_sent": "high",
        "created_at_utc": SAMPLE_AT.isoformat(),
        **columns,
    }
    conn = sqlite3.connect(store)
    try:
        conn.execute(
            f"INSERT INTO arm_samples ({', '.join(values)}) VALUES "
            f"({', '.join('?' for _ in values)})",
            tuple(values.values()),
        )
        conn.commit()
    finally:
        conn.close()


def _run_id(store: Path, arm: str) -> str:
    conn = sqlite3.connect(store)
    try:
        return str(
            conn.execute("SELECT run_id FROM runs WHERE arm_sha256 = ?", (arm,)).fetchone()[0]
        )
    finally:
        conn.close()


def _control(world: World, record_id: str) -> Control:
    return next(control for control in CONTROLS if control.record_id == record_id)


def test_the_same_arm_on_both_sides_is_refused(world: World, two_arms: tuple[str, str]) -> None:
    with pytest.raises(ExperimentError, match="the same arm"):
        report(world, two_arms[0], two_arms[0])


def test_an_arm_under_other_settings_is_refused(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE}, settings="f" * 64)
    b = make_arm(world, "treatment", 1, {rid: [1] for rid in ELIGIBLE})
    with pytest.raises(ExperimentError, match="settings other than this configuration"):
        report(world, a, b)


def test_a_sample_whose_control_hash_disagrees_with_the_ledger_is_refused(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world,
        "treatment",
        1,
        {rid: [1] for rid in ELIGIBLE if rid != "rec-01-binary"},
        selection=ELIGIBLE,
    )
    control = world.control("rec-01-binary")
    record = _arm_record(world, _control(world, "rec-01-binary"), 1)
    sample = _sample(b, _run_id(world.store(), b), control, 0, record)
    _raw_insert(world.store(), sample, control_forecast_sha256="0" * 64)
    with pytest.raises(ExperimentError, match="control hash disagrees"):
        report(world, a, b)


def test_a_sample_beyond_the_specs_sample_count_is_refused(
    world: World, two_arms: tuple[str, str]
) -> None:
    a, b = two_arms
    control = world.control("rec-01-binary")
    record = _arm_record(world, _control(world, "rec-01-binary"), 1)
    sample = _sample(b, _run_id(world.store(), b), control, 5, record)
    _raw_insert(world.store(), sample)
    with pytest.raises(ExperimentError, match="beyond its spec's sample count"):
        report(world, a, b)


def test_an_arm_record_about_another_question_is_refused(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world,
        "treatment",
        1,
        {rid: [1] for rid in ELIGIBLE if rid != "rec-01-binary"},
        selection=ELIGIBLE,
    )
    control = world.control("rec-01-binary")
    other = _arm_record(world, _control(world, "rec-03-group-a"), 1)
    _raw_insert(world.store(), _sample(b, _run_id(world.store(), b), control, 0, other))
    with pytest.raises(ExperimentError, match="not about its control's question"):
        report(world, a, b)


def test_a_sample_outside_the_arms_selection_is_refused(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world,
        "treatment",
        1,
        {rid: [1] for rid in ELIGIBLE if rid != "rec-01-binary"},
        selection=[rid for rid in ELIGIBLE if rid != "rec-01-binary"],
    )
    control = world.control("rec-01-binary")
    record = _arm_record(world, _control(world, "rec-01-binary"), 1)
    _raw_insert(world.store(), _sample(b, _run_id(world.store(), b), control, 0, record))
    with pytest.raises(ExperimentError, match="outside its selection"):
        report(world, a, b)


def test_a_control_the_ledger_does_not_hold_is_refused(world: World) -> None:
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world, "treatment", 1, {rid: [1] for rid in ELIGIBLE}, selection=ELIGIBLE + ["rec-99-gone"]
    )
    control = world.control("rec-01-binary")
    record = _arm_record(world, _control(world, "rec-01-binary"), 1)
    sample = replace(
        _sample(b, _run_id(world.store(), b), control, 0, record), control_record_id="rec-99-gone"
    )
    _raw_insert(world.store(), sample)
    with pytest.raises(ExperimentError, match="written against this ledger"):
        report(world, a, b)


def test_an_unknown_arm_is_refused_and_a_missing_store_is_not_created(
    world: World, two_arms: tuple[str, str]
) -> None:
    with pytest.raises(ExperimentError, match="no arm with that hash"):
        report(world, two_arms[0], "c" * 64)
    missing = world.root / "nowhere" / "store.sqlite3"
    with pytest.raises(ExperimentError, match="does not exist"):
        open_store_readonly(missing)
    assert not missing.exists() and not missing.parent.exists()


def test_a_ledger_named_as_the_store_is_refused(world: World) -> None:
    with pytest.raises(ExperimentError, match="is a ledger"):
        open_store_readonly(world.ledger)


def test_a_stored_arm_whose_spec_does_not_match_its_hash_is_refused(
    world: World, two_arms: tuple[str, str]
) -> None:
    conn = sqlite3.connect(world.store())
    try:
        conn.execute("DROP TRIGGER arms_no_update")
        conn.execute("UPDATE arms SET spec_json = replace(spec_json, 'control', 'kontrol')")
        conn.commit()
    finally:
        conn.close()
    store = open_store_readonly(world.store())
    try:
        with pytest.raises(ExperimentError, match="does not match its hash"):
            read_arm(store, two_arms[0])
    finally:
        store.close()


# --- AC5: the interval recovers a planted effect -----------------------------------------------


def _synthetic(delta_points: float, *, posts: int = 40, seed: int = 7) -> list[QuestionPair]:
    """Binary pairs on ``posts`` posts, some of two or three members, with post-level noise.

    Arm A scores ln 0.5 on every question. Arm B is A plus ``delta`` plus a noise shared by the
    post's members (sd 4 points) plus a small per-question noise (sd 1 point), all in points.
    """
    rng = random.Random(seed)
    pairs = []
    for post in range(1, posts + 1):
        shared = rng.gauss(0.0, 4.0)
        for member in range(1 + post % 3):
            points = delta_points + shared + rng.gauss(0.0, 1.0)
            pairs.append(_pair(f"s-{post}-{member}", post, math.log(0.5), points))
    return pairs


def _pair(record_id: str, post: int, log_a: float, points: float) -> QuestionPair:
    def sample(log_score: float) -> tuple[SampleScore, ...]:
        return (SampleScore(0, f"{record_id}-x", "ab" * 32, log_score, 0.25, 0.5, None),)

    return QuestionPair(
        control_record_id=record_id,
        control_forecast_sha256="ab" * 32,
        observation_sha256="ab" * 32,
        question_id=post * 10,
        post_id=post,
        question_type="binary",
        outcome_yes=1,
        a=sample(log_a),
        b=sample(min(0.0, log_a + points / 100)),
    )


def _summary(side: str) -> ArmSummary:
    return ArmSummary(side, side, "ab" * 32, "replay", 1, None, None, (), 0, 0, 0, 0)  # type: ignore[arg-type]


def _build(pairs: list[QuestionPair]) -> dict[str, Any]:
    return build_paired_report(
        pairs,
        [],
        arm_a=_summary("a"),
        arm_b=_summary("b"),
        source="replay",
        ledger_schema_version=20,
        pairs_sha256="ab" * 32,
    )


def test_a_planted_effect_is_covered_by_the_interval() -> None:
    overall = _build(_synthetic(5.0))["overall"]
    assert overall["interval_points"]["lower"] <= 5.0 <= overall["interval_points"]["upper"]
    assert overall["n_posts"] == 40


def test_no_effect_gives_an_interval_including_zero_and_no_claim() -> None:
    summary = _build(_synthetic(0.0))
    overall = summary["overall"]
    assert overall["interval_points"]["lower"] <= 0.0 <= overall["interval_points"]["upper"]
    assert summary["verdict"]["code"] == "no_difference_claimed"


def test_a_large_effect_on_enough_posts_is_claimed() -> None:
    summary = _build(_synthetic(8.0))
    assert summary["overall"]["interval_excludes_zero"] is True
    assert summary["verdict"]["code"] == "b_scores_higher"


def test_resampling_posts_widens_the_interval_when_members_are_correlated() -> None:
    clustered = _synthetic(5.0)
    independent = [replace(pair, post_id=index + 1) for index, pair in enumerate(clustered)]

    def width(pairs: list[QuestionPair]) -> float:
        interval = _build(pairs)["overall"]["interval_points"]
        return float(interval["upper"] - interval["lower"])

    assert width(clustered) > width(independent)


# --- the CLI ----------------------------------------------------------------------------------


def test_the_cli_writes_the_report_and_refuses_a_second_write(
    world: World, two_arms: tuple[str, str], monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    monkeypatch.setattr(cli, "_load_verified_config", lambda _path: world.config)
    argv = [
        "experiment",
        "report",
        "--ledger",
        str(world.ledger),
        "--store",
        str(world.store()),
        "--arm-a",
        two_arms[0],
        "--arm-b",
        two_arms[1],
        "--config",
        str(world.root / "unused.yaml"),
        "--output",
        str(world.root / "cli-out"),
    ]
    assert cli.main(argv) == 0
    printed = capsys.readouterr().out
    assert "7 questions on 6 posts" in printed and "no_difference_claimed" in printed
    assert cli.main(argv) == 4
    assert "refused" in capsys.readouterr().out


# --- what the report modules can reach ---------------------------------------------------------


@pytest.mark.parametrize(
    "module",
    [
        "whiskeyjack_bot.experiment.paired",
        "whiskeyjack_bot.experiment.paired_read",
        "whiskeyjack_bot.experiment.population",
    ],
)
def test_the_report_loads_nothing_that_approves_posts_runs_or_retrieves(module: str) -> None:
    from tests.unit.test_experiment_harness import POSTING

    code = (
        "import sys, json\nbefore = set(sys.modules)\n"
        f"import {module}\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT
    )
    loaded = set(json.loads(completed.stdout.strip().splitlines()[-1]))
    assert module in loaded
    forbidden = POSTING | {
        "whiskeyjack_bot.experiment.runner",
        "whiskeyjack_bot.research.asknews",
        "whiskeyjack_bot.research.exa",
        "whiskeyjack_bot.research.orchestrate",
    }
    assert not loaded & forbidden, sorted(loaded & forbidden)


# --- found by the mutation pass: each pins a value the earlier tests only exercised ------------


def test_the_noise_floor_is_the_sample_standard_deviation_in_points() -> None:
    """Killed the surviving mutant that divided by n instead of n - 1. Two samples at ln 0.5 and
    ln 0.25 are 100 ln 2 points apart, so their sample SD is 100 ln 2 / sqrt 2."""

    def side(*logs: float) -> tuple[SampleScore, ...]:
        return tuple(
            SampleScore(index, f"s{index}", "ab" * 32, log, 0.25, 0.5, None)
            for index, log in enumerate(logs)
        )

    pairs = [
        replace(
            _pair(f"q{n}", n, math.log(0.5), 0.0),
            a=side(math.log(0.5), math.log(0.25)),
        )
        for n in (1, 2)
    ]
    summary = build_paired_report(
        pairs,
        [],
        arm_a=replace(_summary("a"), samples_per_question=2),
        arm_b=_summary("b"),
        source="replay",
        ledger_schema_version=20,
        pairs_sha256="ab" * 32,
        resamples=200,
    )
    (noise,) = summary["noise_floor"]
    assert noise["sd_points"] == pytest.approx(100 * math.log(2) / math.sqrt(2))


def test_the_brier_difference_is_b_minus_a(world: World, two_arms: tuple[str, str]) -> None:
    """Killed the surviving mutant that reversed it: recomputed from each row's own scores."""
    paired, pairs, _, _ = report(world, *two_arms)
    rows = [row for row in pairs if row["included"] and row["question_type"] in BRIER_TYPES]

    def mean(values: list[float]) -> float:
        return sum(values) / len(values)

    expected = mean(
        [
            mean([s["brier"] for s in row["b"]]) - mean([s["brier"] for s in row["a"]])
            for row in rows
        ]
    )
    assert paired["brier"]["mean_difference"] == pytest.approx(expected, abs=1e-12)
    assert paired["brier"]["n_questions"] == len(rows) == 5


BRIER_TYPES = ("binary", "multiple_choice")


# --- review round 1 (candidate on 5efef12): each reproduced before the fix ---------------------


def test_the_testing_area_is_excluded_under_its_slug_and_its_numeric_id(
    world: World, two_arms: tuple[str, str]
) -> None:
    """B1: a record under project 32977 entered the comparison (8 questions, not 7)."""
    paired, pairs, _, _ = report(world, *two_arms)
    reasons = {row["control_record_id"]: row["exclusions"] for row in pairs if not row["included"]}
    assert reasons == {
        "rec-08-test-area": [{"side": "both", "reason": "not_in_population"}],
        "rec-09-test-area-id": [{"side": "both", "reason": "not_in_population"}],
    }
    assert paired["population"]["paired_questions"] == 7


def test_a_missing_index_cannot_mask_a_forecast_about_another_question(world: World) -> None:
    """B2: index 0 bound to the wrong question, index 1 never bought. Before the fix the report
    succeeded with ``sample_missing``; the public writer accepts such a row."""
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world,
        "treatment",
        2,
        {rid: [1, 1] for rid in ELIGIBLE if rid != "rec-01-binary"},
        selection=ELIGIBLE,
    )
    control = world.control("rec-01-binary")
    other = _arm_record(world, _control(world, "rec-03-group-a"), 1)
    store = open_store(world.store())
    live = connect_readonly(world.ledger)
    try:
        append_arm_sample(store, live, _sample(b, _run_id(world.store(), b), control, 0, other))
    finally:
        store.close()
        live.close()
    with pytest.raises(ExperimentError, match="not about its control's question"):
        report(world, a, b)


def test_a_selected_control_the_ledger_lacks_is_refused_even_when_never_sampled(
    world: World,
) -> None:
    """B2: before the fix it was excluded as ``not_in_population`` and ``sample_missing``."""
    selection = ELIGIBLE + ["rec-99-gone"]
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE}, selection=selection)
    b = make_arm(world, "treatment", 1, {rid: [1] for rid in ELIGIBLE}, selection=selection)
    with pytest.raises(ExperimentError, match="written against this ledger"):
        report(world, a, b)


# --- review round 1 (accepted, 5676ef4): each reproduced before the fix -----------------------


def test_a_missing_index_cannot_hide_an_unscorable_forecast(world: World) -> None:
    """B1: index 0 never priced the resolved option, index 1 never bought. Before the fix the
    report succeeded with ``sample_missing``; with index 1 present it refused."""
    a = make_arm(world, "control", 1, {rid: [0] for rid in ELIGIBLE})
    b = make_arm(
        world,
        "treatment",
        2,
        {rid: [1, 1] for rid in ELIGIBLE if rid != "rec-05-mc"},
        selection=ELIGIBLE,
    )
    control = world.control("rec-05-mc")
    unpriced = _record(
        control.question,
        "multiple_choice",
        (("Option Alpha", 0.5), ("Other", 0.5)),
        record_id="arm-unpriced",
        tournament=control.tournament_id,
    )
    store = open_store(world.store())
    live = connect_readonly(world.ledger)
    try:
        append_arm_sample(store, live, _sample(b, _run_id(world.store(), b), control, 0, unpriced))
    finally:
        store.close()
        live.close()
    with pytest.raises(ExperimentError, match="paired forecast cannot be scored"):
        report(world, a, b)


def test_an_unreadable_packaged_migration_is_refused_not_a_traceback(
    world: World,
    two_arms: tuple[str, str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    """B2: a permission failure on one packaged migration escaped the shared loader raw. The
    patch simulates that ordinary local failure; the CLI now prints a refusal and exits 4."""
    real = Path.read_bytes

    def denied(self: Path) -> bytes:
        if self.name.startswith("001_"):
            raise PermissionError(13, "simulated")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", denied)
    with pytest.raises(ExperimentError, match="cannot read packaged ledger migration 001_"):
        report(world, *two_arms)
    monkeypatch.setattr(cli, "_load_verified_config", lambda _path: world.config)
    code = cli.main(
        [
            "experiment",
            "report-shadow",
            "--ledger",
            str(world.ledger),
            "--config",
            str(world.root / "unused.yaml"),
            "--output",
            str(world.root / "shadow-cli"),
        ]
    )
    assert code == 4
    assert "refused: cannot read packaged ledger migration 001_" in capsys.readouterr().out


# --- review round 2 (1499f69): each reproduced before the fix ----------------------------------


def test_two_stores_sharing_a_sample_id_keep_each_arms_own_score(world: World) -> None:
    """B4: a sample id is unique only within one store. With A at 0.25 and B at 0.75 under one
    id in two stores, B's score overwrote A's in the cache: both read 0.75 and the difference
    was 0. It must be 100 (ln 0.75 - ln 0.25) on a question resolving yes."""
    one = ["rec-01-binary"]
    a = make_arm(world, "control", 1, {}, selection=one)
    b = make_arm(world, "treatment", 1, {}, selection=one, store=world.store("b"))
    control = world.control("rec-01-binary")
    live = connect_readonly(world.ledger)
    try:
        for arm, store, probability in ((a, world.store(), 0.25), (b, world.store("b"), 0.75)):
            record = _record(
                control.question,
                "binary",
                probability,
                record_id=f"arm-{probability}",
                tournament=control.tournament_id,
            )
            conn = open_store(store)
            try:
                sample = _sample(arm, _run_id(store, arm), control, 0, record)
                append_arm_sample(conn, live, replace(sample, sample_id="shared-id"))
            finally:
                conn.close()
    finally:
        live.close()
    _, pairs, _, _ = report(world, a, b, store_b=world.store("b"))
    (row,) = pairs
    assert [s["probability_yes"] for s in row["a"] + row["b"]] == [0.25, 0.75]
    assert row["difference_points"] == pytest.approx(100 * (math.log(0.75) - math.log(0.25)))


def test_an_installation_missing_its_migrations_is_refused_not_a_traceback(
    world: World, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """B2, second half: ``files()`` raises ModuleNotFoundError when the migrations subpackage is
    absent from an installation. The patch simulates that incomplete install."""
    from whiskeyjack_bot import ledger

    def absent(_package: str) -> Any:
        raise ModuleNotFoundError("simulated")

    monkeypatch.setattr(ledger, "files", absent)
    monkeypatch.setattr(cli, "_load_verified_config", lambda _path: world.config)
    code = cli.main(
        [
            "experiment",
            "report-shadow",
            "--ledger",
            str(world.ledger),
            "--config",
            str(world.root / "unused.yaml"),
            "--output",
            str(world.root / "shadow-cli"),
        ]
    )
    assert code == 4
    assert "refused: cannot list the packaged ledger migrations" in capsys.readouterr().out
