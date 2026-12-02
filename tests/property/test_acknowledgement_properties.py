"""Invariants of the comment-absence acknowledgement's pure parts (M1-374).

- **only the module's error**: ``_acknowledgement_arguments`` either accepts or raises
  ``TournamentError``, over arbitrary objects and text in every argument;
- **no value leak**: a refusal's message contains none of the arguments it was given;
- **acceptance is exactly the rule**: a canonical UUID, an attestation of exactly ``True``,
  and an actor and note inside their bounds are accepted;
- **totality and a closed vocabulary**: ``receipt_missing_reason`` and
  ``comment_post_failure`` never raise, and return only their declared shapes, over
  arbitrary JSON and arbitrary exceptions.

Branches are weighted with ``st.integers`` rather than ``st.one_of`` (which does not weight
by repetition), so the accepting side of every rule is drawn often.
"""

from __future__ import annotations

from typing import Any, get_args
from uuid import UUID

from hypothesis import given, strategies as st

from whiskeyjack_bot.metaculus.client import PosterContractError
from whiskeyjack_bot.tournament import (
    MAX_ACTOR_LENGTH,
    MAX_NOTE_LENGTH,
    ReceiptMissingReason,
    _acknowledgement_arguments,
    comment_post_failure,
    receipt_missing_reason,
)
from whiskeyjack_bot.tournament_state import TournamentError

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats() | st.text(),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=4), children, max_size=4)
    ),
    max_leaves=12,
)
ANYTHING = JSON | st.binary() | st.builds(object)


@st.composite
def record_ids(draw: st.DrawFn) -> object:
    branch = draw(st.integers(0, 5))
    canonical = str(UUID(int=draw(st.integers(0, 2**128 - 1))))
    if branch <= 2:
        return canonical
    if branch == 3:
        return canonical.upper() if any(c.isalpha() for c in canonical) else canonical + "x"
    if branch == 4:
        return draw(st.text(max_size=40))
    return draw(ANYTHING)


@st.composite
def bounded_text(draw: st.DrawFn, limit: int) -> object:
    branch = draw(st.integers(0, 5))
    if branch <= 2:
        return draw(
            st.text(
                alphabet=st.characters(codec="utf-8", categories=("L", "N", "P", "Zs")),
                min_size=1,
                max_size=limit,
            )
        )
    if branch == 3:
        return draw(st.text(min_size=limit + 1, max_size=limit + 20))
    if branch == 4:
        return draw(st.text(max_size=8))
    return draw(ANYTHING)


@st.composite
def attestations(draw: st.DrawFn) -> object:
    return True if draw(st.integers(0, 3)) else draw(ANYTHING)


def _accepted(record_id: object, actor: object, note: object, attested: object) -> bool:
    if attested is not True or type(record_id) is not str:
        return False
    try:
        if str(UUID(record_id)) != record_id:
            return False
    except ValueError:
        return False
    return (
        type(actor) is str
        and 0 < len(actor) <= MAX_ACTOR_LENGTH
        and actor.isprintable()
        and actor.strip() == actor
        and type(note) is str
        and 0 < len(note) <= MAX_NOTE_LENGTH
        and note.isprintable()
        and bool(note.strip())
    )


def _leaks(message: str, value: object) -> bool:
    return type(value) is str and len(value) >= 4 and value in message


@given(
    record_ids(),
    bounded_text(MAX_ACTOR_LENGTH),
    bounded_text(MAX_NOTE_LENGTH),
    attestations(),
)
def test_arguments_raise_only_tournament_error_and_never_echo(
    record_id: object, actor: object, note: object, attested: object
) -> None:
    try:
        _acknowledgement_arguments(record_id, actor, note, attested)
    except TournamentError as exc:
        assert not _accepted(record_id, actor, note, attested)
        message = str(exc)
        for value in (record_id, actor, note):
            assert not _leaks(message, value)
        assert exc.__cause__ is None
    else:
        assert _accepted(record_id, actor, note, attested)


@given(JSON)
def test_receipt_missing_reason_is_total_and_closed(response: Any) -> None:
    assert receipt_missing_reason(response) in get_args(ReceiptMissingReason)


@given(
    st.text(max_size=12),
    ANYTHING,
    ANYTHING,
    st.integers(0, 2),
)
def test_comment_post_failure_is_value_free(
    message: str, cause: Any, status: Any, which: int
) -> None:
    exc: BaseException
    if which == 0:
        exc = PosterContractError(message, cause_type=cause, http_status=status)
    elif which == 1:
        exc = ValueError(message)
    else:
        exc = TimeoutError(message)
    row = comment_post_failure(exc)
    assert set(row) == {"error_type", "cause_type", "http_status"}
    assert row["error_type"] == type(exc).__name__
    assert row["cause_type"] is None or (which == 0 and row["cause_type"] == cause)
    assert row["http_status"] is None or (which == 0 and type(row["http_status"]) is int)
    assert type(row["cause_type"]) in (str, type(None))
