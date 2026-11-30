"""Read two arms through the verified readers and write the paired report (M5-805, D62, D65).

Two pair sources, one report shape (:mod:`whiskeyjack_bot.experiment.paired`):

- **replay**: two arms in experiment stores (M5-806). Both are re-runs under their own spec, so
  this is the comparison D62 defines. The two arms may sit in one store or two.
- **shadow**: the live control forecast against the ``shadow_forecasts`` row paired with it in
  the same poll (M1-359, D53 Phase 2). Not a D62 comparison -- the control is the stored live
  forecast, not a re-run, and the shadow differs in prompt and in evidence together (D65) -- so
  the report labels it so and attributes nothing to the lens.

M1-614's live labelled arms will be a third source; :data:`paired.PairSource` is the seam.

**Read-only, one snapshot each.** The ledger is opened with :func:`ledger.connect_readonly` and
each store with :func:`arm_store.open_store_readonly`; every read of each runs inside one deferred
transaction. Nothing here writes to either; the only writes are the three report files.

**Every fact through its verified reader.** Controls through ``read_forecast_record`` (which
re-hashes ``record_json``), resolutions through ``latest_resolution`` (both digests recomputed),
arm samples through ``read_arm_samples`` (each record re-hashed), the arm through ``read_arm``
(spec hash recomputed), shadows through ``read_shadow_forecasts`` (record re-hashed since this
item), and the population through the attribution report's ``read_facts``/``classify`` -- the
same rule M5-806 selects arms with. Synthetic records have no flag in the ledger; what keeps
them out is that every control must be a live ledger record of this population, outside the
test tournaments (AC4).

**Refuse, never exclude, when the inputs are not what they claim.** A control the ledger does
not hold, a sample whose control hash disagrees with the ledger, an arm record about a different
question than its control, a sample index beyond the spec, arms generated under settings other
than ``--config``'s, a forecast that cannot be scored: each refuses the whole report. Excluding
such a question instead would make the result depend on corruption -- dropping an unscorable
sample biases toward the arm that produced it. Questions are *excluded* (listed, with every
reason) only for the ordinary reasons a paired comparison has: one arm lacks the question, a
sample failed or was never bought, or the question has left the population.

**Numeric and discrete forecasts** store percentiles, not the posted CDF, so the CDF is rebuilt
with ``forecast/cdf.py:build_numeric_cdf`` under the configuration's numeric calibration and
scored with ``scoring.score_continuous``. Measured on the live ledger before this was written
(2026-11-29, read-only): on all 135 scored numeric and discrete records the rebuilt CDF equals the
posted one and the local score reproduces Metaculus's spot baseline score to 4e-14. Because the
rebuild depends on the calibration, both replay arms must carry ``settings_sha256(--config)``.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, TypeVar

from whiskeyjack_bot.artifacts import write_new_file
from whiskeyjack_bot.config import AppConfig, NumericCalibrationConfig
from whiskeyjack_bot.experiment.arm_store import (
    EXPERIMENT_STORE_SCHEMA_VERSION,
    ArmSample,
    StoredArm,
    canonical_json,
    open_store_readonly,
    read_arm,
    read_arm_samples,
)
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.paired import (
    PAIRED_REPORT_SCHEMA_VERSION,
    ArmSummary,
    Exclusion,
    ExclusionSide,
    ExcludedQuestion,
    PairSource,
    QuestionPair,
    SampleScore,
    Side,
    build_paired_report,
    excluded_row,
    pair_row,
)
from whiskeyjack_bot.experiment.population import population, settings_sha256
from whiskeyjack_bot.forecast.cdf import NumericCdfError, build_numeric_cdf
from whiskeyjack_bot.forecast.record import ForecastRecord, ForecastRecordError, record_sha256
from whiskeyjack_bot.forecast.schema import (
    BinaryForecastResponse,
    MultipleChoiceForecastResponse,
    NumericForecastResponse,
)
from whiskeyjack_bot.forecast.shadow import (
    SHADOW_CHECKPOINT_KIND,
    ShadowForecastError,
    StoredShadowForecast,
    read_shadow_forecasts,
)
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.ledger import LEDGER_SCHEMA_VERSION, LedgerError, connect_readonly
from whiskeyjack_bot.lifecycle import LifecycleError, StoredResolution, latest_resolution
from whiskeyjack_bot.questions.model import CanonicalDiscreteQuestion, CanonicalNumericQuestion
from whiskeyjack_bot.report import ReportError, read_facts
from whiskeyjack_bot.research.lens_report import LensReportError, summarize_checkpoint
from whiskeyjack_bot.scoring import (
    ScoreError,
    score_binary,
    score_continuous,
    score_multiple_choice,
)

PAIRS_FILENAME: Final = "pairs.jsonl"
PAIRED_FILENAME: Final = "paired.json"
PAIRED_MANIFEST_FILENAME: Final = "manifest.json"
_WHAT: Final = "paired report file"
_MICRO: Final = 1_000_000

_T = TypeVar("_T")


@dataclass(frozen=True)
class PairedInputs:
    """Everything the report is built from, read in one snapshot."""

    source: PairSource
    pairs: tuple[QuestionPair, ...]
    excluded: tuple[ExcludedQuestion, ...]
    arm_a: ArmSummary
    arm_b: ArmSummary
    samples_sha256: tuple[str, str]
    lens: dict[str, Any] | None = None


@dataclass(frozen=True)
class PairedResult:
    """What the CLI prints: counts and the verdict, never a value read from a record."""

    destination: Path
    source: PairSource
    paired_questions: int
    paired_posts: int
    excluded_questions: int
    exclusions: tuple[tuple[str, str, int], ...]
    verdict: str
    mean_difference_points: float | None
    interval_points: tuple[float, float] | None


# ── plumbing ─────────────────────────────────────────────────────────────────


def _wrap(call: Callable[[], _T], what: str) -> _T:
    """Run a collaborator read; its sanitized error becomes this module's, named by ``what``."""
    try:
        return call()
    except ExperimentError:
        raise
    except (
        ForecastRecordError,
        LifecycleError,
        ShadowForecastError,
        LensReportError,
        ReportError,
        LedgerError,
    ) as exc:
        # Each collaborator's message names rules, never stored values.
        raise ExperimentError(f"{what}: {exc}") from None
    except sqlite3.Error:
        raise ExperimentError(f"{what}: the database could not be read") from None


@contextmanager
def _snapshot(conn: sqlite3.Connection, what: str) -> Iterator[None]:
    try:
        conn.execute("BEGIN")
    except sqlite3.Error:
        raise ExperimentError(f"cannot begin a read of {what}") from None
    try:
        yield
    finally:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass


def _microusd(value: float | None) -> int | None:
    if value is None:
        return None
    if type(value) is not float or not math.isfinite(value) or value < 0:
        raise ExperimentError("a recorded cost is not a non-negative finite number")
    return int(round(value * _MICRO))


# ── scoring one forecast ─────────────────────────────────────────────────────


def score_record(
    record: ForecastRecord,
    resolution: StoredResolution,
    calibration: NumericCalibrationConfig,
) -> tuple[float, float | None, float | None]:
    """``(log score, Brier or None, probability_yes or None)`` of ``record`` on its resolution.

    Dispatches on the ``question_type`` literal and then requires the concrete response type,
    as ``lifecycle.py`` does: ``DiscreteQuestion`` subclasses ``NumericQuestion`` in the pinned
    SDK, and a record read back is untrusted. Every refusal names a rule.
    """
    if not resolution.scorable:
        raise ExperimentError("a paired question's latest resolution is not scorable")
    outcome = resolution.observation.outcome
    forecast = record.forecast
    kind = record.question_type
    try:
        if kind == "binary" and type(forecast) is BinaryForecastResponse:
            probability = forecast.final_prediction.probability_yes
            scores = {score.metric: score.value for score in score_binary(probability, outcome)}
            return scores["local_log_binary"], scores["local_brier_binary"], probability
        if kind == "multiple_choice" and type(forecast) is MultipleChoiceForecastResponse:
            options = tuple(
                (entry.option, entry.probability) for entry in forecast.final_prediction.options
            )
            scores = {
                score.metric: score.value for score in score_multiple_choice(options, outcome)
            }
            return scores["local_log_multiclass"], scores["local_brier_multiclass"], None
        question = record.question
        if (
            (kind == "numeric" and type(question) is CanonicalNumericQuestion)
            or (kind == "discrete" and type(question) is CanonicalDiscreteQuestion)
        ) and type(forecast) is NumericForecastResponse:
            cdf = build_numeric_cdf(forecast, calibration, question).values
            score = score_continuous(
                cdf,
                outcome,
                range_min=question.lower_bound,
                range_max=question.upper_bound,
                zero_point=question.zero_point,
                open_lower_bound=question.open_lower_bound,
                open_upper_bound=question.open_upper_bound,
                inbound_outcome_count=question.cdf_size - 1,
            )
            return score.log_mass, None, None
    except ScoreError as exc:
        raise ExperimentError(f"a paired forecast cannot be scored: {exc}") from None
    except NumericCdfError:
        # Its problems name fields; the report refuses rather than drop a question.
        raise ExperimentError("a paired numeric forecast's CDF cannot be rebuilt") from None
    except KeyError:
        raise ExperimentError("the scorer did not return the metrics this report reads") from None
    raise ExperimentError("a paired forecast does not match its question type")


def _require_same_question(record: ForecastRecord, control: ForecastRecord, what: str) -> None:
    if (
        record.question_id != control.question_id
        or record.post_id != control.post_id
        or record.tournament_id != control.tournament_id
        or record.question_type != control.question_type
        or record.question != control.question
    ):
        raise ExperimentError(f"{what} is not about its control's question; refusing the report")


def _outcome_yes(record: ForecastRecord, resolution: StoredResolution) -> int | None:
    if record.question_type != "binary":
        return None
    outcome = resolution.observation.outcome
    if outcome == "yes":
        return 1
    if outcome == "no":
        return 0
    raise ExperimentError("a paired binary question's outcome is neither yes nor no")


# ── replay arms ──────────────────────────────────────────────────────────────


def _digest(rows: list[list[str]]) -> str:
    return hashlib.sha256(canonical_json(sorted(rows)).encode("ascii")).hexdigest()


def _samples_sha256(samples: Sequence[ArmSample]) -> str:
    """Binds the report to the exact rows each arm was read from."""
    rows = sorted(
        [sample.sample_id, sample.control_record_id, sample.sample_index, sample.outcome]
        + [sample.forecast_sha256]
        for sample in samples
    )
    return hashlib.sha256(canonical_json(rows).encode("ascii")).hexdigest()


def _replay_summary(side: Side, arm: StoredArm, samples: Sequence[ArmSample]) -> ArmSummary:
    known = [sample.cost_microusd for sample in samples if sample.cost_microusd is not None]
    return ArmSummary(
        side=side,
        label=arm.spec.name,
        arm_id=arm.arm_sha256,
        source="experiment_store",
        samples_per_question=arm.spec.samples,
        prompt_sha256=arm.spec.prompt.sha256,
        settings_sha256=arm.settings_sha256,
        reported_models=tuple(sorted({m for sample in samples for m in sample.reported_models})),
        all_samples=len(samples),
        all_cost_microusd=sum(known),
        all_cost_unknown=len(samples) - len(known),
        held_microusd=sum(sample.held_microusd for sample in samples),
    )


def _index_samples(
    arm: StoredArm, samples: Sequence[ArmSample], what: str
) -> dict[str, dict[int, ArmSample]]:
    selection = set(arm.selection)
    indexed: dict[str, dict[int, ArmSample]] = {}
    for sample in samples:
        if sample.arm_sha256 != arm.arm_sha256:
            raise ExperimentError(f"{what} holds a sample of another arm")
        if sample.sample_index >= arm.spec.samples:
            raise ExperimentError(f"{what} holds a sample index beyond its spec's sample count")
        if sample.control_record_id not in selection:
            raise ExperimentError(f"{what} holds a sample for a record outside its selection")
        by_index = indexed.setdefault(sample.control_record_id, {})
        if sample.sample_index in by_index:
            raise ExperimentError(f"{what} holds two samples at one index")
        by_index[sample.sample_index] = sample
    return indexed


def _side_reasons(
    side: Side, arm: StoredArm, by_index: Mapping[int, ArmSample] | None
) -> list[tuple[ExclusionSide, Exclusion]]:
    reasons: list[tuple[ExclusionSide, Exclusion]] = []
    for index in range(arm.spec.samples):
        sample = None if by_index is None else by_index.get(index)
        if sample is None:
            reasons.append((side, "sample_missing"))
        elif sample.outcome == "generation_failed":
            reasons.append((side, "generation_failed"))
        elif sample.outcome == "outcome_unknown":
            reasons.append((side, "outcome_unknown"))
    return reasons


def _scored_samples(
    by_index: Mapping[int, ArmSample],
    count: int,
    scores: Mapping[tuple[Side, str], tuple[float, float | None, float | None]],
    side: Side,
    what: str,
) -> tuple[SampleScore, ...]:
    """One arm's complete sample set on a question, from the scores computed beforehand.

    The scores are keyed by side as well as ``sample_id``: a sample id is unique within one
    store, and the two arms may be read from two stores (review round 2, B4).
    """
    scored = []
    for index in range(count):
        sample = by_index[index]
        if sample.record is None or sample.forecast_sha256 is None:
            raise ExperimentError(f"{what} has a forecast sample without its record")
        log_score, brier, probability = scores[(side, sample.sample_id)]
        scored.append(
            SampleScore(
                sample_index=index,
                sample_id=sample.sample_id,
                forecast_sha256=sample.forecast_sha256,
                log_score=log_score,
                brier=brier,
                probability_yes=probability,
                cost_microusd=sample.cost_microusd,
            )
        )
    return tuple(scored)


def read_replay(
    live: sqlite3.Connection,
    store_a: sqlite3.Connection,
    store_b: sqlite3.Connection,
    *,
    arm_a: str,
    arm_b: str,
    config: AppConfig,
) -> PairedInputs:
    """Both replay arms over the live ledger, verified and scored."""
    if arm_a == arm_b:
        raise ExperimentError("arm A and arm B are the same arm; a pair needs two")
    stored_a = _wrap(lambda: read_arm(store_a, arm_a), "arm A")
    stored_b = _wrap(lambda: read_arm(store_b, arm_b), "arm B")
    expected = settings_sha256(config)
    for name, stored in (("arm A", stored_a), ("arm B", stored_b)):
        if stored.settings_sha256 != expected:
            raise ExperimentError(
                f"{name} was generated under settings other than this configuration's; a numeric "
                "forecast's CDF depends on them, so the report is refused"
            )
    samples_a = _wrap(lambda: read_arm_samples(store_a, arm_a), "arm A's samples")
    samples_b = _wrap(lambda: read_arm_samples(store_b, arm_b), "arm B's samples")
    indexed_a = _index_samples(stored_a, samples_a, "arm A")
    indexed_b = _index_samples(stored_b, samples_b, "arm B")
    eligible = set(_wrap(lambda: population(live), "the population"))
    controls: dict[str, ForecastRecord] = {}

    def control(record_id: str) -> ForecastRecord:
        if record_id not in controls:
            controls[record_id] = _wrap(
                lambda: read_forecast_record(live, record_id),
                "a control record the experiment store names (was it written against this ledger?)",
            )
        return controls[record_id]

    # Verify everything the stores claim **before** any exclusion is decided, so an ordinary
    # reason (a missing sample, a question that left the population) can never mask a store
    # written against another ledger or a forecast bound to the wrong question (review round 1).
    # Every control either arm selected must be this ledger's record, sampled or not ...
    for record_id in sorted(set(stored_a.selection) | set(stored_b.selection)):
        control(record_id)
    # ... every sample's control hash must be the ledger's, and every stored forecast must be
    # about its control's question, whether or not its question is later compared.
    for name, samples in (("arm A", samples_a), ("arm B", samples_b)):
        for sample in samples:
            stored_control = control(sample.control_record_id)
            if record_sha256(stored_control) != sample.control_forecast_sha256:
                raise ExperimentError(
                    "an arm sample's control hash disagrees with the ledger's record; the store "
                    "was not written against this ledger"
                )
            if sample.record is not None:
                _require_same_question(sample.record, stored_control, f"a sample of {name}")

    calibration = config.numeric_calibration
    # Score every stored forecast on every eligible question, also before any exclusion is
    # decided: a sample that cannot be scored refuses the report even when another index of its
    # question is missing (review round 1, B1). A question outside the population has no
    # resolution to score against, and is excluded on that ground alone.
    resolutions: dict[str, StoredResolution] = {}
    scores: dict[tuple[Side, str], tuple[float, float | None, float | None]] = {}
    sides: tuple[tuple[Side, dict[str, dict[int, ArmSample]]], ...] = (
        ("a", indexed_a),
        ("b", indexed_b),
    )
    for record_id in sorted((set(stored_a.selection) | set(stored_b.selection)) & eligible):
        resolution = _wrap(lambda: latest_resolution(live, record_id), "a control's resolution")
        if resolution is None:
            raise ExperimentError("a population record has no resolution; the ledger moved")
        resolutions[record_id] = resolution
        for side, indexed in sides:
            for sample in indexed.get(record_id, {}).values():
                if sample.record is not None:
                    scores[(side, sample.sample_id)] = score_record(
                        sample.record, resolution, calibration
                    )
    pairs: list[QuestionPair] = []
    excluded: list[ExcludedQuestion] = []
    for record_id in sorted(set(stored_a.selection) | set(stored_b.selection)):
        reasons: list[tuple[ExclusionSide, Exclusion]] = []
        in_a = record_id in stored_a.selection
        in_b = record_id in stored_b.selection
        if not in_a:
            reasons.append(("a", "only_in_b"))
        if not in_b:
            reasons.append(("b", "only_in_a"))
        if record_id not in eligible:
            reasons.append(("both", "not_in_population"))
        if in_a:
            reasons += _side_reasons("a", stored_a, indexed_a.get(record_id))
        if in_b:
            reasons += _side_reasons("b", stored_b, indexed_b.get(record_id))
        if reasons:
            question_type = controls[record_id].question_type if record_id in controls else None
            excluded.append(ExcludedQuestion(record_id, question_type, tuple(reasons)))
            continue
        record = control(record_id)
        resolution = resolutions[record_id]
        pairs.append(
            QuestionPair(
                control_record_id=record_id,
                control_forecast_sha256=record_sha256(record),
                observation_sha256=resolution.observation_sha256,
                question_id=record.question_id,
                post_id=record.post_id,
                question_type=record.question_type,
                outcome_yes=_outcome_yes(record, resolution),
                a=_scored_samples(
                    indexed_a[record_id], stored_a.spec.samples, scores, "a", "arm A"
                ),
                b=_scored_samples(
                    indexed_b[record_id], stored_b.spec.samples, scores, "b", "arm B"
                ),
            )
        )
    return PairedInputs(
        source="replay",
        pairs=tuple(pairs),
        excluded=tuple(excluded),
        arm_a=_replay_summary("a", stored_a, samples_a),
        arm_b=_replay_summary("b", stored_b, samples_b),
        samples_sha256=(_samples_sha256(samples_a), _samples_sha256(samples_b)),
    )


# ── the shadow pair ──────────────────────────────────────────────────────────


def _shadow_attempts(live: sqlite3.Connection) -> dict[str, list[str]]:
    """Each control's shadow attempt outcomes, from the worker's checkpoint journal."""
    try:
        rows = live.execute(
            "SELECT data FROM tournament_events WHERE kind = ? ORDER BY seq",
            (SHADOW_CHECKPOINT_KIND,),
        ).fetchall()
    except sqlite3.Error:
        raise ExperimentError("the shadow checkpoints could not be read") from None
    attempts: dict[str, list[str]] = {}
    for (data,) in rows:
        try:
            event = json.loads(data)
        except (TypeError, ValueError, RecursionError):
            raise ExperimentError("a shadow checkpoint is not valid JSON") from None
        if not isinstance(event, dict) or type(event.get("control_record_id")) is not str:
            raise ExperimentError("a shadow checkpoint does not name its control record")
        if "error_type" in event:
            outcome = "attempt_failed"
        elif event.get("outcome") in ("written", "no_lens_evidence", "generation_failed"):
            outcome = str(event["outcome"])
        else:
            raise ExperimentError("a shadow checkpoint's outcome is not a known value")
        attempts.setdefault(event["control_record_id"], []).append(outcome)
    return attempts


_SHADOW_REASON: Final[Mapping[str, Exclusion]] = {
    "no_lens_evidence": "shadow_no_lens_evidence",
    "generation_failed": "shadow_generation_failed",
    "attempt_failed": "shadow_attempt_failed",
}


def _counted(counts: Mapping[str, int], key: str) -> list[dict[str, Any]]:
    return [{key: name, "documents": count} for name, count in sorted(counts.items())]


def _lens_block(lenses: Sequence[Any]) -> dict[str, Any]:
    origins: dict[str, int] = {}
    overlap: dict[str, int] = {}
    for lens in lenses:
        for name, count in lens.origins.items():
            origins[name] = origins.get(name, 0) + count
        for name, count in lens.overlap.items():
            overlap[name] = overlap.get(name, 0) + count
    gained = [lens.local_independent_reports for lens in lenses]
    return {
        "counts_what": (
            "documents the local-source lens collected for the paired questions, before the "
            "shadow's freshness filter; not the subset the shadow's model was shown"
        ),
        "paired_questions": len(lenses),
        "lens_documents": sum(lens.lens_documents for lens in lenses),
        "origins": _counted(origins, "origin"),
        "overlap": _counted(overlap, "overlap_class"),
        "reports": sum(lens.reports for lens in lenses),
        "independent_reports": sum(lens.independent_reports for lens in lenses),
        "local_independent_reports": sum(gained),
        "questions_gaining_a_local_report": sum(1 for count in gained if count > 0),
        "lens_cost_usd_floor": round(math.fsum(sorted(lens.cost_usd for lens in lenses)), 6),
        "lens_cost_unknown_calls": sum(lens.cost_unknown_calls for lens in lenses),
    }


def _single(
    sample_id: str,
    record: ForecastRecord,
    scored: tuple[float, float | None, float | None],
    cost_microusd: int | None,
) -> tuple[SampleScore, ...]:
    log_score, brier, probability = scored
    return (
        SampleScore(
            sample_index=0,
            sample_id=sample_id,
            forecast_sha256=record_sha256(record),
            log_score=log_score,
            brier=brier,
            probability_yes=probability,
            cost_microusd=cost_microusd,
        ),
    )


def read_shadow(live: sqlite3.Connection, *, config: AppConfig) -> PairedInputs:
    """Every live control with a shadow attempt, against its shadow forecast."""
    shadows = _wrap(lambda: read_shadow_forecasts(live), "the shadow forecasts")
    attempts = _shadow_attempts(live)
    by_control: dict[str, list[StoredShadowForecast]] = {}
    for shadow in shadows:
        by_control.setdefault(shadow.control_record_id, []).append(shadow)
    eligible = set(_wrap(lambda: population(live), "the population"))
    calibration = config.numeric_calibration
    pairs: list[QuestionPair] = []
    excluded: list[ExcludedQuestion] = []
    lenses = []
    # The arm totals cover every stored row, counted before any question is filtered out (review
    # round 1: an annulled question must not make its stored shadow, or its control, vanish from
    # the arm's cost). The paired subtotals come from the included pairs' own samples.
    control_costs: dict[str, int | None] = {}
    shadow_costs = {shadow.shadow_forecast_id: _microusd(shadow.cost_usd) for shadow in shadows}
    prompts_a: set[str] = set()
    models_a: set[str] = set()
    models_b = {shadow.record.model_settings.name for shadow in shadows}
    controls: list[ForecastRecord] = []
    for record_id in sorted(set(by_control) | set(attempts)):
        rows = by_control.get(record_id, [])
        record = _wrap(lambda: read_forecast_record(live, record_id), "a shadow's control record")
        controls.append(record)
        for shadow in rows:
            _require_same_question(shadow.record, record, "a shadow forecast")
        facts = _wrap(lambda: read_facts(live, record_id), "a control's cost")
        control_costs[record_id] = _microusd(facts.model_cost_usd)
        prompts_a.add(record.model_settings.prompt_sha256)
        models_a.add(record.model_settings.name)
        # As on the replay path: on an eligible question, every stored forecast is scored before
        # any exclusion is decided, so a duplicate cannot hide an unscorable shadow (round 1, B1).
        resolution = None
        scored: dict[str, tuple[float, float | None, float | None]] = {}
        if record_id in eligible:
            resolution = _wrap(lambda: latest_resolution(live, record_id), "a control's resolution")
            if resolution is None:
                raise ExperimentError("a population record has no resolution; the ledger moved")
            scored[record_id] = score_record(record, resolution, calibration)
            for row in rows:
                scored[row.shadow_forecast_id] = score_record(row.record, resolution, calibration)
        reasons: list[tuple[ExclusionSide, Exclusion]] = []
        if record_id not in eligible:
            reasons.append(("both", "not_in_population"))
        if len(rows) > 1:
            reasons.append(("b", "shadow_duplicate"))
        if not rows:
            failed = [outcome for outcome in attempts.get(record_id, []) if outcome != "written"]
            reasons += [("b", _SHADOW_REASON[outcome]) for outcome in sorted(set(failed))]
            if not failed:
                raise ExperimentError("a checkpoint says a shadow was written, and none is stored")
        if reasons:
            excluded.append(ExcludedQuestion(record_id, record.question_type, tuple(reasons)))
            continue
        (shadow,) = rows
        if resolution is None:
            raise ExperimentError("a paired shadow question has no resolution")
        lens = _wrap(
            lambda: summarize_checkpoint(live, shadow.local_lens_checkpoint_id),
            "the shadow's lens checkpoint",
        )
        if lens.question_id != record.question_id:
            raise ExperimentError("a shadow's lens checkpoint is about another question")
        lenses.append(lens)
        a = _single(record_id, record, scored[record_id], control_costs[record_id])
        b = _single(
            shadow.shadow_forecast_id,
            shadow.record,
            scored[shadow.shadow_forecast_id],
            shadow_costs[shadow.shadow_forecast_id],
        )
        pairs.append(
            QuestionPair(
                control_record_id=record_id,
                control_forecast_sha256=record_sha256(record),
                observation_sha256=resolution.observation_sha256,
                question_id=record.question_id,
                post_id=record.post_id,
                question_type=record.question_type,
                outcome_yes=_outcome_yes(record, resolution),
                a=a,
                b=b,
            )
        )
    prompts_b = {shadow.prompt_sha256 for shadow in shadows}

    def summary(
        side: Side, label: str, arm_id: str, costs: Sequence[int | None], prompts: set[str]
    ) -> ArmSummary:
        known = [cost for cost in costs if cost is not None]
        return ArmSummary(
            side=side,
            label=label,
            arm_id=arm_id,
            source="live_ledger",
            samples_per_question=1,
            prompt_sha256=next(iter(prompts)) if len(prompts) == 1 else None,
            settings_sha256=None,
            reported_models=tuple(sorted(models_a if side == "a" else models_b)),
            all_samples=len(costs),
            all_cost_microusd=sum(known),
            all_cost_unknown=len(costs) - len(known),
            held_microusd=0,
        )

    return PairedInputs(
        source="shadow",
        pairs=tuple(pairs),
        excluded=tuple(excluded),
        arm_a=summary(
            "a", "live control", "forecast_records", list(control_costs.values()), prompts_a
        ),
        arm_b=summary(
            "b", "shadow lens arm", "shadow_forecasts", list(shadow_costs.values()), prompts_b
        ),
        samples_sha256=(
            _digest([[record.record_id, record_sha256(record)] for record in controls]),
            _digest([[shadow.shadow_forecast_id, shadow.record_sha256] for shadow in shadows]),
        ),
        lens=_lens_block(lenses),
    )


# ── rendering and writing ────────────────────────────────────────────────────


def render_pairs(inputs: PairedInputs) -> bytes:
    """``pairs.jsonl``: one canonical row per control question in either arm, by record id."""
    rows = [pair_row(pair) for pair in inputs.pairs] + [
        excluded_row(question) for question in inputs.excluded
    ]
    rows.sort(key=lambda row: str(row["control_record_id"]))
    return "".join(f"{canonical_json(row)}\n" for row in rows).encode("ascii")


def render(inputs: PairedInputs) -> tuple[bytes, bytes, bytes, dict[str, Any]]:
    """The three files' bytes and the summary. No timestamp and no path appears in any."""
    pairs = render_pairs(inputs)
    pairs_sha256 = hashlib.sha256(pairs).hexdigest()
    summary = build_paired_report(
        inputs.pairs,
        inputs.excluded,
        arm_a=inputs.arm_a,
        arm_b=inputs.arm_b,
        source=inputs.source,
        ledger_schema_version=LEDGER_SCHEMA_VERSION,
        pairs_sha256=pairs_sha256,
        lens=inputs.lens,
    )
    paired = f"{canonical_json(summary)}\n".encode("ascii")
    manifest = {
        "paired_report_schema_version": PAIRED_REPORT_SCHEMA_VERSION,
        "ledger_schema_version": LEDGER_SCHEMA_VERSION,
        "experiment_store_schema_version": (
            EXPERIMENT_STORE_SCHEMA_VERSION if inputs.source == "replay" else None
        ),
        "source": inputs.source,
        "arms": [
            {
                "side": "a",
                "arm_id": inputs.arm_a.arm_id,
                "samples_sha256": inputs.samples_sha256[0],
            },
            {
                "side": "b",
                "arm_id": inputs.arm_b.arm_id,
                "samples_sha256": inputs.samples_sha256[1],
            },
        ],
        "files": [
            {
                "name": PAIRS_FILENAME,
                "rows": len(inputs.pairs) + len(inputs.excluded),
                "sha256": pairs_sha256,
            },
            {"name": PAIRED_FILENAME, "rows": 1, "sha256": hashlib.sha256(paired).hexdigest()},
        ],
    }
    return pairs, paired, f"{canonical_json(manifest)}\n".encode("ascii"), summary


def _write(destination: Path, inputs: PairedInputs) -> PairedResult:
    pairs, paired, manifest, summary = render(inputs)
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise ExperimentError(f"cannot create the report directory {destination}") from None
    write_new_file(destination / PAIRS_FILENAME, pairs, what=_WHAT, error=ExperimentError)
    write_new_file(destination / PAIRED_FILENAME, paired, what=_WHAT, error=ExperimentError)
    write_new_file(
        destination / PAIRED_MANIFEST_FILENAME, manifest, what=_WHAT, error=ExperimentError
    )
    overall = summary["overall"]
    return PairedResult(
        destination=destination,
        source=inputs.source,
        paired_questions=summary["population"]["paired_questions"],
        paired_posts=summary["population"]["paired_posts"],
        excluded_questions=summary["population"]["excluded_questions"],
        exclusions=tuple(
            (row["side"], row["reason"], row["questions"])
            for row in summary["population"]["exclusions"]
        ),
        verdict=summary["verdict"]["code"],
        mean_difference_points=None if overall is None else overall["mean_difference_points"],
        interval_points=(
            None
            if overall is None
            else (overall["interval_points"]["lower"], overall["interval_points"]["upper"])
        ),
    )


def _open_ledger(path: Path) -> sqlite3.Connection:
    try:
        return connect_readonly(path)
    except LedgerError as exc:
        raise ExperimentError(str(exc)) from None


def write_replay_report(
    ledger_path: Path,
    destination: Path,
    *,
    config: AppConfig,
    store_a: Path,
    store_b: Path | None,
    arm_a: str,
    arm_b: str,
) -> PairedResult:
    """Read two replay arms and write the report into ``destination``; never overwrites."""
    live = _open_ledger(ledger_path)
    try:
        first = open_store_readonly(store_a)
        try:
            second = first if store_b is None else open_store_readonly(store_b)
            try:
                with _snapshot(live, "the ledger"), _snapshot(first, "experiment store A"):
                    if second is first:
                        inputs = read_replay(
                            live, first, second, arm_a=arm_a, arm_b=arm_b, config=config
                        )
                    else:
                        with _snapshot(second, "experiment store B"):
                            inputs = read_replay(
                                live, first, second, arm_a=arm_a, arm_b=arm_b, config=config
                            )
            finally:
                if second is not first:
                    second.close()
        finally:
            first.close()
    finally:
        live.close()
    return _write(destination, inputs)


def write_shadow_report(ledger_path: Path, destination: Path, *, config: AppConfig) -> PairedResult:
    """Read the shadow pair from the ledger and write the report; never overwrites."""
    live = _open_ledger(ledger_path)
    try:
        with _snapshot(live, "the ledger"):
            inputs = read_shadow(live, config=config)
    finally:
        live.close()
    return _write(destination, inputs)
