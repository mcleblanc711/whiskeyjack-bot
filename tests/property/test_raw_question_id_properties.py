"""Any JSON value in an id slot is that exact id or is refused, never another one (M1-379)."""

from __future__ import annotations

from typing import Any

from hypothesis import event, find, given
from hypothesis import strategies as st

from tests.unit.test_raw_question_ids import fetch, single
from whiskeyjack_bot.metaculus.client import QuestionIdentityError
from whiskeyjack_bot.questions.normalize import normalize_questions

# Weighted toward what the SDK's lax coercion accepts.
IDS = st.one_of(
    st.integers(-3, 2**53),
    st.booleans(),
    st.integers(-3, 999).map(float),
    st.integers(-3, 999).map(str),
    st.none() | st.floats(allow_nan=False, allow_infinity=False) | st.text(max_size=4),
    st.lists(st.integers(), max_size=1),
)


def outcome(slot: str, route: str, value: object) -> Any:
    payload = single(id=value) if slot == "question" else {**single(), "id": value}
    try:
        questions = fetch(route, payload)
    except QuestionIdentityError as error:
        assert error.__cause__ is None
        assert str(error) == f"a fetched {slot}'s id is not a positive integer"
        return "refused"
    (only,) = normalize_questions(questions).questions
    return only.question_id if slot == "question" else only.post_id


@given(st.sampled_from(["question", "post"]), st.sampled_from(["list", "post"]), IDS)
def test_an_id_is_exact_or_refused(slot: str, route: str, value: object) -> None:
    result = outcome(slot, route, value)
    event(result if isinstance(result, str) else "accepted")
    if type(value) is int and value > 0:
        assert result == value and type(result) is int
    else:
        assert result == "refused"


def test_the_strategy_reaches_every_outcome() -> None:
    find(IDS, lambda value: outcome("question", "list", value) == "refused")
    find(IDS, lambda value: outcome("question", "list", value) == value and type(value) is int)
    find(IDS, lambda value: value is True)
