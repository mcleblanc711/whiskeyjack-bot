"""Properties of the forecast-arm writer and verified reader (M1-614, AC4).

The convention's three properties, plus the reach tests that keep them honest
(docs/LESSONS.md, lessons 5 and 9):

1. **The writer raises nothing but its own error, and no message carries a value.** Every
   call starts well-formed and has exactly **one** argument replaced by a hostile draw, so each
   refusal is observable on its own (a draw that broke two fields at once would let the first
   check hide the second). The outcome is a written row or a :class:`ForecastArmError` whose
   message is one of the module's own constant strings, read out of its source, with no cause
   and a suppressed context -- which is a stronger statement than "the drawn value is not in
   the text".
2. **The reader does the same on a stored row with one column replaced**, and accepts the
   replacements that are legitimately another valid row.
3. **Replay stability:** what is written reads back as the same record, the same canonical
   text and the same hash, and the record survives the persisted form
   (``model_dump(mode="json")`` -> ``json.dumps(ensure_ascii=True, sort_keys=True)`` -> load).

Each example runs inside ``BEGIN`` ... ``ROLLBACK`` on one module-scoped ledger, so the writer's
own transaction nests as a savepoint and no example sees another's row.
"""

from __future__ import annotations

import ast
import json
import math
import sqlite3
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from arm_rows import PAIRED_ID, QUESTION_ID, arm_call, open_ledger, packet, record
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from strategies import HOSTILE_TEXT

from whiskeyjack_bot.forecast.arms import (
    ARM_LABELS,
    ForecastArmError,
    StoredForecastArm,
    _stored,
    append_forecast_arm,
    read_forecast_arms,
)
from whiskeyjack_bot.forecast.record import (
    ForecastRecord,
    ForecastRecordError,
    canonical_record_json,
    record_sha256,
)

ARMS_SOURCE = Path(__file__).resolve().parents[2] / "src/whiskeyjack_bot/forecast/arms.py"


def _constant_messages() -> frozenset[str]:
    """Every string literal the module passes to ``ForecastArmError``."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(ARMS_SOURCE.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "ForecastArmError"
        ):
            (argument,) = node.args
            assert isinstance(argument, ast.Constant) and isinstance(argument.value, str)
            found.add(argument.value)
    return frozenset(found)


MESSAGES = _constant_messages()
READ_BACK = "a stored forecast arm could not be read back"
REFUSED_BY_LEDGER = "the forecast arm row was refused by the ledger"


def _assert_sanitized(exc: ForecastArmError) -> None:
    assert str(exc) in MESSAGES, str(exc)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ or exc.__context__ is None


@pytest.fixture(scope="module")
def conn(tmp_path_factory: pytest.TempPathFactory) -> Iterator[sqlite3.Connection]:
    connection = open_ledger(tmp_path_factory.mktemp("arm-properties") / "ledger.sqlite3")
    try:
        yield connection
    finally:
        connection.close()


def _attempt(conn: sqlite3.Connection, call: dict[str, Any]) -> str:
    """``"written"`` or the refusal's message; anything else escapes and fails the test."""
    conn.execute("BEGIN")
    try:
        append_forecast_arm(conn, **call)
        (count,) = conn.execute("SELECT count(*) FROM forecast_arms").fetchone()
        assert count == 1
        return "written"
    except ForecastArmError as exc:
        _assert_sanitized(exc)
        (count,) = conn.execute("SELECT count(*) FROM forecast_arms").fetchone()
        assert count == 0
        return str(exc)
    finally:
        conn.execute("ROLLBACK")


# --- 1. the writer ---------------------------------------------------------------------------

BASE = arm_call("arm-prop")
_SHOWN = BASE["packet"]

# Records a caller could plausibly hand over by mistake, each wrong in one way.
_BAD_RECORDS: list[Any] = [
    record("arm-prop", packet_=packet(run_ids=("run-arm", "run-extra"))),  # other packet
    record("arm-prop", packet_=_SHOWN, retrieval_run_id="run-elsewhere"),  # run not in packet
    record("arm-prop", packet_=_SHOWN, forecast_version=2, parent_record_id=PAIRED_ID),  # chain
    record("arm-prop", packet_=_SHOWN, tournament_id="other-tournament"),  # pairing (ledger)
    record("arm-prop", question_id=QUESTION_ID + 1),  # other question (packet differs)
    record("arm-prop", packet_=_SHOWN, prompt_version=" "),  # the reader refuses (review r1)
    record(PAIRED_ID, packet_=_SHOWN),  # an arm id that is a forecast record
    {"record_id": "arm-prop"},
    "arm-prop",
    None,
]


def _uniform(choices: list[Any]) -> st.SearchStrategy[Any]:
    """A near-uniform choice among ``choices``; see :func:`_pick` for the measurement."""
    return st.integers(0, 2**32 - 1).map(lambda value: choices[value % len(choices)])


_JUNK = st.one_of(
    HOSTILE_TEXT,
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(),
    st.binary(max_size=4),
    st.lists(st.integers(), max_size=2),
)
_MUTATIONS: dict[str, st.SearchStrategy[Any]] = {
    "record": _uniform(_BAD_RECORDS),
    # The one valid value first: it is the only paired id that writes.
    "paired_record_id": st.one_of(
        st.just(PAIRED_ID),
        st.sampled_from(["", " ", "no-such-record", "arm-prop"]),
        HOSTILE_TEXT,
        _JUNK,
    ),
    "arm_label": st.one_of(
        st.sampled_from([*ARM_LABELS, "shadow", "Aggregation_Member", "research_control "]),
        _JUNK,
    ),
    "sample_index": st.one_of(
        st.integers(-3, 2**62), st.sampled_from([2**63 - 1, 2**63]), st.booleans(), _JUNK
    ),
    "packet": st.one_of(
        _uniform([packet(run_ids=("run-arm", "run-extra")), packet(QUESTION_ID + 1)]),
        _JUNK,
    ),
    "raw_output_path": st.one_of(st.none(), HOSTILE_TEXT, _JUNK),
    "cost_usd": st.one_of(st.none(), st.floats(), st.integers(-2, 2), _JUNK),
    "model_invocations": st.one_of(
        st.integers(-2, 2**62), st.sampled_from([2**63 - 1, 2**63]), st.booleans(), _JUNK
    ),
}


def _pick(draw: st.DrawFn, choices: list[Any]) -> Any:
    """A near-uniform choice. Measured 2026-11-30 at 600 derandomized draws over ten choices:
    ``st.integers(0, 9)`` and ``st.sampled_from`` inside a composite skew hard toward the first
    choice (the reader's column 0 took 195 of 800 draws; M1-373 is the same effect), while a
    wide integer taken modulo the count landed 50 to 71 in every bucket."""
    return choices[draw(st.integers(0, 2**32 - 1)) % len(choices)]


@st.composite
def _calls(draw: st.DrawFn) -> tuple[str, dict[str, Any]]:
    """One in ten untouched; otherwise exactly one argument replaced."""
    if _pick(draw, list(range(10))) == 0:
        return "none", dict(BASE)
    field = _pick(draw, sorted(_MUTATIONS))
    return field, {**BASE, field: draw(_MUTATIONS[field])}


@given(_calls())
@settings(max_examples=300)
def test_the_writer_raises_only_its_own_error_with_a_constant_message(
    conn: sqlite3.Connection, case: tuple[str, dict[str, Any]]
) -> None:
    field, call = case
    outcome = _attempt(conn, call)
    if field == "none":
        assert outcome == "written"


def test_the_writer_strategy_reaches_every_refusal_and_writes(conn: sqlite3.Connection) -> None:
    outcomes: Counter[str] = Counter()
    by_field: Counter[tuple[str, bool]] = Counter()

    # 1500, not 600: with ten bad records the record field gets about seven draws each at 600,
    # and adding the tenth (review round 1) left one at zero. The test takes about a second.
    @settings(max_examples=1500, database=None, derandomize=True, deadline=None)
    @given(_calls())
    def draw(case: tuple[str, dict[str, Any]]) -> None:
        field, call = case
        outcome = _attempt(conn, call)
        outcomes[outcome] += 1
        by_field[(field, outcome == "written")] += 1

    draw()
    # Every refusal the writer can make is drawn -- except the connection check, which takes
    # the connection rather than a drawn argument (tests/unit/test_forecast_arms.py holds it).
    unreached = (
        MESSAGES
        - set(outcomes)
        - {
            "the ledger connection is not a sqlite3 connection",
            "paired_record_id must be None or a non-blank identifier",
            "arm_label must be None or one of the closed arm labels",
            "the forecast arms could not be read",
            READ_BACK,
            # Hashing a validated packet cannot fail: a ResearchPacket validates on construction.
            "the arm's research packet could not be hashed",
            # Unreachable through a draw: a validated packet always carries a run.
            "the arm's packet names no retrieval run",
        }
    )
    assert unreached == set(), (unreached, outcomes)
    assert outcomes["written"] >= 60, outcomes
    for message in MESSAGES & set(outcomes):
        assert outcomes[message] >= 3, (message, outcomes)
    # Each argument is both refused and (where some value is valid) accepted.
    for field in _MUTATIONS:
        assert by_field[(field, False)] >= 10, (field, by_field)
    for field in ("paired_record_id", "arm_label", "sample_index", "raw_output_path", "cost_usd"):
        assert by_field[(field, True)] >= 3, (field, by_field)


# --- 2. the reader ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def stored_row(conn: sqlite3.Connection) -> tuple[Any, ...]:
    conn.execute("BEGIN")
    try:
        append_forecast_arm(conn, **arm_call("arm-row"))
        (row,) = conn.execute(
            "SELECT arm_id, paired_record_id, question_id, tournament_id, arm_label, "
            "sample_index, research_packet_sha256, packet_schema_version, "
            "retrieval_run_ids_json, prompt_version, prompt_sha256, record_json, record_sha256, "
            "raw_output_path, cost_usd, model_invocations, created_at_utc FROM forecast_arms"
        ).fetchall()
    finally:
        conn.execute("ROLLBACK")
    return tuple(row)


_NEAR: dict[int, list[Any]] = {
    0: ["arm-other", ""],
    1: ["rec-other", "", "  "],
    2: [QUESTION_ID + 1, True, float(QUESTION_ID)],
    3: ["other", ""],
    4: ["research_control", "shadow", "Aggregation_member"],
    5: [7, -1, True, 1.0],
    6: ["d" * 64],
    7: ["1.1.0", "2.0.0", ""],
    8: ['["run-arm", "run-x"]', '["run-x"]', "[]", '"run-arm"', "[1]", "[not json"],
    9: ["9.9.9"],
    10: ["e" * 64],
    11: ["{}", "[not json"],
    12: ["F" * 64],
    13: [None, "elsewhere.json", "", 3],
    14: [None, 0.0, 9.5, -0.5, math.nan, math.inf, 1],
    15: [2, 0, -1, True, 1.0],
    16: ["2027-01-01T00:00:00+00:00", ""],
}


# Review round 1: an arm claiming a chain, with its own matching hash, so that only the reader's
# no-chain rule can refuse it. The one draw that replaces two columns (record and its hash).
_CHAINED = record("arm-row", forecast_version=2, parent_record_id=PAIRED_ID)
_CHAINED_JSON = canonical_record_json(_CHAINED)


@st.composite
def _rows(draw: st.DrawFn, base: tuple[Any, ...]) -> tuple[int, tuple[Any, ...]]:
    column = _pick(draw, list(range(len(base))))
    if column == 11 and _pick(draw, [0, 1, 2]) == 0:
        return column, (*base[:11], _CHAINED_JSON, record_sha256(_CHAINED), *base[13:])
    if column == 11 and _pick(draw, [True, False]):
        # The stored record, re-serialized: same content, not canonical text.
        value: Any = json.dumps(json.loads(base[11]), indent=1)
    elif column == 12 and _pick(draw, [True, False]):
        value = base[12].upper()
    elif _pick(draw, [0, 1, 2]) == 0:
        value = draw(_JUNK)
    else:
        value = _pick(draw, _NEAR[column])
    return column, (*base[:column], value, *base[column + 1 :])


def _assert_a_valid_row(arm: StoredForecastArm) -> None:
    """What the reader accepts, restated independently of it: a row 021 and the writer could
    have produced, whose record names it. Without this the reach test only shows that each
    column is *sometimes* refused, and a reader that dropped one check still passed it."""
    record = arm.record
    assert arm.arm_label in ARM_LABELS
    assert type(arm.sample_index) is int and arm.sample_index >= 0
    assert type(arm.model_invocations) is int and arm.model_invocations >= 1
    assert arm.cost_usd is None or (type(arm.cost_usd) is float and 0 <= arm.cost_usd < math.inf)
    assert arm.packet_schema_version in ("1.0.0", "1.1.0")
    assert arm.retrieval_run_ids and record.retrieval_run_id in arm.retrieval_run_ids
    assert record.forecast_version == 1 and record.parent_record_id is None
    assert (record.record_id, record.question_id, record.tournament_id) == (
        arm.arm_id,
        arm.question_id,
        arm.tournament_id,
    )
    assert record.research_packet_sha256 == arm.research_packet_sha256
    assert record.model_settings.prompt_version == arm.prompt_version
    assert record.model_settings.prompt_sha256 == arm.prompt_sha256


def _read(row: tuple[Any, ...]) -> StoredForecastArm | str:
    try:
        return _stored(row)
    except ForecastArmError as exc:
        _assert_sanitized(exc)
        assert str(exc) == READ_BACK
        return READ_BACK


@given(st.data())
@settings(max_examples=300)
def test_the_reader_raises_only_its_own_error_and_returns_what_is_stored(
    stored_row: tuple[Any, ...], data: st.DataObject
) -> None:
    column, row = data.draw(_rows(stored_row))
    result = _read(row)
    if isinstance(result, StoredForecastArm):
        _assert_a_valid_row(result)
        # Whatever it accepts it returns faithfully, and the record still attests to itself.
        assert result.record_sha256 == record_sha256(result.record) == row[12]
        assert canonical_record_json(result.record) == row[11]
        assert (result.arm_id, result.paired_record_id, result.arm_label) == row[0:2] + (row[4],)


def test_the_reader_strategy_reaches_both_outcomes_on_every_column(
    stored_row: tuple[Any, ...],
) -> None:
    hits: Counter[tuple[int, bool]] = Counter()
    chained = Counter[bool]()
    assert isinstance(_read(stored_row), StoredForecastArm)

    @settings(max_examples=800, database=None, derandomize=True, deadline=None)
    @given(st.data())
    def draw(data: st.DataObject) -> None:
        column, row = data.draw(_rows(stored_row))
        accepted = isinstance(_read(row), StoredForecastArm)
        hits[(column, accepted)] += 1
        if row[11] == _CHAINED_JSON:
            chained[accepted] += 1

    draw()
    # The chained record is drawn, hash and all, and refused only by the no-chain rule.
    assert chained[False] >= 5 and chained[True] == 0, chained
    for column in range(len(stored_row)):
        assert hits[(column, False)] >= 5, (column, hits)
    # Columns a different valid row can differ in, without touching the record.
    for column in (1, 4, 5, 7, 13, 14, 15, 16):
        assert hits[(column, True)] >= 3, (column, hits)


# --- 3. replay stability ---------------------------------------------------------------------


@given(
    probability=st.floats(0.01, 0.99),
    label=st.sampled_from(ARM_LABELS),
    index=st.integers(0, 2**62),
    arm_id=st.one_of(st.uuids().map(str), HOSTILE_TEXT),
)
@settings(max_examples=150)
def test_what_is_written_reads_back_as_the_same_record_and_survives_the_persisted_form(
    conn: sqlite3.Connection, probability: float, label: str, index: int, arm_id: str
) -> None:
    try:
        call = arm_call(arm_id, arm_label=label, sample_index=index, probability_yes=probability)
        call["raw_output_path"] = "artifacts/model/arm.json"
        canonical = canonical_record_json(call["record"])
    except (ValidationError, ForecastRecordError):
        assume(False)  # an id the record contract refuses never reaches the writer
        return
    conn.execute("BEGIN")
    try:
        append_forecast_arm(conn, **call)
        first = read_forecast_arms(conn, paired_record_id=PAIRED_ID)
        second = read_forecast_arms(conn, paired_record_id=PAIRED_ID)
    finally:
        conn.execute("ROLLBACK")
    assert first == second
    (arm,) = first
    assert arm.record == call["record"]
    assert canonical_record_json(arm.record) == canonical
    assert arm.record_sha256 == record_sha256(call["record"])
    assert (arm.arm_label, arm.sample_index) == (label, index)
    persisted = json.dumps(arm.record.model_dump(mode="json"), ensure_ascii=True, sort_keys=True)
    replayed = ForecastRecord.model_validate(json.loads(persisted))
    assert record_sha256(replayed) == arm.record_sha256
