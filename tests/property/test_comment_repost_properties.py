"""Property tests for the 429 repost rule (M1-380), over attempt histories."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any
from uuid import uuid4

from hypothesis import find, given
from hypothesis import strategies as st

from whiskeyjack_bot import tournament as whiskeyjack_tournament
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.tournament_state import StorageFailure, append

HISTORIES = st.lists(
    st.one_of(
        st.just(429),
        st.sampled_from([429.0, True, 408, 500, None, "429", "missing", "receipt", "killed"]),
    ),
    max_size=4,
)


def _all_refused(history: list[Any]) -> bool:
    return all(type(outcome) is int and outcome == 429 for outcome in history)


@given(
    history=HISTORIES,
)
def test_a_comment_is_refused_only_when_every_attempt_was_a_429(history: list[Any]) -> None:
    """Over attempt histories: one uncertain attempt anywhere closes reposting for good."""
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite3"
        initialize_ledger(path)
        conn = connect(path)
        try:
            for index, outcome in enumerate([429, *history]):
                append(conn, "comment_repost" if index else "comment_intent", "rec", {"n": index})
                if outcome == "missing":
                    append(conn, "comment_receipt_missing", "rec", {"reason": "no_id"})
                elif outcome == "receipt":
                    append(conn, "comment_receipt", "rec", {"comment_id": 1})
                elif outcome != "killed":
                    append(conn, "comment_post_failed", "rec", {"n": index, "http_status": outcome})
            assert whiskeyjack_tournament._comment_refused_unprocessed(conn, "rec") is (
                _all_refused(history)
            )
        finally:
            conn.close()


_ANY_JSON = st.recursive(
    st.one_of(
        st.none(),
        st.booleans(),
        st.integers(-9, 999),
        st.floats(allow_nan=False),
        st.text("ab[", max_size=3),
    ),
    lambda inner: st.one_of(
        st.lists(inner, max_size=2),
        st.dictionaries(
            st.sampled_from(["http_status", "text", "marker", "extra"]), inner, max_size=3
        ),
    ),
    max_leaves=5,
)
# Half the time, one extra field: the shape every other check lets through (review round 2).
JSON = st.one_of(
    _ANY_JSON,
    st.fixed_dictionaries(
        {"extra": st.one_of(st.sampled_from([float("inf"), float("-inf")]), _ANY_JSON)}
    ),
)


@given(
    kind=st.sampled_from(["comment_intent", "comment_repost", "comment_post_failed", "witness"]),
    stored=JSON,
)
def test_any_stored_history_decides_or_is_refused_and_never_posts(kind: str, stored: Any) -> None:
    """Review r1, B3. Whatever JSON a row holds, the repeat is refused or raises the module's own
    error; the poster below fails the test if it is ever asked to post."""

    class NeverPosts:
        def list_my_comments(self, *args: Any, **kwargs: Any) -> list[Any]:
            return []

    intent = {
        "account_id": 42,
        "post_id": 1,
        "marker": "[m]",
        "text": "x [m]",
        "is_private": True,
    }
    rows: list[tuple[str, Any]] = [("comment_intent", intent)]
    if kind == "comment_intent":
        # Patched onto a real intent when it can be, so the deeper checks are reached.
        rows = [(kind, {**intent, **stored} if type(stored) is dict else stored)]
        if rows == [(kind, intent)]:
            return
    elif kind == "comment_post_failed" and stored == {"http_status": 429}:
        return
    else:
        rows.append((kind, stored))
    if kind != "comment_post_failed":
        rows.append(("comment_post_failed", {"http_status": 429}))
    if kind == "witness":
        # Two attempts and one refusal, so this case cannot reach the POST either.
        rows.append(("comment_repost", {}))
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "ledger.sqlite3"
        initialize_ledger(path)
        conn = connect(path)
        try:
            for name, data in rows:
                # Raw, not `append`: the row is one SQLite accepts and the writer would refuse.
                # `1e999` is how valid JSON spells what Python reads as infinity.
                conn.execute(
                    "INSERT INTO tournament_events(event_id,kind,scope,data,created_at_utc) "
                    "VALUES(?,?,?,?,?)",
                    (
                        uuid4().hex,
                        name,
                        "rec",
                        json.dumps(data).replace("Infinity", "1e999"),
                        "2026-12-30T00:00:00+00:00",
                    ),
                )
            try:
                posted = whiskeyjack_tournament._repost_refused_comment(
                    conn,
                    Path(directory),
                    NeverPosts(),
                    "rec",
                    account_id=42,
                    post_id=1,
                    marker="[m]",
                    seen=[],
                )
            except StorageFailure as exc:
                assert str(exc) == "the stored comment history is malformed; nothing posted"
            else:
                assert posted is False
        finally:
            conn.close()


def test_the_json_strategy_reaches_an_overflowing_number() -> None:
    find(JSON, lambda value: type(value) is dict and value.get("extra") == float("inf"))


def test_the_strategy_reaches_both_answers() -> None:
    """Vacuity guard: several refusals in a row, and an uncertain attempt followed by a 429."""
    find(HISTORIES, lambda history: len(history) >= 2 and _all_refused(history))
    find(HISTORIES, lambda history: bool(history) and history[-1] == 429 and history[0] == 500)
