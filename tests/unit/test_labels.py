"""M1-615: the label sidecars (022), the closed-vocabulary registry, the writer and the reader.

The acceptance criterion in order:

1. 022 adds ``document_labels`` and ``question_labels``: append-only, each row naming its
   subject, set, version, one key and value, the labeller in exactly one form and the creation
   time; a document label must name a stored document (and a question label a question the
   ledger has seen -- the stricter reading, since there is no questions table).
2. The vocabulary is closed and validated at the writer: an unknown set, version, key or value
   refuses as :class:`LabelError`. Near misses are the property pass's
   (``tests/property/test_label_properties.py``).
3. No existing table, trigger, packet hash or record hash changes across the migration.
4. The readers return the latest labelling for an id and set, or a named version.
5. Labels do not enter the model input.
6. ``docs/SCHEMA.md`` is ``tests/unit/test_schema_doc.py``'s.
"""

from __future__ import annotations

import ast
import itertools
import json
import re
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from label_rows import (
    DOCS_RUN,
    ENCODINGS,
    FORM_V1,
    MODEL,
    PROGRAM,
    PUBLISHER_V1,
    PUBLISHER_V2,
    RECORD_ONLY_QUESTION,
    REGISTRY,
    RUN_ONLY_QUESTION,
    UNKNOWN_QUESTION,
    open_label_ledger,
)
from source_rows import build_source_ledger

import whiskeyjack_bot.ledger as ledger_module
from whiskeyjack_bot.forecast.record import record_sha256
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.labels import (
    LABEL_REGISTRY,
    LabelError,
    LabelRegistry,
    Labeller,
    LabelSetVersion,
    StoredLabelling,
    _verified,
    append_document_labels,
    append_question_labels,
    build_registry,
    label_set_version,
    read_document_labels,
    read_question_labels,
)
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.research.packet import packet_sha256
from whiskeyjack_bot.research.store import load_packet

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC = REPO_ROOT / "src" / "whiskeyjack_bot"
TABLES = ("document_labels", "question_labels")
# Every published (name, version) and its vocabulary digest. Empty in v1 (owner decision,
# 2026-12-03). A labeller that registers a set version adds its pin here in the same change;
# after that, an edit to the version's vocabulary fails this table, which is the point.
PUBLISHED: dict[tuple[str, int], str] = {}


@pytest.fixture
def ledger(tmp_path: Path) -> Iterator[tuple[sqlite3.Connection, tuple[str, ...]]]:
    conn, document_ids = open_label_ledger(tmp_path / "labels.sqlite3")
    try:
        yield conn, document_ids
    finally:
        conn.close()


def _doc(conn: sqlite3.Connection, document_id: str, **overrides: Any) -> StoredLabelling:
    call: dict[str, Any] = {
        "document_id": document_id,
        "label_set": "fixture_publisher",
        "label_set_version": 1,
        "labels": {"class": "wire", "region": "foreign"},
        "labeller": PROGRAM,
        "registry": REGISTRY,
    }
    call.update(overrides)
    return append_document_labels(conn, **call)


def _question(conn: sqlite3.Connection, question_id: int, **overrides: Any) -> StoredLabelling:
    call: dict[str, Any] = {
        "question_id": question_id,
        "label_set": "fixture_form",
        "label_set_version": 1,
        "labels": {"form": "announce_by_date"},
        "labeller": MODEL,
        "registry": REGISTRY,
    }
    call.update(overrides)
    return append_question_labels(conn, **call)


def _sanitized(exc: BaseException) -> bool:
    """No cause, and no context that a rendered traceback would print."""
    return exc.__cause__ is None and (exc.__context__ is None or exc.__suppress_context__)


def _count(conn: sqlite3.Connection) -> int:
    return sum(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] for table in TABLES)


_LABEL_IDS = itertools.count()


def _row(subject: str, subject_id: object, **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "label_id": f"label-{next(_LABEL_IDS)}",
        "labelling_id": "labelling-direct",
        f"{subject}_id": subject_id,
        "label_set": "fixture_publisher" if subject == "document" else "fixture_form",
        "label_set_version": 1,
        "label_key": "class" if subject == "document" else "form",
        "label_value": "wire" if subject == "document" else "other",
        "labeller_program_version": "direct 1.0.0",
        "labeller_model_id": None,
        "labeller_prompt_sha256": None,
        "created_at_utc": "2026-12-03T12:00:00.000000+00:00",
    }
    row.update(overrides)
    return row


def _insert(conn: sqlite3.Connection, subject: str, row: dict[str, object]) -> None:
    table = f"{subject}_labels"
    conn.execute(
        f"INSERT INTO {table} ({', '.join(row)}) VALUES ({', '.join('?' for _ in row)})",
        tuple(row.values()),
    )


# ── AC1: the tables ──────────────────────────────────────────────────────────


def test_a_document_labelling_round_trips(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    written = _doc(conn, document_id)
    assert written == read_document_labels(
        conn, document_id, "fixture_publisher", registry=REGISTRY
    )
    assert written.as_dict() == {"class": "wire", "region": "foreign"}
    assert written.labeller == PROGRAM and written.subject_id == document_id
    rows = conn.execute(
        "SELECT labelling_id, label_key, label_value, created_at_utc FROM document_labels "
        "ORDER BY label_key"
    ).fetchall()
    # One row per key, every row in the one labelling, at the one time.
    assert [tuple(row)[1:3] for row in rows] == [("class", "wire"), ("region", "foreign")]
    assert {row[0] for row in rows} == {written.labelling_id}
    assert {row[3] for row in rows} == {written.created_at_utc}


@pytest.mark.parametrize(
    "question_id", [RUN_ONLY_QUESTION, RECORD_ONLY_QUESTION], ids=["research-run", "record"]
)
def test_a_question_known_through_either_table_can_be_labelled(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], question_id: int
) -> None:
    conn, _ = ledger
    # The fixture's premise, checked rather than assumed: each question is in exactly one table.
    in_runs = conn.execute(
        "SELECT COUNT(*) FROM research_runs WHERE question_id = ?", (question_id,)
    ).fetchone()[0]
    in_records = conn.execute(
        "SELECT COUNT(*) FROM forecast_records WHERE question_id = ?", (question_id,)
    ).fetchone()[0]
    assert (bool(in_runs), bool(in_records)) == (
        (True, False) if question_id == RUN_ONLY_QUESTION else (False, True)
    )
    written = _question(conn, question_id)
    assert written == read_question_labels(conn, question_id, "fixture_form", registry=REGISTRY)
    assert written.labeller == MODEL


def test_a_label_on_something_the_ledger_lacks_is_refused(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, _ = ledger
    with pytest.raises(LabelError, match="^the labelled document is not stored in the ledger$"):
        _doc(conn, "doc-not-stored")
    with pytest.raises(LabelError, match="^the ledger has no forecast record or research run"):
        _question(conn, UNKNOWN_QUESTION)
    assert _count(conn) == 0
    # The trigger holds the same rule on a direct insert.
    with pytest.raises(sqlite3.IntegrityError, match="must name an existing document"):
        _insert(conn, "document", _row("document", "doc-not-stored"))
    with pytest.raises(sqlite3.IntegrityError, match="forecast record or research run"):
        _insert(conn, "question", _row("question", UNKNOWN_QUESTION))
    # Text affinity cannot turn this into an integer, so the trigger sees text and refuses it.
    # ('200' would be stored as the integer 200 before the trigger runs, and rightly admitted.)
    with pytest.raises(sqlite3.IntegrityError, match="forecast record or research run"):
        _insert(conn, "question", _row("question", "question-200"))


def test_label_rows_can_be_neither_updated_nor_deleted(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    _doc(conn, document_id)
    _question(conn, RUN_ONLY_QUESTION)
    for table in TABLES:
        with pytest.raises(
            sqlite3.IntegrityError, match="append-only: a label row is never updated"
        ):
            conn.execute(f"UPDATE {table} SET label_value = 'other'")
        with pytest.raises(
            sqlite3.IntegrityError, match="append-only: a label row is never deleted"
        ):
            conn.execute(f"DELETE FROM {table}")
    assert _count(conn) == 3


# Python's str.strip() set -- the reader's definition of blank -- derived, never written out.
_PY_WHITESPACE = [chr(code) for code in range(0x110000) if chr(code).isspace()]
_WHITESPACE = [*_PY_WHITESPACE, " \t\r\n", "\u00a0\u3000"]
_TEXT_COLUMNS = ["label_id", "labelling_id", "label_set", "label_key", "label_value"]


def test_the_migrations_whitespace_set_is_pythons() -> None:
    """022 spells the set as char() lists; each one must be exactly str.isspace()'s 29."""
    sql = (SRC / "migrations" / "022_label_sidecars.sql").read_text(encoding="utf-8")
    lists = re.findall(r"trim\(NEW\.\w+, char\(([0-9, ]+)\)\)", sql)
    assert len(lists) == 2 * (len(_TEXT_COLUMNS) + 2)  # five columns + two labeller strings
    expected = sorted(ord(ch) for ch in _PY_WHITESPACE)
    assert len(expected) == 29
    for found in lists:
        assert [int(code) for code in found.split(",")] == expected


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize("column", _TEXT_COLUMNS)
@pytest.mark.parametrize("blank", _WHITESPACE, ids=lambda value: repr(value)[1:-1])
def test_the_trigger_refuses_whitespace_of_any_kind_as_blank(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, column: str, blank: str
) -> None:
    """Blank is the reader's str.strip(), not SQLite's one-argument trim() (M1-376, r1)."""
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    with pytest.raises(sqlite3.IntegrityError, match="must be non-blank text"):
        _insert(conn, subject, _row(subject, subject_id, **{column: blank}))


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize("column", _TEXT_COLUMNS)
@pytest.mark.parametrize("value", ["\x00", "wire\x00", "\x00wire", "wi\x00re"], ids=repr)
def test_the_trigger_refuses_a_nul_anywhere_in_a_text_column(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, column: str, value: str
) -> None:
    """SQLite's length() stops at a NUL; only the BLOB cast sees it."""
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    with pytest.raises(sqlite3.IntegrityError, match="must be non-blank text with no NUL"):
        _insert(conn, subject, _row(subject, subject_id, **{column: value}))


_BAD_TIMES = {
    "a-word": "yesterday",
    "space-separator": "2026-12-03 12:00:00.000000+00:00",
    "no-fraction": "2026-12-03T12:00:00+00:00",
    "millis": "2026-12-03T12:00:00.000+00:00",
    "z-suffix": "2026-12-03T12:00:00.000000Z",
    "other-offset": "2026-12-03T12:00:00.000000+01:00",
    "month-13": "2026-13-03T12:00:00.000000+00:00",
    "day-0": "2026-12-00T12:00:00.000000+00:00",
    "february-30": "2026-02-30T12:00:00.000000+00:00",
    "february-29-common": "2026-02-29T12:00:00.000000+00:00",
    "hour-24": "2026-12-03T24:00:00.000000+00:00",
    "minute-60": "2026-12-03T12:60:00.000000+00:00",
    "second-60": "2026-12-03T12:00:60.000000+00:00",
    "year-0": "0000-12-03T12:00:00.000000+00:00",
    "arabic-indic-digits": "٢٠٢٦-12-03T12:00:00.000000+00:00",
    "trailing-nul": "2026-12-03T12:00:00.000000+00:00\x00",
    "trailing-junk": "2026-12-03T12:00:00.000000+00:00x",
    "blob": b"2026-12-03T12:00:00.000000+00:00",
    "null": None,
}


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize("value", list(_BAD_TIMES.values()), ids=list(_BAD_TIMES))
def test_the_trigger_refuses_a_creation_time_the_reader_would(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, value: object
) -> None:
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    with pytest.raises(sqlite3.IntegrityError, match="created_at_utc must be a real UTC time"):
        _insert(conn, subject, _row(subject, subject_id, created_at_utc=value))


@pytest.mark.parametrize(
    "value",
    [
        "2024-02-29T23:59:59.999999+00:00",
        "0001-01-01T00:00:00.000000+00:00",
        "9999-12-31T23:59:59.999999+00:00",
    ],
)
def test_the_trigger_admits_a_real_time_at_the_edges(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], value: str
) -> None:
    conn, (document_id, _) = ledger
    _insert(conn, "document", _row("document", document_id, created_at_utc=value))
    read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
    assert read is not None and read.created_at_utc == value


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("label_id", b"label"),
        ("labelling_id", b"labelling"),
        ("label_set", None),
        ("label_key", b"class"),
        ("label_value", b"wire"),
    ],
)
def test_the_trigger_refuses_a_text_column_holding_another_type(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, column: str, value: object
) -> None:
    """A BLOB or NULL only: TEXT affinity stores an integer or real as text before the trigger."""
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    with pytest.raises(
        sqlite3.IntegrityError, match="must be non-blank text|must be a real UTC time"
    ):
        _insert(conn, subject, _row(subject, subject_id, **{column: value}))


@pytest.mark.parametrize("subject", ["document", "question"])
# Not "1" or 1.0: INTEGER affinity stores both as the integer 1 before the trigger sees them.
@pytest.mark.parametrize("version", [0, -1, "one", 1.5, b"\x01"])
def test_the_trigger_refuses_a_version_below_one_or_not_an_integer(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, version: object
) -> None:
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    with pytest.raises(sqlite3.IntegrityError, match="label_set_version must be an integer"):
        _insert(conn, subject, _row(subject, subject_id, label_set_version=version))


_LABELLERS_REFUSED = {
    "neither": (None, None, None),
    "both": ("p 1.0", "model", "a" * 64),
    "program-and-sha": ("p 1.0", None, "a" * 64),
    "blank-program": ("\t", None, None),
    "model-without-sha": (None, "model", None),
    "sha-without-model": (None, None, "a" * 64),
    "blank-model": (None, "\n", "a" * 64),
    # The reader's shapes, which round 1 found the first trigger admitted.
    "nbsp-program": ("\u00a0", None, None),
    "ideographic-space-model": (None, "\u3000", "a" * 64),
    "spaced-program": (" p 1.0", None, None),
    "program-trailing-tab": ("p 1.0\t", None, None),
    "spaced-model": (None, "model ", "a" * 64),
    "nul-program": ("p\x001.0", None, None),
    "nul-model": (None, "mo\x00del", "a" * 64),
    "sha-then-nul-and-junk": (None, "model", "a" * 64 + "\x00junk"),
    "nul-inside-sha": (None, "model", "a" * 32 + "\x00" + "a" * 31),
    "upper-case-sha": (None, "model", "A" * 64),
    "short-sha": (None, "model", "a" * 63),
    "long-sha": (None, "model", "a" * 65),
    "non-hex-sha": (None, "model", "g" * 64),
    # A BLOB: TEXT affinity would store an integer as text before the trigger saw it.
    "blob-program": (b"p 1.0", None, None),
}


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize(
    "labeller", list(_LABELLERS_REFUSED.values()), ids=list(_LABELLERS_REFUSED)
)
def test_the_trigger_admits_exactly_one_labeller_form(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
    subject: str,
    labeller: tuple[object, object, object],
) -> None:
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    columns = ("labeller_program_version", "labeller_model_id", "labeller_prompt_sha256")
    with pytest.raises(sqlite3.IntegrityError, match="the labeller is a program version"):
        _insert(
            conn, subject, _row(subject, subject_id, **dict(zip(columns, labeller, strict=True)))
        )
    # And the writer's own model refuses every one before SQL is reached.
    with pytest.raises(LabelError):
        Labeller(*labeller)  # type: ignore[arg-type]


@pytest.mark.parametrize("subject", ["document", "question"])
def test_both_labeller_forms_are_admitted_by_the_trigger(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str
) -> None:
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    _insert(conn, subject, _row(subject, subject_id))
    _insert(
        conn,
        subject,
        _row(
            subject,
            subject_id,
            labelling_id="labelling-model",
            labeller_program_version=None,
            labeller_model_id="model",
            labeller_prompt_sha256="0123456789abcdef" * 4,
        ),
    )


_DISAGREEMENTS = {
    "set": {"label_set": "other_set"},
    "version": {"label_set_version": 2},
    "labeller": {"labeller_program_version": "direct 2.0.0"},
    "time": {"created_at_utc": "2026-12-03T12:00:01.000000+00:00"},
}


@pytest.mark.parametrize("subject", ["document", "question"])
@pytest.mark.parametrize("change", list(_DISAGREEMENTS.values()), ids=list(_DISAGREEMENTS))
def test_every_row_of_a_labelling_agrees_on_everything_but_key_and_value(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], subject: str, change: dict[str, object]
) -> None:
    conn, (document_id, _) = ledger
    subject_id = document_id if subject == "document" else RUN_ONLY_QUESTION
    _insert(conn, subject, _row(subject, subject_id))
    with pytest.raises(sqlite3.IntegrityError, match="every row of a labelling names the same"):
        _insert(conn, subject, _row(subject, subject_id, label_key="region", **change))


def test_a_labelling_names_one_subject(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (first, second) = ledger
    _insert(conn, "document", _row("document", first))
    with pytest.raises(sqlite3.IntegrityError, match="every row of a labelling names the same"):
        _insert(conn, "document", _row("document", second, label_key="region"))
    _insert(conn, "question", _row("question", RUN_ONLY_QUESTION, labelling_id="q-labelling"))
    with pytest.raises(sqlite3.IntegrityError, match="every row of a labelling names the same"):
        _insert(
            conn,
            "question",
            _row("question", RECORD_ONLY_QUESTION, labelling_id="q-labelling", label_key="x"),
        )


def test_a_labelling_id_lives_in_one_table_and_names_each_key_once(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    _insert(conn, "document", _row("document", document_id))
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert(conn, "document", _row("document", document_id, label_value="local"))
    taken = conn.execute("SELECT label_id FROM document_labels").fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert(conn, "document", _row("document", document_id, label_id=taken, label_key="region"))
    with pytest.raises(sqlite3.IntegrityError, match="already names a document labelling"):
        _insert(conn, "question", _row("question", RUN_ONLY_QUESTION))
    _insert(conn, "question", _row("question", RUN_ONLY_QUESTION, labelling_id="q-labelling"))
    with pytest.raises(sqlite3.IntegrityError, match="already names a question labelling"):
        _insert(conn, "document", _row("document", document_id, labelling_id="q-labelling"))


@pytest.mark.parametrize("encoding", ENCODINGS)
def test_labels_write_and_read_back_on_every_sqlite_text_encoding(
    tmp_path: Path, encoding: str
) -> None:
    """Round 2: a byte-level NUL test refused every label in a UTF-16 ledger."""
    conn, (document_id, _) = open_label_ledger(tmp_path / "labels.sqlite3", encoding)
    try:
        assert conn.execute("PRAGMA encoding").fetchone()[0] == encoding
        written = _doc(conn, document_id, labeller=MODEL)
        assert (
            read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
            == written
        )
        question = _question(conn, RUN_ONLY_QUESTION, labeller=PROGRAM)
        assert (
            read_question_labels(conn, RUN_ONLY_QUESTION, "fixture_form", registry=REGISTRY)
            == question
        )
        # And the shapes round 1 found are still refused, in this encoding too.
        for change in (
            {"labeller_program_version": "\u00a0"},
            {
                "labeller_program_version": None,
                "labeller_model_id": "m",
                "labeller_prompt_sha256": "a" * 64 + "\x00junk",
            },
            {"created_at_utc": "yesterday"},
            {"label_value": "wi\x00re"},
        ):
            with pytest.raises(sqlite3.IntegrityError):
                _insert(
                    conn,
                    "document",
                    _row("document", document_id, labelling_id="direct-enc", **change),
                )
    finally:
        conn.close()


# ── AC2: the closed vocabulary, at the writer ────────────────────────────────

_REFUSALS: dict[str, tuple[dict[str, Any], str]] = {
    "unknown-set": (
        {"label_set": "fixture_publishers"},
        "no registered label set version has this name and version",
    ),
    "unknown-version": (
        {"label_set_version": 3},
        "no registered label set version has this name and version",
    ),
    "question-set": (
        {"label_set": "fixture_form", "labels": {"form": "other"}},
        "this label set labels a different subject",
    ),
    "unknown-key": (
        {"labels": {"class": "wire", "Region": "foreign"}},
        "a label key is not in this label set version's vocabulary",
    ),
    "unknown-value": (
        {"labels": {"class": "Wire"}},
        "a label value is not in its key's vocabulary",
    ),
    # In v2's vocabulary, not v1's: the version a row names is the vocabulary it is checked against.
    "later-version-value": (
        {"labels": {"class": "official"}},
        "a label value is not in its key's vocabulary",
    ),
    "empty": ({"labels": {}}, "labels must be a non-empty mapping of key to value"),
    "not-a-mapping": (
        {"labels": [("class", "wire")]},
        "labels must be a non-empty mapping of key to value",
    ),
    "value-not-text": ({"labels": {"class": 1}}, "a label value is not in its key's vocabulary"),
    "bool-version": (
        {"label_set_version": True},
        "label_set must be text and label_set_version an integer of at least 1",
    ),
    "labeller": ({"labeller": "program 1.0"}, "the labeller is not a Labeller"),
    "registry": ({"registry": {}}, "the label registry is not a label registry"),
    "production-registry": (
        {"registry": LABEL_REGISTRY},
        "no registered label set version has this name and version",
    ),
}


@pytest.mark.parametrize(("change", "message"), list(_REFUSALS.values()), ids=list(_REFUSALS))
def test_the_writer_refuses_outside_the_vocabulary_and_writes_nothing(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], change: dict[str, Any], message: str
) -> None:
    conn, (document_id, _) = ledger
    with pytest.raises(LabelError) as caught:
        _doc(conn, document_id, **change)
    assert str(caught.value) == message
    assert _sanitized(caught.value)
    assert _count(conn) == 0


def test_a_document_set_cannot_label_a_question(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, _ = ledger
    with pytest.raises(LabelError, match="^this label set labels a different subject$"):
        _question(conn, RUN_ONLY_QUESTION, label_set="fixture_publisher", labels={"class": "wire"})
    assert _count(conn) == 0


@pytest.mark.parametrize("question_id", [True, "200", 2**63, -(2**63) - 1, 1.0])
def test_the_writer_refuses_a_question_id_sqlite_cannot_hold(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], question_id: object
) -> None:
    conn, _ = ledger
    with pytest.raises(LabelError, match="^question_id must be an integer SQLite can store$"):
        _question(conn, question_id)  # type: ignore[arg-type]


@pytest.mark.parametrize("document_id", ["", " \t", "doc\x00", "\ud800", 7, None])
def test_the_writer_refuses_a_document_id_sqlite_cannot_hold(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], document_id: object
) -> None:
    conn, _ = ledger
    with pytest.raises(LabelError, match="^document_id must be a non-blank identifier$"):
        _doc(conn, document_id)  # type: ignore[arg-type]


def test_the_writer_and_reader_refuse_a_non_connection() -> None:
    with pytest.raises(LabelError, match="not a sqlite3 connection"):
        append_document_labels(
            "ledger.sqlite3",  # type: ignore[arg-type]
            document_id="d",
            label_set="fixture_publisher",
            label_set_version=1,
            labels={"class": "wire"},
            labeller=PROGRAM,
            registry=REGISTRY,
        )
    with pytest.raises(LabelError, match="not a sqlite3 connection"):
        read_question_labels(None, 1, "fixture_form", registry=REGISTRY)  # type: ignore[arg-type]


# ── AC4: the latest labelling, or a named version ────────────────────────────


def test_the_reader_returns_none_for_an_unlabelled_id(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    assert read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY) is None
    assert (
        read_document_labels(
            conn, document_id, "fixture_publisher", label_set_version=2, registry=REGISTRY
        )
        is None
    )
    assert read_question_labels(conn, RUN_ONLY_QUESTION, "fixture_form", registry=REGISTRY) is None


def test_the_highest_version_wins_whatever_order_it_was_written_in(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (first, second) = ledger
    # first: v1 then v2. second: v2 then v1, so v1 is the later write and still loses.
    v1_first = _doc(conn, first)
    v2_first = _doc(conn, first, label_set_version=2, labels={"class": "official"})
    v2_second = _doc(conn, second, label_set_version=2, labels={"class": "official"})
    v1_second = _doc(conn, second)
    assert v1_second.created_at_utc > v2_second.created_at_utc
    assert read_document_labels(conn, first, "fixture_publisher", registry=REGISTRY) == v2_first
    assert read_document_labels(conn, second, "fixture_publisher", registry=REGISTRY) == v2_second
    # A named version returns that version's labelling.
    for document_id, expected in ((first, v1_first), (second, v1_second)):
        assert (
            read_document_labels(
                conn, document_id, "fixture_publisher", label_set_version=1, registry=REGISTRY
            )
            == expected
        )


def test_within_a_version_the_latest_labelling_wins_whole(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    """A later labelling with fewer keys replaces the earlier one; keys never mix across two."""
    conn, (document_id, _) = ledger
    _doc(conn, document_id, labels={"class": "wire", "region": "foreign"})
    later = _doc(conn, document_id, labels={"class": "local"}, labeller=MODEL)
    read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
    assert read == later and read.as_dict() == {"class": "local"}


def test_a_tie_on_version_and_time_goes_to_the_higher_labelling_id(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    for labelling_id, value in (("labelling-b", "local"), ("labelling-a", "national")):
        _insert(
            conn,
            "document",
            _row("document", document_id, labelling_id=labelling_id, label_value=value),
        )
    read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
    assert read is not None
    assert (read.labelling_id, read.as_dict()) == ("labelling-b", {"class": "local"})
    # Time beats id: a later time with the lower id wins.
    _insert(
        conn,
        "document",
        _row(
            "document",
            document_id,
            labelling_id="labelling-0",
            label_value="wire",
            created_at_utc="2026-12-03T12:00:00.000001+00:00",
        ),
    )
    read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
    assert read is not None and read.labelling_id == "labelling-0"


def test_the_reader_keeps_sets_and_subjects_apart(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (first, second) = ledger
    labelled = _doc(conn, first)
    question = _question(conn, RUN_ONLY_QUESTION)
    assert read_document_labels(conn, second, "fixture_publisher", registry=REGISTRY) is None
    assert read_document_labels(conn, first, "fixture_publisher", registry=REGISTRY) == labelled
    assert (
        read_question_labels(conn, RECORD_ONLY_QUESTION, "fixture_form", registry=REGISTRY) is None
    )
    assert (
        read_question_labels(conn, RUN_ONLY_QUESTION, "fixture_form", registry=REGISTRY) == question
    )
    with pytest.raises(LabelError, match="^this label set labels a different subject$"):
        read_question_labels(conn, RUN_ONLY_QUESTION, "fixture_publisher", registry=REGISTRY)
    with pytest.raises(LabelError, match="^no version of this label set is registered$"):
        read_document_labels(conn, first, "fixture_unknown", registry=REGISTRY)
    with pytest.raises(LabelError, match="^no registered label set version has this name"):
        read_document_labels(
            conn, first, "fixture_publisher", label_set_version=3, registry=REGISTRY
        )
    with pytest.raises(LabelError, match="^no registered label set version has this name"):
        read_document_labels(
            conn, first, "fixture_publisher", label_set_version=True, registry=REGISTRY
        )


_CORRUPTIONS = {
    "unregistered-value": {"label_value": "satellite"},
    "unregistered-key": {"label_key": "tier"},
    "unregistered-version": {"label_set_version": 9},
}
# Shape corruptions (time format, a spaced labeller) are no longer reachable here: since review
# round 1 the trigger refuses them first (the tests above), which is the point.


@pytest.mark.parametrize("change", list(_CORRUPTIONS.values()), ids=list(_CORRUPTIONS))
def test_the_reader_refuses_a_stored_row_the_registry_does_not_admit(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], change: dict[str, object]
) -> None:
    """Values read back out of the ledger are untrusted: the trigger checks shape, not words."""
    conn, (document_id, _) = ledger
    _doc(conn, document_id)
    _insert(conn, "document", _row("document", document_id, **change))
    with pytest.raises(LabelError) as caught:
        read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
    assert str(caught.value) == "a stored labelling does not verify against the label registry"
    assert _sanitized(caught.value)


_GOOD_ROW = (
    "label-1",
    "labelling-1",
    "doc-1",
    "fixture_publisher",
    1,
    "class",
    "wire",
    "direct 1.0.0",
    None,
    None,
    "2026-12-03T12:00:00.000000+00:00",
)


def _variant(**changes: object) -> tuple[object, ...]:
    names = (
        "label_id",
        "labelling_id",
        "subject_id",
        "label_set",
        "version",
        "key",
        "value",
        "program",
        "model",
        "sha",
        "created",
    )
    row = dict(zip(names, _GOOD_ROW, strict=True))
    row.update(changes)
    return tuple(row.values())


_INCOHERENT_LABELLINGS = {
    # Each is a pair of rows SQLite would never hand back (022's agreement and UNIQUE clauses
    # refuse them), so only a direct call reaches these checks. They stay because the reader's
    # contract is that stored values are untrusted, not that the trigger was always present.
    "second-row-other-subject": [
        _GOOD_ROW,
        _variant(label_id="label-2", subject_id="doc-2", key="region", value="foreign"),
    ],
    "second-row-other-labeller": [
        _GOOD_ROW,
        _variant(label_id="label-2", program="other 1.0", key="region", value="foreign"),
    ],
    "second-row-other-time": [
        _GOOD_ROW,
        _variant(
            label_id="label-2",
            created="2026-12-03T12:00:01.000000+00:00",
            key="region",
            value="foreign",
        ),
    ],
    "second-row-bool-version": [
        _GOOD_ROW,
        _variant(label_id="label-2", version=True, key="region", value="foreign"),
    ],
    "repeated-key": [_GOOD_ROW, _variant(label_id="label-2", value="local")],
    "repeated-label-id": [_GOOD_ROW, _variant(key="region", value="foreign")],
    "no-rows": [],
}


@pytest.mark.parametrize(
    "rows", list(_INCOHERENT_LABELLINGS.values()), ids=list(_INCOHERENT_LABELLINGS)
)
def test_the_verifier_refuses_rows_that_are_not_one_coherent_labelling(
    rows: list[tuple[object, ...]],
) -> None:
    assert _verified("document", [_GOOD_ROW], REGISTRY).as_dict() == {"class": "wire"}
    with pytest.raises(LabelError) as caught:
        _verified("document", rows, REGISTRY)  # type: ignore[arg-type]
    assert str(caught.value) == "a stored labelling does not verify against the label registry"
    assert _sanitized(caught.value)


def test_the_verifier_refuses_a_set_of_the_other_subject() -> None:
    """The reader's query only asks for sets of its own subject; the verifier holds it anyway."""
    question_row = _variant(
        subject_id=RUN_ONLY_QUESTION, label_set="fixture_form", key="form", value="other"
    )
    assert _verified("question", [question_row], REGISTRY).subject_id == RUN_ONLY_QUESTION
    with pytest.raises(LabelError, match="does not verify against the label registry"):
        _verified(
            "document",
            [_variant(subject_id="doc-1", label_set="fixture_form", key="form", value="other")],
            REGISTRY,
        )


# ── the registry ────────────────────────────────────────────────────────────


def test_every_published_set_version_is_pinned_and_none_has_changed() -> None:
    """Total, both ways: a new version needs a pin, and an edited one no longer matches."""
    assert {
        (entry.name, entry.version): entry.sha256 for entry in LABEL_REGISTRY.entries
    } == PUBLISHED


def test_v1_registers_no_production_label_set() -> None:
    """Owner decision 2026-12-03: each labeller (M1-369, M1-368, M1-207) brings its own."""
    assert LABEL_REGISTRY.entries == ()


def test_a_vocabulary_is_one_value_however_it_is_spelled() -> None:
    reordered = label_set_version(
        "fixture_publisher",
        1,
        "document",
        {"region": ("foreign", "domestic"), "class": ["wire", "local", "national"]},
    )
    assert reordered == PUBLISHER_V1 and reordered.sha256 == PUBLISHER_V1.sha256
    assert PUBLISHER_V2.sha256 != PUBLISHER_V1.sha256
    assert len({PUBLISHER_V1.sha256, PUBLISHER_V2.sha256, FORM_V1.sha256}) == 3


_BAD_VERSIONS: dict[str, tuple[Any, ...]] = {
    "name-case": ("Fixture", 1, "document", {"k": ["v"]}),
    "name-space": ("fixture ", 1, "document", {"k": ["v"]}),
    "version-zero": ("fixture", 0, "document", {"k": ["v"]}),
    "version-bool": ("fixture", True, "document", {"k": ["v"]}),
    "subject": ("fixture", 1, "documents", {"k": ["v"]}),
    "no-keys": ("fixture", 1, "document", {}),
    "key-case": ("fixture", 1, "document", {"K": ["v"]}),
    "key-not-text": ("fixture", 1, "document", {1: ["v"]}),
    "no-values": ("fixture", 1, "document", {"k": []}),
    "value-case": ("fixture", 1, "document", {"k": ["V"]}),
    "value-space": ("fixture", 1, "document", {"k": ["v "]}),
    "value-not-text": ("fixture", 1, "document", {"k": [1]}),
    "values-a-string": ("fixture", 1, "document", {"k": "v"}),
    "duplicate-value": ("fixture", 1, "document", {"k": ["v", "v"]}),
    "vocabulary-not-a-mapping": ("fixture", 1, "document", [("k", ["v"])]),
}


@pytest.mark.parametrize("arguments", list(_BAD_VERSIONS.values()), ids=list(_BAD_VERSIONS))
def test_a_malformed_set_version_is_refused_as_label_error(arguments: tuple[Any, ...]) -> None:
    with pytest.raises(LabelError):
        label_set_version(*arguments)


def test_a_duplicate_value_is_named_as_a_typo_not_collapsed() -> None:
    """The builder's own message, not the canonical-form check's that would also refuse it."""
    with pytest.raises(LabelError, match="^a label key's values must be distinct$"):
        label_set_version("fixture", 1, "document", {"k": ["v", "v"]})


def test_a_set_version_built_directly_must_already_be_canonical() -> None:
    with pytest.raises(LabelError, match="sorted and distinct"):
        LabelSetVersion("fixture", 1, "document", (("k", ("b", "a")),))
    with pytest.raises(LabelError, match="sorted and distinct"):
        LabelSetVersion("fixture", 1, "document", (("z", ("a",)), ("a", ("a",))))


@pytest.mark.parametrize(
    "entries",
    [(None,), (PUBLISHER_V1, PUBLISHER_V1), [PUBLISHER_V1], ("fixture_publisher",)],
    ids=["none-entry", "repeated", "a-list", "a-name"],
)
def test_a_registry_built_directly_is_held_to_the_factorys_rules(entries: Any) -> None:
    """Round 1: ``LabelRegistry((None,))`` reached the reader and raised AttributeError."""
    with pytest.raises(LabelError) as caught:
        LabelRegistry(entries)
    assert _sanitized(caught.value)
    with pytest.raises(LabelError):
        LabelRegistry(
            (PUBLISHER_V1, label_set_version("fixture_publisher", 2, "question", {"k": ["v"]}))
        )


def test_the_registry_refuses_a_repeated_version_and_a_set_on_two_subjects() -> None:
    with pytest.raises(LabelError, match="^a label set version is registered twice$"):
        build_registry(PUBLISHER_V1, PUBLISHER_V1)
    with pytest.raises(LabelError, match="same subject"):
        build_registry(
            PUBLISHER_V1, label_set_version("fixture_publisher", 2, "question", {"k": ["v"]})
        )
    with pytest.raises(LabelError, match="must be a label set version"):
        build_registry("fixture_publisher")  # type: ignore[arg-type]


# ── AC3: nothing existing moves ──────────────────────────────────────────────


def _existing_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """Everything AC3 says must not move: objects, rows, packet hashes and record hashes."""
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


def test_a_021_ledger_upgrades_to_022_with_nothing_existing_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC3 over the richest fixture ledger there is (``source_rows``), before and after."""
    packaged = ledger_module._load_migrations
    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(
            ledger_module, "_load_migrations", lambda: [m for m in packaged() if m[0] <= 21]
        )
        build_source_ledger(path)
        old = connect(path)
        try:
            assert old.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0] == 21
            before = _existing_state(old)
            assert not old.execute(
                "SELECT 1 FROM sqlite_master WHERE name IN ('document_labels', 'question_labels')"
            ).fetchall()
        finally:
            old.close()
    # The witness that the comparison is not vacuous: the fixture holds what AC3 names.
    assert len(before["packets"]) >= 5 and len(before["records"]) >= 5
    assert sum(len(rows) for rows in before["rows"].values()) >= 50
    assert initialize_ledger(path) == 22
    new = connect(path)
    try:
        assert _existing_state(new) == before
        # And the upgraded ledger takes labels on what it already held.
        (document_id,) = new.execute(
            "SELECT document_id FROM research_documents ORDER BY document_id LIMIT 1"
        ).fetchone()
        written = _doc(new, document_id)
        assert _existing_state(new) == before
        assert (
            read_document_labels(new, document_id, "fixture_publisher", registry=REGISTRY)
            == written
        )
    finally:
        new.close()


# ── AC5: labels never reach the model ────────────────────────────────────────


def test_labelling_a_packets_documents_does_not_move_the_packet(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    """The model's evidence is the packet; labelling every document in it changes nothing."""
    conn, document_ids = ledger
    before = load_packet(conn, question_id=RUN_ONLY_QUESTION, retrieval_run_ids=[DOCS_RUN])
    for document_id in document_ids:
        _doc(conn, document_id)
        _doc(conn, document_id, label_set_version=2, labels={"class": "official"})
    _question(conn, RUN_ONLY_QUESTION)
    after = load_packet(conn, question_id=RUN_ONLY_QUESTION, retrieval_run_ids=[DOCS_RUN])
    assert after == before and packet_sha256(after) == packet_sha256(before)


def test_forecast_inputs_names_neither_label_table_nor_the_labels_module() -> None:
    tree = ast.parse((SRC / "forecast" / "inputs.py").read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert "document_labels" not in node.value and "question_labels" not in node.value
        if isinstance(node, ast.ImportFrom):
            assert node.module is not None and "labels" not in node.module.split(".")
            assert all(alias.name != "labels" for alias in node.names)
        if isinstance(node, ast.Import):
            assert all("labels" not in alias.name.split(".") for alias in node.names)
        if isinstance(node, ast.Name):
            assert not node.id.startswith(("read_document_labels", "read_question_labels"))


def test_importing_forecast_inputs_does_not_load_the_labels_module() -> None:
    """Out of process, so this suite's own imports cannot make the check pass or fail."""
    script = (
        "import json, sys\n"
        "before = set(sys.modules)\n"
        "import whiskeyjack_bot.forecast.inputs\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env={"LITELLM_LOCAL_MODEL_COST_MAP": "True", "PYTHON_DOTENV_DISABLED": "1"},
    )
    loaded = json.loads(result.stdout.strip().splitlines()[-1])
    # The witness that the measurement measured something.
    assert "whiskeyjack_bot.forecast.inputs" in loaded
    assert "whiskeyjack_bot.labels" not in loaded
