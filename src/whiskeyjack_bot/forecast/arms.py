"""Labelled never-submittable forecast arms: the writer and the verified reader (M1-614).

D62: a live arm -- a second forecast generated in the worker pass beside the forecast the
worker submits -- is stored in ``forecast_arms`` (migration 021), a labelled table that no
approval or posting path can reach. Two consumers are queued: M1-410's aggregation members
(``aggregation_member``, several samples of the forecaster combined into the submitted
forecast, D60) and M1-372's research control (``research_control``, the baseline-packet
forecast beside the submitted extended-packet one). This module only **writes and reads**; its
callers are those items.

**An arm can never be approved, reserved or posted, and that is structural.** Every path that
can do any of those starts from a ``forecast_records`` row: ``approval.approve`` and
``submission.submission_key_for_record`` read one, and ``approval_events``,
``lifecycle_events``, ``submission_key_reservations``, ``submission_attempts`` and
``submission_reconciliations`` each have a foreign key to one. An arm is written to
``forecast_arms`` and nowhere else, and 021's ``forecast_records_refuse_arm_id`` stops an arm
id ever becoming a forecast record (``shadow_forecasts_refuse_arm_id`` does the same for the
shadow table, and the insert trigger refuses an id already used by either).

**No generation here, deliberately.** ``forecast/shadow.py`` both generates and stores, so it
imports ``forecast.generate``, which loads the provider SDKs into any importer (M5-809). This
module imports nothing that approves, posts or calls a provider, and
``tests/unit/test_forecast_arms.py`` measures that out of process.

**The writer cannot commit a row its own reader refuses.** Before the INSERT, the row it built
is passed through :func:`_stored`, the reader's verification, so whatever the argument checks
did not anticipate (a blank ``prompt_version`` the record model admits, a ``question_id``
outside SQLite's INTEGER range) is refused with no row written. Review round 1 found two such
gaps; this closes the class rather than the two cases.

Errors: one type, :class:`ForecastArmError`, with constant messages. No message echoes a
record, an id, a path or any stored value, and every wrap is ``from None``.
"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal, cast, get_args

from whiskeyjack_bot.forecast.record import (
    ForecastRecord,
    ForecastRecordError,
    canonical_record_json,
    record_from_json,
    record_sha256,
)
from whiskeyjack_bot.lifecycle import LifecycleError, transaction
from whiskeyjack_bot.research.packet import (
    PACKET_LOCALES_SCHEMA_VERSION,
    PACKET_SCHEMA_VERSION,
    PacketError,
    ResearchPacket,
    packet_sha256,
)

# The closed label vocabulary, owner-decided 2026-11-30. 021's insert trigger holds the same
# two names; a third is a DROP/CREATE of that trigger in a new migration, and a new member here.
ArmLabel = Literal["aggregation_member", "research_control"]
ARM_LABELS: tuple[ArmLabel, ...] = get_args(ArmLabel)

_PACKET_SCHEMA_VERSIONS = (PACKET_SCHEMA_VERSION, PACKET_LOCALES_SCHEMA_VERSION)

# The INTEGER range SQLite stores. Not a policy cap: outside it sqlite3 raises a raw
# ``OverflowError`` from ``execute`` (not a ``sqlite3.Error``), which the property pass found.
# Checked rather than caught, so the refusal says which argument is wrong.
_SQLITE_INTEGER_MIN = -(2**63)
_SQLITE_INTEGER_MAX = 2**63 - 1

_COLUMNS = (
    "arm_id",
    "paired_record_id",
    "question_id",
    "tournament_id",
    "arm_label",
    "sample_index",
    "research_packet_sha256",
    "packet_schema_version",
    "retrieval_run_ids_json",
    "prompt_version",
    "prompt_sha256",
    "record_json",
    "record_sha256",
    "raw_output_path",
    "cost_usd",
    "model_invocations",
    "created_at_utc",
)


class ForecastArmError(Exception):
    """A forecast arm could not be stored or read back.

    The module's own error, for the project rule that callers handle one type. Messages are
    constants: none echoes a record, a model reply, an id or a stored value.
    """


@dataclass(frozen=True)
class StoredForecastArm:
    """One ``forecast_arms`` row, read back and verified."""

    arm_id: str
    paired_record_id: str
    question_id: int
    tournament_id: str
    arm_label: ArmLabel
    sample_index: int
    research_packet_sha256: str
    packet_schema_version: str
    retrieval_run_ids: tuple[str, ...]
    prompt_version: str
    prompt_sha256: str
    record: ForecastRecord
    record_sha256: str
    raw_output_path: str | None
    cost_usd: float | None
    model_invocations: int
    created_at_utc: str


def _non_blank(value: object) -> bool:
    """Text a TEXT column can hold and an identifier can be: not blank, no NUL, and encodable.

    Encodable because sqlite3 binds ``str`` as UTF-8, and a lone surrogate raises a raw
    ``UnicodeEncodeError`` out of ``execute`` -- not a ``sqlite3.Error`` -- which the property
    pass found escaping the writer on its first run.
    """
    if type(value) is not str or value.strip() == "" or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def append_forecast_arm(
    conn: sqlite3.Connection,
    *,
    record: ForecastRecord,
    paired_record_id: str,
    arm_label: ArmLabel,
    sample_index: int,
    packet: ResearchPacket,
    raw_output_path: str | None,
    cost_usd: float | None,
    model_invocations: int,
) -> None:
    """Insert one ``forecast_arms`` row for ``record``, paired with ``paired_record_id``.

    ``record`` is the arm's forecast in canonical record form, built by the same builders as
    the record it is paired with, with the arm's id as its ``record_id`` (callers mint it with
    ``forecast.store.mint_record_id``). ``packet`` is the packet the model was shown: the row's
    run ids are its runs, in order, and its digest must be the one the record stamps, so the
    row cannot name evidence its record did not see. 021's trigger checks the pairing.

    Raises :class:`ForecastArmError` for every refusal, the writer's own and the ledger's.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise ForecastArmError("the ledger connection is not a sqlite3 connection")
    if not isinstance(record, ForecastRecord):
        raise ForecastArmError("the arm's forecast is not a forecast record")
    # One condition, not two: the record model already ties the parent to the version (version
    # 1 has none, every later version names one), so "or parent is not None" could never refuse
    # a record this one admits, and as a second half it would survive its own removal.
    if record.forecast_version != 1:
        raise ForecastArmError("an arm's record is version 1 with no parent: it is in no chain")
    if not _non_blank(paired_record_id):
        raise ForecastArmError("paired_record_id must be a non-blank identifier")
    if record.record_id == paired_record_id:
        raise ForecastArmError("an arm cannot be paired with itself")
    if type(arm_label) is not str or arm_label not in ARM_LABELS:
        raise ForecastArmError("arm_label must be one of the closed arm labels")
    if type(sample_index) is not int or not 0 <= sample_index <= _SQLITE_INTEGER_MAX:
        raise ForecastArmError("sample_index must be an integer of at least 0")
    if raw_output_path is not None and not _non_blank(raw_output_path):
        raise ForecastArmError("raw_output_path must be None or a non-blank path")
    if cost_usd is not None and (
        type(cost_usd) is not float or not math.isfinite(cost_usd) or cost_usd < 0
    ):
        raise ForecastArmError("cost_usd must be None or a finite non-negative float")
    if type(model_invocations) is not int or not 1 <= model_invocations <= _SQLITE_INTEGER_MAX:
        raise ForecastArmError("model_invocations must be an integer of at least 1")
    if not isinstance(packet, ResearchPacket):
        raise ForecastArmError("the arm's packet is not a research packet")
    try:
        digest = packet_sha256(packet)
    except PacketError:
        raise ForecastArmError("the arm's research packet could not be hashed") from None
    if packet.question_id != record.question_id:
        raise ForecastArmError("the arm's packet is for a different question than its record")
    if digest != record.research_packet_sha256:
        raise ForecastArmError("the arm's packet is not the packet its record was built from")
    run_ids = tuple(run.retrieval_run_id for run in packet.runs)
    if not run_ids:
        raise ForecastArmError("the arm's packet names no retrieval run")
    if record.retrieval_run_id not in run_ids:
        raise ForecastArmError("the arm's record names a retrieval run its packet does not carry")
    try:
        row = (
            record.record_id,
            paired_record_id,
            record.question_id,
            record.tournament_id,
            arm_label,
            sample_index,
            record.research_packet_sha256,
            PACKET_LOCALES_SCHEMA_VERSION if packet.locales else PACKET_SCHEMA_VERSION,
            json.dumps(list(run_ids)),
            record.model_settings.prompt_version,
            record.model_settings.prompt_sha256,
            canonical_record_json(record),
            record_sha256(record),
            raw_output_path,
            cost_usd,
            model_invocations,
            datetime.now(timezone.utc).isoformat(),
        )
        try:
            _stored(row)
        except ForecastArmError:
            raise ForecastArmError(
                "the arm row would not read back: a value is outside what the ledger verifies"
            ) from None
        with transaction(conn):
            conn.execute(
                f"INSERT INTO forecast_arms ({', '.join(_COLUMNS)}) "
                f"VALUES ({', '.join('?' for _ in _COLUMNS)})",
                row,
            )
    except (sqlite3.Error, ForecastRecordError, LifecycleError):
        raise ForecastArmError("the forecast arm row was refused by the ledger") from None


def read_forecast_arms(
    conn: sqlite3.Connection,
    *,
    paired_record_id: str | None = None,
    arm_label: ArmLabel | None = None,
) -> tuple[StoredForecastArm, ...]:
    """Every arm row, or those paired with one record and/or under one label.

    Ordered by ``(paired_record_id, arm_label, sample_index)``, the row's unique key, so the
    order is a property of the stored rows and not of the clock that wrote them.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise ForecastArmError("the ledger connection is not a sqlite3 connection")
    if paired_record_id is not None and not _non_blank(paired_record_id):
        raise ForecastArmError("paired_record_id must be None or a non-blank identifier")
    if arm_label is not None and (type(arm_label) is not str or arm_label not in ARM_LABELS):
        raise ForecastArmError("arm_label must be None or one of the closed arm labels")
    clauses: list[str] = []
    arguments: list[str] = []
    if paired_record_id is not None:
        clauses.append("paired_record_id = ?")
        arguments.append(paired_record_id)
    if arm_label is not None:
        clauses.append("arm_label = ?")
        arguments.append(arm_label)
    query = f"SELECT {', '.join(_COLUMNS)} FROM forecast_arms"
    if clauses:
        query += " WHERE " + " AND ".join(clauses)
    query += " ORDER BY paired_record_id, arm_label, sample_index"
    try:
        rows = conn.execute(query, arguments).fetchall()
    except sqlite3.Error:
        raise ForecastArmError("the forecast arms could not be read") from None
    return tuple(_stored(tuple(row)) for row in rows)


# Columns that must be non-blank text: every TEXT NOT NULL column.
_TEXT_COLUMNS = (0, 1, 3, 4, 6, 7, 8, 9, 10, 11, 12, 16)


def _stored(row: tuple[Any, ...]) -> StoredForecastArm:
    """One row, read back strictly: every column typed, the record re-hashed and matched.

    The same discipline as ``forecast/shadow.py:_stored`` and
    ``forecast/store.py:read_forecast_record``: a value read back out of the ledger is
    untrusted, so the stored ``record_sha256`` is recomputed from ``record_json``, and the
    record must name this row -- its id, question, tournament, packet and prompt -- and be
    version 1 with no parent. The writer runs every row it builds through this before the
    INSERT, so anything refused here is refused there too.
    """
    try:
        if type(row) is not tuple or len(row) != len(_COLUMNS):
            raise ValueError
        if any(not _non_blank(row[index]) for index in _TEXT_COLUMNS):
            raise ValueError
        if type(row[2]) is not int or not _SQLITE_INTEGER_MIN <= row[2] <= _SQLITE_INTEGER_MAX:
            raise ValueError
        if row[4] not in ARM_LABELS:
            raise ValueError
        if type(row[5]) is not int or row[5] < 0:
            raise ValueError
        if row[7] not in _PACKET_SCHEMA_VERSIONS:
            raise ValueError
        if row[13] is not None and not _non_blank(row[13]):
            raise ValueError
        if row[14] is not None and (
            type(row[14]) is not float or not math.isfinite(row[14]) or row[14] < 0
        ):
            raise ValueError
        if type(row[15]) is not int or row[15] < 1:
            raise ValueError
        runs = json.loads(row[8])
        if type(runs) is not list or not runs or any(not _non_blank(run) for run in runs):
            raise ValueError
        record = record_from_json(row[11])
        if record_sha256(record) != row[12]:
            raise ValueError
        if (
            record.record_id != row[0]
            or record.question_id != row[2]
            or record.tournament_id != row[3]
            or record.research_packet_sha256 != row[6]
            or record.model_settings.prompt_version != row[9]
            or record.model_settings.prompt_sha256 != row[10]
            or record.retrieval_run_id not in runs
            # An arm is in no chain: the writer and 021's trigger refuse one that claims to be.
            # The version alone decides it; the record model ties the parent to the version.
            or record.forecast_version != 1
        ):
            raise ValueError
    except (ValueError, TypeError, RecursionError, ForecastRecordError):
        raise ForecastArmError("a stored forecast arm could not be read back") from None
    return StoredForecastArm(
        arm_id=row[0],
        paired_record_id=row[1],
        question_id=row[2],
        tournament_id=row[3],
        arm_label=cast(ArmLabel, row[4]),
        sample_index=row[5],
        research_packet_sha256=row[6],
        packet_schema_version=row[7],
        retrieval_run_ids=tuple(runs),
        prompt_version=row[9],
        prompt_sha256=row[10],
        record=record,
        record_sha256=row[12],
        raw_output_path=row[13],
        cost_usd=row[14],
        model_invocations=row[15],
        created_at_utc=row[16],
    )
