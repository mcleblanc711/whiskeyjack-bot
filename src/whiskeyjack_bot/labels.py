"""Closed-vocabulary label sets, and the writer and verified reader for 022's sidecars (M1-615).

D63 makes legitimacy an **ex-ante label**: a source class is good if including it improves
scores, and a label is a valid quality signal if it predicts that. Labels need somewhere to live
that moves no stored hash, which is ``document_labels`` and ``question_labels`` (migration
022). This module is the only writer and the verified reader of both.

**The vocabulary is a registry in code, and the writer and the reader both enforce it.** A label
set is a name, a vocabulary version and, per key, the closed tuple of values that key admits
(:class:`LabelSetVersion`). An unknown set, version, key or value is refused as
:class:`LabelError` before anything is written, and a stored row that the registry does not admit
is refused on the way back out, because a value read back out of the ledger is untrusted. 022's
triggers hold the row's *shape* and nothing about its words: a vocabulary in SQL would make every
new label set a migration, which is the cost the sidecar pair exists to remove.

**A published vocabulary version is frozen.** Changing what a set admits is a new version, never
an edit, because every stored row names the version it was validated against. Each registered
version's :attr:`LabelSetVersion.sha256` is pinned in ``tests/unit/test_labels.py``, and that
test compares the pins with :data:`LABEL_REGISTRY` as sets, so an edit to a published version and
a new version added without a pin both fail it.

**M1-615 registered no production label set** (owner decision, 2026-12-03): each labeller
brings its own vocabulary. M1-369 registers ``publisher_class`` and ``resolution_source_match``;
M1-368 registers ``asknews_signals``; M1-207 (question form) and M1-360 (evidence roles) follow.
Tests use a fixture registry through the ``registry`` argument, which every writer and reader
takes.

**A key may be closed by shape instead of by list (M1-368).** A provider's own values are not ours
to enumerate: AskNews sends ``en-US``, ``Source Selection`` and any page rank. Such a key names a
:data:`LabelShape`, and its stored value is one of two things: the provider's value in its canonical
JSON spelling (``"en-US"`` with its quotes, ``-1``), or one of the bare words ``missing`` and
``malformed``. The spelling is what keeps them apart: a provider string that reads ``missing`` is
stored as ``"missing"``. :func:`provider_label` writes the form and :meth:`LabelSetVersion.admits`
checks it, on the way in and on the way out. A set with no shaped key keeps the digest it had.

**A labelling is one coherent unit.** One writer call labels one id under one set version, and
every row it writes carries the same ``labelling_id``. :func:`read_document_labels` and
:func:`read_question_labels` return one labelling, the latest: highest vocabulary version, then
latest ``created_at_utc``, then highest ``labelling_id``. That order reads only persisted values,
so a replay of an export picks the same labelling the ledger does.

**Labels never reach the model.** ``forecast/inputs.py`` does not read these tables or import this
module, and nothing that builds model input loads it; ``tests/unit/test_labels.py`` holds both
statically and out of process (AC5).

Errors: one type, :class:`LabelError`, with constant messages. No message echoes a set name, a
key, a value, an id or a stored value -- a label value can be provider text -- and every wrap is
``from None``.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal, TypeGuard, get_args

from whiskeyjack_bot.forecast.store import mint_record_id
from whiskeyjack_bot.lifecycle import LifecycleError, transaction

LabelSubject = Literal["document", "question"]
LABEL_SUBJECTS: tuple[LabelSubject, ...] = get_args(LabelSubject)

# Set names and keys are identifiers; values are short lower-case tokens. Both are authored in
# this file, never taken from a provider, so a near miss (case, whitespace, punctuation) is an
# unknown name and is refused, never normalized into a known one.
_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
_VALUE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_INTEGER = re.compile(r"-?[0-9]{1,19}")

# What a key closed by shape admits (M1-368): the provider's own string, or its own integer.
LabelShape = Literal["provider_integer", "provider_text"]
LABEL_SHAPES: tuple[LabelShape, ...] = get_args(LabelShape)
# The two values that are ours. Bare words, so no JSON spelling of a provider's value is either.
MISSING_VALUE: Final = "missing"
MALFORMED_VALUE: Final = "malformed"
_MAX_PROVIDER_TEXT: Final = 200
# Fixed width, so text order is time order: the reader's tiebreak compares these as text.
# ASCII digits only: ``\d`` also matches every Unicode decimal digit.
_CREATED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}\+00:00")

# The INTEGER range SQLite stores; outside it sqlite3 raises a raw OverflowError (M1-614).
_SQLITE_INTEGER_MIN = -(2**63)
_SQLITE_INTEGER_MAX = 2**63 - 1

_TABLES: Final[Mapping[LabelSubject, tuple[str, str]]] = {
    "document": ("document_labels", "document_id"),
    "question": ("question_labels", "question_id"),
}


class LabelError(Exception):
    """A label set, label or labelling could not be registered, stored or read back.

    The module's own error, for the project rule that callers handle one type. Messages are
    constants: none echoes a name, a key, a value, an id or a stored value.
    """


def _non_blank(value: object) -> bool:
    """Text a TEXT column can hold: not blank, no NUL, and encodable (see ``forecast/arms.py``)."""
    if type(value) is not str or value.strip() == "" or "\x00" in value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeError:
        return False
    return True


def _exact_text(value: object) -> bool:
    """Non-blank text with no surrounding whitespace, so two spellings cannot name one thing."""
    return _non_blank(value) and type(value) is str and value == value.strip()


def _is_int(value: object, minimum: int) -> TypeGuard[int]:
    return type(value) is int and minimum <= value <= _SQLITE_INTEGER_MAX


def provider_label(shape: LabelShape, value: object) -> str:
    """The stored form of a provider's ``value`` under ``shape``. Never raises, never coerces.

    ``None`` is ``missing``. A value of the wrong type (a boolean or a float is not an integer),
    blank text, text over 200 characters or that SQLite cannot hold, and an integer outside
    SQLite's range are ``malformed``. Anything else is the value itself in canonical JSON.
    """
    if value is None:
        return MISSING_VALUE
    if shape == "provider_text":
        if type(value) is str and _non_blank(value) and len(value) <= _MAX_PROVIDER_TEXT:
            return json.dumps(value, ensure_ascii=True)
        return MALFORMED_VALUE
    if shape == "provider_integer" and _is_int(value, _SQLITE_INTEGER_MIN):
        return str(value)
    return MALFORMED_VALUE


def _is_provider_label(shape: LabelShape, label: str) -> bool:
    """Whether ``label`` is a form :func:`provider_label` writes under ``shape``."""
    if label in (MISSING_VALUE, MALFORMED_VALUE):
        return True
    try:
        if shape == "provider_text":
            # Only a string literal is parsed, so nested JSON never reaches the parser.
            return label.startswith('"') and provider_label(shape, json.loads(label)) == label
        if shape == "provider_integer":
            return (
                _INTEGER.fullmatch(label) is not None and provider_label(shape, int(label)) == label
            )
    except ValueError:
        return False
    return False


# ── the registry ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class LabelSetVersion:
    """One version of one label set: its subject and, per key, the values the key admits.

    ``shapes`` holds the keys closed by a :data:`LabelShape` instead of a list (M1-368), in the
    same canonical order. A key is in one or the other, never both.

    The vocabulary is held canonically -- keys sorted, each key's values sorted and distinct --
    so that two spellings of one vocabulary are one value with one :attr:`sha256`. Build one with
    :func:`label_set_version`, which canonicalizes; constructing one directly requires the
    canonical form already.
    """

    name: str
    version: int
    subject: LabelSubject
    vocabulary: tuple[tuple[str, tuple[str, ...]], ...]
    shapes: tuple[tuple[str, LabelShape], ...] = ()

    def __post_init__(self) -> None:
        if type(self.name) is not str or not _NAME.fullmatch(self.name):
            raise LabelError("a label set name must be a lower-case identifier")
        if not _is_int(self.version, 1):
            raise LabelError("a label set version must be an integer of at least 1")
        if type(self.subject) is not str or self.subject not in LABEL_SUBJECTS:
            raise LabelError("a label set's subject must be document or question")
        if type(self.vocabulary) is not tuple or type(self.shapes) is not tuple:
            raise LabelError("a label set's vocabulary must be (key, values) pairs")
        if not self.vocabulary and not self.shapes:
            raise LabelError("a label set version must have at least one key")
        keys: list[str] = []
        for entry in self.vocabulary:
            if type(entry) is not tuple or len(entry) != 2:
                raise LabelError("a label set's vocabulary must be (key, values) pairs")
            key, values = entry
            if type(key) is not str or not _NAME.fullmatch(key):
                raise LabelError("a label key must be a lower-case identifier")
            if type(values) is not tuple or not values:
                raise LabelError("a label key must admit at least one value")
            if any(type(value) is not str or not _VALUE.fullmatch(value) for value in values):
                raise LabelError("a label value must be a short lower-case token")
            if list(values) != sorted(set(values)):
                raise LabelError("a label key's values must be sorted and distinct")
            keys.append(key)
        if keys != sorted(set(keys)):
            raise LabelError("a label set's keys must be sorted and distinct")
        shaped: list[str] = []
        for pair in self.shapes:
            if type(pair) is not tuple or len(pair) != 2:
                raise LabelError("a label set's shapes must be (key, shape) pairs")
            key, shape = pair
            if type(key) is not str or not _NAME.fullmatch(key):
                raise LabelError("a label key must be a lower-case identifier")
            if type(shape) is not str or shape not in LABEL_SHAPES:
                raise LabelError("a label key's shape is not a registered shape")
            shaped.append(key)
        if shaped != sorted(set(shaped)) or set(shaped) & set(keys):
            raise LabelError("a label set's keys must be sorted and distinct")

    def values_for(self, key: str) -> tuple[str, ...] | None:
        """The values ``key`` lists, or ``None`` when this version lists none for it."""
        for name, values in self.vocabulary:
            if name == key:
                return values
        return None

    def shape_for(self, key: str) -> LabelShape | None:
        """The shape ``key`` is closed by, or ``None`` when it is not a shaped key."""
        return dict(self.shapes).get(key)

    def has_key(self, key: str) -> bool:
        return self.values_for(key) is not None or self.shape_for(key) is not None

    def admits(self, key: str, value: str) -> bool:
        """Whether ``value`` may be stored under ``key``. The writer and the reader both ask."""
        shape = self.shape_for(key)
        if shape is not None:
            return _is_provider_label(shape, value)
        return value in (self.values_for(key) or ())

    @property
    def sha256(self) -> str:
        """The digest a published version is pinned by: a frozen version never changes it."""
        canonical = json.dumps(
            {
                "name": self.name,
                "subject": self.subject,
                "version": self.version,
                "vocabulary": [[key, list(values)] for key, values in self.vocabulary],
                # Absent when empty: a set published before M1-368 keeps the digest it is pinned by.
                **({"shapes": [list(pair) for pair in self.shapes]} if self.shapes else {}),
            },
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def label_set_version(
    name: str,
    version: int,
    subject: LabelSubject,
    vocabulary: Mapping[str, Any],
    shapes: Mapping[str, LabelShape] | None = None,
) -> LabelSetVersion:
    """Build a :class:`LabelSetVersion` from ``{key: values}``, canonicalizing the order.

    A duplicate value under one key is refused rather than collapsed: in an authored vocabulary
    it is a typo, and silently dropping it would hide one.
    """
    if not isinstance(vocabulary, Mapping):
        raise LabelError("a label set's vocabulary must be a mapping of key to values")
    pairs: list[tuple[str, tuple[str, ...]]] = []
    for key, values in vocabulary.items():
        if type(key) is not str:
            raise LabelError("a label key must be a lower-case identifier")
        if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple, frozenset)):
            raise LabelError("a label key's values must be a list of tokens")
        listed = list(values)
        if any(type(value) is not str for value in listed):
            raise LabelError("a label value must be a short lower-case token")
        if len(set(listed)) != len(listed):
            raise LabelError("a label key's values must be distinct")
        pairs.append((key, tuple(sorted(listed))))
    if shapes is None:
        shapes = {}
    if not isinstance(shapes, Mapping) or any(type(key) is not str for key in shapes):
        raise LabelError("a label set's shapes must be a mapping of key to shape")
    shaped = tuple(sorted(shapes.items(), key=lambda pair: pair[0]))
    return LabelSetVersion(name, version, subject, tuple(sorted(pairs)), shaped)


@dataclass(frozen=True)
class LabelRegistry:
    """Every registered label set version. Build one with :func:`build_registry`.

    Constructing one directly is held to the same rules (review round 1): each entry a
    :class:`LabelSetVersion`, each (name, version) once, each name on one subject.
    """

    entries: tuple[LabelSetVersion, ...]

    def __post_init__(self) -> None:
        if type(self.entries) is not tuple:
            raise LabelError("a registry's entries must be a tuple of label set versions")
        seen: dict[str, LabelSubject] = {}
        versions: set[tuple[str, int]] = set()
        for entry in self.entries:
            if not isinstance(entry, LabelSetVersion):
                raise LabelError("a registry entry must be a label set version")
            if (entry.name, entry.version) in versions:
                raise LabelError("a label set version is registered twice")
            if seen.setdefault(entry.name, entry.subject) != entry.subject:
                raise LabelError("every version of a label set must label the same subject")
            versions.add((entry.name, entry.version))

    def get(self, name: str, version: int) -> LabelSetVersion | None:
        for entry in self.entries:
            if entry.name == name and entry.version == version:
                return entry
        return None

    def subject_of(self, name: str) -> LabelSubject | None:
        """The subject of set ``name``, or ``None`` when no version of it is registered."""
        for entry in self.entries:
            if entry.name == name:
                return entry.subject
        return None


def build_registry(*entries: LabelSetVersion) -> LabelRegistry:
    """A registry of ``entries``, in (name, version) order; :class:`LabelRegistry` checks them."""
    if any(not isinstance(entry, LabelSetVersion) for entry in entries):
        raise LabelError("a registry entry must be a label set version")
    return LabelRegistry(tuple(sorted(entries, key=lambda entry: (entry.name, entry.version))))


# ── production label sets ─────────────────────────────────────────────────────
# M1-615 shipped the registry empty (owner decision, 2026-12-03) so that each labeller brings
# its own vocabulary. M1-369 registers the first two.

# What kind of publisher a document came from (M1-369, D63 RQ2). A **type**, never a verdict:
# no value scores credibility or judges by nationality or regime (D53). ``unlabelled`` is the
# value for a domain the reviewed registry (``config/publisher_classes.yaml``) does not list,
# never a guess; the registry itself may not assign it. ``forecasting_platform`` is not in the
# backlog row's list (owner decision 2026-12-04, recorded as a deviation in the notes).
PUBLISHER_CLASS_SET: Final = "publisher_class"
PUBLISHER_CLASS_KEY: Final = "class"
UNLABELLED_CLASS: Final = "unlabelled"
PUBLISHER_CLASS_V1: Final[LabelSetVersion] = label_set_version(
    PUBLISHER_CLASS_SET,
    1,
    "document",
    {
        PUBLISHER_CLASS_KEY: (
            "aggregator",
            "forecasting_platform",
            "local_news",
            "national_news",
            "official",
            "other",
            "reference",
            "social",
            "specialist",
            UNLABELLED_CLASS,
            "wire",
        )
    },
)

# Whether a document's host is one the resolution criteria of its run's question name, by
# ``research.quality``'s rule (M1-369, D63 RQ6). ``no_named_source``: the question names none.
RESOLUTION_SOURCE_MATCH_SET: Final = "resolution_source_match"
RESOLUTION_SOURCE_MATCH_KEY: Final = "match"
RESOLUTION_SOURCE_MATCH_V1: Final[LabelSetVersion] = label_set_version(
    RESOLUTION_SOURCE_MATCH_SET,
    1,
    "document",
    {RESOLUTION_SOURCE_MATCH_KEY: ("match", "no_match", "no_named_source")},
)

# AskNews's own per-article signals, exactly as the provider sent them (M1-368, D63 RQ6). Each key
# is the provider's field name. They are its claims, not ours: a value here is not a judgement this
# project makes about a publisher or a country (D53).
ASKNEWS_SIGNALS_SET: Final = "asknews_signals"
ASKNEWS_SIGNALS_V1: Final[LabelSetVersion] = label_set_version(
    ASKNEWS_SIGNALS_SET,
    1,
    "document",
    {},
    {
        "bias": "provider_text",
        "country": "provider_text",
        "language": "provider_text",
        "page_rank": "provider_integer",
        "reporting_voice": "provider_text",
        "sentiment": "provider_integer",
    },
)

LABEL_REGISTRY: Final[LabelRegistry] = build_registry(
    ASKNEWS_SIGNALS_V1, PUBLISHER_CLASS_V1, RESOLUTION_SOURCE_MATCH_V1
)


# ── labellers and stored labellings ─────────────────────────────────────────


@dataclass(frozen=True)
class Labeller:
    """Who produced a labelling: a program version, or a model id with its prompt's sha256.

    Exactly one of the two forms; 022's trigger holds the same rule. Build one with
    :meth:`program` or :meth:`model`.
    """

    program_version: str | None = None
    model_id: str | None = None
    prompt_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.program_version is not None:
            if self.model_id is not None or self.prompt_sha256 is not None:
                raise LabelError("a labeller is a program or a model, not both")
            if not _exact_text(self.program_version):
                raise LabelError("a program labeller's version must be non-blank text")
            return
        if not _exact_text(self.model_id):
            raise LabelError("a model labeller needs a non-blank model id")
        if type(self.prompt_sha256) is not str or not _SHA256.fullmatch(self.prompt_sha256):
            raise LabelError("a model labeller needs its prompt's lower-case sha256")

    @classmethod
    def program(cls, version: str) -> Labeller:
        return cls(program_version=version)

    @classmethod
    def model(cls, model_id: str, prompt_sha256: str) -> Labeller:
        return cls(model_id=model_id, prompt_sha256=prompt_sha256)


@dataclass(frozen=True)
class StoredLabelling:
    """One labelling read back and verified: every row one writer call wrote, keys sorted."""

    labelling_id: str
    subject: LabelSubject
    subject_id: str | int
    label_set: str
    label_set_version: int
    labels: tuple[tuple[str, str], ...]
    labeller: Labeller
    created_at_utc: str

    def as_dict(self) -> dict[str, str]:
        return dict(self.labels)


def _columns(subject: LabelSubject) -> tuple[str, ...]:
    return (
        "label_id",
        "labelling_id",
        _TABLES[subject][1],
        "label_set",
        "label_set_version",
        "label_key",
        "label_value",
        "labeller_program_version",
        "labeller_model_id",
        "labeller_prompt_sha256",
        "created_at_utc",
    )


def _valid_subject_id(subject: LabelSubject, value: object) -> bool:
    if subject == "document":
        return _non_blank(value)
    return _is_int(value, _SQLITE_INTEGER_MIN)


def _verified(
    subject: LabelSubject, rows: list[tuple[Any, ...]], registry: LabelRegistry
) -> StoredLabelling:
    """One labelling's rows, read back strictly against the registry.

    Every column typed; every row agreeing on everything but its key and value; each key once;
    the set version registered for this subject; and each key and value in its vocabulary. The
    writer passes every labelling it builds through this before the INSERT, so anything refused
    here is refused there, with no row written.
    """
    try:
        if not rows or any(type(row) is not tuple or len(row) != 11 for row in rows):
            raise ValueError
        if any(not _non_blank(row[0]) for row in rows) or len({row[0] for row in rows}) != len(
            rows
        ):
            raise ValueError
        # The row's own id is checked and dropped: everything below reads the labelling.
        rows = [row[1:] for row in rows]
        head = rows[0]
        for row in rows:
            # Types as well as values: ``True == 1``, so equality alone would let a boolean
            # version or id ride along with a head row that typed correctly.
            shared, head_shared = row[:4] + row[6:], head[:4] + head[6:]
            if shared != head_shared or [type(x) for x in shared] != [type(x) for x in head_shared]:
                raise ValueError
        labelling_id, subject_id, label_set, version = head[:4]
        if not _non_blank(labelling_id) or not _valid_subject_id(subject, subject_id):
            raise ValueError
        if type(label_set) is not str or not _is_int(version, 1):
            raise ValueError
        created_at = head[9]
        if type(created_at) is not str or not _CREATED_AT.fullmatch(created_at):
            raise ValueError
        datetime.fromisoformat(created_at)
        labeller = Labeller(head[6], head[7], head[8])
        entry = registry.get(label_set, version)
        if entry is None or entry.subject != subject:
            raise ValueError
        labels: dict[str, str] = {}
        for row in rows:
            key, value = row[4], row[5]
            if type(key) is not str or type(value) is not str or key in labels:
                raise ValueError
            if not entry.admits(key, value):
                raise ValueError
            labels[key] = value
    except (ValueError, LabelError):
        raise LabelError("a stored labelling does not verify against the label registry") from None
    return StoredLabelling(
        labelling_id=labelling_id,
        subject=subject,
        subject_id=subject_id,
        label_set=label_set,
        label_set_version=version,
        labels=tuple(sorted(labels.items())),
        labeller=labeller,
        created_at_utc=created_at,
    )


# ── the writers ──────────────────────────────────────────────────────────────


def _append(
    conn: sqlite3.Connection,
    subject: LabelSubject,
    subject_id: object,
    label_set: object,
    label_set_version: object,
    labels: object,
    labeller: object,
    registry: object,
) -> StoredLabelling:
    if not isinstance(conn, sqlite3.Connection):
        raise LabelError("the ledger connection is not a sqlite3 connection")
    if not isinstance(registry, LabelRegistry):
        raise LabelError("the label registry is not a label registry")
    if not _valid_subject_id(subject, subject_id):
        if subject == "document":
            raise LabelError("document_id must be a non-blank identifier")
        raise LabelError("question_id must be an integer SQLite can store")
    if type(label_set) is not str or not _is_int(label_set_version, 1):
        raise LabelError("label_set must be text and label_set_version an integer of at least 1")
    entry = registry.get(label_set, label_set_version)
    if entry is None:
        raise LabelError("no registered label set version has this name and version")
    if entry.subject != subject:
        raise LabelError("this label set labels a different subject")
    if not isinstance(labels, Mapping) or not labels:
        raise LabelError("labels must be a non-empty mapping of key to value")
    for key, value in labels.items():
        if type(key) is not str or not entry.has_key(key):
            raise LabelError("a label key is not in this label set version's vocabulary")
        if type(value) is not str or not entry.admits(key, value):
            raise LabelError("a label value is not in its key's vocabulary")
    if not isinstance(labeller, Labeller):
        raise LabelError("the labeller is not a Labeller")
    labelling_id = mint_record_id()
    created_at = datetime.now(timezone.utc).isoformat(timespec="microseconds")
    rows = [
        (
            mint_record_id(),
            labelling_id,
            subject_id,
            label_set,
            label_set_version,
            key,
            labels[key],
            labeller.program_version,
            labeller.model_id,
            labeller.prompt_sha256,
            created_at,
        )
        for key in sorted(labels)
    ]
    try:
        stored = _verified(subject, rows, registry)
    except LabelError:
        raise LabelError(
            "the labelling would not read back: a value is outside what the ledger verifies"
        ) from None
    table = _TABLES[subject][0]
    columns = _columns(subject)
    try:
        with transaction(conn):
            # Checked inside the write transaction, so the answer is the one the INSERT meets.
            # 022's trigger holds the same rule; this only makes the refusal say which one.
            if subject == "document":
                if (
                    conn.execute(
                        "SELECT 1 FROM research_documents WHERE document_id = ?", (subject_id,)
                    ).fetchone()
                    is None
                ):
                    raise LabelError("the labelled document is not stored in the ledger")
            elif (
                conn.execute(
                    "SELECT 1 WHERE EXISTS (SELECT 1 FROM forecast_records WHERE question_id = ?) "
                    "OR EXISTS (SELECT 1 FROM research_runs WHERE question_id = ?)",
                    (subject_id, subject_id),
                ).fetchone()
                is None
            ):
                raise LabelError(
                    "the ledger has no forecast record or research run for the question"
                )
            conn.executemany(
                f"INSERT INTO {table} ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                rows,
            )
    except (sqlite3.Error, LifecycleError):
        raise LabelError("the labelling was refused by the ledger") from None
    return stored


def append_document_labels(
    conn: sqlite3.Connection,
    *,
    document_id: str,
    label_set: str,
    label_set_version: int,
    labels: Mapping[str, str],
    labeller: Labeller,
    registry: LabelRegistry = LABEL_REGISTRY,
) -> StoredLabelling:
    """Write one labelling of a stored document; return it as the reader would.

    Raises :class:`LabelError` for every refusal, the writer's own and the ledger's: an unknown
    set, version, key or value, a set that labels questions, or a document the ledger lacks.
    """
    return _append(
        conn, "document", document_id, label_set, label_set_version, labels, labeller, registry
    )


def append_question_labels(
    conn: sqlite3.Connection,
    *,
    question_id: int,
    label_set: str,
    label_set_version: int,
    labels: Mapping[str, str],
    labeller: Labeller,
    registry: LabelRegistry = LABEL_REGISTRY,
) -> StoredLabelling:
    """Write one labelling of a question the ledger has seen; return it as the reader would.

    "Seen" is 022's rule: a ``forecast_records`` or ``research_runs`` row names the question.
    Raises :class:`LabelError` for every refusal.
    """
    return _append(
        conn, "question", question_id, label_set, label_set_version, labels, labeller, registry
    )


# ── the readers ──────────────────────────────────────────────────────────────


def _read_all(
    conn: sqlite3.Connection,
    subject: LabelSubject,
    subject_id: object,
    label_set: object,
    label_set_version: object,
    registry: object,
) -> list[StoredLabelling]:
    if not isinstance(conn, sqlite3.Connection):
        raise LabelError("the ledger connection is not a sqlite3 connection")
    if not isinstance(registry, LabelRegistry):
        raise LabelError("the label registry is not a label registry")
    if not _valid_subject_id(subject, subject_id):
        if subject == "document":
            raise LabelError("document_id must be a non-blank identifier")
        raise LabelError("question_id must be an integer SQLite can store")
    if type(label_set) is not str or registry.subject_of(label_set) is None:
        raise LabelError("no version of this label set is registered")
    if registry.subject_of(label_set) != subject:
        raise LabelError("this label set labels a different subject")
    if label_set_version is not None:
        if not _is_int(label_set_version, 1) or registry.get(label_set, label_set_version) is None:
            raise LabelError("no registered label set version has this name and version")
    table, subject_column = _TABLES[subject]
    query = (
        f"SELECT {', '.join(_columns(subject))} FROM {table} "
        f"WHERE {subject_column} = ? AND label_set = ?"
    )
    arguments: list[object] = [subject_id, label_set]
    if label_set_version is not None:
        query += " AND label_set_version = ?"
        arguments.append(label_set_version)
    query += " ORDER BY label_id"
    # One statement is one read snapshot: every labelling is judged from the same committed state.
    try:
        rows = [tuple(row) for row in conn.execute(query, arguments).fetchall()]
    except sqlite3.Error:
        raise LabelError("the labels could not be read") from None
    groups: dict[object, list[tuple[Any, ...]]] = {}
    for row in rows:
        groups.setdefault(row[1], []).append(row)
    # Every labelling is verified, not only the winner: a corrupt version or time on any row
    # could change which one wins.
    labellings = [_verified(subject, group, registry) for group in groups.values()]
    return sorted(
        labellings,
        key=lambda item: (item.label_set_version, item.created_at_utc, item.labelling_id),
    )


def _read(
    conn: sqlite3.Connection,
    subject: LabelSubject,
    subject_id: object,
    label_set: object,
    label_set_version: object,
    registry: object,
) -> StoredLabelling | None:
    labellings = _read_all(conn, subject, subject_id, label_set, label_set_version, registry)
    return labellings[-1] if labellings else None


def read_document_labels(
    conn: sqlite3.Connection,
    document_id: str,
    label_set: str,
    *,
    label_set_version: int | None = None,
    registry: LabelRegistry = LABEL_REGISTRY,
) -> StoredLabelling | None:
    """The latest labelling of ``document_id`` under ``label_set``, or ``None`` if it has none.

    Latest is the highest vocabulary version, then the latest ``created_at_utc``, then the
    highest ``labelling_id``. With ``label_set_version`` it is the latest at that version.
    """
    return _read(conn, "document", document_id, label_set, label_set_version, registry)


def read_document_labellings(
    conn: sqlite3.Connection,
    document_id: str,
    label_set: str,
    *,
    label_set_version: int | None = None,
    registry: LabelRegistry = LABEL_REGISTRY,
) -> list[StoredLabelling]:
    """Every labelling of ``document_id`` under ``label_set``, each verified, oldest first.

    The order is :func:`read_document_labels`'s, so its answer is this list's last element.
    For a caller whose own rule decides which labelling is current (M1-369: a publisher
    registry's version outranks the clock), every candidate is verified here, not only the
    one the timestamp would pick.
    """
    return _read_all(conn, "document", document_id, label_set, label_set_version, registry)


def read_question_labels(
    conn: sqlite3.Connection,
    question_id: int,
    label_set: str,
    *,
    label_set_version: int | None = None,
    registry: LabelRegistry = LABEL_REGISTRY,
) -> StoredLabelling | None:
    """The latest labelling of ``question_id`` under ``label_set``; see :func:`read_document_labels`."""
    return _read(conn, "question", question_id, label_set, label_set_version, registry)
