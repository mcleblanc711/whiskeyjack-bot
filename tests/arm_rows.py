"""Shared seed for ``forecast_arms`` tests (M1-614): a real paired record, packet and arm record.

Imported by bare name (``from arm_rows import ...``) from both ``tests/unit`` and
``tests/property``, like ``score_rows``, and self-contained for the reason that file gives: a
helper must not lean on ``tests/unit/records.py`` resolving. Every record is built by the real
draft assembler and the paired record is written through ``store._projection``, so its columns
cannot drift from what ``read_forecast_record`` checks.
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from whiskeyjack_bot.forecast.generate import ForecastGeneration, ModelSettings
from whiskeyjack_bot.forecast.inputs import SourceReference
from whiskeyjack_bot.forecast.record import ForecastRecord, build_forecast_record_draft
from whiskeyjack_bot.forecast.schema import response_model_for, validate_forecast_response
from whiskeyjack_bot.forecast.store import _projection
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.questions.model import CanonicalBinaryQuestion
from whiskeyjack_bot.research.model import validate_run
from whiskeyjack_bot.research.packet import ResearchPacket, build_packet, packet_sha256

_PROMPT = (Path(__file__).resolve().parents[1] / "prompts" / "forecaster.md").read_text(
    encoding="utf-8"
)
GENERATED_AT = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)
CREATED = "2026-11-30T12:00:00.000000+00:00"
QUESTION_ID = 100
TOURNAMENT = "minibench"
RUN_ID = "run-arm"
PAIRED_ID = "rec-paired"
PROMPT_VERSION = "1.1.0"
PROMPT_SHA = "b" * 64


def _json_block(heading: str) -> str:
    body = _PROMPT.split(f"\n## {heading}\n", 1)[1]
    match = re.search(r"```json\n(.*?)\n```", body, re.DOTALL)
    assert match is not None, heading
    return match.group(1)


def _generation(question_id: int, probability_yes: float, prompt_version: str) -> Any:
    payload: dict[str, Any] = {
        **json.loads(_json_block("Shared fields")),
        **json.loads("{" + _json_block("Binary schema") + "}"),
    }
    payload["question_id"] = question_id
    payload["final_prediction"] = {"probability_yes": probability_yes}
    forecast = validate_forecast_response(payload, response_model_for("binary"))
    return ForecastGeneration(
        forecast=forecast,
        settings=ModelSettings(
            provider="openrouter",
            name="openrouter/test-model",
            temperature=0.1,
            max_output_tokens=2048,
            timeout_seconds=60.0,
            allowed_tries=2,
            prompt_version=prompt_version,
            prompt_sha256=PROMPT_SHA,
        ),
        sources=tuple(
            SourceReference(
                source_id=source_id,
                document_id=None,
                canonical_url=f"https://example.test/{source_id}",
                content_sha256="c" * 64,
            )
            for source_id in ("src-001", "src-002")
        ),
        request="the rendered reasoning packet",
        raw_responses=("{}",),
        invocations=1,
        repair_attempted=False,
        cost_usd=None,
        failure_code=None,
        failure_problems=(),
    )


def packet(question_id: int = QUESTION_ID, run_ids: tuple[str, ...] = (RUN_ID,)) -> ResearchPacket:
    """A real, validated packet of empty runs: its digest is what a record stamps."""
    runs = [
        validate_run(
            {
                "retrieval_run_id": run_id,
                "question_id": question_id,
                "provider": "asknews",
                "provider_config": {"hours_back": 720},
                "queries": ["the thing"],
                "started_at_utc": GENERATED_AT,
                "completed_at_utc": GENERATED_AT,
            }
        )
        for run_id in run_ids
    ]
    return build_packet(question_id, runs, [])


def record(
    record_id: str,
    *,
    packet_: ResearchPacket | None = None,
    question_id: int = QUESTION_ID,
    tournament_id: str = TOURNAMENT,
    retrieval_run_id: str = RUN_ID,
    probability_yes: float = 0.7,
    prompt_version: str = PROMPT_VERSION,
    forecast_version: int = 1,
    parent_record_id: str | None = None,
) -> ForecastRecord:
    """A validated record whose packet digest is ``packet_``'s (the default packet's if None)."""
    shown = packet_ if packet_ is not None else packet(question_id)
    draft = build_forecast_record_draft(
        question=CanonicalBinaryQuestion(
            question_id=question_id, post_id=question_id + 1, title="Will the thing happen?"
        ),
        generation=_generation(question_id, probability_yes, prompt_version),
        tournament_id=tournament_id,
        attempt_id=f"att-{record_id}",
        retrieval_run_id=retrieval_run_id,
        research_packet_sha256=packet_sha256(shown),
        generated_at=GENERATED_AT,
    )
    return ForecastRecord(
        **draft.model_dump(),
        record_id=record_id,
        forecast_version=forecast_version,
        parent_record_id=parent_record_id,
    )


def seed_paired(
    conn: sqlite3.Connection,
    record_id: str = PAIRED_ID,
    *,
    question_id: int = QUESTION_ID,
    tournament_id: str = TOURNAMENT,
) -> ForecastRecord:
    """Store a real draft forecast record (and the run it cites) and return it."""
    conn.execute(
        "INSERT OR IGNORE INTO research_runs (retrieval_run_id, provider, question_id, "
        "started_at_utc, created_at_utc) VALUES (?, 'asknews', ?, ?, ?)",
        (RUN_ID, question_id, CREATED, CREATED),
    )
    stored = record(record_id, question_id=question_id, tournament_id=tournament_id)
    projected = _projection(stored)
    columns = ", ".join((*projected, "status", "created_at_utc"))
    placeholders = ", ".join("?" for _ in range(len(projected) + 2))
    conn.execute(
        f"INSERT INTO forecast_records ({columns}) VALUES ({placeholders})",
        (*projected.values(), "draft", CREATED),
    )
    return stored


def open_ledger(path: Path) -> sqlite3.Connection:
    """A fresh ledger at ``path`` with the default paired record seeded."""
    initialize_ledger(path)
    conn = connect(path)
    seed_paired(conn)
    return conn


def arm_call(
    arm_id: str,
    *,
    paired_record_id: str = PAIRED_ID,
    arm_label: str = "aggregation_member",
    sample_index: int = 0,
    probability_yes: float = 0.6,
    question_id: int = QUESTION_ID,
) -> dict[str, Any]:
    """Keyword arguments for one well-formed ``append_forecast_arm`` call."""
    shown = packet(question_id)
    return {
        "record": record(
            arm_id, packet_=shown, question_id=question_id, probability_yes=probability_yes
        ),
        "paired_record_id": paired_record_id,
        "arm_label": arm_label,
        "sample_index": sample_index,
        "packet": shown,
        "raw_output_path": f"artifacts/model/{arm_id}.json",
        "cost_usd": 0.0125,
        "model_invocations": 1,
    }
