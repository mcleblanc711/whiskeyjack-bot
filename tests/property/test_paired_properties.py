"""Property tests for the paired arm report's statistics (M5-805).

The CLAUDE.md pre-review fuzz pass over :mod:`whiskeyjack_bot.experiment.paired`, a pure module:

1. **Never raises outside ``ExperimentError``**, on well-formed pairs and on corrupted ones.
2. **No value leaks** into a refusal: a canary planted in every identifier never appears.
3. **Order is irrelevant**: shuffled pairs and exclusions give byte-identical canonical output.
4. **Swapping A and B negates exactly**: estimate, interval (``(-hi, -lo)``), Brier difference
   and the verdict's direction; the sign test's counts swap and its p-value is unchanged.
5. **The interval lies within the differences** it resamples, and a constant difference gives a
   point interval at that constant.
6. **A mirrored dataset has an estimate of exactly zero.**
7. **Replay-stable** through the persisted form (``canonical_json`` -> ``json.loads`` ->
   ``canonical_json``).
8. **The sign test** is a probability, symmetric, and 1 when the counts are equal.

Resamples are 200 here (the interval's tails must split evenly: 200/40 = 5); the full 10,000 run
in ``tests/unit/test_paired_report.py``'s planted-effect tests. Reach is measured by
:func:`test_the_strategy_reaches_every_branch`.
"""

from __future__ import annotations

import json
import random
from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from whiskeyjack_bot.experiment.arm_store import canonical_json
from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.paired import (
    POINTS_PER_NAT,
    ArmSummary,
    ExcludedQuestion,
    QuestionPair,
    SampleScore,
    build_paired_report,
    comparison_table,
    difference,
    exclusion_counts,
    excluded_row,
    pair_row,
    sign_test,
)

CANARY = "zqx-canary-5150"
RESAMPLES = 200
SHA = "ab" * 32
TYPES = ("binary", "multiple_choice", "numeric", "discrete")
LOG_SCORE = st.one_of(
    st.floats(-30.0, 0.0, allow_nan=False),
    st.sampled_from([0.0, -0.0, -1e-300, -0.6931471805599453]),
)


def _sample(index: int, question_type: str, log_score: float, draw: st.DrawFn) -> SampleScore:
    return SampleScore(
        sample_index=index,
        sample_id=f"{CANARY}-sample-{index}",
        forecast_sha256=SHA,
        log_score=log_score,
        brier=draw(st.floats(0.0, 2.0)) if question_type in ("binary", "multiple_choice") else None,
        probability_yes=draw(st.floats(0.0, 1.0)) if question_type == "binary" else None,
        cost_microusd=draw(st.one_of(st.none(), st.integers(0, 10**6))),
    )


@st.composite
def datasets(draw: st.DrawFn) -> tuple[list[QuestionPair], int, int]:
    # Weighted by repetition (`sampled_from` draws an index uniformly): single-sample arms, which
    # have no noise floor, and single-type datasets, which have one table (and, for numeric, no
    # Brier block), must be drawn often enough to reach under the 25-draw inner-loop profile.
    samples_a = draw(st.sampled_from([1, 1, 2, 3]))
    samples_b = draw(st.sampled_from([1, 1, 2]))
    only = draw(st.sampled_from([None, None, "binary", "numeric"]))
    pairs: list[QuestionPair] = []
    posts = draw(st.integers(0, 10))
    for post in range(1, posts + 1):
        for member in range(draw(st.integers(1, 3))):
            question_type = only or draw(st.sampled_from(TYPES))
            pairs.append(
                QuestionPair(
                    control_record_id=f"{CANARY}-{post}-{member}",
                    control_forecast_sha256=SHA,
                    observation_sha256=SHA,
                    question_id=post * 10 + member,
                    post_id=post,
                    question_type=question_type,
                    outcome_yes=draw(st.sampled_from([0, 1]))
                    if question_type == "binary"
                    else None,
                    a=tuple(
                        _sample(i, question_type, draw(LOG_SCORE), draw) for i in range(samples_a)
                    ),
                    b=tuple(
                        _sample(i, question_type, draw(LOG_SCORE), draw) for i in range(samples_b)
                    ),
                )
            )
    return pairs, samples_a, samples_b


def _arm(side: str, samples: int) -> ArmSummary:
    return ArmSummary(
        side=side,  # type: ignore[arg-type]
        label=f"{CANARY}-{side}",
        arm_id=SHA,
        source="replay",
        samples_per_question=samples,
        prompt_sha256=SHA,
        settings_sha256=SHA,
        reported_models=("openai/gpt-6-astra",),
        all_samples=7,
        all_cost_microusd=100,
        all_cost_unknown=0,
        held_microusd=0,
    )


EXCLUDED = [
    ExcludedQuestion(f"{CANARY}-x1", "binary", (("a", "generation_failed"),)),
    ExcludedQuestion(f"{CANARY}-x2", None, (("b", "only_in_a"), ("a", "sample_missing"))),
]


def _report(
    pairs: list[QuestionPair], samples_a: int, samples_b: int, *, excluded: Any = None
) -> dict[str, Any]:
    return build_paired_report(
        pairs,
        EXCLUDED if excluded is None else excluded,
        arm_a=_arm("a", samples_a),
        arm_b=_arm("b", samples_b),
        source="replay",
        ledger_schema_version=20,
        pairs_sha256=SHA,
        resamples=RESAMPLES,
    )


def _swap(pair: QuestionPair) -> QuestionPair:
    return replace(pair, a=pair.b, b=pair.a)


@given(datasets())
def test_shuffling_the_pairs_changes_no_byte(data: tuple[list[QuestionPair], int, int]) -> None:
    pairs, samples_a, samples_b = data
    shuffled = list(pairs)
    random.Random(len(pairs)).shuffle(shuffled)
    excluded = list(reversed(EXCLUDED))
    assert canonical_json(_report(pairs, samples_a, samples_b)) == canonical_json(
        _report(shuffled, samples_a, samples_b, excluded=excluded)
    )


@given(datasets())
def test_swapping_the_arms_negates_exactly(data: tuple[list[QuestionPair], int, int]) -> None:
    pairs, samples_a, samples_b = data
    forward = _report(pairs, samples_a, samples_b)
    backward = _report([_swap(pair) for pair in pairs], samples_b, samples_a)
    if not pairs:
        assert forward["overall"] is None and backward["overall"] is None
        return
    tables = [(forward["overall"], backward["overall"])] + list(
        zip(forward["by_question_type"], backward["by_question_type"], strict=True)
    )
    flip = {
        "b_scores_higher": "b_scores_lower",
        "b_scores_lower": "b_scores_higher",
        "no_difference_claimed": "no_difference_claimed",
    }
    for one, other in tables:
        assert other["mean_difference_points"] == -one["mean_difference_points"]
        assert other["interval_points"]["lower"] == -one["interval_points"]["upper"]
        assert other["interval_points"]["upper"] == -one["interval_points"]["lower"]
        assert other["mean_log_score_a"] == one["mean_log_score_b"]
        assert other["verdict"] == flip[one["verdict"]]
    for level in ("by_post", "by_question"):
        one, other = forward["sign_test"][level], backward["sign_test"][level]
        assert (other["positive"], other["negative"]) == (one["negative"], one["positive"])
        assert other["p_value_two_sided"] == one["p_value_two_sided"]
    if forward["brier"] is not None:
        assert backward["brier"]["mean_difference"] == -forward["brier"]["mean_difference"]


@given(datasets())
def test_the_interval_lies_within_the_differences(
    data: tuple[list[QuestionPair], int, int],
) -> None:
    pairs, samples_a, samples_b = data
    report = _report(pairs, samples_a, samples_b)
    if not pairs:
        return
    differences = [difference(pair) for pair in pairs]
    table = report["overall"]
    low, high = table["interval_points"]["lower"], table["interval_points"]["upper"]
    assert min(differences) <= low <= high <= max(differences)
    assert min(differences) <= table["mean_difference_points"] <= max(differences)


@given(datasets(), st.floats(-5.0, 0.0), st.floats(-5.0, 0.0))
def test_a_constant_difference_gives_a_point_interval_at_it(
    data: tuple[list[QuestionPair], int, int], a: float, b: float
) -> None:
    pairs, samples_a, samples_b = data
    fixed = [
        replace(
            pair,
            question_type="numeric",
            outcome_yes=None,
            a=tuple(replace(s, log_score=a, brier=None, probability_yes=None) for s in pair.a),
            b=tuple(replace(s, log_score=b, brier=None, probability_yes=None) for s in pair.b),
        )
        for pair in pairs
    ]
    if not fixed:
        return
    constant = difference(fixed[0])
    table = _report(fixed, samples_a, samples_b)["overall"]
    assert table["mean_difference_points"] == constant
    assert table["interval_points"] == {"lower": constant, "upper": constant}


@given(datasets())
def test_a_mirrored_dataset_has_an_estimate_of_exactly_zero(
    data: tuple[list[QuestionPair], int, int],
) -> None:
    pairs, samples, _ = data
    # Give B as many samples as A, so a swapped copy has the same sample counts per side.
    pairs = [
        replace(pair, b=tuple(replace(s, log_score=pair.b[0].log_score) for s in pair.a))
        for pair in pairs
    ]
    mirrored = pairs + [
        replace(_swap(pair), control_record_id=pair.control_record_id + "-m") for pair in pairs
    ]
    if not mirrored:
        return
    assert _report(mirrored, samples, samples)["overall"]["mean_difference_points"] == 0.0


@given(datasets())
def test_the_report_is_replay_stable(data: tuple[list[QuestionPair], int, int]) -> None:
    pairs, samples_a, samples_b = data
    rendered = canonical_json(_report(pairs, samples_a, samples_b))
    assert canonical_json(json.loads(rendered)) == rendered
    for pair in pairs:
        row = canonical_json(pair_row(pair))
        assert canonical_json(json.loads(row)) == row
    for question in EXCLUDED:
        row = canonical_json(excluded_row(question))
        assert canonical_json(json.loads(row)) == row


@given(st.lists(st.sampled_from([-1.0, 0.0, -0.0, 1.0, 2.5, -3.0]), max_size=40))
def test_the_sign_test_is_a_symmetric_probability(values: list[float]) -> None:
    result = sign_test(values)
    mirrored = sign_test([-value for value in values])
    assert 0.0 <= result["p_value_two_sided"] <= 1.0
    assert mirrored["p_value_two_sided"] == result["p_value_two_sided"]
    assert result["positive"] + result["negative"] + result["ties_dropped"] == len(values)
    if result["positive"] == result["negative"]:
        assert result["p_value_two_sided"] == 1.0


# Ways to corrupt a well-formed pair, each of which the module must refuse as its own error.
_CORRUPTIONS = (
    ("log above zero", lambda p: replace(p, a=(replace(p.a[0], log_score=0.5), *p.a[1:]))),
    ("log nan", lambda p: replace(p, b=(replace(p.b[0], log_score=float("nan")), *p.b[1:]))),
    ("log inf", lambda p: replace(p, a=(replace(p.a[0], log_score=float("-inf")), *p.a[1:]))),
    ("index gap", lambda p: replace(p, a=(replace(p.a[0], sample_index=3), *p.a[1:]))),
    ("no samples", lambda p: replace(p, b=())),
    ("bad type", lambda p: replace(p, question_type=CANARY)),
    ("bad post", lambda p: replace(p, post_id=0)),
    ("bad hash", lambda p: replace(p, observation_sha256=CANARY)),
    ("int log", lambda p: replace(p, a=(replace(p.a[0], log_score=-1), *p.a[1:]))),
    ("bad cost", lambda p: replace(p, b=(replace(p.b[0], cost_microusd=-1), *p.b[1:]))),
    ("outcome", lambda p: replace(p, outcome_yes=2 if p.outcome_yes is not None else 1)),
    ("probability", lambda p: replace(p, a=(replace(p.a[0], probability_yes=1.5), *p.a[1:]))),
    ("brier", lambda p: replace(p, a=(replace(p.a[0], brier=float("nan")), *p.a[1:]))),
    ("not a pair", lambda p: CANARY),
    # Unhashable and wrongly typed field shapes (review round 1, B4): before the fix a list as
    # the question type raised a raw TypeError from the dictionary lookup.
    ("unhashable type", lambda p: replace(p, question_type=[CANARY])),
    ("dict type", lambda p: replace(p, question_type={CANARY: 1})),
    ("list post", lambda p: replace(p, post_id=[1])),
    ("list samples", lambda p: replace(p, a=list(p.a))),
    ("list outcome", lambda p: replace(p, outcome_yes=[1])),
)


@given(datasets(), st.sampled_from(_CORRUPTIONS))
def test_a_corrupted_pair_is_refused_as_the_module_error_without_leaking(
    data: tuple[list[QuestionPair], int, int], corruption: Any
) -> None:
    pairs, samples_a, samples_b = data
    if not pairs:
        return
    name, corrupt = corruption
    broken = [corrupt(pairs[0]), *pairs[1:]]
    if name == "brier" and pairs[0].question_type not in ("binary", "multiple_choice"):
        broken = [replace(pairs[0], a=(replace(pairs[0].a[0], brier=1.0), *pairs[0].a[1:]))]
    if name == "probability" and pairs[0].question_type != "binary":
        broken = [replace(pairs[0], a=(replace(pairs[0].a[0], probability_yes=0.5),))]
    with pytest.raises(ExperimentError) as raised:
        _report(broken, samples_a, samples_b)
    assert CANARY not in str(raised.value)


def test_the_points_per_nat_agree_with_scoring() -> None:
    from whiskeyjack_bot.scoring import peer_points_per_nat

    assert {kind: peer_points_per_nat(kind) for kind in TYPES} == dict(POINTS_PER_NAT)


def test_the_strategy_reaches_every_branch() -> None:
    """The vacuous-property guard: every branch the properties are about is drawn."""
    seen: Counter[str] = Counter()

    # Its own settings, so the measurement does not depend on the profile in force (the fast
    # inner-loop profile's 25 draws would starve it while every property still passed).
    @settings(max_examples=200, derandomize=True, deadline=None)
    @given(datasets())
    def probe(data: tuple[list[QuestionPair], int, int]) -> None:
        pairs, samples_a, samples_b = data
        report = _report(pairs, samples_a, samples_b)
        seen["empty" if not pairs else "nonempty"] += 1
        if pairs:
            seen["noise_floor" if report["noise_floor"] else "no_noise_floor"] += 1
            seen["brier" if report["brier"] else "no_brier"] += 1
            seen[f"types_{len(report['by_question_type'])}"] += 1
            if len({pair.post_id for pair in pairs}) < len(pairs):
                seen["grouped_post"] += 1
            if report["overall"]["mean_difference_points"] != 0.0:
                seen["nonzero_estimate"] += 1
            if report["sign_test"]["by_question"]["ties_dropped"]:
                seen["tie"] += 1

    probe()
    for branch in (
        "empty",
        "nonempty",
        "noise_floor",
        "no_noise_floor",
        "brier",
        "no_brier",
        "grouped_post",
        "types_1",
        "types_3",
        "nonzero_estimate",
    ):
        assert seen[branch] > 0, (branch, seen)


@given(datasets(), st.text())
def test_any_seed_text_either_works_or_is_refused_as_the_module_error(
    data: tuple[list[QuestionPair], int, int], seed: str
) -> None:
    """B4 (review round 1): a non-ASCII seed raised a raw UnicodeEncodeError that rendered the
    character. Valid text is now encoded as UTF-8; a lone surrogate is refused, value withheld."""
    pairs, _, _ = data
    if not pairs:
        return
    try:
        comparison_table(pairs, table="all", seed=seed, resamples=RESAMPLES)
    except ExperimentError as exc:
        assert seed == "" or seed not in str(exc)


def test_a_non_ascii_seed_is_accepted_and_a_surrogate_is_refused() -> None:
    pair = QuestionPair(
        control_record_id="q",
        control_forecast_sha256=SHA,
        observation_sha256=SHA,
        question_id=1,
        post_id=1,
        question_type="numeric",
        outcome_yes=None,
        a=(SampleScore(0, "s", SHA, -1.0, None, None, None),),
        b=(SampleScore(0, "t", SHA, -0.5, None, None, None),),
    )
    assert comparison_table([pair], table="all", seed="réplique", resamples=RESAMPLES)
    with pytest.raises(ExperimentError, match="encodable text"):
        comparison_table([pair], table="all", seed="\ud800", resamples=RESAMPLES)


@given(st.text(min_size=1), st.sampled_from(["a", "b", "both", "c", ""]))
def test_an_unknown_exclusion_is_refused_by_every_entry_point(reason: str, side: str) -> None:
    """B3 (review round 1): ``exclusion_counts`` indexed an unknown reason and raised a KeyError
    that named it. Both public entry points now refuse it as the module's error, value withheld."""
    from whiskeyjack_bot.experiment.paired import EXCLUSIONS

    question = ExcludedQuestion("rec", "binary", ((side, CANARY + reason),))  # type: ignore[arg-type]
    for entry in (exclusion_counts, lambda q: excluded_row(q[0])):
        with pytest.raises(ExperimentError) as raised:
            entry([question])
        assert CANARY not in str(raised.value)
    assert CANARY + reason not in EXCLUSIONS
