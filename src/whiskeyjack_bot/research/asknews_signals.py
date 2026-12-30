"""Keep AskNews's own per-article signals as document labels (M1-368, D63 RQ6).

The adapter's ``_to_document`` drops the provider's language, country, page rank, reporting voice,
sentiment and bias, so they survive only in the raw artifact. This module copies them into
``document_labels`` under the ``asknews_signals`` set, exactly as the provider wrote them
(:func:`labels.provider_label` gives the stored form). They are ex-ante facts about a document,
and like every label they move no stored hash and reach no model input.

**One rule, two callers.** :func:`backfill` labels every stored AskNews document;
:func:`document_labels.label_checkpointed_runs` calls :func:`label_runs` for what an attempt just
stored, best-effort and outside the question's wall-clock phase. Both read the stored artifact, so
a live label and a back-filled one cannot differ, and both skip a document this labeller already
labelled.

**How a document finds its article.** By the run's artifact, the article URL and the content hash:
the pair the adapter keys its own duplicates on, with its own hash rule. The first article with the
pair is the one the adapter kept. A document with no such article is counted and gets no label.

**An artifact must name the run it is read for** (review round 1, B1): its envelope's run id,
question and provider are compared with the ledger's row, because a shared article would match
another run's artifact by URL and text.

**The artifact is untrusted provider JSON.** Every container is type-checked, and an entry of the
wrong shape is no article. Errors are :class:`document_labels.DocumentLabellingError` with constant
messages; no message carries a path, a URL or a value.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Final

from whiskeyjack_bot.labels import (
    ASKNEWS_SIGNALS_SET,
    ASKNEWS_SIGNALS_V1,
    MALFORMED_VALUE,
    MISSING_VALUE,
    Labeller,
    LabelError,
    append_document_labels,
    provider_label,
)
from whiskeyjack_bot.lifecycle import LifecycleError, transaction
from whiskeyjack_bot.research.artifacts import ArtifactError, read_raw_responses
from whiskeyjack_bot.research.asknews import _hash_source
from whiskeyjack_bot.research.document_labels import DocumentLabellingError, _labelled_by
from whiskeyjack_bot.research.hashing import ContentHashError, content_sha256

# Changes when the matching rule or the stored form does.
ASKNEWS_SIGNALS_PROGRAM: Final = "asknews-signals/v1"
_LABELLER: Final = Labeller.program(ASKNEWS_SIGNALS_PROGRAM)
_HASHED_FIELDS: Final = ("full_text", "summary", "eng_title", "title")


class SignalArtifactError(DocumentLabellingError):
    """An artifact this attempt stored could not be read, so its documents are not labelled."""


@dataclass
class SignalCounts:
    """What a pass wrote, skipped and could not label. Counts and field names only."""

    documents: int = 0
    written: int = 0
    skipped: int = 0
    unmatched: int = 0
    artifact_unreadable: int = 0
    missing: Counter[str] = field(default_factory=Counter)
    malformed: Counter[str] = field(default_factory=Counter)

    def as_dict(self) -> dict[str, object]:
        """For the operator's JSON. Not ``dataclasses.asdict``: it rebuilds a ``Counter`` from
        pairs, which counts the pairs."""
        return {
            "documents": self.documents,
            "written": self.written,
            "skipped": self.skipped,
            "unmatched": self.unmatched,
            "artifact_unreadable": self.artifact_unreadable,
            "missing": dict(sorted(self.missing.items())),
            "malformed": dict(sorted(self.malformed.items())),
        }

    def add(self, other: SignalCounts) -> None:
        self.documents += other.documents
        self.written += other.written
        self.skipped += other.skipped
        self.unmatched += other.unmatched
        self.artifact_unreadable += other.artifact_unreadable
        self.missing.update(other.missing)
        self.malformed.update(other.malformed)


def signal_labels(article: Mapping[str, Any]) -> dict[str, str]:
    """The six labels of one raw article: always every key, ``missing`` when it has no value."""
    return {
        key: provider_label(shape, article.get(key)) for key, shape in ASKNEWS_SIGNALS_V1.shapes
    }


def articles_by_identity(
    responses: Iterable[Mapping[str, Any]],
) -> dict[tuple[str, str], Mapping[str, Any]]:
    """Each raw article under its (URL, content hash), first occurrence kept."""
    found: dict[tuple[str, str], Mapping[str, Any]] = {}
    for response in responses:
        articles = response.get("as_dicts")
        if not isinstance(articles, list):
            continue
        for article in articles:
            if not isinstance(article, dict):
                continue
            url = article.get("article_url")
            hashed = {name: article.get(name) for name in _HASHED_FIELDS}
            if type(url) is not str or any(
                value is not None and type(value) is not str for value in hashed.values()
            ):
                continue
            try:
                digest = content_sha256(_hash_source(SimpleNamespace(**hashed)))
            except ContentHashError:
                continue
            found.setdefault((url, digest), article)
    return found


@dataclass(frozen=True)
class _Run:
    """One AskNews run as the ledger holds it; ``path`` and ``question_id`` are unchecked."""

    run_id: str
    question_id: object
    path: object


def _label_run(
    conn: sqlite3.Connection, artifact_root: Path, run: _Run, *, dry_run: bool
) -> SignalCounts:
    """Label one run's documents. An artifact that cannot be read is counted, never raised."""
    try:
        rows = conn.execute(
            "SELECT document_id, original_url, content_sha256 FROM research_documents "
            "WHERE retrieval_run_id = ? ORDER BY document_id",
            (run.run_id,),
        ).fetchall()
        if any(type(value) is not str for row in rows for value in row):
            raise DocumentLabellingError("a stored document row is not of the expected shape")
        waiting = [
            row
            for row in rows
            if not _labelled_by(conn, row[0], ASKNEWS_SIGNALS_SET, ASKNEWS_SIGNALS_PROGRAM)
        ]
    except sqlite3.Error:
        raise DocumentLabellingError("the stored documents could not be read") from None
    counts = SignalCounts(documents=len(rows), skipped=len(rows) - len(waiting))
    if not waiting:
        return counts
    if type(run.path) is not str or type(run.question_id) is not int:
        counts.artifact_unreadable = len(waiting)
        return counts
    try:
        responses = read_raw_responses(
            artifact_root, run.path, expected_run=(run.run_id, run.question_id, "asknews")
        )
    except ArtifactError:
        counts.artifact_unreadable = len(waiting)
        return counts
    articles = articles_by_identity(responses)
    try:
        # A dry run takes no write lock, so it can run against a read-only connection.
        with nullcontext() if dry_run else transaction(conn):
            for document_id, url, digest in waiting:
                article = articles.get((url, digest))
                if article is None:
                    counts.unmatched += 1
                    continue
                labels = signal_labels(article)
                counts.written += 1
                counts.missing.update(k for k, v in labels.items() if v == MISSING_VALUE)
                counts.malformed.update(k for k, v in labels.items() if v == MALFORMED_VALUE)
                if not dry_run:
                    append_document_labels(
                        conn,
                        document_id=document_id,
                        label_set=ASKNEWS_SIGNALS_SET,
                        label_set_version=ASKNEWS_SIGNALS_V1.version,
                        labels=labels,
                        labeller=_LABELLER,
                    )
    except (LabelError, LifecycleError, sqlite3.Error):
        raise DocumentLabellingError("the documents could not be labelled") from None
    return counts


def _asknews_runs(conn: sqlite3.Connection) -> list[_Run]:
    try:
        rows = conn.execute(
            "SELECT retrieval_run_id, question_id, raw_response_path FROM research_runs "
            "WHERE provider = 'asknews' ORDER BY retrieval_run_id"
        ).fetchall()
    except sqlite3.Error:
        raise DocumentLabellingError("the stored research runs could not be read") from None
    if any(type(row[0]) is not str for row in rows):
        raise DocumentLabellingError("a stored research run id is not text")
    return [_Run(*row) for row in rows]


def label_runs(
    conn: sqlite3.Connection, artifact_root: Path, run_ids: Sequence[str]
) -> SignalCounts:
    """Label the documents of the AskNews runs among ``run_ids``; other providers' are ignored.

    One transaction per run. Raises :class:`DocumentLabellingError` for every ledger refusal,
    and, once every run has had its turn, :class:`SignalArtifactError` if one recorded an
    artifact that could not be read, so the worker (through ``_best_effort``) logs it. A run
    with no path is not that: raw retention is switched off, which is configured.
    """
    wanted = set(run_ids)
    total, lost = SignalCounts(), False
    for run in _asknews_runs(conn):
        if run.run_id in wanted:
            counts = _label_run(conn, artifact_root, run, dry_run=False)
            lost = lost or (run.path is not None and counts.artifact_unreadable > 0)
            total.add(counts)
    if lost:
        raise SignalArtifactError("a stored artifact of this attempt could not be read")
    return total


def backfill(
    conn: sqlite3.Connection, artifact_root: Path, *, dry_run: bool = False
) -> SignalCounts:
    """Label every stored AskNews document from its run's artifact. Append-only, idempotent.

    A run whose artifact cannot be read is counted by its unlabelled documents and passed over,
    so one lost file does not stop the rest; a later run tries it again. Raises
    :class:`DocumentLabellingError` for a ledger refusal; runs before it stay labelled.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise DocumentLabellingError("the ledger connection is not a sqlite3 connection")
    total = SignalCounts()
    for run in _asknews_runs(conn):
        total.add(_label_run(conn, artifact_root, run, dry_run=dry_run))
    return total
