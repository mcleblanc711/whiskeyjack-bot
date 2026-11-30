"""SQLite attribution-ledger schema and access layer (M1-601).

The ledger is the v1 source of truth (decision D16): an append-only,
replayable record of every forecast, its evidence, approvals, submission
attempts, resolutions and scores. This module owns database connections and
migration application only. The database-level append-only enforcement
(UPDATE/DELETE-blocking triggers) and the lifecycle state machine shipped with
M1-603 -- see ``003_lifecycle_events.sql`` and :mod:`whiskeyjack_bot.lifecycle`;
forecast versioning and its writer are M1-602's. Pre-forecast (research/generation)
failure events shipped with M1-606 -- see ``004_pipeline_failure_events.sql`` and the
same module. ``005_research_run_counters.sql`` (M1-306) adds the two
discarded-evidence counters a research run had nowhere to record; its writers live in
:mod:`whiskeyjack_bot.research.store`.

Migrations live inside the package (:mod:`whiskeyjack_bot.migrations`) rather
than at the repository root shown in the handoff's proposed tree, so they ship
in the wheel and load via ``importlib.resources`` regardless of install layout.

Error hygiene follows ``ConfigError``/``SnapshotError``: a :class:`LedgerError`
never echoes stored row values, and wrapped raises use ``from None`` so an
underlying database exception cannot reprint a value through its cause chain.
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from importlib.resources import files
from pathlib import Path

LEDGER_SCHEMA_VERSION = 20

_MIGRATIONS_PACKAGE = "whiskeyjack_bot.migrations"
_MIGRATION_NAME_RE = re.compile(r"^(\d+)_.*\.sql$")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_BUSY_TIMEOUT_MS = 5000


class LedgerError(Exception):
    """The ledger database cannot be opened or migrated.

    Same hygiene rule as ``ConfigError``: the message never echoes stored
    values, and wrapped raises use ``from None`` so a mistakenly stored secret
    cannot surface through the underlying exception's text or traceback.
    """


def connect(path: Path, *, create: bool = True) -> sqlite3.Connection:
    """Open the ledger with WAL, foreign keys, recursive triggers and explicit
    transactions.

    ``create=False`` opens an **existing** database only, through SQLite's
    ``file:...?mode=rw`` URI, and fails rather than creating one. ``sqlite3.connect``
    creates a database for any path it is given, so a caller that has already checked the
    file exists still races the check: between the check and the open the file can be
    removed or rotated, and what comes back is then a brand-new empty ledger that answers
    questions about content it never held. Checking again cannot close that -- only an
    open that *cannot* create can (M2-701 review round 1, finding 1; reproduced).

    Ordinary local I/O races are reachable reliability conditions under CLAUDE.md's
    threat boundary, so this is not a defence against a hostile operator; it is the
    difference between a wrong answer and an error.

    The default stays ``True`` so that every existing caller -- and
    :func:`initialize_ledger`'s ordinary create-or-upgrade path -- is unchanged.

    Purely local file I/O: no network access on any path through here.
    """
    try:
        target: str | Path = path
        if not create:
            # as_uri() percent-encodes, and requires an absolute path; resolve() supplies
            # one (non-strict, so a missing file resolves rather than raising here -- the
            # refusal belongs to the open, which is the operation that is racing).
            target = f"{path.resolve().as_uri()}?mode=rw"
        conn = sqlite3.connect(target, uri=not create)
    except (sqlite3.Error, OSError, ValueError):
        # from None: the underlying error can name the file; wrap it and keep
        # the cause chain from reprinting anything about the target. OSError and
        # ValueError join sqlite3.Error because the create=False branch above can raise
        # them: resolve() an OSError, and as_uri() a ValueError on a path that resolve()
        # could not make absolute.
        raise LedgerError(f"cannot open ledger database at {path}") from None
    try:
        conn.row_factory = sqlite3.Row
        # Autocommit mode: DDL and migration bookkeeping run inside explicit
        # BEGIN/COMMIT blocks (spec: explicit transactions), while the pragmas
        # below run outside any transaction as SQLite requires.
        conn.isolation_level = None
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        journal_mode_row = conn.execute("PRAGMA journal_mode = WAL").fetchone()
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA foreign_keys = ON")
        foreign_keys_row = conn.execute("PRAGMA foreign_keys").fetchone()
        # The append-only guarantee depends on this one. `INSERT OR REPLACE` (and
        # `UPDATE OR REPLACE`) resolve a constraint conflict by DELETING the row in the
        # way -- and with recursive_triggers off, which is SQLite's default, those
        # deletes do not fire BEFORE DELETE triggers. Every block trigger in migration
        # 003 is therefore bypassable by a single REPLACE: an approval row can be
        # rewritten to 'rejected' underneath the event that points at it, a verified
        # submission attempt downgraded to success=0, or event_seq 1 erased so a history
        # begins at 2. Found in GPT review round 1, reproduced on all three counts.
        conn.execute("PRAGMA recursive_triggers = ON")
        recursive_triggers_row = conn.execute("PRAGMA recursive_triggers").fetchone()
    except sqlite3.Error:
        conn.close()
        raise LedgerError(f"cannot open ledger database at {path}") from None
    # PRAGMA journal_mode returns the mode actually in force. A filesystem/VFS that
    # cannot support WAL -- or a special path such as :memory: -- silently keeps a
    # different mode, which would break the ledger's durability assumptions, so fail
    # loudly rather than run in a mode the caller did not ask for.
    journal_mode = str(journal_mode_row[0]).lower() if journal_mode_row is not None else ""
    if journal_mode != "wal":
        conn.close()
        raise LedgerError(f"ledger database at {path} does not support WAL journal mode")
    # Read back for the same reason: an unknown or ignored PRAGMA is a silent no-op in
    # SQLite, and M1-607's non-blank-identifier guard leans on every unguarded identifier
    # column being an enforced foreign key into a guarded primary key -- a transitivity
    # that only holds if this pragma actually took. No deterministic failure is
    # reproducible on the supported SQLite runtime (the PRAGMA is recognized and set
    # outside a transaction), so this closes an unverified assumption rather than a
    # demonstrated defect (M1-609).
    foreign_keys = int(foreign_keys_row[0]) if foreign_keys_row is not None else 0
    if foreign_keys != 1:
        conn.close()
        raise LedgerError(f"ledger database at {path} does not support foreign keys")
    # Read back for the same reason: an unknown or ignored PRAGMA is a silent no-op in
    # SQLite, and a silently-off recursive_triggers restores the hole invisibly. The
    # setting is per *connection*, so this makes the append-only guarantee one about
    # connections opened here -- a raw `sqlite3` CLI session against the file can still
    # REPLACE, and SQLite offers no schema-level defence against that.
    recursive_triggers = int(recursive_triggers_row[0]) if recursive_triggers_row is not None else 0
    if recursive_triggers != 1:
        conn.close()
        raise LedgerError(f"ledger database at {path} does not support recursive triggers")
    return conn


def initialize_ledger(path: Path) -> int:
    """Create or upgrade the ledger schema; return the applied schema version.

    Idempotent: migrations already recorded in ``schema_migrations`` are
    skipped (after a checksum re-check), so re-running is a no-op that does not
    error. Fails safely on schema drift, duplicate migration numbers, or a
    database written by a newer build.

    Opens, migrates and closes. A caller that then *uses* the ledger wants
    :func:`open_verified_ledger` instead -- see its docstring for why reopening the
    pathname is not the same thing.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        # from None: the OSError can name parent paths; wrap it with a constant
        # message so nothing about the target filesystem is reprinted.
        raise LedgerError(f"cannot create ledger directory for {path}") from None
    conn = connect(path)
    try:
        return _migrate(conn)
    finally:
        conn.close()


def open_verified_ledger(path: Path) -> sqlite3.Connection:
    """Open an **existing** ledger, verify its schema, and return *that* connection.

    For a command that acts on a ledger someone else recorded. Two properties, and the
    second is the reason this is a function rather than two calls:

    - It never creates. ``sqlite3.connect`` brings a database into being for any path it
      is handed, so a caller who checks the file exists first still races the check: the
      file can be removed between the two, and what comes back is a brand-new empty
      ledger that answers questions about content it never held. Checking again cannot
      close that; ``create=False`` can.
    - **It verifies and returns the same open connection.** Verifying through one
      connection and then reopening the pathname is a second, worse window: both files
      exist, so refusing to create catches nothing, and an ordinary atomic rotation --
      a backup, a restore, a log-style rename -- in between means the schema that was
      checked and the database that is written are different files. On the approval path
      that lands an immutable decision in a ledger the command never read (M2-701 review
      round 2, finding 1; reproduced: the command exited 0, printed the *replacement's*
      hash, and left the verified ledger with no approval). Holding one connection makes
      the rotation harmless: the open descriptor still refers to the database that was
      verified, which is the ledger the operator was shown.

    The caller owns the returned connection and must close it.
    """
    conn = connect(path, create=False)
    try:
        _migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def connect_readonly(path: Path) -> sqlite3.Connection:
    """Open an **existing** ledger read-only, verify its schema, and apply nothing (M1-604).

    The third opener, for a caller that derives something *from* the ledger rather than
    recording something *in* it -- exports today, ``show`` and the attribution report
    dataset next. Neither existing opener can serve that:

    - :func:`connect` opens read-write, sets ``journal_mode = WAL`` and
      ``synchronous = NORMAL``, and its pragmas are writes.
    - :func:`open_verified_ledger` calls :func:`_migrate`, so reading through it would let
      an *export* migrate a ledger -- a derived read that rewrites its own source.

    ``file:...?mode=ro`` was chosen over ``immutable=1`` by measurement, and the difference
    is not a nuance. ``immutable=1`` asserts to SQLite that no other process can be writing;
    against a ledger whose ``-wal`` still holds committed frames it does not error, it
    **silently reads the stale main database** -- reproduced on a two-transaction ledger,
    where the second transaction's table came back ``no such table``. An export that
    silently omits every uncheckpointed row is exactly the shortcut CLAUDE.md forbids.
    ``mode=ro`` reads the WAL correctly and refuses every write: ``INSERT``, ``CREATE
    TABLE`` and ``PRAGMA user_version`` all raise *attempt to write a readonly database*.

    **What "read-only" does and does not promise about the files.** The main database and
    the ``-wal`` are left byte-identical -- a read-only connection cannot checkpoint, so no
    frame moves. The ``-shm`` is not: SQLite records read locks in it, and creates it (plus
    an empty ``-wal``) if the ledger was cleanly checkpointed. That file is derived lock
    state, regenerated from the WAL on demand, and every reader touches it, ``sqlite3``'s
    own shell included. The guarantee this function makes is about the ledger's *content*.

    Callers reading arbitrary columns should also set ``text_factory``: the default raises
    ``sqlite3.OperationalError`` on a column that is not valid UTF-8, and that message
    quotes the offending bytes. This function leaves the default alone because its own
    reads are confined to ``schema_migrations``.

    The schema is verified but never changed. A database written by a newer build is
    refused as it is by :func:`_migrate`; so is one whose applied migrations no longer
    match their packaged checksums, and one that is *behind* this build -- the columns a
    reader names may simply not exist there, and "run ``init-ledger``" is a better answer
    than ``no such column``.

    The caller owns the returned connection and must close it. Purely local file I/O.
    """
    try:
        # as_uri() percent-encodes and needs an absolute path; resolve() supplies one
        # (non-strict, so a missing file resolves here and the refusal belongs to the
        # open). mode=ro never creates, so the check-then-open race connect(create=False)
        # documents cannot arise here either.
        target = f"{path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(target, uri=True)
    except (sqlite3.Error, OSError, ValueError):
        # from None: the underlying error can name the file, and ValueError/OSError can
        # come from resolve()/as_uri() rather than from SQLite.
        raise LedgerError(f"cannot open ledger database at {path}") from None
    try:
        conn.row_factory = sqlite3.Row
        # Autocommit, so a caller can open one explicit deferred transaction and hold a
        # single snapshot across many reads. No journal_mode or synchronous pragma: both
        # are writes, and on a read-only connection they are the wrong request anyway.
        conn.isolation_level = None
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    except sqlite3.Error:
        conn.close()
        raise LedgerError(f"cannot open ledger database at {path}") from None
    try:
        _verify_schema(conn, path)
    except sqlite3.Error:
        # A read-only open is lazy: a file that is not a database at all opens fine and
        # fails at the first statement, which is _verify_schema's `sqlite_master` probe.
        # `connect` never reaches that probe raw -- its journal_mode pragma is guarded and
        # fails first -- so without this arm the third opener was the one that let
        # `file is not a database` escape unsanitized (GPT review round 1, B1).
        conn.close()
        raise LedgerError(f"cannot read ledger database at {path}") from None
    except BaseException:
        conn.close()
        raise
    return conn


def _verify_schema(conn: sqlite3.Connection, path: Path) -> None:
    """Check an open ledger against the packaged migrations without applying any.

    :func:`_migrate` without the writes: same newer-database refusal and the same
    per-migration checksum re-check, plus the one case ``_migrate`` answers by applying
    rather than refusing -- a database behind this build.
    """
    migrations = _load_migrations()
    applied = _applied_migrations(conn)
    _reject_newer_database(applied, migrations)
    for version, _, checksum in migrations:
        if version not in applied:
            # The version numbers here are derived from packaged filenames, not from row
            # content, so naming them leaks nothing (same reasoning as
            # _reject_newer_database).
            raise LedgerError(
                f"ledger database at {path} is behind this build's schema "
                f"(migration {version} has not been applied); run init-ledger first"
            )
        _verify_checksum(version, applied[version], checksum)


def _migrate(conn: sqlite3.Connection) -> int:
    """Apply every pending migration on an open connection; return the schema version.

    Takes a connection rather than a path so that verification and use cannot end up on
    two different databases. See :func:`open_verified_ledger`.
    """
    migrations = _load_migrations()
    applied = _applied_migrations(conn)
    _reject_newer_database(applied, migrations)
    for version, sql, checksum in migrations:
        if version in applied:
            _verify_checksum(version, applied[version], checksum)
            continue
        _apply_migration(conn, version, sql, checksum)
    return _current_version(conn)


def _applied_migrations(conn: sqlite3.Connection) -> dict[int, str]:
    """Return already-applied migrations as ``{version: stored_checksum}``.

    A malformed ``schema_migrations`` table (missing columns, or a non-integer
    version) is treated as an opening failure rather than allowed to raise a raw
    exception whose text could echo a stored value.
    """
    present = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_migrations'"
    ).fetchone()
    if present is None:
        return {}
    try:
        rows = conn.execute("SELECT version, checksum FROM schema_migrations").fetchall()
        return {int(row[0]): str(row[1]) for row in rows}
    except (sqlite3.Error, TypeError, ValueError):
        # from None: a malformed row (non-integer/NULL version, absent column) can
        # carry arbitrary stored bytes through the underlying message or traceback.
        raise LedgerError(
            "ledger schema_migrations table is malformed "
            "(detail withheld: it can echo stored values)"
        ) from None


def _current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        # from None: same hygiene as _applied_migrations -- never echo the value.
        raise LedgerError(
            "ledger schema_migrations contains a non-integer version "
            "(detail withheld: it can echo stored values)"
        ) from None


def _verify_checksum(version: int, stored: str, expected: str) -> None:
    if stored != expected:
        # Constant message: never echo the stored or expected checksum. A mismatch
        # means the packaged migration changed after it was applied (schema drift).
        raise LedgerError(
            f"ledger migration {version} does not match the checksum recorded when it "
            "was applied (schema drift)"
        )


def _reject_newer_database(applied: dict[int, str], migrations: list[tuple[int, str, str]]) -> None:
    if not applied:
        return
    highest_packaged = max((version for version, _, _ in migrations), default=0)
    if max(applied) > highest_packaged:
        # highest_applied is int(stored schema_migrations.version), i.e. row content,
        # so it must not appear in the message. highest_packaged is derived from the
        # packaged migration filenames and is safe to name.
        raise LedgerError(
            "ledger database was written by a newer build than this one supports "
            f"(this build's newest migration is {highest_packaged}); refusing to run"
        )


def _load_migrations() -> list[tuple[int, str, str]]:
    migrations: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    # An unreadable packaged migration is an ordinary local I/O failure (a permission change,
    # a broken install), and must arrive as this module's error rather than a raw traceback
    # (M5-805 review round 1, B2). The packaged file name is not content; it is named.
    try:
        entries = list(files(_MIGRATIONS_PACKAGE).iterdir())
    except (ImportError, OSError):
        # ImportError covers an installation missing the migrations subpackage, which
        # `files()` reports as ModuleNotFoundError (M5-805 review round 2).
        raise LedgerError("cannot list the packaged ledger migrations") from None
    for entry in entries:
        match = _MIGRATION_NAME_RE.match(entry.name)
        if match is None:
            continue
        version = int(match.group(1))
        if version in seen:
            raise LedgerError(f"duplicate ledger migration number {version}")
        seen.add(version)
        try:
            data = entry.read_bytes()
            text = data.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            raise LedgerError(f"cannot read packaged ledger migration {entry.name}") from None
        migrations.append((version, text, hashlib.sha256(data).hexdigest()))
    migrations.sort(key=lambda item: item[0])
    return migrations


def _apply_migration(conn: sqlite3.Connection, version: int, sql: str, checksum: str) -> None:
    applied_at = datetime.now(tz=timezone.utc).isoformat()
    # Split before opening the transaction so a splitter failure cannot leave an
    # open BEGIN for the caller's finally-close to roll back implicitly.
    statements = _statements(sql)
    try:
        conn.execute("BEGIN")
        for statement in statements:
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_migrations (version, applied_at_utc, checksum) VALUES (?, ?, ?)",
            (version, applied_at, checksum),
        )
        conn.execute("COMMIT")
    except sqlite3.Error:
        conn.execute("ROLLBACK")
        # version is a filename-derived integer, never a stored value.
        raise LedgerError(f"failed to apply ledger migration {version}") from None


def _statements(sql: str) -> list[str]:
    """Split a migration into individually executable statements.

    Supported grammar: a sequence of SQL statements each terminated by a
    semicolon. Splitting uses :func:`sqlite3.complete_statement` (a wrapper over
    C ``sqlite3_complete``) instead of a naive ``str.split(";")``, so a semicolon
    inside a string literal, an inline ``--`` comment, or a ``CREATE TRIGGER ...
    BEGIN ... END;`` body does not falsely end a statement. This is what lets
    ``003_lifecycle_events.sql``'s state-machine and append-only-enforcement
    triggers be applied by this same runner.

    The scan emits at every top-level statement terminator, so more than one
    statement may share a physical line (``CREATE TABLE a(x); CREATE TABLE b(y);``)
    -- ``conn.execute`` rejects a chunk holding two statements, so the split must be
    exact, not line-based. A remainder after the last complete statement that is not
    purely ``--`` line comments or ``/* ... */`` block comments means the final
    statement is unterminated and is rejected.
    """
    statements: list[str] = []
    buffer = ""
    for char in sql:
        buffer += char
        # complete_statement only ever flips to True on a terminating ``;``, so gate
        # the (cheap but non-trivial) call on that character. It stays False while the
        # ``;`` sits inside a string literal, a comment, or an unfinished trigger body.
        if char == ";" and sqlite3.complete_statement(buffer):
            statement = buffer.strip()
            buffer = ""
            if statement:
                statements.append(statement)
    if _has_executable_sql(buffer):
        raise LedgerError("ledger migration ends with an unterminated statement")
    return statements


def _has_executable_sql(text: str) -> bool:
    """True if ``text`` holds SQL beyond blank lines and ``--`` / ``/* */`` comments.

    Used only on the remainder trailing the last complete statement, where a
    well-formed migration leaves nothing but whitespace and comments.
    """
    without_block_comments = _BLOCK_COMMENT_RE.sub("", text)
    return any(
        stripped and not stripped.startswith("--")
        for stripped in (line.strip() for line in without_block_comments.splitlines())
    )
