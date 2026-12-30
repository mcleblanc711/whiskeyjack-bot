"""Property tests for the 429 repost rule (M1-380), over attempt histories."""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from hypothesis import find, given
from hypothesis import strategies as st

from whiskeyjack_bot import tournament as whiskeyjack_tournament
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.tournament_state import append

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


def test_the_strategy_reaches_both_answers() -> None:
    """Vacuity guard: several refusals in a row, and an uncertain attempt followed by a 429."""
    find(HISTORIES, lambda history: len(history) >= 2 and _all_refused(history))
    find(HISTORIES, lambda history: bool(history) and history[-1] == 429 and history[0] == 500)
