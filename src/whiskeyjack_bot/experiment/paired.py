"""The paired arm report's statistics: two arms, the same resolved questions (M5-805, D62, D65).

For two of this account's forecasts on one question, with every other forecaster fixed, the
difference in Metaculus spot peer score is ``k`` times the difference in local log score, ``k``
being 100 for binary and multiple choice and 50 for numeric and discrete (D62; the identity is
proved in ``docs/M4-NOTES.md`` "the paired identity"). So a paired comparison measures
tournament points directly, and this module reports it in those points.

**Pure.** Nothing here reads a file, opens a database or scores a forecast: the reader
(:mod:`whiskeyjack_bot.experiment.paired_read`) hands over already-scored samples, and this module
turns them into the report. Every refusal is an :class:`ExperimentError` naming a rule, never a
value.

**What is computed, and how** (SOURCE-ALPHA "Analysis", pre-registered):

- *The difference per question* is B minus A: the mean of B's sample log scores minus the mean of
  A's, times ``k``. A is the control.
- *The estimate* is the mean over questions.
- *The interval* is a percentile bootstrap that resamples **posts** -- a group's subquestions are
  not independent -- 10,000 times. Each resample's statistic is a ratio estimator: the sum of the
  drawn posts' summed differences over the number of questions drawn. Each question-type table
  resamples its own posts, so a sparse type is never divided by zero.
- *The sign test* is exact and two-sided, at the post level (the sign of each post's summed
  difference); the question-level test is reported beside it and labelled as ignoring
  clustering. Exact ties are dropped and counted.

**Deterministic, and antisymmetric.** Randomness is a hash, not a generator (M5-806's rule): draw
``j`` of resample ``r`` is read from ``shake_256(seed, table, r)``, so the same inputs give the
same bytes on any machine and Python version. Every sum is ``math.fsum`` (exact, so independent of
order), every mean is a single division clamped into the range of what it averages, and the
interval uses symmetric order statistics without interpolation. Together these make swapping A and
B negate the estimate and the interval *exactly*, which a property test asserts.

**What is claimed.** An improvement is claimed only when the interval excludes zero **and** the
table has at least ``SMALL_SAMPLE_THRESHOLD`` posts; otherwise the verdict is "no difference
claimed". With one post, or a constant difference, the interval collapses to a point, and a point
"excludes zero" without meaning anything.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Final, Literal, get_args

from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.report import SMALL_SAMPLE_THRESHOLD, ReportError, calibration_cells

PAIRED_REPORT_SCHEMA_VERSION: Final = 1

# The bootstrap's fixed seed, recorded in every report. A constant rather than one derived from
# the arm hashes, so a reader can rerun any report's interval from the output alone, and so the
# seed cannot depend on which arm is called A.
BOOTSTRAP_SEED: Final = "M5-805/1"
BOOTSTRAP_RESAMPLES: Final = 10_000
INTERVAL_LEVEL: Final = 0.95

# What one nat of local log score is worth in spot peer points. Restated from scoring.py's
# `peer_points_per_nat` so this module stays pure; a unit test holds the two equal.
POINTS_PER_NAT: Final[Mapping[str, float]] = {
    "binary": 100.0,
    "multiple_choice": 100.0,
    "numeric": 50.0,
    "discrete": 50.0,
}
QUESTION_TYPES: Final[tuple[str, ...]] = ("binary", "multiple_choice", "numeric", "discrete")
BRIER_QUESTION_TYPES: Final[tuple[str, ...]] = ("binary", "multiple_choice")

PairSource = Literal["replay", "shadow"]
Side = Literal["a", "b"]
# Which side an exclusion is about: one arm, or the question itself (``both``).
ExclusionSide = Literal["a", "b", "both"]
Exclusion = Literal[
    "not_in_population",
    "only_in_a",
    "only_in_b",
    "sample_missing",
    "generation_failed",
    "outcome_unknown",
    "shadow_duplicate",
    "shadow_no_lens_evidence",
    "shadow_generation_failed",
    "shadow_attempt_failed",
]
EXCLUSIONS: Final[tuple[Exclusion, ...]] = get_args(Exclusion)
Verdict = Literal["b_scores_higher", "b_scores_lower", "no_difference_claimed"]

_SHA256_HEX: Final = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class SampleScore:
    """One scored forecast of one arm on one question.

    ``sample_id`` and ``forecast_sha256`` cite the stored row the score was computed from.
    ``log_score`` is the natural log of the probability (or mass) put on the outcome; ``brier`` is
    set for binary and multiple choice; ``probability_yes`` for binary, for calibration.
    """

    sample_index: int
    sample_id: str
    forecast_sha256: str
    log_score: float
    brier: float | None
    probability_yes: float | None
    cost_microusd: int | None


@dataclass(frozen=True)
class QuestionPair:
    """Both arms' complete sample sets on one control question."""

    control_record_id: str
    control_forecast_sha256: str
    observation_sha256: str
    question_id: int
    post_id: int
    question_type: str
    outcome_yes: int | None
    a: tuple[SampleScore, ...]
    b: tuple[SampleScore, ...]


@dataclass(frozen=True)
class ExcludedQuestion:
    """A control question in either arm that did not enter the comparison, and every reason."""

    control_record_id: str
    question_type: str | None
    reasons: tuple[tuple[ExclusionSide, Exclusion], ...]


@dataclass(frozen=True)
class ArmSummary:
    """What the report says about one arm beyond its scores."""

    side: Side
    label: str
    arm_id: str
    source: str
    samples_per_question: int
    prompt_sha256: str | None
    settings_sha256: str | None
    reported_models: tuple[str, ...]
    all_samples: int
    all_cost_microusd: int
    all_cost_unknown: int
    held_microusd: int


# ── checks ───────────────────────────────────────────────────────────────────


def _finite(value: object, what: str) -> float:
    if type(value) is not float or not math.isfinite(value):
        raise ExperimentError(f"{what} is not a finite number")
    return value + 0.0


def _require_sha256(value: object, what: str) -> None:
    if type(value) is not str or len(value) != 64 or not set(value) <= _SHA256_HEX:
        raise ExperimentError(f"{what} is not a sha256")


def _check_sample(sample: object) -> SampleScore:
    if not isinstance(sample, SampleScore):
        raise ExperimentError("a paired sample is not a SampleScore")
    if type(sample.sample_index) is not int or sample.sample_index < 0:
        raise ExperimentError("a paired sample index is not a non-negative integer")
    if type(sample.sample_id) is not str or not sample.sample_id:
        raise ExperimentError("a paired sample has no id")
    _require_sha256(sample.forecast_sha256, "a paired sample's forecast hash")
    _finite(sample.log_score, "a paired sample's log score")
    if sample.log_score > 0.0:
        raise ExperimentError("a log score above zero is not a log of a probability")
    if sample.brier is not None:
        _finite(sample.brier, "a paired sample's Brier score")
    if sample.probability_yes is not None:
        probability = _finite(sample.probability_yes, "a paired sample's probability")
        if not 0.0 <= probability <= 1.0:
            raise ExperimentError("a paired sample's probability is outside [0, 1]")
    if sample.cost_microusd is not None and (
        type(sample.cost_microusd) is not int or sample.cost_microusd < 0
    ):
        raise ExperimentError("a paired sample's cost is not a non-negative integer")
    return sample


def _check_side(samples: object, what: str) -> tuple[SampleScore, ...]:
    if type(samples) is not tuple or not samples:
        raise ExperimentError(f"{what} has no samples")
    checked = tuple(_check_sample(sample) for sample in samples)
    if [sample.sample_index for sample in checked] != list(range(len(checked))):
        raise ExperimentError(f"{what} is not one complete set of sample indices in order")
    return checked


def check_pair(pair: object) -> QuestionPair:
    """``pair`` if it is well formed; refuses as :class:`ExperimentError`, values withheld."""
    if not isinstance(pair, QuestionPair):
        raise ExperimentError("a paired question is not a QuestionPair")
    if type(pair.control_record_id) is not str or not pair.control_record_id:
        raise ExperimentError("a paired question has no control record id")
    _require_sha256(pair.control_forecast_sha256, "a paired question's control hash")
    _require_sha256(pair.observation_sha256, "a paired question's observation hash")
    for name in ("question_id", "post_id"):
        value = getattr(pair, name)
        if type(value) is not int or value < 1:
            raise ExperimentError(f"a paired question's {name} is not a positive integer")
    if type(pair.question_type) is not str or pair.question_type not in POINTS_PER_NAT:
        raise ExperimentError("a paired question's type is not one this report scores")
    if pair.outcome_yes is not None and (
        type(pair.outcome_yes) is not int or pair.outcome_yes not in (0, 1)
    ):
        raise ExperimentError("a paired binary outcome is neither yes nor no")
    if (pair.question_type == "binary") != (pair.outcome_yes is not None):
        raise ExperimentError("a binary outcome is carried exactly when the question is binary")
    for side in (_check_side(pair.a, "arm A"), _check_side(pair.b, "arm B")):
        brier = pair.question_type in BRIER_QUESTION_TYPES
        if any((sample.brier is not None) != brier for sample in side):
            raise ExperimentError("a Brier score is carried exactly for binary and multiple choice")
        binary = pair.question_type == "binary"
        if any((sample.probability_yes is not None) != binary for sample in side):
            raise ExperimentError("a probability is carried exactly for binary questions")
    return pair


# ── arithmetic ───────────────────────────────────────────────────────────────


def _mean(values: Sequence[float]) -> float:
    """The mean of finite values: one correctly rounded sum, one division, clamped.

    The clamp keeps a mean of equal values equal to them (three 0.1s sum to 0.30000000000000004,
    and a third of that is one ulp above 0.1), and it is symmetric under negation.
    """
    if not values:
        raise ExperimentError("a mean of no values")
    try:
        mean = math.fsum(values) / len(values)
    except (OverflowError, ValueError):
        raise ExperimentError("a mean is not representable as a finite number") from None
    if not math.isfinite(mean):
        raise ExperimentError("a mean is not representable as a finite number")
    return min(max(mean, min(values)), max(values))


def difference(pair: QuestionPair) -> float:
    """B minus A for one question, in spot peer points."""
    pair = check_pair(pair)
    return POINTS_PER_NAT[pair.question_type] * (
        _mean([sample.log_score for sample in pair.b])
        - _mean([sample.log_score for sample in pair.a])
    )


def _draws(table: str, resample: int, count: int, seed: str) -> list[int]:
    """``count`` indices in ``range(count)`` for one resample, read from a hash."""
    try:
        key = f"{seed}\x1f{table}\x1f{resample}".encode("utf-8")
    except UnicodeEncodeError:
        # A lone surrogate: not text that has one encoding. The value is not named.
        raise ExperimentError("the bootstrap seed and table must be encodable text") from None
    stream = hashlib.shake_256(key).digest(8 * count)
    return [(int.from_bytes(stream[8 * j : 8 * j + 8], "big") * count) >> 64 for j in range(count)]


def _tail(resamples: int) -> int:
    """How many resamples lie beyond each end of the interval."""
    tail = Fraction(resamples) * Fraction(1 - Fraction(str(INTERVAL_LEVEL))) / 2
    if tail.denominator != 1 or tail < 1:
        raise ExperimentError("the resample count must split evenly into the interval's tails")
    return int(tail)


def cluster_bootstrap(
    clusters: Sequence[tuple[float, int]],
    *,
    table: str,
    seed: str = BOOTSTRAP_SEED,
    resamples: int = BOOTSTRAP_RESAMPLES,
    bounds: tuple[float, float],
) -> tuple[float, float]:
    """The percentile interval of the ratio estimator over resampled clusters.

    ``clusters`` is one ``(sum of differences, number of questions)`` per post, in post order.
    ``bounds`` is the smallest and largest per-question difference, which every resample
    statistic is clamped into: the exact statistic is a weighted mean of those differences, so
    the clamp only absorbs the final division's rounding.
    """
    if type(resamples) is not int or resamples < 1:
        raise ExperimentError("the resample count must be a positive integer")
    if type(seed) is not str or type(table) is not str:
        raise ExperimentError("the bootstrap seed and table must be text")
    if (
        type(bounds) is not tuple
        or len(bounds) != 2
        or any(type(value) is not float or not math.isfinite(value) for value in bounds)
        or bounds[0] > bounds[1]
    ):
        raise ExperimentError("the bootstrap bounds must be two ordered finite numbers")
    for cluster in clusters:
        if (
            type(cluster) is not tuple
            or len(cluster) != 2
            or type(cluster[0]) is not float
            or not math.isfinite(cluster[0])
            or type(cluster[1]) is not int
            or cluster[1] < 1
        ):
            raise ExperimentError("a bootstrap cluster is not a finite sum and a positive count")
    tail = _tail(resamples)
    count = len(clusters)
    if count == 0:
        raise ExperimentError("a bootstrap over no posts")
    low, high = bounds
    sums = [total for total, _ in clusters]
    sizes = [size for _, size in clusters]
    statistics: list[float] = []
    for resample in range(resamples):
        drawn = _draws(table, resample, count, seed)
        try:
            value = math.fsum(sums[index] for index in drawn) / sum(sizes[index] for index in drawn)
        except (OverflowError, ValueError):
            raise ExperimentError("a bootstrap statistic is not a finite number") from None
        statistics.append(min(max(value, low), high))
    statistics.sort()
    return statistics[tail - 1], statistics[resamples - tail]


def _binomial_two_sided(positive: int, negative: int) -> float:
    """The exact two-sided sign-test p-value for ``positive`` against ``negative``."""
    n = positive + negative
    if n == 0:
        return 1.0
    smaller = min(positive, negative)
    tail = Fraction(sum(math.comb(n, i) for i in range(smaller + 1)), 2**n)
    return float(min(Fraction(1), 2 * tail))


def sign_test(values: Sequence[float]) -> dict[str, Any]:
    """Counts of positive, negative and exactly-zero values, and the exact two-sided p-value."""
    if any(type(value) is not float or math.isnan(value) for value in values):
        raise ExperimentError("a sign test is over numbers")
    positive = sum(1 for value in values if value > 0.0)
    negative = sum(1 for value in values if value < 0.0)
    return {
        "positive": positive,
        "negative": negative,
        "ties_dropped": len(values) - positive - negative,
        "p_value_two_sided": _binomial_two_sided(positive, negative),
    }


def _verdict(lower: float, upper: float, posts: int) -> Verdict:
    if posts >= SMALL_SAMPLE_THRESHOLD and lower > 0.0:
        return "b_scores_higher"
    if posts >= SMALL_SAMPLE_THRESHOLD and upper < 0.0:
        return "b_scores_lower"
    return "no_difference_claimed"


_VERDICT_TEXT: Final[Mapping[Verdict, str]] = {
    "b_scores_higher": "arm B scores higher than arm A: the interval excludes zero",
    "b_scores_lower": "arm B scores lower than arm A: the interval excludes zero",
    "no_difference_claimed": (
        "no difference is claimed: the interval includes zero, or there are fewer than "
        f"{SMALL_SAMPLE_THRESHOLD} posts"
    ),
}


def _posts(pairs: Sequence[QuestionPair]) -> list[tuple[int, list[float]]]:
    grouped: dict[int, list[float]] = {}
    for pair in pairs:
        grouped.setdefault(pair.post_id, []).append(difference(pair))
    return sorted(grouped.items())


def comparison_table(
    pairs: Sequence[QuestionPair],
    *,
    table: str,
    seed: str = BOOTSTRAP_SEED,
    resamples: int = BOOTSTRAP_RESAMPLES,
) -> dict[str, Any]:
    """One table: n, the estimate, its interval, both arms' mean log scores, the verdict."""
    if not pairs:
        raise ExperimentError("a comparison table needs at least one paired question")
    pairs = [check_pair(pair) for pair in pairs]
    differences = [difference(pair) for pair in pairs]
    posts = _posts(pairs)
    clusters = [(math.fsum(values), len(values)) for _, values in posts]
    bounds = (min(differences), max(differences))
    lower, upper = cluster_bootstrap(
        clusters, table=table, seed=seed, resamples=resamples, bounds=bounds
    )
    verdict = _verdict(lower, upper, len(posts))
    return {
        "n_questions": len(pairs),
        "n_posts": len(posts),
        "small_sample": len(posts) < SMALL_SAMPLE_THRESHOLD,
        "mean_difference_points": _mean(differences),
        "interval_points": {"lower": lower, "upper": upper},
        "interval_excludes_zero": lower > 0.0 or upper < 0.0,
        "mean_log_score_a": _mean([_mean([s.log_score for s in pair.a]) for pair in pairs]),
        "mean_log_score_b": _mean([_mean([s.log_score for s in pair.b]) for pair in pairs]),
        "verdict": verdict,
    }


def _brier_block(pairs: Sequence[QuestionPair]) -> dict[str, Any] | None:
    chosen = [pair for pair in pairs if pair.question_type in BRIER_QUESTION_TYPES]
    if not chosen:
        return None
    differences = []
    for pair in chosen:
        b = _mean([sample.brier for sample in pair.b if sample.brier is not None])
        a = _mean([sample.brier for sample in pair.a if sample.brier is not None])
        differences.append(b - a)
    return {
        "question_types": list(BRIER_QUESTION_TYPES),
        "n_questions": len(chosen),
        "mean_difference": _mean(differences),
        "difference": "b minus a",
        "lower_is_better": True,
    }


def _noise_floor(pairs: Sequence[QuestionPair], side: Side) -> dict[str, Any] | None:
    """The within-question spread of one arm's samples, in peer points, by question type."""

    def spread(members: Sequence[QuestionPair]) -> float | None:
        variances = []
        for pair in members:
            samples = pair.a if side == "a" else pair.b
            if len(samples) < 2:
                return None
            points = [POINTS_PER_NAT[pair.question_type] * s.log_score for s in samples]
            mean = _mean(points)
            variances.append(
                math.fsum((point - mean) * (point - mean) for point in points) / (len(points) - 1)
            )
        return math.sqrt(_mean(variances)) if variances else None

    overall = spread(pairs)
    if overall is None:
        return None
    by_type = []
    for question_type in QUESTION_TYPES:
        members = [pair for pair in pairs if pair.question_type == question_type]
        if members:
            by_type.append(
                {
                    "question_type": question_type,
                    "n_questions": len(members),
                    "sd_points": spread(members),
                }
            )
    return {"side": side, "sd_points": overall, "by_question_type": by_type}


def _calibration(pairs: Sequence[QuestionPair], side: Side) -> dict[str, Any]:
    points: list[tuple[float, int]] = []
    questions = 0
    for pair in pairs:
        if pair.question_type != "binary" or pair.outcome_yes is None:
            continue
        questions += 1
        for sample in pair.a if side == "a" else pair.b:
            if sample.probability_yes is not None:
                points.append((sample.probability_yes, pair.outcome_yes))
    try:
        cells = calibration_cells(points)
    except ReportError as exc:
        raise ExperimentError(f"calibration cannot be computed: {exc}") from None
    return {"side": side, "n_questions": questions, "n_samples": cells["n"], **cells}


def _cost(pairs: Sequence[QuestionPair], arm: ArmSummary) -> dict[str, Any]:
    paired = [sample for pair in pairs for sample in (pair.a if arm.side == "a" else pair.b)]
    known = [sample.cost_microusd for sample in paired if sample.cost_microusd is not None]
    return {
        "side": arm.side,
        "all_samples": arm.all_samples,
        "all_cost_microusd": arm.all_cost_microusd,
        "all_cost_unknown_samples": arm.all_cost_unknown,
        "held_microusd": arm.held_microusd,
        "paired_samples": len(paired),
        "paired_cost_microusd": sum(known),
        "paired_cost_unknown_samples": len(paired) - len(known),
    }


def _arm(arm: ArmSummary) -> dict[str, Any]:
    return {
        "side": arm.side,
        "label": arm.label,
        "arm_id": arm.arm_id,
        "source": arm.source,
        "samples_per_question": arm.samples_per_question,
        "prompt_sha256": arm.prompt_sha256,
        "settings_sha256": arm.settings_sha256,
        "reported_models": sorted(arm.reported_models),
    }


def _warnings(a: ArmSummary, b: ArmSummary) -> list[dict[str, str]]:
    warnings = []
    if a.prompt_sha256 != b.prompt_sha256:
        warnings.append(
            {
                "code": "prompts_differ",
                "text": "the two arms were generated under different prompts",
            }
        )
    if a.settings_sha256 != b.settings_sha256:
        warnings.append(
            {
                "code": "settings_differ",
                "text": "the two arms were generated under different generation settings",
            }
        )
    if sorted(a.reported_models) != sorted(b.reported_models):
        warnings.append(
            {
                "code": "reported_models_differ",
                "text": "the provider reported different model snapshots for the two arms",
            }
        )
    return warnings


def exclusion_counts(excluded: Sequence[ExcludedQuestion]) -> list[dict[str, Any]]:
    """One ``{side, reason, questions}`` row per (side, reason) that occurs, in a fixed order."""
    for question in excluded:
        # The same validation `excluded_row` applies (review round 1, B3): an unknown reason
        # indexed `order` below and escaped as a KeyError naming it.
        excluded_row(question)
    counts: dict[tuple[str, str], int] = {}
    for question in excluded:
        for side, reason in sorted(set(question.reasons)):
            counts[(side, reason)] = counts.get((side, reason), 0) + 1
    order: dict[str, int] = {reason: index for index, reason in enumerate(EXCLUSIONS)}
    return [
        {"side": side, "reason": reason, "questions": count}
        for (side, reason), count in sorted(counts.items(), key=lambda k: (k[0][0], order[k[0][1]]))
    ]


def build_paired_report(
    pairs: Sequence[QuestionPair],
    excluded: Sequence[ExcludedQuestion],
    *,
    arm_a: ArmSummary,
    arm_b: ArmSummary,
    source: PairSource,
    ledger_schema_version: int,
    pairs_sha256: str,
    seed: str = BOOTSTRAP_SEED,
    resamples: int = BOOTSTRAP_RESAMPLES,
    lens: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The summary (``paired.json``) for checked pairs; order of ``pairs`` does not matter.

    ``lens`` is the shadow pair's AC6 block and is carried only for that source.
    """
    if source not in get_args(PairSource):
        raise ExperimentError("the pair source is not one this report knows")
    if (lens is not None) != (source == "shadow"):
        raise ExperimentError("a lens block is carried exactly for the shadow pair")
    for question in excluded:
        excluded_row(question)
    if not isinstance(arm_a, ArmSummary) or not isinstance(arm_b, ArmSummary):
        raise ExperimentError("the arms are not described by ArmSummary")
    if arm_a.side != "a" or arm_b.side != "b":
        raise ExperimentError("the arm summaries are not on sides a and b")
    for arm in (arm_a, arm_b):
        if type(arm.samples_per_question) is not int or arm.samples_per_question < 1:
            raise ExperimentError("an arm's samples per question is not a positive integer")
    if type(ledger_schema_version) is not int:
        raise ExperimentError("the ledger schema version is not an integer")
    if lens is not None and not isinstance(lens, Mapping):
        raise ExperimentError("the lens block is not a mapping")
    _require_sha256(pairs_sha256, "the pairs file digest")
    checked = sorted((check_pair(pair) for pair in pairs), key=lambda p: p.control_record_id)
    if len({pair.control_record_id for pair in checked}) != len(checked):
        raise ExperimentError("a control question appears in more than one pair")
    for pair in checked:
        if len(pair.a) != arm_a.samples_per_question or len(pair.b) != arm_b.samples_per_question:
            raise ExperimentError("a paired question's sample set is not the arm's full set")
    summary: dict[str, Any] = {
        "paired_report_schema_version": PAIRED_REPORT_SCHEMA_VERSION,
        "ledger_schema_version": ledger_schema_version,
        "source": source,
        "d62_comparison": source == "replay",
        "confounds": [] if source == "replay" else ["control_not_rerun", "prompt", "evidence"],
        "arms": [_arm(arm_a), _arm(arm_b)],
        "method": {
            "metric": "local log score",
            "unit": "spot peer points",
            "difference": "b minus a",
            "points_per_nat": [
                {"question_type": kind, "points": POINTS_PER_NAT[kind]} for kind in QUESTION_TYPES
            ],
            "complete_sample_sets_only": True,
            "bootstrap": {
                "cluster": "post_id",
                "resamples": resamples,
                "seed": seed,
                "level": INTERVAL_LEVEL,
                "statistic": "sum of drawn posts' differences over questions drawn",
                "randomness": "shake_256 over seed, table and resample index",
            },
            "small_sample_threshold": SMALL_SAMPLE_THRESHOLD,
        },
        "population": {
            "paired_questions": len(checked),
            "paired_posts": len({pair.post_id for pair in checked}),
            "excluded_questions": len(excluded),
            "exclusions": exclusion_counts(excluded),
        },
        "pairs_sha256": pairs_sha256,
        "warnings": _warnings(arm_a, arm_b),
    }
    if lens is not None:
        summary["lens"] = dict(lens)
    if not checked:
        summary.update(
            {
                "overall": None,
                "by_question_type": [],
                "sign_test": None,
                "brier": None,
                "noise_floor": [],
                "calibration": [],
                "cost": [_cost(checked, arm_a), _cost(checked, arm_b)],
                "verdict": {
                    "code": "no_difference_claimed",
                    "text": "no question has a complete sample set in both arms",
                },
            }
        )
        return summary
    overall = comparison_table(checked, table="all", seed=seed, resamples=resamples)
    by_type = []
    for question_type in QUESTION_TYPES:
        members = [pair for pair in checked if pair.question_type == question_type]
        if members:
            by_type.append(
                {
                    "question_type": question_type,
                    **comparison_table(
                        members, table=question_type, seed=seed, resamples=resamples
                    ),
                }
            )
    post_sums = [math.fsum(values) for _, values in _posts(checked)]
    verdict: Verdict = overall["verdict"]
    text = _VERDICT_TEXT[verdict]
    if source == "shadow":
        text += (
            "; the shadow pair is not a D62 comparison (the control is the stored live forecast, "
            "and the prompt and the evidence both differ), so no difference is attributed to the "
            "lens"
        )
    noise = [block for block in (_noise_floor(checked, "a"), _noise_floor(checked, "b")) if block]
    summary.update(
        {
            "overall": overall,
            "by_question_type": by_type,
            "sign_test": {
                "by_post": sign_test(post_sums),
                "by_question": {
                    **sign_test([difference(pair) for pair in checked]),
                    "ignores_clustering": True,
                },
            },
            "brier": _brier_block(checked),
            "noise_floor": noise,
            "calibration": [_calibration(checked, "a"), _calibration(checked, "b")],
            "cost": [_cost(checked, arm_a), _cost(checked, arm_b)],
            "verdict": {"code": verdict, "text": text},
        }
    )
    return summary


def pair_row(pair: QuestionPair) -> dict[str, Any]:
    """One ``pairs.jsonl`` row for an included question."""
    checked = check_pair(pair)

    def samples(side: tuple[SampleScore, ...]) -> list[dict[str, Any]]:
        return [
            {
                "sample_index": sample.sample_index,
                "sample_id": sample.sample_id,
                "forecast_sha256": sample.forecast_sha256,
                "log_score": sample.log_score,
                "brier": sample.brier,
                "probability_yes": sample.probability_yes,
            }
            for sample in side
        ]

    return {
        "control_record_id": checked.control_record_id,
        "control_forecast_sha256": checked.control_forecast_sha256,
        "observation_sha256": checked.observation_sha256,
        "question_id": checked.question_id,
        "post_id": checked.post_id,
        "question_type": checked.question_type,
        "included": True,
        "exclusions": [],
        "difference_points": difference(checked),
        "a": samples(checked.a),
        "b": samples(checked.b),
    }


def excluded_row(question: ExcludedQuestion) -> dict[str, Any]:
    """One ``pairs.jsonl`` row for a question that did not enter the comparison."""
    if (
        not isinstance(question, ExcludedQuestion)
        or type(question.reasons) is not tuple
        or not question.reasons
    ):
        raise ExperimentError("an excluded question must carry at least one reason")
    if type(question.control_record_id) is not str or (
        question.question_type is not None and type(question.question_type) is not str
    ):
        raise ExperimentError("an excluded question's id and type must be text")
    for item in question.reasons:
        if type(item) is not tuple or len(item) != 2:
            raise ExperimentError("an exclusion is a (side, reason) pair")
        side, reason = item
        if type(side) is not str or type(reason) is not str:
            raise ExperimentError("an exclusion names a side or reason this report does not know")
        if side not in get_args(ExclusionSide) or reason not in EXCLUSIONS:
            raise ExperimentError("an exclusion names a side or reason this report does not know")
    return {
        "control_record_id": question.control_record_id,
        "control_forecast_sha256": None,
        "observation_sha256": None,
        "question_id": None,
        "post_id": None,
        "question_type": question.question_type,
        "included": False,
        "exclusions": [
            {"side": side, "reason": reason} for side, reason in sorted(set(question.reasons))
        ],
        "difference_points": None,
        "a": [],
        "b": [],
    }
