"""The label sidecars' fixture: a fixture registry and a ledger with something to label (M1-615).

Imported by bare name, like ``arm_rows``. v1 registers no production label set (owner decision,
2026-12-03), so every test labels against :data:`REGISTRY`, which exercises every shape the
registry admits: a document set with two versions whose vocabularies differ, and a question set.

:func:`open_label_ledger` writes:

- run ``run-docs`` on question :data:`RUN_ONLY_QUESTION` with two stored documents, so that
  question is known to the ledger through ``research_runs`` alone;
- the paired forecast record from ``arm_rows`` (question :data:`arm_rows.QUESTION_ID`, run
  ``run-arm``), known through both tables;
- a second record on question :data:`RECORD_ONLY_QUESTION` that cites ``run-arm``, so that
  question is known through ``forecast_records`` alone. 022's question trigger has two
  branches, and each needs a question only it admits.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

from arm_rows import seed_paired

from whiskeyjack_bot.forecast.record import record_sha256
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.labels import Labeller, build_registry, label_set_version
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.research.model import validate_document, validate_run
from whiskeyjack_bot.research.packet import packet_sha256
from whiskeyjack_bot.research.store import load_packet, persist_retrieval

PUBLISHER_V1 = label_set_version(
    "fixture_publisher",
    1,
    "document",
    {"class": ["local", "national", "wire"], "region": ["domestic", "foreign"]},
)
PUBLISHER_V2 = label_set_version(
    "fixture_publisher",
    2,
    "document",
    {"class": ["local", "national", "official", "wire"], "region": ["domestic", "foreign"]},
)
FORM_V1 = label_set_version(
    "fixture_form", 1, "question", {"form": ["announce_by_date", "other", "quantity"]}
)
REGISTRY = build_registry(PUBLISHER_V1, PUBLISHER_V2, FORM_V1)

PROGRAM = Labeller.program("label-fixture 1.0.0")
MODEL = Labeller.model("openai/gpt-fixture", "c" * 64)

RUN_ONLY_QUESTION = 200
RECORD_ONLY_QUESTION = 300
UNKNOWN_QUESTION = 999
DOCS_RUN = "run-docs"
_WHEN = "2026-12-01T12:00:00+00:00"
_LATER = "2026-12-01T12:05:00+00:00"


def seed_documents(conn: sqlite3.Connection) -> tuple[str, ...]:
    """Store run ``run-docs`` with two documents; return their ids."""
    run = validate_run(
        {
            "retrieval_run_id": DOCS_RUN,
            "question_id": RUN_ONLY_QUESTION,
            "provider": "asknews",
            "provider_config": {},
            "queries": ["fixture query"],
            "started_at_utc": _WHEN,
            "completed_at_utc": _LATER,
            "freshness_cutoff_utc": None,
            "cost_usd": None,
        }
    )
    documents = [
        validate_document(
            {
                "retrieval_run_id": DOCS_RUN,
                "original_url": f"https://news.example.org/story/{index}",
                "canonical_url": f"https://news.example.org/story/{index}",
                "title": f"Story {index}",
                "publisher": "Example News",
                "author": None,
                "snippet": f"Snippet {index}",
                "summary": None,
                "published_at_utc": _WHEN,
                "retrieved_at_utc": _LATER,
                "source_type": "news",
                "provenance": "direct_api",
                "content_sha256": f"{index + 0xD000:064x}",
            }
        )
        for index in range(2)
    ]
    return tuple(persist_retrieval(conn, run, documents))


ENCODINGS = ("UTF-8", "UTF-16le", "UTF-16be")


def open_label_ledger(
    path: Path, encoding: str = "UTF-8"
) -> tuple[sqlite3.Connection, tuple[str, ...]]:
    """A fresh ledger at ``path`` seeded as the module docstring says; its document ids.

    ``encoding`` is fixed before the first table exists, the only time SQLite lets it be set.
    The program never asks for UTF-16, but 022's triggers must mean the same in any encoding
    SQLite has (review round 2), so the tests that hold the trigger's shape run on all three.
    """
    if encoding not in ENCODINGS:
        raise ValueError(encoding)
    if encoding != "UTF-8":
        raw = sqlite3.connect(path)
        try:
            raw.execute(f"PRAGMA encoding = '{encoding}'")
            raw.execute("CREATE TABLE encoding_probe (x)")
            raw.execute("DROP TABLE encoding_probe")
            raw.commit()
        finally:
            raw.close()
    initialize_ledger(path)
    conn = connect(path)
    document_ids = seed_documents(conn)
    seed_paired(conn)
    seed_paired(conn, "rec-record-only", question_id=RECORD_ONLY_QUESTION)
    return conn, document_ids


def existing_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything a label write must not move: objects, rows, packet and record hashes.

    M1-615's AC3 helper, shared since M1-369 (its AC6 asks the same of the back-fill).
    """
    objects = sorted(
        tuple(row)
        for row in conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT IN ('document_labels', 'question_labels') "
            "AND tbl_name NOT IN ('document_labels', 'question_labels')"
        )
    )
    tables = [row[1] for row in objects if row[0] == "table" and not row[1].startswith("sqlite_")]
    rows = {
        table: conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
        for table in tables
        if table != "schema_migrations"
    }
    runs = conn.execute(
        "SELECT question_id, retrieval_run_id FROM research_runs ORDER BY retrieval_run_id"
    ).fetchall()
    packets = {
        run_id: packet_sha256(
            load_packet(conn, question_id=question_id, retrieval_run_ids=[run_id])
        )
        for question_id, run_id in runs
    }
    records = {}
    for (record_id,) in conn.execute("SELECT record_id FROM forecast_records ORDER BY 1"):
        record = read_forecast_record(conn, record_id)
        records[record_id] = (record_sha256(record), record.research_packet_sha256)
    return {"objects": objects, "rows": rows, "packets": packets, "records": records}
