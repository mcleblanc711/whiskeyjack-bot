"""M5-807: properties of :func:`report.sources_block`, the attribution report's sources block.

Asserted over generated records and their supplied sources, before the first review (CLAUDE.md):

- every supplied entry of an included record sits in exactly one provider row and exactly one
  class row, and each dimension's rows sum to the totals;
- the block does not depend on the order of the records or of the source facts;
- the block survives its persisted form: rebuilt from ``records.jsonl`` it is byte-identical;
- a malformed input -- including a JSON list or object in any field -- arrives as
  :class:`ReportError`, and no message echoes a value.

The last test measures the strategy, so none of the above can pass over one bucket.
"""

from __future__ import annotations

import dataclasses
import json
import random
from collections import Counter
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from whiskeyjack_bot.export import canonical_json
from whiskeyjack_bot.platform_scores import COMPARISON_BASELINES, IMPLEMENTATION_VERSIONS
from whiskeyjack_bot.report import (
    HASH_MISMATCH,
    UNLABELLED,
    UNSTORED,
    AttributionRow,
    RecordFacts,
    ReportError,
    ResolutionFact,
    ScoreFact,
    SourceFacts,
    SuppliedSource,
    classify,
    render_records,
    sources_block,
)

CANARY = "zqx-source-canary-807"
PROVIDERS = ("asknews", "exa", "structured", UNSTORED, HASH_MISMATCH)
# Drawn from the production vocabulary (M1-369), so the class rows exercise real values.
CLASSES = (UNLABELLED, "wire", "official", "forecasting_platform")
REGISTRIES = (None, "publisher-class-registry/v1/sha256:" + "a" * 64, "registry-b")
# A small pool, so cited entries repeat bytes within and across records.
HASHES = tuple(f"{index:064x}" for index in range(6))
TOURNAMENTS = ("33125", "33122", "33125", "bot-testing-area")
(_METRIC, _VERSION) = next(iter(IMPLEMENTATION_VERSIONS.items()))


@st.composite
def supplied_for(draw: st.DrawFn) -> tuple[SuppliedSource, ...]:
    count = draw(st.integers(0, 6))
    entries = []
    for index in range(count):
        provider = draw(st.sampled_from(PROVIDERS))
        is_reserved = provider in (UNSTORED, HASH_MISMATCH)
        entries.append(
            SuppliedSource(
                source_id=f"src-{index + 1:03d}",
                content_sha256=draw(st.sampled_from(HASHES)),
                provider=provider,
                publisher_class=UNLABELLED if is_reserved else draw(st.sampled_from(CLASSES)),
                cited=draw(st.booleans()),
                publisher_class_registry=None if is_reserved else draw(st.sampled_from(REGISTRIES)),
            )
        )
    return tuple(entries)


@st.composite
def record_for(draw: st.DrawFn, record_id: str) -> tuple[RecordFacts, SourceFacts]:
    scored = draw(st.booleans())
    resolution = None
    scores: tuple[ScoreFact, ...] = ()
    if scored:
        resolution = ResolutionFact(1, "resolved", "yes", "a" * 64, "b" * 64, "2026-09-17")
        scores = (
            ScoreFact(
                event_id=1,
                resolution_event_id=1,
                metric=_METRIC,
                implementation_version=_VERSION,
                comparison_baseline=COMPARISON_BASELINES[_METRIC],  # type: ignore[index]
                value=draw(st.floats(-100.0, 100.0)),
            ),
        )
    facts = RecordFacts(
        record_id=record_id,
        question_id=draw(st.integers(1, 1000)),
        post_id=1,
        tournament_id=draw(st.sampled_from(TOURNAMENTS)),
        forecast_version=1,
        parent_record_id=None,
        forecast_sha256="c" * 64,
        generated_at_utc="2026-09-09T12:00:00.000000+00:00",
        question_type="binary",
        question_domain=None,
        source_categories=(),
        model_provider="openrouter",
        model_name="m1",
        prompt_version="1.2.0",
        prompt_sha256="d" * 64,
        reasoning_strategy_tags=(),
        evidence_gaps=tuple(draw(st.sets(st.sampled_from(["evidence_poor"])))),
        lifecycle_status="scored" if scored else draw(st.sampled_from(["submitted", "draft"])),
        probability_yes=0.5,
        resolution=resolution,
        scores=scores,
        stale_score_rows=0,
        model_cost_usd=None,
        model_invocations=None,
    )
    sources = SourceFacts(
        record_id=record_id,
        supplied=draw(supplied_for()),
        load_bearing_background_only=draw(st.sampled_from(["all", "some", "none"])),
        unsupplied_citations=draw(st.integers(0, 2)),
    )
    return facts, sources


@st.composite
def populations(draw: st.DrawFn) -> tuple[list[RecordFacts], list[SourceFacts]]:
    count = draw(st.integers(0, 10))
    drawn = [draw(record_for(f"rec-{index:02d}")) for index in range(count)]
    return [facts for facts, _ in drawn], [sources for _, sources in drawn]


def _block(facts: list[RecordFacts], sources: list[SourceFacts]) -> str:
    return canonical_json(sources_block(classify(facts), sources), "block")


# ── the partition ────────────────────────────────────────────────────────────


@given(population=populations())
def test_every_entry_is_in_exactly_one_row_of_each_dimension(
    population: tuple[list[RecordFacts], list[SourceFacts]],
) -> None:
    facts, sources = population
    rows = classify(facts)
    block = sources_block(rows, sources)
    included = {row.facts.record_id for row in rows if row.included}
    entries = [entry for item in sources if item.record_id in included for entry in item.supplied]
    for dimension, field in (("providers", "provider"), ("publisher_classes", "publisher_class")):
        counted = Counter(getattr(entry, field) for entry in entries)
        by_row = {row["key"][field]: row for row in block[dimension]}
        assert set(by_row) == set(counted)
        for bucket, row in by_row.items():
            assert row["supplied"] == counted[bucket]
            assert row["cited"] == sum(
                1 for entry in entries if getattr(entry, field) == bucket and entry.cited
            )
            assert row["with_cited"]["records"] + row["without_cited"]["records"] == len(included)
            assert row["distinct_cited"] == len(
                {
                    entry.content_sha256
                    for entry in entries
                    if getattr(entry, field) == bucket and entry.cited
                }
            )
        assert sum(row["supplied"] for row in block[dimension]) == len(entries)
        assert sum(row["cited"] for row in block[dimension]) == block["totals"]["cited"]
    assert block["totals"]["supplied"] == len(entries)
    assert block["totals"]["forecasts"] == len(included)


# ── order and the persisted form ─────────────────────────────────────────────


@given(population=populations(), seed=st.integers(0, 2**32 - 1))
def test_shuffling_records_and_source_facts_gives_byte_identical_output(
    population: tuple[list[RecordFacts], list[SourceFacts]], seed: int
) -> None:
    facts, sources = population
    shuffled_facts, shuffled_sources = list(facts), list(sources)
    generator = random.Random(seed)
    generator.shuffle(shuffled_facts)
    generator.shuffle(shuffled_sources)
    assert _block(facts, sources) == _block(shuffled_facts, shuffled_sources)


def _from_line(line: dict[str, Any]) -> SourceFacts:
    return SourceFacts(
        record_id=line["record_id"],
        supplied=tuple(SuppliedSource(**entry) for entry in line["supplied_sources"]),
        load_bearing_background_only=line["load_bearing_background_only"],
        unsupplied_citations=line["unsupplied_citations"],
    )


@given(population=populations())
def test_the_block_rebuilt_from_records_jsonl_is_byte_identical(
    population: tuple[list[RecordFacts], list[SourceFacts]],
) -> None:
    """Every number in the block is recoverable from records.jsonl alone (AC3)."""
    facts, sources = population
    rows = classify(facts)
    persisted = render_records(rows, sources=sources).decode("utf-8")
    replayed = [_from_line(json.loads(line)) for line in persisted.splitlines()]
    assert canonical_json(sources_block(rows, replayed), "block") == _block(facts, sources)


# ── refusals ─────────────────────────────────────────────────────────────────


_FACT_FIELDS = ("record_id", "supplied", "load_bearing_background_only", "unsupplied_citations")
_ENTRY_FIELDS = (
    "source_id",
    "content_sha256",
    "provider",
    "publisher_class",
    "cited",
    "publisher_class_registry",
)
# JSON's two container shapes, each carrying the canary: what a field rebuilt from a parsed
# records.jsonl line can be when the line is not what it claims (review round 1, B2).
_JSON_SHAPES: dict[str, Any] = {"list": [CANARY], "object": {"key": CANARY}}


def _json_shaped(base: SourceFacts, how: str) -> list[Any]:
    """``json:<field>:<shape>``: one field of the facts or of their one entry is a container."""
    _, field, shape = how.split(":")
    value = _JSON_SHAPES[shape]
    entry = SuppliedSource("src-001", HASHES[0], "asknews", UNLABELLED, True)
    if field in _ENTRY_FIELDS:
        entry = dataclasses.replace(entry, **{field: value})
    item = SourceFacts(base.record_id, (entry,), "none", 0)
    if field in _FACT_FIELDS:
        item = dataclasses.replace(item, **{field: value})
    return [item]


def _malformed(base: SourceFacts, how: str) -> list[Any]:
    if how.startswith("json:"):
        return _json_shaped(base, how)
    entry = SuppliedSource("src-001", HASHES[0], "asknews", UNLABELLED, True)
    if how == "provider":
        supplied: Any = (SuppliedSource("src-001", HASHES[0], CANARY, UNLABELLED, True),)
    elif how == "hash":
        supplied = (SuppliedSource("src-001", CANARY, "asknews", UNLABELLED, True),)
    elif how == "class":
        supplied = (SuppliedSource("src-001", HASHES[0], "asknews", " ", True),)
    elif how == "reserved_class":
        supplied = (SuppliedSource("src-001", HASHES[0], UNSTORED, CANARY, True),)
    elif how == "registry":
        supplied = (SuppliedSource("src-001", HASHES[0], "asknews", UNLABELLED, True, " \t"),)
    elif how == "reserved_registry":
        supplied = (SuppliedSource("src-001", HASHES[0], UNSTORED, UNLABELLED, True, CANARY),)
    elif how == "cited":
        supplied = (SuppliedSource("src-001", HASHES[0], "asknews", UNLABELLED, 1),)  # type: ignore[arg-type]
    elif how == "repeat":
        supplied = (entry, entry)
    elif how == "entry_type":
        supplied = ({"source_id": CANARY},)
    elif how == "supplied_type":
        supplied = [entry]
    elif how == "source_id":
        supplied = (SuppliedSource("", HASHES[0], "asknews", UNLABELLED, True),)
    else:
        supplied = (entry,)
    item: Any = SourceFacts(base.record_id, supplied, "none", 0)
    if how == "reading":
        item = SourceFacts(base.record_id, (entry,), CANARY, 0)  # type: ignore[arg-type]
    elif how == "unsupplied":
        item = SourceFacts(base.record_id, (entry,), "none", -1)
    elif how == "not_facts":
        item = {"record_id": base.record_id, "canary": CANARY}
    elif how == "extra_record":
        return [item, SourceFacts(CANARY, (), "none", 0)]
    elif how == "missing_record":
        return []
    elif how == "twice":
        return [item, item]
    return [item]


_HOWS = (
    "provider",
    "hash",
    "class",
    "reserved_class",
    "registry",
    "reserved_registry",
    "cited",
    "repeat",
    "entry_type",
    "supplied_type",
    "source_id",
    "reading",
    "unsupplied",
    "not_facts",
    "extra_record",
    "missing_record",
    "twice",
    *(
        f"json:{field}:{shape}"
        for field in (*_FACT_FIELDS, *_ENTRY_FIELDS)
        for shape in _JSON_SHAPES
    ),
)


@pytest.mark.parametrize("how", _HOWS)
def test_a_malformed_source_fact_is_refused_without_echoing_it(how: str) -> None:
    facts, base = _one()
    rows = classify([facts])
    with pytest.raises(ReportError) as caught:
        sources_block(rows, _malformed(base, how))
    assert CANARY not in str(caught.value)
    with pytest.raises(ReportError):
        render_records(rows, sources=_malformed(base, how))


def _one() -> tuple[RecordFacts, SourceFacts]:
    facts = RecordFacts(
        record_id="rec-01",
        question_id=1,
        post_id=1,
        tournament_id="33125",
        forecast_version=1,
        parent_record_id=None,
        forecast_sha256="c" * 64,
        generated_at_utc="2026-09-09T12:00:00.000000+00:00",
        question_type="numeric",
        question_domain=None,
        source_categories=(),
        model_provider="openrouter",
        model_name="m1",
        prompt_version="1.2.0",
        prompt_sha256="d" * 64,
        reasoning_strategy_tags=(),
        evidence_gaps=(),
        lifecycle_status="submitted",
        probability_yes=None,
        resolution=None,
        scores=(),
        stale_score_rows=0,
        model_cost_usd=None,
        model_invocations=None,
    )
    return facts, SourceFacts("rec-01", (), "none", 0)


@given(population=populations(), how=st.sampled_from((None, *_HOWS)))
def test_the_block_never_raises_outside_its_error(
    population: tuple[list[RecordFacts], list[SourceFacts]], how: str | None
) -> None:
    facts, sources = population
    if how is not None and facts:
        sources = sources[1:] + _malformed(sources[0], how)
    rows = classify(facts)
    try:
        sources_block(rows, sources)
    except ReportError as exc:
        assert CANARY not in str(exc)


# ── reach ────────────────────────────────────────────────────────────────────


def test_the_strategy_reaches_every_bucket() -> None:
    """Measured: without this the partition could hold over one bucket and prove nothing."""
    hits: Counter[str] = Counter()

    @settings(max_examples=300, database=None, derandomize=True)
    @given(population=populations())
    def draw(population: tuple[list[RecordFacts], list[SourceFacts]]) -> None:
        facts, sources = population
        rows: tuple[AttributionRow, ...] = classify(facts)
        block = sources_block(rows, sources)
        providers = {row["key"]["provider"] for row in block["providers"]}
        if {UNSTORED, HASH_MISMATCH} <= providers and len(providers) >= 4:
            hits["both_reserved_and_two_providers"] += 1
        if len(block["publisher_classes"]) >= 2:
            hits["several_classes"] += 1
        for row in block["providers"]:
            if row["distinct_cited"] < row["cited"]:
                hits["repeated_bytes"] += 1
            if row["with_cited"]["scores"] and row["without_cited"]["scores"]:
                hits["scores_on_both_sides"] += 1
        if any(not row.included for row in rows):
            hits["excluded"] += 1

    draw()
    for branch in (
        "both_reserved_and_two_providers",
        "several_classes",
        "repeated_bytes",
        "scores_on_both_sides",
        "excluded",
    ):
        assert hits[branch] >= 20, (branch, hits)
