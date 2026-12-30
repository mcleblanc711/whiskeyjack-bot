"""Fetch resolution state for submitted forecasts and append it to the ledger (M4-801).

``whiskeyjack-bot ingest-resolutions`` is this module's only caller. It reads Metaculus and
writes the ledger; it never posts, never reads a submission flag, and makes no paid call.

**Which records.** Every forecast record whose lifecycle history reached ``submitted`` --
including records already ``resolved`` or ``scored``, because the platform can re-resolve or
retract after the record has moved. A record that was never posted is out of scope, and not
only for tidiness: Metaculus returns a resolution value only for a question the account
predicted on (``docs/openapi.yml``), so polling one would record ``withheld`` forever.

**One GET per post.** Records are grouped by ``post_id``, so a group post whose subquestions
were each forecast is fetched once, and every record reads the same payload observed at the
same instant. The fetch goes through the pinned SDK's ``get_question_by_post_id`` (D03),
whose read retry is kept as shipped -- a GET is idempotent.

**A settled record is re-read weekly, not every run (M4-810).** The platform can re-resolve
after the fact, so no record leaves the schedule; but refetching every post ever forecast grew
to 477 GETs and 40 minutes a run, past the unit's timeout. A post whose every record has stood
on one definitive observation for :data:`SETTLED_AFTER` is fetched in one of the
:data:`RECHECK_SLOTS` six-hour slots of a week, chosen by its id, and reads ``not_due`` in the
others. ``full=True`` or a question filter fetches it regardless.

**A deleted post is reported, not failed (M4-810).** Metaculus answers 404 for a post it has
removed, and no re-run can change that; two deleted test posts kept every run failing, and so
kept ``score`` from running at all, for twelve days. Such a record reads ``gone``. That reading
needs a witness: at least one other post must have been read in the same run. Without one a 404
is as likely to be a wrong base URL or a lost account, and stays a failure.
:func:`notify_gone` alerts for a tournament forecast that lost its resolution this way.

**Failures are per question.** A post that cannot be fetched or classified, and a record the
ledger refuses, are reported and skipped; the rest of the run proceeds. ``ingest-resolutions``
exits non-zero if anything was skipped, so a scheduled run cannot fail quietly.

**A withheld resolution is reported, not failed (M4-807).** ``withheld`` -- resolved, value
masked -- is an access fact and exits 0 (M4-801), so the schedule's pager never sees it. After
a run, :func:`withheld_records` reads which of the run's records currently stand on a
``withheld`` observation, and :func:`notify_withheld` sends one ``resolution_withheld`` push per
record through ``notify.emit``, whose per-record daily throttle bounds the repeats and which
absorbs every failure: the alert can never change an exit code.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Final, Literal

import requests
from forecasting_tools.helpers.metaculus_client import MetaculusClient

from whiskeyjack_bot.lifecycle import (
    LifecycleError,
    ResolutionWriteOutcome,
    StoredResolution,
    latest_resolution,
    record_resolution_observation,
)
from whiskeyjack_bot.notify import emit
from whiskeyjack_bot.report import TEST_TOURNAMENTS
from whiskeyjack_bot.resolution import DEFINITIVE_KINDS, ResolutionKind

# post_id -> the raw post payload, exactly as the API returned it.
FetchPost = Callable[[int], object]

IngestStatus = Literal["appended", "unchanged", "nothing_to_retract", "not_due", "gone", "failed"]

# How long a definitive observation must have stood before its post is read weekly instead of
# every run. The latest change the live ledger holds came 7.3 days after its record's first
# observation (read 2026-12-30, 414 resolved records); this is twice that.
SETTLED_AFTER: Final = timedelta(days=14)
# One week of the schedule's six-hour runs. A settled post is due in the one slot its id picks,
# so the recheck load is spread evenly and needs no stored state.
RECHECK_SLOTS: Final = 28
_SLOT_SECONDS: Final = 6 * 60 * 60

_GONE_DETAIL: Final = "Metaculus no longer has this post (HTTP 404)"


class ResolutionFetchError(Exception):
    """A Metaculus post could not be fetched, or came back in a shape with no payload.

    The message never carries the SDK's exception text: ``requests`` and the SDK both put
    URLs, response bodies and headers into theirs.
    """


class ResolutionPostGone(ResolutionFetchError):
    """Metaculus answered 404 for a post: it was deleted, or this account cannot see it."""


class ResolutionIngestError(Exception):
    """The set of records to resolve could not be read from the ledger."""


@dataclass(frozen=True)
class IngestResult:
    """What happened to one forecast record in one run.

    ``detail`` is a message from this package's own sanitized error types, set only when
    ``status`` is ``failed`` or ``gone``; it names rules and fields, never a payload value.
    """

    record_id: str
    question_id: int
    post_id: int | None
    status: IngestStatus
    kind: ResolutionKind | None = None
    scorable: bool | None = None
    moved_to_resolved: bool = False
    detail: str | None = None


def ingest_resolutions(
    conn: sqlite3.Connection,
    fetch_post: FetchPost,
    *,
    question_id: int | None = None,
    full: bool = False,
    clock: Callable[[], datetime] | None = None,
) -> tuple[IngestResult, ...]:
    """Fetch and record the resolution state of every submitted record, or of one question.

    ``full`` fetches settled posts too, whatever slot they fall in (M4-810).
    """
    if question_id is not None and (type(question_id) is not int or question_id < 1):
        raise ResolutionIngestError("question_id must be a positive integer")
    now = clock if clock is not None else _utcnow
    records = _submitted_records(conn, question_id)

    by_post: dict[int, list[tuple[str, int]]] = {}
    results: list[IngestResult] = []
    for record_id, record_question_id, post_id in records:
        if post_id is None:
            results.append(
                IngestResult(
                    record_id=record_id,
                    question_id=record_question_id,
                    post_id=None,
                    status="failed",
                    detail="the forecast record has no post_id to fetch",
                )
            )
            continue
        by_post.setdefault(post_id, []).append((record_id, record_question_id))

    started = now()
    read_any = False
    for post_id, members in by_post.items():
        if (
            question_id is None
            and not full
            and not _due(post_id, started)
            and all(_settled(conn, record_id, started) for record_id, _ in members)
        ):
            results.extend(
                IngestResult(
                    record_id=record_id,
                    question_id=record_question_id,
                    post_id=post_id,
                    status="not_due",
                )
                for record_id, record_question_id in members
            )
            continue
        try:
            payload = fetch_post(post_id)
        except ResolutionFetchError as exc:
            for record_id, record_question_id in members:
                results.append(
                    IngestResult(
                        record_id=record_id,
                        question_id=record_question_id,
                        post_id=post_id,
                        status="gone" if isinstance(exc, ResolutionPostGone) else "failed",
                        detail=str(exc),
                    )
                )
            continue
        read_any = True
        observed_at = now()
        for record_id, record_question_id in members:
            results.append(
                _record_one(conn, record_id, record_question_id, post_id, payload, observed_at)
            )
    if not read_any:
        # Nothing was read, so nothing shows the platform was answering for this account.
        results = [
            replace(result, status="failed") if result.status == "gone" else result
            for result in results
        ]
    return tuple(results)


def _due(post_id: int, moment: datetime) -> bool:
    """Whether a settled post's weekly slot is the one ``moment`` falls in."""
    return post_id % RECHECK_SLOTS == int(moment.timestamp()) // _SLOT_SECONDS % RECHECK_SLOTS


def _settled(conn: sqlite3.Connection, record_id: str, moment: datetime) -> bool:
    """Whether the record's latest observation is definitive and has stood long enough.

    An observation is appended only when it changes, so the latest row's own time is how long
    the current answer has stood. ``withheld`` and ``unresolved`` are never settled.
    """
    latest = _latest(conn, record_id)
    if latest is None or latest.kind not in DEFINITIVE_KINDS:
        return False
    try:
        observed = datetime.fromisoformat(latest.observed_at_utc)
        return moment - observed >= SETTLED_AFTER
    except (TypeError, ValueError):
        raise ResolutionIngestError(
            "a record's latest resolution has an unreadable observation time (detail "
            "withheld: it can echo stored values)"
        ) from None


def _latest(conn: sqlite3.Connection, record_id: str) -> StoredResolution | None:
    try:
        return latest_resolution(conn, record_id)
    except LifecycleError as exc:
        raise ResolutionIngestError(
            f"a record's latest resolution could not be read: {exc}"
        ) from None


@dataclass(frozen=True)
class WithheldRecord:
    """A record whose latest resolution observation is ``withheld``. Ledger identifiers only."""

    record_id: str
    question_id: int


def withheld_records(
    conn: sqlite3.Connection, results: tuple[IngestResult, ...]
) -> tuple[WithheldRecord, ...]:
    """The run's records that currently stand on a ``withheld`` observation, in result order.

    A **condition**, read from the ledger after the run, not the run's transitions: a record
    that went withheld on an earlier run reads ``unchanged`` with no kind on this one, and an
    alert keyed to the append alone would be sent once and lost if that one push failed.
    Every record in ``results`` is read, including one that failed this run -- its failure
    already exits non-zero, but what the ledger holds for it is still true.

    The read is :func:`lifecycle.latest_resolution`, which re-verifies both digests, so a row
    whose content no longer matches what was hashed is a :class:`ResolutionIngestError` --
    ``ingest-resolutions``' existing refusal -- and never reads as "nothing withheld".
    """
    found: list[WithheldRecord] = []
    seen: set[str] = set()
    for result in results:
        if result.record_id in seen:
            continue
        seen.add(result.record_id)
        latest = _latest(conn, result.record_id)
        if latest is not None and latest.kind == "withheld":
            found.append(WithheldRecord(record_id=result.record_id, question_id=result.question_id))
    return tuple(found)


def notify_withheld(found: tuple[WithheldRecord, ...]) -> None:
    """Send one ``resolution_withheld`` alert per record (M4-807).

    Keyed on the record, so each one is throttled on its own. The message carries the
    record's ledger identifiers and nothing read from the platform's payload -- no value, no
    title, no status text. ``emit`` absorbs every failure and is a no-op with no notifier
    installed, so this can never change what the command exits with.
    """
    for entry in found:
        emit(
            "resolution_withheld",
            subject=entry.record_id,
            title="whiskeyjack: a posted forecast's resolution is withheld",
            body=(
                f"Metaculus reports the question resolved but returns no value for it, so the "
                f"record cannot be scored. record={entry.record_id} "
                f"question={entry.question_id}. The platform unmasks a resolution for a "
                f"question the account predicted on; if every resolved record reads withheld, "
                f"the account cannot see its own resolutions (runbook step 6)."
            ),
        )


def unresolved_gone_records(
    conn: sqlite3.Connection, results: tuple[IngestResult, ...]
) -> tuple[IngestResult, ...]:
    """The run's ``gone`` tournament records that hold no definitive resolution, in order.

    These are attribution losses: a forecast was posted and its outcome can no longer be read.
    A record resolved before its post disappeared lost nothing, and one on a Metaculus test
    area was never going to be scored; neither is worth a daily reminder.
    """
    found: list[IngestResult] = []
    for result in results:
        if result.status != "gone":
            continue
        latest = _latest(conn, result.record_id)
        if latest is not None and latest.kind in DEFINITIVE_KINDS:
            continue
        if _tournament_of(conn, result.record_id) not in TEST_TOURNAMENTS:
            found.append(result)
    return tuple(found)


def notify_gone(found: tuple[IngestResult, ...]) -> None:
    """Send one ``resolution_post_gone`` alert per record (M4-810).

    The same contract as :func:`notify_withheld`: ledger identifiers only, throttled per
    record, and never able to change an exit code.
    """
    for entry in found:
        emit(
            "resolution_post_gone",
            subject=entry.record_id,
            title="whiskeyjack: a posted forecast's question is gone",
            body=(
                f"Metaculus answers 404 for a post this account forecast on, so its "
                f"resolution can no longer be read and the record cannot be scored. "
                f"record={entry.record_id} question={entry.question_id}. Open the post as "
                f"the bot account to see whether it was deleted or made private (runbook "
                f"step 6)."
            ),
        )


def _tournament_of(conn: sqlite3.Connection, record_id: str) -> str | None:
    try:
        row = conn.execute(
            "SELECT tournament_id FROM forecast_records WHERE record_id = ?", (record_id,)
        ).fetchone()
    except sqlite3.Error:
        raise ResolutionIngestError(
            "a forecast record's tournament could not be read (detail withheld: a database "
            "message can echo stored values)"
        ) from None
    return row[0] if row is not None and type(row[0]) is str else None


def sdk_post_fetcher(client: MetaculusClient) -> FetchPost:
    """Adapt the pinned SDK's ``get_question_by_post_id`` into a :data:`FetchPost`.

    ``unpack_subquestions`` so a group post returns rather than raising; every question the
    SDK builds from one post carries a deep copy of that post as ``api_json``, including the
    full ``group_of_questions``, so the first one is the whole payload and the classifier
    selects the subquestion by id. The SDK's parse runs, and a payload it cannot parse is a
    fetch failure: that is the same payload the forecasting pipeline would have refused.
    """

    def fetch(post_id: int) -> object:
        try:
            fetched = client.get_question_by_post_id(
                post_id, group_question_mode="unpack_subquestions"
            )
        except Exception as exc:
            if _http_status(exc) == 404:
                raise ResolutionPostGone(_GONE_DETAIL) from None
            raise ResolutionFetchError(
                "the Metaculus post could not be fetched or parsed (detail withheld: the "
                "SDK's message can carry URLs and response content)"
            ) from None
        question = fetched[0] if isinstance(fetched, list) and fetched else fetched
        payload = getattr(question, "api_json", None)
        if type(payload) is not dict or not payload:
            raise ResolutionFetchError("the Metaculus post came back with no payload")
        return payload

    return fetch


def _http_status(exc: BaseException) -> int | None:
    """The status code of an SDK fetch failure, or ``None``. Reads no text.

    The pinned SDK re-raises ``requests``' ``HTTPError`` as a new one built from a message
    alone, so the response is on the original, its ``__cause__``.
    """
    for error in (exc, exc.__cause__):
        if isinstance(error, requests.exceptions.HTTPError) and error.response is not None:
            code = error.response.status_code
            return code if type(code) is int else None
    return None


def _record_one(
    conn: sqlite3.Connection,
    record_id: str,
    question_id: int,
    post_id: int,
    payload: object,
    observed_at: datetime,
) -> IngestResult:
    try:
        write = record_resolution_observation(
            conn, record_id=record_id, source_response=payload, observed_at=observed_at
        )
    except LifecycleError as exc:
        return IngestResult(
            record_id=record_id,
            question_id=question_id,
            post_id=post_id,
            status="failed",
            detail=str(exc),
        )
    outcome: ResolutionWriteOutcome = write.outcome
    stored = write.stored
    return IngestResult(
        record_id=record_id,
        question_id=question_id,
        post_id=post_id,
        status=outcome,
        kind=None if stored is None else stored.kind,
        scorable=None if stored is None else stored.scorable,
        moved_to_resolved=write.event is not None,
    )


def _submitted_records(
    conn: sqlite3.Connection, question_id: int | None
) -> list[tuple[str, int, int | None]]:
    try:
        rows = conn.execute(
            "SELECT f.record_id, f.question_id, f.post_id FROM forecast_records f "
            "WHERE EXISTS (SELECT 1 FROM lifecycle_events e "
            "              WHERE e.forecast_record_id = f.record_id "
            "                AND e.to_status = 'submitted') "
            "  AND (? IS NULL OR f.question_id = ?) "
            "ORDER BY f.post_id, f.question_id, f.record_id",
            (question_id, question_id),
        ).fetchall()
    except sqlite3.Error:
        raise ResolutionIngestError(
            "the ledger's submitted records could not be read (detail withheld: a database "
            "message can echo stored values)"
        ) from None
    records: list[tuple[str, int, int | None]] = []
    for row in rows:
        record_id, record_question_id, post_id = row[0], row[1], row[2]
        if (
            type(record_id) is not str
            or type(record_question_id) is not int
            or (post_id is not None and type(post_id) is not int)
        ):
            raise ResolutionIngestError(
                "a stored forecast record has a malformed identifier (detail withheld: it can "
                "echo stored values)"
            )
        records.append((record_id, record_question_id, post_id))
    return records


def _utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)
