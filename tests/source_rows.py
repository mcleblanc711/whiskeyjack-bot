"""The sources block's fixture: the query ledger plus records that reach every bucket (M5-807).

Imported by bare name, like ``report_rows`` and ``query_rows``. :func:`build_source_ledger` writes
everything :func:`query_rows.build_query_ledger` writes and then three more records, so
that a partition test over it cannot pass vacuously (two providers, both reserved buckets, a
cited and an uncited document of each provider, and every background reading):

- ``report_rows.SPECS`` -- every record supplied two **unstored** sources (``document_id`` null),
  both cited; the scored records live here, so score cells are populated.
- ``rec-src`` (``query_rows``) -- three asknews documents, two cited and one not; one
  load-bearing fact is background-only and one is mixed, so its reading is ``some``.
- ``rec-drift`` (``query_rows``) -- a stored document whose recorded hash is not the stored
  one (**hash_mismatch**, cited) and a never-stored source (**unstored**, cited).
- ``rec-mixed`` (question 203) -- one asknews document (cited), two exa documents (one cited,
  one not), and a ``document_id`` the store does not hold (**unstored**, uncited). Every
  load-bearing fact cites only the background: reading ``all``.
- ``rec-exa`` (question 204) -- an exa document whose bytes equal ``rec-mixed``'s cited exa
  document (so ``distinct_cited`` is less than ``cited``), a second exa document (cited), and an
  asknews document nobody cites. Its load-bearing fact cites a document: reading ``none``.
- ``rec-bare`` (question 205) -- supplied nothing, no load-bearing fact (reading ``none``, not
  ``all``), and **scored**: the one included scored record without a cited document of any
  bucket, so every row's ``without_cited`` score cells are populated.

Every provider-written text field carries :data:`query_rows.TEXT_CANARY`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from query_rows import TEXT_CANARY, _response, _seed_sourced, seed_sources
from report_rows import FIRST_OBSERVED, FIRST_SCORED, SPECS, Spec, _observe, seed

from whiskeyjack_bot.lifecycle import record_local_scores, record_platform_scores

from whiskeyjack_bot.forecast.inputs import SourceReference
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.research.model import validate_document, validate_run
from whiskeyjack_bot.research.store import persist_retrieval

MIXED_RECORD = "rec-mixed"
EXA_RECORD = "rec-exa"
BARE_RECORD = "rec-bare"
MISSING_DOCUMENT_ID = "doc-not-in-the-store"

_WHEN = "2026-09-08T12:00:00+00:00"
_LATER = "2026-09-08T12:05:00+00:00"


def _hash(seed_value: int) -> str:
    return f"{seed_value + 0xB000:064x}"


def _persist(
    conn: sqlite3.Connection, run_id: str, question_id: int, provider: str, contents: list[int]
) -> list[str]:
    run = validate_run(
        {
            "retrieval_run_id": run_id,
            "question_id": question_id,
            "provider": provider,
            "provider_config": {},
            "queries": [f"query {TEXT_CANARY}"],
            "started_at_utc": _WHEN,
            "completed_at_utc": _LATER,
            "freshness_cutoff_utc": None,
            "cost_usd": None,
        }
    )
    documents = [
        validate_document(
            {
                "retrieval_run_id": run_id,
                "original_url": f"https://{provider}.example.org/{run_id}/{index}",
                "canonical_url": f"https://{provider}.example.org/{run_id}/{index}",
                "title": f"Title {index} {TEXT_CANARY}",
                "publisher": f"Publisher {TEXT_CANARY}",
                "author": f"Author {TEXT_CANARY}",
                "snippet": f"Snippet {index} {TEXT_CANARY}",
                "summary": f"Summary {index} {TEXT_CANARY}",
                "published_at_utc": _WHEN,
                "retrieved_at_utc": _LATER,
                "source_type": "news",
                "provenance": "direct_api",
                "content_sha256": _hash(content),
            }
        )
        for index, content in enumerate(contents)
    ]
    return list(persist_retrieval(conn, run, documents))


def _reference(source_id: str, document_id: str | None, url: str, content: int) -> SourceReference:
    return SourceReference(
        source_id=source_id,
        document_id=document_id,
        canonical_url=f"{url}?headline-{TEXT_CANARY}",
        content_sha256=_hash(content),
    )


def seed_source_census(conn: sqlite3.Connection) -> None:
    """Write ``rec-mixed``, ``rec-exa`` (with their stored documents) and ``rec-bare``."""
    (asknews_id,) = _persist(conn, "run-mixed-asknews", 203, "asknews", [1])
    exa_cited, exa_uncited = _persist(conn, "run-mixed-exa", 203, "exa", [2, 3])
    sources = [
        _reference("src-001", asknews_id, "https://asknews.example.org/a", 1),
        _reference("src-002", exa_cited, "https://exa.example.org/b", 2),
        _reference("src-003", exa_uncited, "https://exa.example.org/c", 3),
        _reference("src-004", MISSING_DOCUMENT_ID, "https://nowhere.example.org/d", 4),
    ]
    facts: list[dict[str, Any]] = [
        {"claim": f"Background fact {TEXT_CANARY}", "source_ids": ["question-background"]},
        {"claim": f"Background again {TEXT_CANARY}", "source_ids": ["question-background"]},
    ]
    # `_response` cites src-002 from its one evidence adjustment; the base rate cites src-001.
    response = _response(203, facts, ["src-001"])
    _seed_sourced(conn, MIXED_RECORD, 203, sources, response, "run-mixed-asknews")

    exa_same_bytes, exa_other = _persist(conn, "run-exa", 204, "exa", [2, 5])
    (asknews_uncited,) = _persist(conn, "run-exa-asknews", 204, "asknews", [6])
    sources = [
        _reference("src-001", exa_same_bytes, "https://exa.example.org/e", 2),
        _reference("src-002", exa_other, "https://exa.example.org/f", 5),
        _reference("src-003", asknews_uncited, "https://asknews.example.org/g", 6),
    ]
    facts = [{"claim": f"Document fact {TEXT_CANARY}", "source_ids": ["src-001"]}]
    _seed_sourced(conn, EXA_RECORD, 204, sources, _response(204, facts, ["src-001"]), "run-exa")

    bare = _response(205, [], [])
    bare = bare.model_copy(update={"evidence_adjustments": []})
    _persist(conn, "run-bare", 205, "asknews", [])  # a run that returned nothing
    _seed_sourced(conn, BARE_RECORD, 205, [], bare, "run-bare")
    _observe(conn, Spec(BARE_RECORD, 205), "yes", 12.5, FIRST_OBSERVED)
    record_local_scores(conn, record_id=BARE_RECORD, computed_at=FIRST_SCORED)
    record_platform_scores(conn, record_id=BARE_RECORD, computed_at=FIRST_SCORED)


def build_source_ledger(path: Path) -> Path:
    """The query fixture's records plus ``rec-mixed``, ``rec-exa`` and ``rec-bare``."""
    initialize_ledger(path)
    conn = connect(path)
    try:
        for spec in SPECS:
            seed(conn, spec)
        seed_sources(conn)
        seed_source_census(conn)
    finally:
        conn.close()
    return path


__all__ = [
    "BARE_RECORD",
    "EXA_RECORD",
    "MISSING_DOCUMENT_ID",
    "MIXED_RECORD",
    "build_source_ledger",
    "seed_source_census",
]
