"""Properties of the ledger query layer (M5-809, AC6).

Three things a single local run can find and a review round should not have to:

- **Total over untrusted input.** Tool arguments come from an LLM client. Any JSON value, as
  any tool's arguments, either validates or raises :class:`LedgerQueryError` -- never a raw
  ``ValidationError``, ``UnicodeEncodeError`` or ``KeyError``.
- **No value leaks.** Every argument string carries a canary, and no refusal message contains
  it: not an unknown key, not a wrong-typed value, not an unknown record id.
- **Replay-stable output.** A result survives the persisted form --
  ``json.dumps(ensure_ascii=True, sort_keys=True)`` and back -- unchanged, so what a client
  stores is what the tool said.

And the citation join's own invariants, against an oracle written independently of it.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from query_rows import DRIFT_RECORD, SOURCE_RECORD, build_query_ledger

from whiskeyjack_bot.forecast.attribution import BACKGROUND_SOURCE_ID
from whiskeyjack_bot.query.args import (
    AttributionSummaryArgs,
    CompareArmsArgs,
    FindForecastsArgs,
    QuestionHistoryArgs,
    RecordTextArgs,
    parse_arguments,
)
from whiskeyjack_bot.query.citations import ClaimRef, join_citations
from whiskeyjack_bot.query.errors import LedgerQueryError
from whiskeyjack_bot.query.tools import TOOLS, LedgerQuery

CANARY = "zq5809leak"
MODELS = (
    FindForecastsArgs,
    RecordTextArgs,
    QuestionHistoryArgs,
    AttributionSummaryArgs,
    CompareArmsArgs,
)
FIELD_NAMES = sorted({name for model in MODELS for name in model.model_fields})

# Text that always carries the canary, around arbitrary (surrogate-capable) characters.
tainted = st.builds(lambda a, b: f"{a}{CANARY}{b}", st.text(max_size=8), st.text(max_size=8))
scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-(2**70), max_value=2**70),
    st.floats(allow_nan=True, allow_infinity=True),
    tainted,
)
json_values = st.recursive(
    scalars,
    lambda children: st.one_of(
        st.lists(children, max_size=4),
        st.dictionaries(st.one_of(st.sampled_from(FIELD_NAMES), tainted), children, max_size=4),
    ),
    max_leaves=12,
)
# Mostly objects whose keys are real field names, so validation gets past "unknown key".
arguments = st.one_of(
    st.dictionaries(st.sampled_from(FIELD_NAMES), json_values, max_size=5),
    json_values,
)


@given(model=st.sampled_from(MODELS), value=arguments)
def test_parsing_is_total_and_never_echoes_an_argument(model: Any, value: Any) -> None:
    try:
        parse_arguments(model, value)
    except LedgerQueryError as exc:
        assert CANARY not in str(exc)


# Aware timestamps, weighted to both ends of the calendar where a UTC shift overflows (round 1,
# B3): the shape check accepts them, so the property is that parsing either refuses as a query
# error or yields a bound that really can be moved to UTC.
_edges = st.one_of(
    st.datetimes(min_value=datetime(9999, 12, 30)),
    st.datetimes(max_value=datetime(1, 1, 2)),
    st.datetimes(),
)
_offsets = st.integers(min_value=-1439, max_value=1439).map(
    lambda minutes: timezone(timedelta(minutes=minutes))
)
stamps = st.builds(lambda moment, zone: moment.replace(tzinfo=zone).isoformat(), _edges, _offsets)


@given(bound=st.sampled_from(["generated_after", "generated_before"]), stamp=stamps)
def test_a_date_bound_parses_to_utc_or_refuses(bound: str, stamp: str) -> None:
    try:
        parsed = parse_arguments(FindForecastsArgs, {bound: stamp})
    except LedgerQueryError as exc:
        assert stamp not in str(exc)
        return
    getattr(parsed, bound).astimezone(timezone.utc)


@pytest.fixture(scope="module")
def query(tmp_path_factory: pytest.TempPathFactory) -> LedgerQuery:
    path = build_query_ledger(tmp_path_factory.mktemp("query-properties") / "ledger.sqlite3")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return LedgerQuery(path)


RECORD_IDS = ("rec-01", "rec-04", "rec-05", "rec-10", "rec-12", SOURCE_RECORD, DRIFT_RECORD)
record_ids = st.one_of(st.sampled_from(RECORD_IDS), tainted)
tool_calls = st.one_of(
    st.tuples(
        st.sampled_from(["get_forecast", "forecast_sources"]),
        st.fixed_dictionaries({"record_id": record_ids}, optional={"include_text": st.booleans()}),
    ),
    st.tuples(st.just("forecast_outcome"), st.fixed_dictionaries({"record_id": record_ids})),
    st.tuples(
        st.just("question_history"),
        st.fixed_dictionaries({"question_id": st.integers(min_value=-5, max_value=210)}),
    ),
    st.tuples(
        st.just("find_forecasts"),
        st.fixed_dictionaries(
            {},
            optional={
                "question_id": st.integers(min_value=100, max_value=203),
                "state": st.sampled_from(["scored", "superseded", "not_posted", CANARY]),
                "outcome": st.one_of(st.sampled_from(["yes", "no"]), tainted),
                "probability_min": st.floats(min_value=-1, max_value=2),
                "limit": st.integers(min_value=-1, max_value=120),
                "offset": st.integers(min_value=-1, max_value=30),
                "included_only": st.booleans(),
            },
        ),
    ),
    st.tuples(st.one_of(st.sampled_from([spec.name for spec in TOOLS]), tainted), arguments),
)


@settings(suppress_health_check=[HealthCheck.too_slow], max_examples=60)
@given(call=tool_calls)
def test_every_call_answers_replay_stably_or_refuses_without_a_leak(
    query: LedgerQuery, call: tuple[str, Any]
) -> None:
    name, value = call
    try:
        result = query.call(name, value)
    except LedgerQueryError as exc:
        assert CANARY not in str(exc)
        return
    persisted = json.dumps(result, ensure_ascii=True, sort_keys=True, allow_nan=False)
    assert json.loads(persisted) == result
    assert json.dumps(json.loads(persisted), ensure_ascii=True, sort_keys=True) == persisted


# --- the citation join ---------------------------------------------------------------------

source_ids = st.text(alphabet="abcdefgh-0123", min_size=1, max_size=4)
sections = st.sampled_from(["base_rate", "evidence_adjustment", "load_bearing_fact"])


@st.composite
def joins(draw: st.DrawFn) -> tuple[list[str], list[ClaimRef]]:
    supplied = draw(st.lists(source_ids, unique=True, max_size=6))
    pool = st.one_of(
        st.sampled_from(supplied) if supplied else st.nothing(),
        st.just(BACKGROUND_SOURCE_ID),
        source_ids,
    )
    claims = [
        ClaimRef(draw(sections), index, tuple(draw(st.lists(pool, max_size=4))))
        for index in range(draw(st.integers(min_value=0, max_value=6)))
    ]
    return supplied, claims


@given(case=joins())
def test_the_join_matches_an_independent_oracle(case: tuple[list[str], list[ClaimRef]]) -> None:
    supplied, claims = case
    join = join_citations(supplied, claims)
    assert [use.source_id for use in join.sources] == supplied
    for use in join.sources:
        expected = [
            (claim.section, claim.index) for claim in claims if use.source_id in claim.source_ids
        ]
        assert [(loc.section, loc.index) for loc in use.cited_by] == expected
    assert set(join.cited_source_ids) | set(join.uncited_source_ids) == set(supplied)
    assert not set(join.cited_source_ids) & set(join.uncited_source_ids)
    background = [c for c in claims if BACKGROUND_SOURCE_ID in c.source_ids]
    assert [(loc.section, loc.index) for loc in join.background] == [
        (c.section, c.index) for c in background
    ]
    only = [c for c in background if set(c.source_ids) == {BACKGROUND_SOURCE_ID}]
    assert [(loc.section, loc.index) for loc in join.background_only] == [
        (c.section, c.index) for c in only
    ]
    unsupplied = [
        (c.section, c.index, source_id)
        for c in claims
        for source_id in dict.fromkeys(c.source_ids)
        if source_id not in supplied and source_id != BACKGROUND_SOURCE_ID
    ]
    assert [
        (item.location.section, item.location.index, item.source_id) for item in join.unsupplied
    ] == unsupplied


@given(supplied=json_values, claims=json_values)
def test_the_join_is_total_over_wrong_shapes(supplied: Any, claims: Any) -> None:
    try:
        join_citations(supplied, claims)
    except LedgerQueryError as exc:
        assert CANARY not in str(exc)


def test_a_repeated_supplied_id_is_refused() -> None:
    with pytest.raises(LedgerQueryError, match="repeat"):
        join_citations(["src-001", "src-001"], [])


def test_the_property_fixture_is_not_vacuous(query: LedgerQuery) -> None:
    """The record-id strategy reaches real records, so the replay property sees real output."""
    assert query.call("forecast_sources", {"record_id": SOURCE_RECORD})["counts"]["supplied"] == 3
