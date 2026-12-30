"""Property tests for the weekly recheck slot (M4-810).

The slot is the only thing between a settled record and never being read again, so the claim
is coverage: any 28 consecutive six-hour runs read every post exactly once.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from hypothesis import given
from hypothesis import strategies as st

from whiskeyjack_bot.resolution_ingest import RECHECK_SLOTS, _due

MOMENTS = st.datetimes(
    min_value=datetime(2026, 1, 1),
    max_value=datetime(2100, 1, 1),
    timezones=st.sampled_from(
        [timezone.utc, timezone(timedelta(hours=-6)), timezone(timedelta(hours=5, minutes=45))]
    ),
)


@given(post_id=st.integers(1, 2**63 - 1), start=MOMENTS)
def test_every_week_of_runs_reads_every_post_exactly_once(post_id: int, start: datetime) -> None:
    runs = [_due(post_id, start + timedelta(hours=6) * run) for run in range(RECHECK_SLOTS)]
    assert runs.count(True) == 1


@given(post_id=st.integers(1, 2**63 - 1), moment=MOMENTS)
def test_the_slot_is_the_instant_and_not_its_spelling(post_id: int, moment: datetime) -> None:
    assert _due(post_id, moment) == _due(post_id, moment.astimezone(timezone.utc))


@given(first=st.integers(1, 10**9), moment=MOMENTS)
def test_the_recheck_load_is_spread_evenly(first: int, moment: datetime) -> None:
    """Consecutive ids -- how Metaculus numbers a round -- land in different slots."""
    batch = range(first, first + RECHECK_SLOTS)
    assert sum(_due(post_id, moment) for post_id in batch) == 1
