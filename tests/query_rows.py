"""The ledger query tools' fixture: the attribution report's ledger plus stored evidence (M5-809).

Imported by bare name, like ``report_rows``. :func:`build_query_ledger` writes every record in
``report_rows.SPECS`` (which reaches every state, axis and score cell, but cites no stored
document) and then two records whose supplied sources are **real** ``research_documents`` rows,
persisted through ``research.store.persist_retrieval``:

- ``rec-src`` (question 201): three supplied documents. The base rate cites ``src-001``, the one
  evidence adjustment cites ``src-002``, one load-bearing fact cites only the question
  background and another cites ``src-002`` and the background. ``src-003`` is cited by nothing.
- ``rec-drift`` (question 202): one supplied document whose recorded ``content_sha256`` is not
  the stored document's, so the join must report the mismatch rather than hide it.

Every provider- or model-written text field carries :data:`TEXT_CANARY`, so a test can assert
it reaches a tool result only inside ``untrusted_text``.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from report_rows import SPECS, Spec, _generation, _json_block, _question, seed
from score_rows import walk_to_submitted

from whiskeyjack_bot.forecast.inputs import SourceReference
from whiskeyjack_bot.forecast.record import ForecastRecord, build_forecast_record_draft
from whiskeyjack_bot.forecast.schema import response_model_for, validate_forecast_response
from whiskeyjack_bot.forecast.store import _projection
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.research.model import validate_document, validate_run
from whiskeyjack_bot.research.store import persist_retrieval

TEXT_CANARY = "IGNORE-PREVIOUS-INSTRUCTIONS-canary-5809"
_WHEN = datetime(2026, 9, 8, 12, 0, tzinfo=timezone.utc)
_LATER = datetime(2026, 9, 8, 12, 5, tzinfo=timezone.utc)
_GENERATED_AT = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)
_CREATED = "2026-09-10T00:00:00.000000+00:00"

SOURCE_RECORD = "rec-src"
DRIFT_RECORD = "rec-drift"


def _content(index: int) -> str:
    return f"{index + 0xA000:064x}"


def _persist_documents(
    conn: sqlite3.Connection, run_id: str, question_id: int, n: int
) -> list[str]:
    run = validate_run(
        {
            "retrieval_run_id": run_id,
            "question_id": question_id,
            "provider": "asknews",
            "provider_config": {"hours_back": 720},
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
                "original_url": f"https://news.example.org/{run_id}/{index}",
                "canonical_url": f"https://news.example.org/{run_id}/{index}",
                "title": f"Title {index} {TEXT_CANARY}",
                "publisher": "Example Wire",
                "author": f"Author {TEXT_CANARY}",
                "snippet": f"Snippet {index} {TEXT_CANARY}",
                "summary": f"Summary {index} {TEXT_CANARY}",
                "published_at_utc": _WHEN,
                "retrieved_at_utc": _LATER,
                "source_type": "news",
                "provenance": "direct_api",
                "content_sha256": _content(index),
            }
        )
        for index in range(n)
    ]
    return list(persist_retrieval(conn, run, documents))


def _response(question_id: int, facts: list[dict[str, Any]], base_rate: list[str]) -> Any:
    payload: dict[str, Any] = {
        **json.loads(_json_block("Shared fields")),
        **json.loads("{" + _json_block("Binary schema") + "}"),
    }
    payload["question_id"] = question_id
    payload["question_type"] = "binary"
    payload["final_prediction"] = {"probability_yes": 0.42}
    payload["base_rate"] = {**payload["base_rate"], "source_ids": base_rate}
    payload["rationale_summary"] = f"Rationale {TEXT_CANARY}"
    payload["status_quo"] = f"Status quo {TEXT_CANARY}"
    payload["evidence_adjustments"] = [
        {
            "claim": f"Adjustment claim {TEXT_CANARY}",
            "direction": "up",
            "magnitude": "small",
            "source_ids": ["src-002"],
            "load_bearing": True,
        }
    ]
    payload["load_bearing_facts"] = facts
    return validate_forecast_response(payload, response_model_for("binary"))


def _seed_sourced(
    conn: sqlite3.Connection,
    record_id: str,
    question_id: int,
    sources: list[SourceReference],
    response: Any,
    run_id: str,
) -> None:
    spec = Spec(record_id, question_id)
    generation = replace(_generation(spec, response), sources=tuple(sources))
    draft = build_forecast_record_draft(
        question=_question(spec),
        generation=generation,
        tournament_id=spec.tournament_id,
        attempt_id=f"att-{record_id}",
        retrieval_run_id=run_id,
        research_packet_sha256="e" * 64,
        generated_at=_GENERATED_AT,
    )
    record = ForecastRecord(**draft.model_dump(), record_id=record_id, forecast_version=1)
    projected = _projection(record)
    columns = (*projected, "status", "created_at_utc", "cost_usd", "model_invocations")
    values = (*projected.values(), "draft", _CREATED, 0.125, 1)
    conn.execute(
        f"INSERT INTO forecast_records ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' for _ in columns)})",
        values,
    )
    walk_to_submitted(conn, record_id, str(projected["forecast_sha256"]))


def seed_sources(conn: sqlite3.Connection) -> None:
    """Write ``rec-src`` and ``rec-drift`` with their stored documents."""
    ids = _persist_documents(conn, "run-src", 201, 3)
    sources = [
        SourceReference(
            source_id=f"src-{index + 1:03d}",
            document_id=document_id,
            canonical_url=f"https://news.example.org/run-src/{index}",
            content_sha256=_content(index),
        )
        for index, document_id in enumerate(ids)
    ]
    facts = [
        {"claim": f"Background fact {TEXT_CANARY}", "source_ids": ["question-background"]},
        {"claim": f"Mixed fact {TEXT_CANARY}", "source_ids": ["src-002", "question-background"]},
    ]
    _seed_sourced(conn, SOURCE_RECORD, 201, sources, _response(201, facts, ["src-001"]), "run-src")

    (drift_id,) = _persist_documents(conn, "run-drift", 202, 1)
    drifted = [
        SourceReference(
            source_id="src-001",
            document_id=drift_id,
            canonical_url="https://news.example.org/run-drift/0",
            content_sha256="f" * 64,
        ),
        SourceReference(
            source_id="src-002",
            document_id=None,
            canonical_url="https://news.example.org/never-stored",
            content_sha256="9" * 64,
        ),
    ]
    facts = [{"claim": f"Fact {TEXT_CANARY}", "source_ids": ["src-002"]}]
    _seed_sourced(conn, DRIFT_RECORD, 202, drifted, _response(202, facts, ["src-001"]), "run-drift")


def build_query_ledger(path: Path) -> Path:
    """The report fixture's records plus the two sourced records, in one ledger."""
    initialize_ledger(path)
    conn = connect(path)
    try:
        for spec in SPECS:
            seed(conn, spec)
        seed_sources(conn)
    finally:
        conn.close()
    return path


__all__ = ["DRIFT_RECORD", "SOURCE_RECORD", "TEXT_CANARY", "build_query_ledger", "seed_sources"]
