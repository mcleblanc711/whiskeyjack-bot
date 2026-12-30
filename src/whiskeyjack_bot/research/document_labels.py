"""Write the publisher-class and resolution-source-match labels of stored documents (M1-369).

Two label sets, both on ``document_labels`` (022), both ex-ante facts about a document that move
no stored hash (D63):

- ``publisher_class`` -- the reviewed registry's class for the document's registrable domain,
  or ``unlabelled`` (:mod:`research.publishers`). The labeller string names the registry's
  version and the sha256 of its bytes.
- ``resolution_source_match`` -- whether the document's host is one the resolution criteria
  of its run's question name, by :func:`research.quality.matches_source_domain`, the rule
  ``missing_source_domains`` already applies. ``no_named_source`` when the question names
  none.

**Why the match is a document label, not a question label.** It depends on a document *and* a
question, and ``document_labels`` names only the document. It is sound because a document has
exactly one question: ``research_documents.document_id`` is the primary key and its
``retrieval_run_id`` is NOT NULL, and a run carries one ``question_id``. So the pair is
(document, its run's question), and that is what this module labels.

**Two writers, one rule.** :func:`label_checkpointed_runs` labels what one attempt stored:
``tournament.run_once`` and ``pipeline_live.run_live`` (the ``run`` command) call it once per
question, after the attempt and its checkpoints, with the question in hand. :func:`backfill` labels everything stored, taking each question's text from its forecast
records. Both call :func:`label_documents`, and both skip a document that a labelling by **the
same labeller string** already labelled under that set, so a second run writes nothing. A new
registry is a new labeller string, so it writes a new labelling.

**Which labelling is current.** :func:`current_publisher_class` ranks a document's
``publisher_class`` labellings by **registry version**, then time, then labelling id (review
round 1, B3). A backward clock step, or a stale checkout rerunning an older registry later,
cannot make an older registry's class current. It also refuses a ``publisher_class`` labelling
that was not written from a registry (B4).

**The per-attempt labeller cannot fail a poll.** Labels are a sidecar: nothing the forecast
needs reads them, and the back-fill writes whatever an attempt missed. :func:`label_run_documents`
runs outside the question's wall-clock phase, under a deadline of its own, and catches
everything, that deadline included. It never leaves its transaction open (round 2). On failure
it logs one constant line naming the exception class and returns ``None``.

**Never a model input (AC6).** ``forecast/inputs.py`` does not import this module or the labels
module; ``tests/unit/test_labels.py`` holds that statically and out of process.

Errors: :class:`DocumentLabellingError`, with constant messages. No message names a domain, a
URL, an id or a stored value; every wrap is ``from None``.
"""

from __future__ import annotations

import logging
from datetime import datetime
from contextlib import suppress
import re
import signal
import sqlite3
from collections import Counter
from contextlib import nullcontext
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, TypeVar

from whiskeyjack_bot.forecast.record import ForecastRecordError
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.labels import (
    PUBLISHER_CLASS_KEY,
    PUBLISHER_CLASS_SET,
    RESOLUTION_SOURCE_MATCH_KEY,
    RESOLUTION_SOURCE_MATCH_SET,
    Labeller,
    LabelError,
    append_document_labels,
    read_document_labellings,
)
from whiskeyjack_bot.lifecycle import LifecycleError, transaction
from whiskeyjack_bot.questions.model import CanonicalQuestion
from whiskeyjack_bot.research.publishers import (
    DEFAULT_REGISTRY_PATH,
    PublisherRegistry,
    PublisherRegistryError,
    load_registry,
    publisher_class,
)
from whiskeyjack_bot.research.quality import matches_source_domain, source_domains
from whiskeyjack_bot.timeouts import _PhaseExpired, phase_timeout

_LOGGER = logging.getLogger(__name__)

# The match rule's own version. It changes when ``matches_source_domain`` or
# ``source_domains`` changes what it answers, never for a registry edit.
RESOLUTION_SOURCE_MATCH_PROGRAM: Final = "resolution-source-match/v1"
_MATCH_LABELLER: Final = Labeller.program(RESOLUTION_SOURCE_MATCH_PROGRAM)

# One write transaction per batch in the back-fill: one fsync per batch, not per document.
BACKFILL_BATCH: Final = 200


class DocumentLabellingError(Exception):
    """Documents could not be labelled. Messages are constants and never echo a value."""


# The labeller string a publisher registry writes (``PublisherRegistry.labeller_program_version``),
# read back strictly: a version is a positive integer with no leading zero, and the sha256 is 64
# lower-case hex characters, as the registry produces them.
_REGISTRY_LABELLER: Final = re.compile(
    r"publisher-class-registry/v([1-9][0-9]*)/sha256:[0-9a-f]{64}"
)


def current_publisher_class(
    conn: sqlite3.Connection, document_id: str, *, label_set_version: int = 1
) -> tuple[str, str] | None:
    """The document's current class and the registry labeller that gave it, or ``None``.

    Current is the labelling from the **highest registry version**, then the latest
    ``created_at_utc``, then the highest ``labelling_id`` (review round 1, B3). The clock is
    only a tie-break within one registry: a correction that steps it back must not leave an
    older registry's class current, and a stale checkout rerunning an older registry later
    must not become current either.

    Every ``publisher_class`` labelling must have been written from a registry: a program
    labeller whose version is exactly ``publisher-class-registry/v<N>/sha256:<hex>``. The
    labels writer accepts any labeller for the set, so anything else is refused as
    :class:`DocumentLabellingError` rather than reported as a registry (round 1, B4). The
    message does not echo the labeller. Raises :class:`DocumentLabellingError` for every
    refusal, the verified reader's included.
    """
    try:
        labellings = read_document_labellings(
            conn, document_id, PUBLISHER_CLASS_SET, label_set_version=label_set_version
        )
    except LabelError:
        raise DocumentLabellingError(
            "the document's publisher_class labels could not be read"
        ) from None
    # The version is ranked as (digit count, digits): numeric order for any positive integer
    # without a leading zero, with no ``int()`` and so no conversion limit (round 2, finding 3).
    ranked: list[tuple[tuple[int, str], str, str, str, str]] = []
    for labelling in labellings:
        version = labelling.labeller.program_version
        matched = None if version is None else _REGISTRY_LABELLER.fullmatch(version)
        if matched is None or version is None:
            raise DocumentLabellingError(
                "a publisher_class labelling was not written from a publisher-class registry"
            )
        ranked.append(
            (
                (len(matched.group(1)), matched.group(1)),
                labelling.created_at_utc,
                labelling.labelling_id,
                labelling.as_dict()[PUBLISHER_CLASS_KEY],
                version,
            )
        )
    if not ranked:
        return None
    _, _, _, value, version = max(ranked)
    return value, version


def match_value(url: str, domains: tuple[str, ...]) -> str:
    """The ``resolution_source_match`` value of ``url`` against a question's named domains."""
    if not domains:
        return "no_named_source"
    return "match" if matches_source_domain(url, domains) else "no_match"


@dataclass(frozen=True)
class LabellingItem:
    """One stored document to label, and its question's named domains when they are known.

    ``domains`` is ``None`` when the question's text is not available, and then no match
    label is written: an unknown question is not a question that names nothing.
    """

    document_id: str
    canonical_url: str
    domains: tuple[str, ...] | None


@dataclass
class LabellingCounts:
    """What one labelling pass wrote, skipped and could not decide."""

    publisher_written: int = 0
    publisher_skipped: int = 0
    match_written: int = 0
    match_skipped: int = 0
    match_unavailable: int = 0
    classes: Counter[str] = field(default_factory=Counter)
    matches: Counter[str] = field(default_factory=Counter)

    def add(self, other: LabellingCounts) -> None:
        self.publisher_written += other.publisher_written
        self.publisher_skipped += other.publisher_skipped
        self.match_written += other.match_written
        self.match_skipped += other.match_skipped
        self.match_unavailable += other.match_unavailable
        self.classes.update(other.classes)
        self.matches.update(other.matches)


def _labelled_by(conn: sqlite3.Connection, document_id: str, label_set: str, program: str) -> bool:
    """Whether any labelling of ``document_id`` under ``label_set`` came from ``program``.

    A skip decision, not a fact anything reports: the labels themselves are only ever read
    back through :func:`labels.read_document_labels`, which verifies them.
    """
    row = conn.execute(
        "SELECT 1 FROM document_labels WHERE document_id = ? AND label_set = ? "
        "AND labeller_program_version = ? LIMIT 1",
        (document_id, label_set, program),
    ).fetchone()
    return row is not None


def label_documents(
    conn: sqlite3.Connection,
    items: Sequence[LabellingItem],
    registry: PublisherRegistry,
    *,
    dry_run: bool = False,
) -> LabellingCounts:
    """Label ``items`` under both sets in one write transaction; return the counts.

    A document already labelled under a set by the same labeller string is skipped for that
    set. With ``dry_run`` nothing is written and the counts say what would have been.
    Raises :class:`DocumentLabellingError` for every refusal, and then nothing of the batch
    is written.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise DocumentLabellingError("the ledger connection is not a sqlite3 connection")
    if not isinstance(registry, PublisherRegistry):
        raise DocumentLabellingError("the publisher registry is not a publisher registry")
    if type(dry_run) is not bool:
        raise DocumentLabellingError("dry_run must be a bool")
    if any(not isinstance(item, LabellingItem) for item in items):
        raise DocumentLabellingError("every item must be a LabellingItem")
    publisher_labeller = Labeller.program(registry.labeller_program_version)
    counts = LabellingCounts()
    # A dry run takes no write lock, so it can run against a read-only connection.
    scope = nullcontext() if dry_run else transaction(conn)
    try:
        with scope:
            for item in items:
                value = publisher_class(item.canonical_url, registry)
                counts.classes[value] += 1
                if _labelled_by(
                    conn,
                    item.document_id,
                    PUBLISHER_CLASS_SET,
                    registry.labeller_program_version,
                ):
                    counts.publisher_skipped += 1
                else:
                    counts.publisher_written += 1
                    if not dry_run:
                        append_document_labels(
                            conn,
                            document_id=item.document_id,
                            label_set=PUBLISHER_CLASS_SET,
                            label_set_version=registry.label_set_version,
                            labels={PUBLISHER_CLASS_KEY: value},
                            labeller=publisher_labeller,
                        )
                if item.domains is None:
                    counts.match_unavailable += 1
                    continue
                match = match_value(item.canonical_url, item.domains)
                counts.matches[match] += 1
                if _labelled_by(
                    conn,
                    item.document_id,
                    RESOLUTION_SOURCE_MATCH_SET,
                    RESOLUTION_SOURCE_MATCH_PROGRAM,
                ):
                    counts.match_skipped += 1
                    continue
                counts.match_written += 1
                if not dry_run:
                    append_document_labels(
                        conn,
                        document_id=item.document_id,
                        label_set=RESOLUTION_SOURCE_MATCH_SET,
                        label_set_version=1,
                        labels={RESOLUTION_SOURCE_MATCH_KEY: match},
                        labeller=_MATCH_LABELLER,
                    )
    except (LabelError, PublisherRegistryError, LifecycleError, sqlite3.Error):
        raise DocumentLabellingError("the documents could not be labelled") from None
    return counts


def _stored_items(
    conn: sqlite3.Connection, document_ids: Iterable[str] | None
) -> list[tuple[str, str, int | None]]:
    """``(document_id, canonical_url, question_id)`` for stored documents, typed strictly.

    Every stored document when ``document_ids`` is ``None``, else exactly those. A value read
    back out of the ledger is untrusted, so a row of the wrong shape is refused, not coerced.
    """
    query = (
        "SELECT d.document_id, d.canonical_url, r.question_id FROM research_documents d "
        "JOIN research_runs r ON r.retrieval_run_id = d.retrieval_run_id"
    )
    arguments: list[object] = []
    if document_ids is not None:
        wanted = list(document_ids)
        if any(type(document_id) is not str for document_id in wanted):
            raise DocumentLabellingError("every document id must be a string")
        if not wanted:
            return []
        query += f" WHERE d.document_id IN ({', '.join('?' for _ in wanted)})"
        arguments.extend(wanted)
    query += " ORDER BY d.document_id"
    try:
        rows = conn.execute(query, arguments).fetchall()
    except sqlite3.Error:
        raise DocumentLabellingError("the stored documents could not be read") from None
    result: list[tuple[str, str, int | None]] = []
    for row in rows:
        document_id, url, question_id = row
        if type(document_id) is not str or not document_id.strip() or type(url) is not str:
            raise DocumentLabellingError("a stored document row is not of the expected shape")
        if question_id is not None and type(question_id) is not int:
            raise DocumentLabellingError("a stored research run's question_id is not an integer")
        result.append((document_id, url, question_id))
    return result


# The labeller's own wall-clock bound (review round 1, B1). Labelling is local SQLite and one
# small YAML file, so this is generous; what matters is that it is its own phase, run after the
# question's phases and their checkpoints, never inside them.
LABEL_TIMEOUT_SECONDS: Final = 30.0


def label_new_documents(
    conn: sqlite3.Connection,
    document_ids: Sequence[str],
    question: CanonicalQuestion,
    *,
    registry_path: Path | str = DEFAULT_REGISTRY_PATH,
    timeout_seconds: float = LABEL_TIMEOUT_SECONDS,
) -> LabellingCounts | None:
    """Label just-stored documents with the question in hand. **Never raises.**

    See :func:`label_run_documents`, which the worker calls; this takes document ids.
    """
    return _best_effort(
        conn,
        lambda: _label_with_question(
            conn, _stored_items(conn, document_ids), question, registry_path
        ),
        timeout_seconds,
    )


def label_run_documents(
    conn: sqlite3.Connection,
    run_ids: Sequence[str],
    question: CanonicalQuestion,
    *,
    registry_path: Path | str = DEFAULT_REGISTRY_PATH,
    timeout_seconds: float = LABEL_TIMEOUT_SECONDS,
) -> LabellingCounts | None:
    """Label the documents of ``run_ids``. **Never raises.**

    :func:`label_checkpointed_runs` calls it once per question, after the attempt's phases have
    finished and their checkpoints are written (review round 1, B1). Labelling used to run on
    the persist path, inside the question's wall-clock phase: the phase's ``_PhaseExpired`` is a
    ``BaseException``, so a deadline that fell during labelling escaped the catch below and failed
    the question before its research checkpoint was written, and a retry could buy the evidence
    again. Now nothing the labeller does can touch the question's outcome. It runs under its own
    :func:`timeouts.phase_timeout`, and refuses to start while any other wall-clock phase is armed,
    because arming its own would cancel that phase's timer.

    On any failure -- a registry that cannot be read, a ledger refusal, its own deadline, a bug --
    it logs one line naming the exception class, never a value, and returns ``None``;
    ``label-documents`` writes what was missed. The breadth of the ``except`` is the point: a
    sidecar must not be able to fail a poll.
    """
    return _best_effort(
        conn,
        lambda: _label_with_question(
            conn, _stored_items(conn, _run_document_ids(conn, run_ids)), question, registry_path
        ),
        timeout_seconds,
    )


def label_checkpointed_runs(
    conn: sqlite3.Connection,
    question: CanonicalQuestion,
    now: datetime,
    *,
    artifact_root: Path,
    registry_path: Path | str = DEFAULT_REGISTRY_PATH,
) -> LabellingCounts | None:
    """Label the documents of the runs this attempt's checkpoints name. **Never raises.**

    Two passes, each best-effort on its own: this module's two sets, then AskNews's own signals
    from the run's stored artifact under ``artifact_root`` (M1-368). One failing does not stop
    the other. The counts returned are the first pass's.

    The runs are the ones named by the ``research_checkpoint`` and ``local_lens_checkpoint``
    events whose ``at`` is this attempt's ``now``, the rule the lens uses to decide that an
    attempt bought research. Both drivers call it once per question, after the attempt and
    outside every wall-clock phase: ``tournament.run_once`` (review round 1, B1) and
    ``pipeline_live.run_live``, the standalone ``run`` command (round 2, finding 2). A run that
    failed before its checkpoint, or research reused from an earlier attempt, is not named;
    the earlier attempt or ``label-documents`` labels those.
    """
    from whiskeyjack_bot.tournament_state import events, question_fingerprint

    at = now.isoformat()
    try:
        fingerprint = question_fingerprint(question)
        run_ids: set[str] = set()
        for kind, key in (
            ("research_checkpoint", "run_ids"),
            ("local_lens_checkpoint", "lens_run_ids"),
        ):
            for event in events(conn, kind, fingerprint):
                if event.get("at") == at and isinstance(event.get(key), list):
                    run_ids.update(value for value in event[key] if type(value) is str)
    except Exception as exc:  # noqa: BLE001 -- a sidecar must not fail the attempt
        _LOGGER.warning(
            "document labels were not written for this run (%s); label-documents will write them",
            type(exc).__name__,
        )
        return None
    if not run_ids:
        return None
    counts = label_run_documents(conn, sorted(run_ids), question, registry_path=registry_path)
    from whiskeyjack_bot.research.asknews_signals import label_runs

    _best_effort(
        conn, lambda: label_runs(conn, artifact_root, sorted(run_ids)), LABEL_TIMEOUT_SECONDS
    )
    return counts


def _label_with_question(
    conn: sqlite3.Connection,
    stored: Sequence[tuple[str, str, int | None]],
    question: CanonicalQuestion,
    registry_path: Path | str,
) -> LabellingCounts:
    registry = load_registry(registry_path)
    domains = source_domains(question)
    items = [LabellingItem(document_id, url, domains) for document_id, url, _ in stored]
    return label_documents(conn, items, registry)


_Result = TypeVar("_Result")


def _best_effort(
    conn: sqlite3.Connection, work: Callable[[], _Result], timeout_seconds: float
) -> _Result | None:
    """Run ``work`` under its own deadline; on any failure log one line and return ``None``."""
    own_transaction = False
    try:
        if signal.getitimer(signal.ITIMER_REAL)[0] > 0:
            raise DocumentLabellingError("another wall-clock phase is running")
        if conn.in_transaction:
            # The rollback below is only ours to run on a transaction we opened.
            raise DocumentLabellingError("the connection is already inside a transaction")
        own_transaction = True
        with phase_timeout(timeout_seconds):
            return work()
    except (Exception, _PhaseExpired) as exc:  # noqa: BLE001 -- deliberate: see the docstring
        # Review round 2, finding 1. ``transaction`` runs BEGIN before its ``try`` and COMMIT
        # after it, so a deadline landing at either edge leaves the transaction open, and the
        # worker's next write (its heartbeat) would ride in it and be lost. The timer is
        # disarmed by now (``phase_timeout``'s ``finally``), so this rollback cannot be cut short.
        if own_transaction and conn.in_transaction:
            with suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
        _LOGGER.warning(
            "document labels were not written for this run (%s); label-documents will write them",
            type(exc).__name__,
        )
        return None


def _run_document_ids(conn: sqlite3.Connection, run_ids: Sequence[str]) -> list[str]:
    """The ids of the documents ``run_ids`` stored. Values from the journal are untrusted."""
    wanted = list(run_ids)
    if any(type(run_id) is not str for run_id in wanted):
        raise DocumentLabellingError("every retrieval run id must be a string")
    if not wanted:
        return []
    try:
        rows = conn.execute(
            "SELECT document_id FROM research_documents WHERE retrieval_run_id IN "
            f"({', '.join('?' for _ in wanted)}) ORDER BY document_id",
            wanted,
        ).fetchall()
    except sqlite3.Error:
        raise DocumentLabellingError("the run's documents could not be listed") from None
    identifiers = [row[0] for row in rows]
    if any(type(identifier) is not str for identifier in identifiers):
        raise DocumentLabellingError("a stored document id is not text")
    return identifiers


def _question_domains(
    conn: sqlite3.Connection, question_ids: Iterable[int]
) -> dict[int, tuple[str, ...] | None]:
    """Each question's named domains, from its forecast records; ``None`` when not knowable.

    The ledger keeps a question's text only on its forecast records. A question with none has
    no stored text; one whose records disagree on the named domains has no single answer.
    Both are ``None``: the match label is not written rather than guessed.
    """
    result: dict[int, tuple[str, ...] | None] = {}
    for question_id in sorted(set(question_ids)):
        try:
            record_ids = [
                row[0]
                for row in conn.execute(
                    "SELECT record_id FROM forecast_records WHERE question_id = ? "
                    "ORDER BY record_id",
                    (question_id,),
                ).fetchall()
            ]
        except sqlite3.Error:
            raise DocumentLabellingError("the forecast records could not be read") from None
        named: set[tuple[str, ...]] = set()
        for record_id in record_ids:
            if type(record_id) is not str:
                raise DocumentLabellingError("a stored record id is not a string")
            try:
                record = read_forecast_record(conn, record_id)
            except ForecastRecordError:
                raise DocumentLabellingError("a stored forecast record does not verify") from None
            named.add(source_domains(record.question))
        result[question_id] = named.pop() if len(named) == 1 else None
    return result


@dataclass(frozen=True)
class BackfillSummary:
    """What :func:`backfill` did, for the operator. Counts and labels only, no document text."""

    documents: int
    publisher_class_written: int
    publisher_class_skipped: int
    resolution_source_match_written: int
    resolution_source_match_skipped: int
    resolution_source_match_unavailable: int
    classes: dict[str, int]
    matches: dict[str, int]
    registry_labeller: str
    dry_run: bool


def backfill(
    conn: sqlite3.Connection,
    registry: PublisherRegistry,
    *,
    dry_run: bool = False,
    batch_size: int = BACKFILL_BATCH,
) -> BackfillSummary:
    """Label every stored document under both sets; return what was written.

    Append-only and idempotent: a document already labelled by the same labeller string is
    skipped, so a second run writes nothing. Batches of ``batch_size`` documents, one write
    transaction each. Raises :class:`DocumentLabellingError`; a batch that fails writes
    nothing, and batches before it stay written (a rerun completes the rest).
    """
    if not isinstance(conn, sqlite3.Connection):
        raise DocumentLabellingError("the ledger connection is not a sqlite3 connection")
    if type(batch_size) is not int or batch_size < 1:
        raise DocumentLabellingError("batch_size must be a positive integer")
    stored = _stored_items(conn, None)
    domains = _question_domains(
        conn, (question_id for _, _, question_id in stored if question_id is not None)
    )
    items = [
        LabellingItem(document_id, url, None if question_id is None else domains.get(question_id))
        for document_id, url, question_id in stored
    ]
    total = LabellingCounts()
    for start in range(0, len(items), batch_size):
        total.add(
            label_documents(conn, items[start : start + batch_size], registry, dry_run=dry_run)
        )
    return BackfillSummary(
        documents=len(items),
        publisher_class_written=total.publisher_written,
        publisher_class_skipped=total.publisher_skipped,
        resolution_source_match_written=total.match_written,
        resolution_source_match_skipped=total.match_skipped,
        resolution_source_match_unavailable=total.match_unavailable,
        classes=dict(sorted(total.classes.items())),
        matches=dict(sorted(total.matches.items())),
        registry_labeller=registry.labeller_program_version,
        dry_run=dry_run,
    )
