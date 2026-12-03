"""M1-614: labelled never-submittable forecast arms (``forecast_arms``, migration 021; D62).

What is held here:

- the writer and the verified reader round-trip both labels and several samples;
- no approval, idempotency key or downstream row can be made for an arm id, by the schema's
  foreign keys and 021's triggers, and the arms module imports nothing that approves, posts or
  calls a provider, measured out of process (AC3);
- the three id spaces -- forecast records, shadow forecasts, arms -- stay disjoint whichever row
  is written first (AC2), each refusal shown against a well-formed twin that is accepted, so
  the trigger is the only thing refusing;
- the table is append-only and its insert trigger refuses a row that misdescribes itself;
- the writer refuses every malformed argument as its own error, with a constant message;
- a ledger built at 020 upgrades to 021 with its rows untouched (AC5).
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from arm_rows import (
    PAIRED_ID,
    PROMPT_VERSION,
    QUESTION_ID,
    TOURNAMENT,
    arm_call,
    open_ledger,
    packet,
    record,
    seed_paired,
)
from records import CALIBRATION

import whiskeyjack_bot.ledger as ledger_module
from whiskeyjack_bot.approval import ApprovalError, approve
from whiskeyjack_bot.forecast.arms import (
    ARM_LABELS,
    ForecastArmError,
    StoredForecastArm,
    _stored,
    append_forecast_arm,
    read_forecast_arms,
)
from whiskeyjack_bot.forecast.record import canonical_record_json, record_sha256
from whiskeyjack_bot.forecast.store import read_forecast_record
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.lifecycle import record_validation
from whiskeyjack_bot.submission import SubmissionError, submission_key_for_record

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 30, 13, 0, tzinfo=timezone.utc)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_ledger(tmp_path / "ledger.sqlite3")
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def written(conn: sqlite3.Connection) -> tuple[sqlite3.Connection, str]:
    append_forecast_arm(conn, **arm_call("arm-0"))
    return conn, "arm-0"


# --- the writer and the reader ---------------------------------------------------------------


def test_both_labels_and_several_samples_round_trip(conn: sqlite3.Connection) -> None:
    calls = [
        arm_call(f"arm-{label}-{index}", arm_label=label, sample_index=index)
        for label in ARM_LABELS
        for index in (2, 0, 1)
    ]
    for call in calls:
        append_forecast_arm(conn, **call)
    stored = read_forecast_arms(conn)
    # Ordered by the unique key, not by write order.
    assert [(arm.arm_label, arm.sample_index) for arm in stored] == [
        (label, index) for label in sorted(ARM_LABELS) for index in (0, 1, 2)
    ]
    by_id = {arm.arm_id: arm for arm in stored}
    for call in calls:
        arm = by_id[call["record"].record_id]
        assert arm.record == call["record"]
        assert arm.record_sha256 == record_sha256(call["record"])
        assert arm.paired_record_id == PAIRED_ID
        assert (arm.question_id, arm.tournament_id) == (QUESTION_ID, TOURNAMENT)
        assert arm.retrieval_run_ids == ("run-arm",)
        assert arm.packet_schema_version == "1.0.0"
        assert (arm.prompt_version, arm.cost_usd, arm.model_invocations) == (
            PROMPT_VERSION,
            0.0125,
            1,
        )
        assert arm.raw_output_path == call["raw_output_path"]


def test_the_reader_filters_by_paired_record_and_label(conn: sqlite3.Connection) -> None:
    seed_paired(conn, "rec-other", question_id=QUESTION_ID + 1)
    append_forecast_arm(conn, **arm_call("a1", arm_label="aggregation_member"))
    append_forecast_arm(conn, **arm_call("a2", arm_label="research_control"))
    append_forecast_arm(
        conn, **arm_call("a3", paired_record_id="rec-other", question_id=QUESTION_ID + 1)
    )
    assert [a.arm_id for a in read_forecast_arms(conn, paired_record_id=PAIRED_ID)] == [
        "a1",
        "a2",
    ]
    # Ordered by paired record first: "rec-other" sorts before "rec-paired".
    assert [a.arm_id for a in read_forecast_arms(conn, arm_label="aggregation_member")] == [
        "a3",
        "a1",
    ]
    assert [
        a.arm_id
        for a in read_forecast_arms(
            conn, paired_record_id="rec-other", arm_label="research_control"
        )
    ] == []
    with pytest.raises(ForecastArmError):
        read_forecast_arms(conn, arm_label="shadow")  # type: ignore[arg-type]
    with pytest.raises(ForecastArmError):
        read_forecast_arms(conn, paired_record_id="\ud800")


def test_the_stored_record_is_the_canonical_text_and_hash(
    written: tuple[sqlite3.Connection, str],
) -> None:
    conn, arm_id = written
    (row,) = conn.execute(
        "SELECT record_json, record_sha256 FROM forecast_arms WHERE arm_id = ?", (arm_id,)
    ).fetchall()
    (arm,) = read_forecast_arms(conn)
    assert tuple(row) == (canonical_record_json(arm.record), record_sha256(arm.record))


# --- nothing that approves, reserves or posts can reach an arm (AC3) -------------------------


def test_approval_cannot_name_an_arm(written: tuple[sqlite3.Connection, str]) -> None:
    conn, arm_id = written
    with pytest.raises(ApprovalError):
        approve(
            conn, record_id=arm_id, actor="policy:test", occurred_at=NOW, calibration=CALIBRATION
        )
    # Positive control: the same call approves the paired record once it is validated.
    record_validation(conn, record_id=PAIRED_ID, occurred_at=NOW)
    approve(
        conn, record_id=PAIRED_ID, actor="policy:test", occurred_at=NOW, calibration=CALIBRATION
    )


def test_no_idempotency_key_can_be_derived_for_an_arm(
    written: tuple[sqlite3.Connection, str],
) -> None:
    conn, arm_id = written
    assert submission_key_for_record(conn, PAIRED_ID, request_payload_sha256="a" * 64)
    with pytest.raises(SubmissionError):
        submission_key_for_record(conn, arm_id, request_payload_sha256="a" * 64)


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO approval_events (forecast_record_id, decision, actor, forecast_sha256, "
        "created_at_utc, payload_sha256) VALUES (?, 'approved', 'x', ?, "
        "'2026-01-01T00:00:00+00:00', ?)",
        "INSERT INTO lifecycle_events (forecast_record_id, event_seq, event_type, from_status, "
        "to_status, occurred_at_utc, created_at_utc) VALUES (?, 99, 'validated', 'draft', "
        "'validated', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
        "INSERT INTO submission_key_reservations (reservation_id, forecast_record_id, "
        "idempotency_key, reservation_seq, reserved_at_utc, created_at_utc) VALUES "
        "('wjres-arm', ?, ?, 1, '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')",
    ],
    ids=["approval_events", "lifecycle_events", "submission_key_reservations"],
)
def test_the_schema_refuses_every_downstream_row_for_an_arm_id(
    written: tuple[sqlite3.Connection, str], statement: str
) -> None:
    conn, arm_id = written
    params = (arm_id, "b" * 64, "c" * 64)[: statement.count("?")]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement, params)


POSTING_OR_PROVIDER = {
    "whiskeyjack_bot.approval",
    "whiskeyjack_bot.submission",
    "whiskeyjack_bot.submission_gateway",
    "whiskeyjack_bot.submission_live",
    "whiskeyjack_bot.submission_payload",
    "whiskeyjack_bot.submission_policy",
    "whiskeyjack_bot.submission_reconcile",
    "whiskeyjack_bot.metaculus.client",
    "whiskeyjack_bot.metaculus.poster",
    "whiskeyjack_bot.tournament",
    "whiskeyjack_bot.pipeline_live",
    "whiskeyjack_bot.restore",
    "whiskeyjack_bot.follow",
    "whiskeyjack_bot.research.asknews",
    "whiskeyjack_bot.research.exa",
    "whiskeyjack_bot.research.orchestrate",
    "whiskeyjack_bot.forecast.generate",
    "whiskeyjack_bot.forecast.shadow",
    "whiskeyjack_bot.forecast.store",
    "litellm",
    "openai",
    "forecasting_tools",
    "asknews_sdk",
}


def _imported_by(statement: str) -> set[str]:
    code = (
        "import sys, json\n"
        "before = set(sys.modules)\n"
        f"{statement}\n"
        "print(json.dumps(sorted(set(sys.modules) - before)))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=ROOT
    )
    return set(json.loads(completed.stdout.strip().splitlines()[-1]))


def test_the_arms_module_loads_nothing_that_approves_posts_or_calls_a_provider() -> None:
    """Out of process, so what the test suite has already imported cannot mask it."""
    loaded = _imported_by("import whiskeyjack_bot.forecast.arms")
    assert "whiskeyjack_bot.forecast.arms" in loaded
    assert not loaded & POSTING_OR_PROVIDER, sorted(loaded & POSTING_OR_PROVIDER)
    # Anti-vacuity: the same probe sees a posting module and a provider module when imported.
    assert "whiskeyjack_bot.approval" in _imported_by("import whiskeyjack_bot.approval")
    assert "whiskeyjack_bot.forecast.generate" in _imported_by(
        "import whiskeyjack_bot.forecast.shadow"
    )


# --- the three id spaces stay disjoint, whichever is written first (AC2) ---------------------


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in conn.execute(f"PRAGMA table_info({table})")]


def _insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> None:
    columns = list(values)
    conn.execute(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join('?' for _ in columns)})",
        [values[c] for c in columns],
    )


def _row(conn: sqlite3.Connection, table: str, key: str, value: str) -> dict[str, Any]:
    columns = _columns(conn, table)
    (row,) = conn.execute(f"SELECT * FROM {table} WHERE {key} = ?", (value,)).fetchall()
    return dict(zip(columns, row, strict=True))


def _record_row(conn: sqlite3.Connection, record_id: str) -> dict[str, Any]:
    """The paired record's row as a well-formed next version under ``record_id``."""
    values = _row(conn, "forecast_records", "record_id", PAIRED_ID)
    values.update(
        record_id=record_id,
        attempt_id=f"att-{record_id}",
        status="draft",
        forecast_version=values["forecast_version"] + 1,
        parent_record_id=PAIRED_ID,
    )
    return values


def _shadow_row(conn: sqlite3.Connection, shadow_id: str, checkpoint: str) -> dict[str, Any]:
    """A well-formed ``shadow_forecasts`` row under ``shadow_id``, paired with the record."""
    conn.execute(
        "INSERT INTO tournament_events (event_id, kind, scope, data, created_at_utc) "
        "VALUES (?, 'local_lens_checkpoint', 'fp', '{}', '2026-01-01T00:00:00+00:00')",
        (checkpoint,),
    )
    stored = record(shadow_id)
    return {
        "shadow_forecast_id": shadow_id,
        "control_record_id": PAIRED_ID,
        "question_id": QUESTION_ID,
        "tournament_id": TOURNAMENT,
        "local_lens_checkpoint_id": checkpoint,
        "research_packet_sha256": stored.research_packet_sha256,
        "packet_schema_version": "1.0.0",
        "retrieval_run_ids_json": '["run-arm"]',
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": stored.model_settings.prompt_sha256,
        "record_json": canonical_record_json(stored),
        "record_sha256": record_sha256(stored),
        "raw_output_path": None,
        "cost_usd": None,
        "model_invocations": 1,
        "created_at_utc": "2026-01-01T00:00:00+00:00",
    }


def test_an_arm_id_can_never_become_a_forecast_record(
    written: tuple[sqlite3.Connection, str],
) -> None:
    """021's ``forecast_records_refuse_arm_id``."""
    conn, arm_id = written
    with pytest.raises(sqlite3.IntegrityError, match="forecast arm id"):
        _insert(conn, "forecast_records", _record_row(conn, arm_id))
    _insert(conn, "forecast_records", _record_row(conn, "fresh-record-id"))


def test_an_arm_id_can_never_become_a_shadow_forecast(
    written: tuple[sqlite3.Connection, str],
) -> None:
    """021's ``shadow_forecasts_refuse_arm_id``."""
    conn, arm_id = written
    with pytest.raises(sqlite3.IntegrityError, match="forecast arm id"):
        _insert(conn, "shadow_forecasts", _shadow_row(conn, arm_id, "lens-1"))
    _insert(conn, "shadow_forecasts", _shadow_row(conn, "fresh-shadow-id", "lens-2"))


def test_a_forecast_record_id_can_never_become_an_arm(conn: sqlite3.Connection) -> None:
    """The insert trigger's first clause, raw and through the writer; a fresh id is accepted."""
    _insert(conn, "forecast_records", _record_row(conn, "rec-sibling"))
    with pytest.raises(sqlite3.IntegrityError, match="never also be a forecast record id"):
        _insert(conn, "forecast_arms", _arm_values(conn, "rec-sibling"))
    with pytest.raises(ForecastArmError):
        append_forecast_arm(conn, **arm_call("rec-sibling"))
    _insert(conn, "forecast_arms", _arm_values(conn, "arm-fresh"))


def test_a_shadow_id_can_never_become_an_arm(conn: sqlite3.Connection) -> None:
    _insert(conn, "shadow_forecasts", _shadow_row(conn, "shadow-1", "lens-1"))
    with pytest.raises(sqlite3.IntegrityError, match="never also be a shadow forecast id"):
        _insert(conn, "forecast_arms", _arm_values(conn, "shadow-1"))
    _insert(conn, "forecast_arms", _arm_values(conn, "arm-fresh"))


# --- append-only, and the insert trigger checks what a row claims ----------------------------


def test_an_arm_row_can_be_neither_updated_nor_deleted(
    written: tuple[sqlite3.Connection, str],
) -> None:
    conn, arm_id = written
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE forecast_arms SET raw_output_path = 'x' WHERE arm_id = ?", (arm_id,))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM forecast_arms WHERE arm_id = ?", (arm_id,))


def _arm_values(
    conn: sqlite3.Connection, arm_id: str, *, sample_index: int | None = None
) -> dict[str, Any]:
    """A well-formed raw ``forecast_arms`` row under ``arm_id``, at an unused sample index."""
    stored = record(arm_id)
    if sample_index is None:
        sample_index = 100 + conn.execute("SELECT count(*) FROM forecast_arms").fetchone()[0]
    return {
        "arm_id": arm_id,
        "paired_record_id": PAIRED_ID,
        "question_id": QUESTION_ID,
        "tournament_id": TOURNAMENT,
        "arm_label": "aggregation_member",
        "sample_index": sample_index,
        "research_packet_sha256": stored.research_packet_sha256,
        "packet_schema_version": "1.0.0",
        "retrieval_run_ids_json": '["run-arm"]',
        "prompt_version": PROMPT_VERSION,
        "prompt_sha256": stored.model_settings.prompt_sha256,
        "record_json": canonical_record_json(stored),
        "record_sha256": record_sha256(stored),
        "raw_output_path": None,
        "cost_usd": 0.5,
        "model_invocations": 1,
        "created_at_utc": "2026-01-01T00:00:00+00:00",
    }


def _with_record(values: dict[str, Any], **changes: Any) -> dict[str, Any]:
    document = json.loads(values["record_json"])
    for path, value in changes.items():
        target = document
        *parents, leaf = path.split("__")
        for parent in parents:
            target = target[parent]
        target[leaf] = value
    return dict(values, record_json=json.dumps(document))


def _broken(conn: sqlite3.Connection, values: dict[str, Any], clause: str) -> dict[str, Any]:
    if clause == "paired_missing":
        return dict(values, paired_record_id="no-such-record")
    if clause in ("paired_other_question", "paired_other_tournament"):
        # The record agrees with the row, so only the pairing clause can refuse it.
        field, value = (
            ("question_id", QUESTION_ID + 1)
            if clause == "paired_other_question"
            else ("tournament_id", "another-tournament")
        )
        return _with_record(dict(values, **{field: value}), **{field: value})
    simple: dict[str, dict[str, Any]] = {
        "label_unknown": {"arm_label": "shadow"},
        "label_blob": {"arm_label": b"aggregation_member"},
        "label_case": {"arm_label": "Aggregation_Member"},
        "index_negative": {"sample_index": -1},
        "index_real": {"sample_index": 1.5},
        "index_text": {"sample_index": "x"},
        "runs_not_json": {"retrieval_run_ids_json": "[not json"},
        "runs_not_array": {"retrieval_run_ids_json": '{"run": 1}'},
        "runs_empty": {"retrieval_run_ids_json": "[]"},
        "invocations_zero": {"model_invocations": 0},
        "invocations_real": {"model_invocations": 1.5},
        "cost_negative": {"cost_usd": -0.01},
        "cost_text": {"cost_usd": "free"},
        "record_not_json": {"record_json": "{not json"},
    }
    if clause in simple:
        return dict(values, **simple[clause])
    in_record: dict[str, dict[str, Any]] = {
        "record_id_mismatch": {"record_id": "someone-else"},
        "record_question_mismatch": {"question_id": QUESTION_ID + 1},
        "record_tournament_mismatch": {"tournament_id": "another-tournament"},
        "packet_mismatch": {"research_packet_sha256": "d" * 64},
        "prompt_sha_mismatch": {"model_settings__prompt_sha256": "e" * 64},
        "prompt_version_mismatch": {"model_settings__prompt_version": "9.9.9"},
        "record_version_two": {"forecast_version": 2},
        "record_has_parent": {"parent_record_id": PAIRED_ID},
    }
    if clause == "record_parent_absent":
        # A missing key extracts as NULL like a JSON null does; only json_type tells them apart.
        document = json.loads(values["record_json"])
        del document["parent_record_id"]
        return dict(values, record_json=json.dumps(document))
    runs: dict[str, str] = {
        "runs_not_text": '["run-arm", 1]',
        "runs_blank": '["run-arm", " "]',
        "runs_without_records_run": '["another-run"]',
    }
    if clause in runs:
        return dict(values, retrieval_run_ids_json=runs[clause])
    return _with_record(values, **in_record[clause])


CLAUSES = [
    "paired_missing",
    "paired_other_question",
    "paired_other_tournament",
    "label_unknown",
    "label_blob",
    "label_case",
    "index_negative",
    "index_real",
    "index_text",
    "runs_not_json",
    "runs_not_array",
    "runs_empty",
    "invocations_zero",
    "invocations_real",
    "cost_negative",
    "cost_text",
    "record_not_json",
    "record_id_mismatch",
    "record_question_mismatch",
    "record_tournament_mismatch",
    "packet_mismatch",
    "prompt_sha_mismatch",
    "prompt_version_mismatch",
    # Review round 1: 021 accepted an arm claiming a chain, and a run list that contradicted
    # the record, both of which the reader refuses.
    "record_version_two",
    "record_has_parent",
    "record_parent_absent",
    "runs_not_text",
    "runs_blank",
    "runs_without_records_run",
]


@pytest.mark.parametrize("clause", CLAUSES)
def test_the_insert_trigger_refuses_a_row_that_misdescribes_itself(
    conn: sqlite3.Connection, clause: str
) -> None:
    good = _arm_values(conn, "arm-good")
    with pytest.raises(sqlite3.IntegrityError, match="forecast_arms"):
        _insert(conn, "forecast_arms", _broken(conn, good, clause))
    _insert(conn, "forecast_arms", good)  # positive control: the well-formed twin is accepted


def test_one_row_per_paired_record_label_and_sample(
    written: tuple[sqlite3.Connection, str],
) -> None:
    conn, _ = written
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        _insert(conn, "forecast_arms", _arm_values(conn, "arm-dup", sample_index=0))
    with pytest.raises(ForecastArmError):
        append_forecast_arm(conn, **arm_call("arm-dup-2", sample_index=0))
    # The same index under the other label, or the next index, is another row.
    append_forecast_arm(conn, **arm_call("arm-ctl", arm_label="research_control", sample_index=0))
    append_forecast_arm(conn, **arm_call("arm-1", sample_index=1))


# --- the writer's own refusals ---------------------------------------------------------------


def _refusals() -> list[tuple[str, dict[str, Any]]]:
    other_packet = packet(run_ids=("run-arm", "run-other"))
    return [
        ("label_unknown", {"arm_label": "shadow"}),
        ("label_not_text", {"arm_label": 0}),
        ("index_negative", {"sample_index": -1}),
        ("index_bool", {"sample_index": True}),
        ("index_float", {"sample_index": 1.0}),
        ("paired_blank", {"paired_record_id": "  "}),
        ("paired_not_text", {"paired_record_id": 7}),
        # Found by the property pass: sqlite3 binds str as UTF-8, and a lone surrogate raised a
        # raw UnicodeEncodeError out of execute.
        ("paired_lone_surrogate", {"paired_record_id": "\ud800"}),
        ("path_lone_surrogate", {"raw_output_path": "\udfff.json"}),
        # Also found by it: past SQLite's INTEGER range sqlite3 raised a raw OverflowError.
        ("index_past_sqlite_integer", {"sample_index": 2**63}),
        ("invocations_past_sqlite_integer", {"model_invocations": 2**63}),
        ("paired_self", {"paired_record_id": "arm-x"}),
        ("cost_nan", {"cost_usd": float("nan")}),
        ("cost_inf", {"cost_usd": float("inf")}),
        ("cost_negative", {"cost_usd": -1.0}),
        ("cost_int", {"cost_usd": 1}),
        ("invocations_zero", {"model_invocations": 0}),
        ("invocations_bool", {"model_invocations": True}),
        ("path_blank", {"raw_output_path": ""}),
        ("path_not_text", {"raw_output_path": 3}),
        ("packet_other", {"packet": other_packet}),
        ("packet_other_question", {"packet": packet(question_id=QUESTION_ID + 1)}),
        ("packet_not_packet", {"packet": "packet"}),
        ("record_not_record", {"record": {"record_id": "arm-x"}}),
        (
            "record_in_a_chain",
            {"record": record("arm-x", forecast_version=2, parent_record_id=PAIRED_ID)},
        ),
        (
            "record_run_not_in_packet",
            {"record": record("arm-x", retrieval_run_id="run-elsewhere")},
        ),
        ("record_other_tournament", {"record": record("arm-x", tournament_id="other")}),
        ("paired_missing", {"paired_record_id": "no-such-record"}),
        # Review round 1: the record model admits these, and the writer used to commit a row its
        # own reader refused (a blank prompt version) or escape a raw OverflowError (a question
        # id outside SQLite's INTEGER range, on both sides).
        ("record_prompt_version_blank", {"record": record("arm-x", prompt_version=" ")}),
        (
            "question_past_sqlite_integer",
            {
                "record": record("arm-x", packet_=packet(2**63), question_id=2**63),
                "packet": packet(2**63),
            },
        ),
        (
            "question_below_sqlite_integer",
            {
                "record": record("arm-x", packet_=packet(-(2**63) - 1), question_id=-(2**63) - 1),
                "packet": packet(-(2**63) - 1),
            },
        ),
    ]


_WOULD_NOT_READ_BACK = (
    "the arm row would not read back: a value is outside what the ledger verifies"
)

_NAMED = {
    "paired_lone_surrogate": "paired_record_id must be a non-blank identifier",
    "path_lone_surrogate": "raw_output_path must be None or a non-blank path",
    "index_past_sqlite_integer": "sample_index must be an integer of at least 0",
    "invocations_past_sqlite_integer": "model_invocations must be an integer of at least 1",
    "packet_other": "the arm's packet is not the packet its record was built from",
    "record_run_not_in_packet": (
        "the arm's record names a retrieval run its packet does not carry"
    ),
    "record_in_a_chain": "an arm's record is version 1 with no parent: it is in no chain",
    "paired_self": "an arm cannot be paired with itself",
    "paired_missing": "the forecast arm row was refused by the ledger",
    "record_prompt_version_blank": _WOULD_NOT_READ_BACK,
    "question_past_sqlite_integer": _WOULD_NOT_READ_BACK,
    "question_below_sqlite_integer": _WOULD_NOT_READ_BACK,
}


@pytest.mark.parametrize(("name", "change"), _refusals(), ids=[name for name, _ in _refusals()])
def test_the_writer_refuses_a_malformed_argument_as_its_own_error(
    conn: sqlite3.Connection, name: str, change: dict[str, Any]
) -> None:
    with pytest.raises(ForecastArmError) as caught:
        append_forecast_arm(conn, **{**arm_call("arm-x"), **change})
    assert caught.value.__suppress_context__ or caught.value.__context__ is None
    if name in _NAMED:
        # Refused by the argument's own check, not by the ledger after the fact.
        assert str(caught.value) == _NAMED[name]
    assert "arm-x" not in str(caught.value) and PAIRED_ID not in str(caught.value)
    assert conn.execute("SELECT count(*) FROM forecast_arms").fetchone()[0] == 0
    append_forecast_arm(conn, **arm_call("arm-x"))  # positive control


def test_the_writer_refuses_a_non_connection() -> None:
    with pytest.raises(ForecastArmError):
        append_forecast_arm(object(), **arm_call("arm-x"))  # type: ignore[arg-type]
    with pytest.raises(ForecastArmError):
        read_forecast_arms(object())  # type: ignore[arg-type]


# --- the reader verifies what it returns -----------------------------------------------------


def test_the_reader_refuses_a_row_whose_hash_does_not_match(
    written: tuple[sqlite3.Connection, str],
) -> None:
    conn, arm_id = written
    columns = _columns(conn, "forecast_arms")
    (row,) = conn.execute(f"SELECT {', '.join(columns)} FROM forecast_arms").fetchall()
    assert isinstance(_stored(tuple(row)), StoredForecastArm)
    index = columns.index("record_sha256")
    tampered = (*row[:index], "f" * 64, *row[index + 1 :])
    with pytest.raises(ForecastArmError) as caught:
        _stored(tampered)
    assert str(caught.value) == "a stored forecast arm could not be read back"


def test_the_reader_refuses_an_arm_that_claims_a_chain(
    written: tuple[sqlite3.Connection, str],
) -> None:
    """Review round 1: the reader returned a chained arm as verified. The row is built past
    021's trigger (which now refuses it too), so only the reader's own rule is under test.
    The record model ties the two fields together (version 1 has no parent, every later
    version has one), so a version-2 record with a parent is the only chain it admits."""
    conn, arm_id = written
    columns = _columns(conn, "forecast_arms")
    (row,) = conn.execute(f"SELECT {', '.join(columns)} FROM forecast_arms").fetchall()
    chained = record(arm_id, forecast_version=2, parent_record_id=PAIRED_ID)
    index = columns.index("record_json")
    tampered = (
        *row[:index],
        canonical_record_json(chained),
        record_sha256(chained),
        *row[index + 2 :],
    )
    assert columns[index + 1] == "record_sha256"
    with pytest.raises(ForecastArmError) as caught:
        _stored(tampered)
    assert str(caught.value) == "a stored forecast arm could not be read back"
    unchained = record(arm_id)  # positive control: the same row with its own record reads back
    control = (
        *row[:index],
        canonical_record_json(unchained),
        record_sha256(unchained),
        *row[index + 2 :],
    )
    assert isinstance(_stored(control), StoredForecastArm)


# --- AC5: a ledger built at 020 upgrades with its rows untouched -----------------------------


def test_a_020_ledger_upgrades_to_021_with_its_rows_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    packaged = ledger_module._load_migrations
    path = tmp_path / "old.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(
            ledger_module, "_load_migrations", lambda: [m for m in packaged() if m[0] <= 20]
        )
        assert initialize_ledger(path) == 20
        old = connect(path)
        try:
            seed_paired(old)
            _insert(old, "shadow_forecasts", _shadow_row(old, "shadow-1", "lens-1"))
            before = {
                table: old.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                for table in ("forecast_records", "shadow_forecasts")
            }
            assert not old.execute(
                "SELECT 1 FROM sqlite_master WHERE name = 'forecast_arms'"
            ).fetchall()
        finally:
            old.close()
    assert initialize_ledger(path) == 22  # through 021 and on to 022 (M1-615)
    new = connect(path)
    try:
        for table, rows in before.items():
            assert new.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall() == rows
        assert read_forecast_record(new, PAIRED_ID).record_id == PAIRED_ID
        append_forecast_arm(new, **arm_call("arm-after-upgrade"))
        with pytest.raises(sqlite3.IntegrityError, match="never also be a shadow forecast id"):
            _insert(new, "forecast_arms", _arm_values(new, "shadow-1"))
    finally:
        new.close()
