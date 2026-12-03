"""Properties of the label registry, writer and verified reader (M1-615, AC2 and AC4).

The convention's properties, plus the reach tests that keep them honest (docs/LESSONS.md):

1. **The writer raises nothing but its own error, and no message carries a value.** Every call
   starts well-formed and has exactly **one** argument replaced by a hostile draw. The outcome is
   a written labelling or a :class:`LabelError` whose message is one of the module's own constant
   strings, read out of its source, with no cause and no printable context.
2. **Near misses are unknown names.** Every key and value of the fixture vocabulary is respelled
   in each way a provider or a typo respells it (case, surrounding whitespace, a lookalike
   letter, Unicode normalization, another set's or another key's word). Each is refused, and
   nothing is written. This runs exhaustively, not by sampling: the list is small and finite.
3. **The reader does the same on a stored row with one column replaced**, and anything it
   accepts is inside the registry.
4. **"Latest" is a total order**: over any sequence of writes the reader returns the maximum by
   ``(version, created_at_utc, labelling_id)``, and a named version the maximum within it.
5. **Replay stability**: the stored rows, through ``json.dumps(ensure_ascii=True,
   sort_keys=True)`` and back, verify to the same labelling, and pick the same latest one.
6. **The vocabulary builder** raises only :class:`LabelError`, and a vocabulary's digest does not
   depend on how it was spelled.

Each example runs inside ``BEGIN`` ... ``ROLLBACK`` on one module-scoped ledger, so the writer's
own transaction nests as a savepoint and no example sees another's rows.
"""

from __future__ import annotations

import ast
import json
import sqlite3
import unicodedata
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from label_rows import (
    ENCODINGS,
    FORM_V1,
    MODEL,
    PROGRAM,
    PUBLISHER_V1,
    PUBLISHER_V2,
    REGISTRY,
    UNKNOWN_QUESTION,
    open_label_ledger,
)
from strategies import HOSTILE_TEXT

from whiskeyjack_bot.labels import (
    LabelError,
    Labeller,
    StoredLabelling,
    _columns,
    _verified,
    append_document_labels,
    label_set_version,
    read_document_labels,
)

LABELS_SOURCE = Path(__file__).resolve().parents[2] / "src/whiskeyjack_bot/labels.py"


def _constant_messages() -> frozenset[str]:
    """Every string literal the module passes to ``LabelError``; any other argument fails."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(LABELS_SOURCE.read_text(encoding="utf-8"))):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "LabelError"
        ):
            (argument,) = node.args
            assert isinstance(argument, ast.Constant) and isinstance(argument.value, str)
            found.add(argument.value)
    return frozenset(found)


MESSAGES = _constant_messages()
READ_BACK = "a stored labelling does not verify against the label registry"
REFUSED_BY_LEDGER = "the labelling was refused by the ledger"


def _assert_sanitized(exc: LabelError) -> None:
    assert str(exc) in MESSAGES, str(exc)
    assert exc.__cause__ is None
    assert exc.__suppress_context__ or exc.__context__ is None


@pytest.fixture(scope="module")
def ledger(
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[tuple[sqlite3.Connection, tuple[str, ...]]]:
    conn, document_ids = open_label_ledger(tmp_path_factory.mktemp("labels") / "l.sqlite3")
    try:
        yield conn, document_ids
    finally:
        conn.close()


def _rows(conn: sqlite3.Connection) -> int:
    return sum(
        conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("document_labels", "question_labels")
    )


def _attempt(conn: sqlite3.Connection, call: dict[str, Any]) -> str:
    """``"written"`` or the refusal's message; anything else escapes and fails the test."""
    conn.execute("BEGIN")
    try:
        written = append_document_labels(conn, **call)
        assert _rows(conn) == len(written.labels) >= 1
        assert written == read_document_labels(
            conn,
            written.subject_id,
            written.label_set,
            registry=REGISTRY,  # type: ignore[arg-type]
        )
        return "written"
    except LabelError as exc:
        _assert_sanitized(exc)
        assert _rows(conn) == 0
        return str(exc)
    finally:
        conn.execute("ROLLBACK")


# --- 1. the writer -----------------------------------------------------------------------


def _uniform(choices: list[Any]) -> st.SearchStrategy[Any]:
    """A near-uniform choice; ``sampled_from`` in a composite skews to the first (M1-614)."""
    return st.integers(0, 2**32 - 1).map(lambda value: choices[value % len(choices)])


_JUNK = st.one_of(
    HOSTILE_TEXT,
    st.none(),
    st.booleans(),
    st.integers(),
    st.floats(),
    st.binary(max_size=4),
    st.lists(st.integers(), max_size=2),
)


def _base(document_id: str) -> dict[str, Any]:
    return {
        "document_id": document_id,
        "label_set": "fixture_publisher",
        "label_set_version": 1,
        "labels": {"class": "wire", "region": "foreign"},
        "labeller": PROGRAM,
        "registry": REGISTRY,
    }


_LABELS = st.one_of(
    # Valid under v1 (which the base call names): every subset that is non-empty.
    _uniform([{"class": "wire"}, {"region": "domestic"}, {"class": "local", "region": "foreign"}]),
    _uniform([{}, {"class": "official"}, {"tier": "wire"}, {"class": "Wire"}, [("class", "wire")]]),
    st.dictionaries(HOSTILE_TEXT, HOSTILE_TEXT, max_size=2),
    st.dictionaries(_uniform(["class", "region"]), _JUNK, min_size=1, max_size=2),
    _JUNK,
)
_MUTATIONS: dict[str, st.SearchStrategy[Any]] = {
    "document_id": st.one_of(
        _uniform(["", " \t", "doc-not-stored", "doc\x00"]), HOSTILE_TEXT, _JUNK
    ),
    "label_set": st.one_of(
        _uniform(["fixture_publisher", "fixture_form", "Fixture_Publisher", "fixture_publisher "]),
        HOSTILE_TEXT,
        _JUNK,
    ),
    "label_set_version": st.one_of(_uniform([1, 2, 3, 0, -1, True, 2**63]), st.integers(), _JUNK),
    "labels": _LABELS,
    "labeller": st.one_of(_uniform([PROGRAM, MODEL, "program 1.0", None]), _JUNK),
    "registry": st.one_of(_uniform([REGISTRY, {}, None]), _JUNK),
}


def _pick(draw: st.DrawFn, choices: list[Any]) -> Any:
    return choices[draw(st.integers(0, 2**32 - 1)) % len(choices)]


@st.composite
def _calls(draw: st.DrawFn) -> tuple[str, dict[str, Any] | None]:
    """One in ten untouched; otherwise exactly one argument replaced. The document id is
    filled in by the test, which owns the ledger."""
    if _pick(draw, list(range(10))) == 0:
        return "none", None
    field = _pick(draw, sorted(_MUTATIONS))
    return field, {field: draw(_MUTATIONS[field])}


def _call(document_id: str, change: dict[str, Any] | None) -> dict[str, Any]:
    return {**_base(document_id), **(change or {})}


@given(case=_calls())
@settings(max_examples=300)
def test_the_writer_raises_only_its_own_error_with_a_constant_message(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
    case: tuple[str, dict[str, Any] | None],
) -> None:
    conn, (document_id, _) = ledger
    field, change = case
    outcome = _attempt(conn, _call(document_id, change))
    if field == "none":
        assert outcome == "written"


# Refusals only the reader, the ledger or a registry/labeller constructor can produce: the
# writer's strategy is not expected to reach these through one replaced argument.
_NOT_THE_WRITERS = {
    READ_BACK,
    REFUSED_BY_LEDGER,
    "the labelling would not read back: a value is outside what the ledger verifies",
    "the ledger connection is not a sqlite3 connection",
    "question_id must be an integer SQLite can store",
    "the ledger has no forecast record or research run for the question",
    "the labels could not be read",
    "no version of this label set is registered",
}


def test_the_writer_strategy_reaches_every_refusal_and_writes(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    outcomes: Counter[str] = Counter()
    by_field: Counter[tuple[str, bool]] = Counter()

    @settings(max_examples=1500, database=None, derandomize=True, deadline=None)
    @given(_calls())
    def draw(case: tuple[str, dict[str, Any] | None]) -> None:
        field, change = case
        outcome = _attempt(conn, _call(document_id, change))
        outcomes[outcome] += 1
        by_field[(field, outcome == "written")] += 1

    draw()
    writer_messages = {
        message
        for message in MESSAGES
        if message not in _NOT_THE_WRITERS
        # Registry and labeller construction messages belong to those constructors.
        and not message.startswith(
            ("a label", "a program", "a model", "every version", "a registry")
        )
    }
    reached = set(outcomes) - {"written"}
    assert writer_messages <= reached, sorted(writer_messages - reached)
    assert outcomes["written"] >= 50
    # Every mutated argument both writes (a valid replacement) and refuses.
    for field in _MUTATIONS:
        assert by_field[(field, False)] > 0, field
        if field not in ("registry", "document_id"):
            assert by_field[(field, True)] > 0, field


# --- 2. near misses ----------------------------------------------------------------------

# A lookalike for each Latin letter the fixture words use: Cyrillic, Greek or fullwidth.
_LOOKALIKES = {"a": "а", "c": "с", "e": "е", "o": "о", "i": "і", "l": "ⅼ", "r": "г", "w": "ԝ"}


def _respellings(word: str) -> set[str]:
    spellings = {
        word.upper(),
        word.title(),
        word.capitalize(),
        f" {word}",
        f"{word} ",
        f"\t{word}",
        f"{word}\n",
        f"{word}.",
        word.replace("_", "-"),
        word.replace("_", " "),
        word.replace("_", ""),
        word + "s",
        word[:-1],
        unicodedata.normalize("NFKD", word.replace("e", "é")),
        word.replace("e", "é"),
        "".join(chr(ord(ch) + 0xFEE0) if ch.isalpha() else ch for ch in word),  # fullwidth
    }
    for latin, lookalike in _LOOKALIKES.items():
        if latin in word:
            spellings.add(word.replace(latin, lookalike, 1))
    spellings.discard(word)
    return spellings


def _near_miss_keys() -> list[str]:
    known = {key for key, _ in PUBLISHER_V1.vocabulary}
    other_sets = {key for entry in (FORM_V1,) for key, _ in entry.vocabulary}
    found = {spelling for key in known for spelling in _respellings(key)} | other_sets
    return sorted(found - known)


def _near_miss_values(key: str) -> list[str]:
    admitted = set(PUBLISHER_V1.values_for(key) or ())
    elsewhere = {
        value
        for entry in (PUBLISHER_V1, PUBLISHER_V2, FORM_V1)
        for _, values in entry.vocabulary
        for value in values
    }
    found = {spelling for value in admitted for spelling in _respellings(value)} | elsewhere
    return sorted(found - admitted)


def test_every_near_miss_key_is_refused_and_writes_nothing(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    misses = _near_miss_keys()
    assert len(misses) >= 30 and "form" in misses and "Class" in misses  # the list is the list
    for key in misses:
        outcome = _attempt(conn, _call(document_id, {"labels": {"class": "wire", key: "foreign"}}))
        assert outcome == "a label key is not in this label set version's vocabulary", repr(key)


def test_every_near_miss_value_is_refused_and_writes_nothing(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    checked = 0
    for key, _ in PUBLISHER_V1.vocabulary:
        misses = _near_miss_values(key)
        # v2's "official" and another key's words are in every list: the version and the key a
        # value is checked against are the row's own, not the union of the registry.
        assert "official" in misses and "announce_by_date" in misses
        for value in misses:
            outcome = _attempt(conn, _call(document_id, {"labels": {key: value}}))
            assert outcome == "a label value is not in its key's vocabulary", (key, repr(value))
            checked += 1
    assert checked >= 60


def test_every_near_miss_set_name_is_refused(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    for name in _respellings("fixture_publisher"):
        outcome = _attempt(conn, _call(document_id, {"label_set": name}))
        assert outcome == "no registered label set version has this name and version", repr(name)


# --- 3. the reader -----------------------------------------------------------------------

_COLUMN_NAMES = _columns("document")
_READER_JUNK = st.one_of(
    _uniform(["wire", "official", "Wire", "class", "region", 1, 2, 0, None, "", "\t"]),
    HOSTILE_TEXT,
    st.integers(-3, 3),
    st.floats(allow_nan=False),
    st.binary(max_size=3),
)


@st.composite
def _corruptions(draw: st.DrawFn) -> tuple[int, Any]:
    # Columns 1-3 (the labelling, subject and set) change which rows the query selects or
    # whether the trigger admits the row at all; the rest are what the reader must judge.
    return _pick(draw, list(range(len(_COLUMN_NAMES)))), draw(_READER_JUNK)


def _read_after_inserting(
    conn: sqlite3.Connection, document_id: str, column: int, value: Any
) -> str:
    conn.execute("BEGIN")
    try:
        append_document_labels(conn, **_base(document_id))
        row = list(
            conn.execute(
                f"SELECT {', '.join(_COLUMN_NAMES)} FROM document_labels ORDER BY label_id LIMIT 1"
            ).fetchone()
        )
        # A labelling of its own, so the trigger's agreement and UNIQUE clauses do not refuse it
        # before the reader is asked: the reader is what is under test.
        row[0], row[1] = "label-corrupt", "labelling-corrupt"
        row[column] = value
        try:
            conn.execute(
                f"INSERT INTO document_labels ({', '.join(_COLUMN_NAMES)}) "
                f"VALUES ({', '.join('?' for _ in _COLUMN_NAMES)})",
                row,
            )
        except (sqlite3.Error, OverflowError, UnicodeEncodeError):
            return "trigger"
        try:
            read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
        except LabelError as exc:
            _assert_sanitized(exc)
            return str(exc)
        assert read is not None
        entry = REGISTRY.get(read.label_set, read.label_set_version)
        assert entry is not None and entry.subject == "document"
        for key, label in read.labels:
            assert label in (entry.values_for(key) or ())
        return "read"
    finally:
        conn.execute("ROLLBACK")


@given(case=_corruptions())
@settings(max_examples=300)
def test_the_reader_raises_only_its_own_error_and_returns_only_registered_labels(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]], case: tuple[int, Any]
) -> None:
    conn, (document_id, _) = ledger
    _read_after_inserting(conn, document_id, *case)


def test_the_reader_strategy_reaches_every_outcome_on_the_columns_it_judges(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = ledger
    by_column: Counter[tuple[int, str]] = Counter()

    @settings(max_examples=1500, database=None, derandomize=True, deadline=None)
    @given(_corruptions())
    def draw(case: tuple[int, Any]) -> None:
        outcome = _read_after_inserting(conn, document_id, *case)
        by_column[(case[0], "refused" if outcome == READ_BACK else outcome)] += 1

    draw()
    # The vocabulary columns -- version, key, value -- are the registry's alone: the trigger
    # admits a shape the registry does not, so each is both refused by the reader and, with a
    # legitimate replacement, read. The shape columns -- program labeller and time -- are refused
    # by the trigger itself since review round 1, so the reader never sees a bad one; each is
    # both trigger-refused and read. (Trigger/reader agreement on those is property 7's.)
    assert _COLUMN_NAMES[4:8] + _COLUMN_NAMES[10:] == (
        "label_set_version",
        "label_key",
        "label_value",
        "labeller_program_version",
        "created_at_utc",
    )
    for column in (4, 5, 6):
        assert by_column[(column, "refused")] > 0, _COLUMN_NAMES[column]
        assert by_column[(column, "read")] > 0, _COLUMN_NAMES[column]
    for column in (7, 10):
        assert by_column[(column, "refused")] == 0, _COLUMN_NAMES[column]
        assert by_column[(column, "trigger")] > 0, _COLUMN_NAMES[column]
    assert by_column[(7, "read")] > 0


# --- 4. latest is a total order ------------------------------------------------------------

_WRITES = st.lists(
    st.tuples(
        _uniform([1, 2]),
        _uniform(
            [{"class": "wire"}, {"class": "local", "region": "domestic"}, {"region": "foreign"}]
        ),
        _uniform([PROGRAM, MODEL]),
    ),
    min_size=1,
    max_size=6,
)


@given(writes=_WRITES)
@settings(max_examples=150)
def test_the_reader_returns_the_maximum_labelling_by_version_time_and_id(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
    writes: list[tuple[int, dict[str, str], Labeller]],
) -> None:
    conn, (document_id, _) = ledger
    conn.execute("BEGIN")
    try:
        written: list[StoredLabelling] = []
        for version, labels, labeller in writes:
            written.append(
                append_document_labels(
                    conn,
                    document_id=document_id,
                    label_set="fixture_publisher",
                    label_set_version=version,
                    labels=labels,
                    labeller=labeller,
                    registry=REGISTRY,
                )
            )
        order = lambda item: (item.label_set_version, item.created_at_utc, item.labelling_id)  # noqa: E731
        assert len({order(item) for item in written}) == len(written)  # a total order
        assert read_document_labels(
            conn, document_id, "fixture_publisher", registry=REGISTRY
        ) == max(written, key=order)
        for version in (1, 2):
            at_version = [item for item in written if item.label_set_version == version]
            expected = max(at_version, key=order) if at_version else None
            assert (
                read_document_labels(
                    conn,
                    document_id,
                    "fixture_publisher",
                    label_set_version=version,
                    registry=REGISTRY,
                )
                == expected
            )
    finally:
        conn.execute("ROLLBACK")


# --- 5. replay stability -------------------------------------------------------------------


@given(writes=_WRITES)
@settings(max_examples=100)
def test_stored_rows_survive_the_persisted_form_and_pick_the_same_latest(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
    writes: list[tuple[int, dict[str, str], Labeller]],
) -> None:
    conn, (document_id, _) = ledger
    conn.execute("BEGIN")
    try:
        written = [
            append_document_labels(
                conn,
                document_id=document_id,
                label_set="fixture_publisher",
                label_set_version=version,
                labels=labels,
                labeller=labeller,
                registry=REGISTRY,
            )
            for version, labels, labeller in writes
        ]
        stored = [
            dict(zip(_COLUMN_NAMES, tuple(row), strict=True))
            for row in conn.execute(
                f"SELECT {', '.join(_COLUMN_NAMES)} FROM document_labels ORDER BY label_id"
            )
        ]
        persisted = json.dumps(stored, ensure_ascii=True, sort_keys=True)
        replayed: dict[str, list[tuple[Any, ...]]] = {}
        for row in json.loads(persisted):
            replayed.setdefault(row["labelling_id"], []).append(
                tuple(row[name] for name in _COLUMN_NAMES)
            )
        labellings = [_verified("document", rows, REGISTRY) for rows in replayed.values()]
        assert sorted(labellings, key=lambda item: item.labelling_id) == sorted(
            written, key=lambda item: item.labelling_id
        )
        order = lambda item: (item.label_set_version, item.created_at_utc, item.labelling_id)  # noqa: E731
        assert max(labellings, key=order) == read_document_labels(
            conn, document_id, "fixture_publisher", registry=REGISTRY
        )
    finally:
        conn.execute("ROLLBACK")


# --- 6. the vocabulary builder -------------------------------------------------------------

_WORDS = st.one_of(_uniform(["class", "region", "wire", "local", "a", "b_c", "x1"]), HOSTILE_TEXT)
_VOCABULARIES = st.one_of(
    st.dictionaries(_WORDS, st.lists(_WORDS, max_size=4), max_size=3),
    st.dictionaries(_WORDS, _JUNK, max_size=2),
    _JUNK,
)


@given(
    name=st.one_of(_uniform(["fixture", "Fixture", "fixture "]), HOSTILE_TEXT, _JUNK),
    version=st.one_of(_uniform([1, 2, 0, True]), _JUNK),
    subject=st.one_of(_uniform(["document", "question", "documents"]), _JUNK),
    vocabulary=_VOCABULARIES,
)
@settings(max_examples=300)
def test_the_builder_raises_only_label_error_and_digests_independently_of_spelling(
    name: Any, version: Any, subject: Any, vocabulary: Any
) -> None:
    try:
        built = label_set_version(name, version, subject, vocabulary)
    except LabelError as exc:
        _assert_sanitized(exc)
        return
    reversed_spelling = {
        key: list(reversed(values)) for key, values in reversed(vocabulary.items())
    }
    again = label_set_version(name, version, subject, reversed_spelling)
    assert again == built and again.sha256 == built.sha256


def test_the_builder_strategy_reaches_both_outcomes() -> None:
    outcomes: Counter[bool] = Counter()

    @settings(max_examples=800, database=None, derandomize=True, deadline=None)
    @given(
        st.dictionaries(
            _uniform(["class", "region", "Class", " a", "b_c"]),
            # Mostly well-formed lists, so acceptance is common; duplicates, an empty list, a
            # bad key or a bad token each refuse. Measured split recorded in M1-NOTES.
            st.one_of(
                st.lists(
                    _uniform(["wire", "local", "x", "a1"]), min_size=1, max_size=3, unique=True
                ),
                st.lists(_uniform(["wire", "Wire", "x"]), min_size=0, max_size=3),
            ),
            max_size=3,
        )
    )
    def draw(vocabulary: dict[str, list[str]]) -> None:
        try:
            label_set_version("fixture", 1, "document", vocabulary)
            outcomes[True] += 1
        except LabelError as exc:
            _assert_sanitized(exc)
            outcomes[False] += 1

    draw()
    # Measured 182 accepted / 618 refused at 800 derandomized draws (2026-12-03); the floor
    # leaves margin, since the full suite drew differently from a solo run once already.
    assert outcomes[True] > 100 and outcomes[False] > 100


def test_a_question_labelling_refuses_an_unknown_question_without_a_value_in_the_message(
    ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    from whiskeyjack_bot.labels import append_question_labels

    conn, _ = ledger
    conn.execute("BEGIN")
    try:
        with pytest.raises(LabelError) as caught:
            append_question_labels(
                conn,
                question_id=UNKNOWN_QUESTION,
                label_set="fixture_form",
                label_set_version=1,
                labels={"form": "other"},
                labeller=MODEL,
                registry=REGISTRY,
            )
        _assert_sanitized(caught.value)
        assert str(UNKNOWN_QUESTION) not in str(caught.value)
    finally:
        conn.execute("ROLLBACK")


# --- 7. the trigger's shape is the reader's shape (review rounds 1 and 2) --------------------
#
# On every SQLite text encoding: round 2 found a byte-level NUL test that refused all text in a
# UTF-16 ledger, which a UTF-8-only parity property could not see.


@pytest.fixture(scope="module", params=ENCODINGS)
def encoded_ledger(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[tuple[sqlite3.Connection, tuple[str, ...]]]:
    encoding = request.param
    path = tmp_path_factory.mktemp(f"labels-{encoding}") / "l.sqlite3"
    conn, document_ids = open_label_ledger(path, encoding)
    assert conn.execute("PRAGMA encoding").fetchone()[0] == encoding
    try:
        yield conn, document_ids
    finally:
        conn.close()


_SPACES = [chr(code) for code in range(0x110000) if chr(code).isspace()]
_SPICE = [*_SPACES, "\x00", "٢", "A", "g", "-", ""]


@st.composite
def _spiced(draw: st.DrawFn, base: str) -> str:
    """``base`` with one character replaced, inserted or appended from a pool of near misses."""
    position = draw(st.integers(0, len(base)))
    spice = _pick(draw, _SPICE)
    mode = _pick(draw, ["replace", "insert"])
    if mode == "replace" and position < len(base):
        return base[:position] + spice + base[position + 1 :]
    return base[:position] + spice + base[position:]


_STAMPS = st.datetimes(
    min_value=__import__("datetime").datetime(1, 1, 1),
    max_value=__import__("datetime").datetime(9999, 12, 31, 23, 59, 59, 999999),
).map(lambda moment: moment.isoformat(timespec="microseconds") + "+00:00")
_STAMP_LIKE = st.one_of(
    _STAMPS,
    _STAMPS.flatmap(_spiced),
    _uniform(
        [
            "2026-02-29T12:00:00.000000+00:00",
            "2024-02-29T12:00:00.000000+00:00",
            "2026-12-03T24:00:00.000000+00:00",
            "0000-01-01T00:00:00.000000+00:00",
            "2026-12-03T12:00:00.000000+00:00\x00",
        ]
    ),
    HOSTILE_TEXT,
)
_HEX64 = st.text("0123456789abcdef", min_size=64, max_size=64)
_SHA_LIKE = st.one_of(
    _HEX64, _HEX64.flatmap(_spiced), _HEX64.map(lambda sha: sha + "\x00junk"), HOSTILE_TEXT
)
_WORD_LIKE = st.one_of(
    _uniform(["p 1.0", "model", "openai/gpt-x", "label-x"]).flatmap(_spiced),
    _uniform(["p 1.0", "model", "label-x"]),
    HOSTILE_TEXT,
)
# (column, strategy, labeller form the rest of the row takes)
_PARITY: dict[int, tuple[st.SearchStrategy[Any], str]] = {
    0: (_WORD_LIKE, "program"),  # label_id
    1: (_WORD_LIKE, "program"),  # labelling_id
    7: (_WORD_LIKE, "program"),  # labeller_program_version
    8: (_WORD_LIKE, "model"),  # labeller_model_id
    9: (_SHA_LIKE, "model"),  # labeller_prompt_sha256
    10: (_STAMP_LIKE, "program"),  # created_at_utc
}


@st.composite
def _parity_cases(draw: st.DrawFn) -> tuple[int, Any]:
    column = _pick(draw, sorted(_PARITY))
    return column, draw(_PARITY[column][0])


def _parity(conn: sqlite3.Connection, document_id: str, column: int, value: Any) -> bool:
    """Assert trigger-admits == reader-accepts for one row; return whether it was admitted."""
    row: list[Any] = [
        "label-p",
        "labelling-p",
        document_id,
        "fixture_publisher",
        1,
        "class",
        "wire",
        "p 1.0",
        None,
        None,
        "2026-12-03T12:00:00.000000+00:00",
    ]
    if _PARITY[column][1] == "model":
        row[7], row[8], row[9] = None, "model", "a" * 64
    row[column] = value
    try:
        accepted = _verified("document", [tuple(row)], REGISTRY) is not None
    except LabelError:
        accepted = False
    conn.execute("BEGIN")
    try:
        try:
            conn.execute(
                f"INSERT INTO document_labels ({', '.join(_COLUMN_NAMES)}) "
                f"VALUES ({', '.join('?' for _ in _COLUMN_NAMES)})",
                row,
            )
            admitted = True
        except sqlite3.IntegrityError:
            admitted = False
        except (UnicodeEncodeError, OverflowError):
            # sqlite3 cannot bind a lone surrogate; the writer's _non_blank refuses one first.
            assert not accepted
            return False
        assert admitted == accepted, (column, repr(value), admitted, accepted)
        if admitted:
            read = read_document_labels(conn, document_id, "fixture_publisher", registry=REGISTRY)
            assert read is not None and read.labelling_id == row[1]
        return admitted
    finally:
        conn.execute("ROLLBACK")


@given(case=_parity_cases())
@settings(max_examples=400)
def test_the_trigger_admits_a_shape_exactly_when_the_reader_does(
    encoded_ledger: tuple[sqlite3.Connection, tuple[str, ...]], case: tuple[int, Any]
) -> None:
    conn, (document_id, _) = encoded_ledger
    _parity(conn, document_id, *case)


def test_the_parity_strategy_reaches_both_outcomes_on_every_column(
    encoded_ledger: tuple[sqlite3.Connection, tuple[str, ...]],
) -> None:
    conn, (document_id, _) = encoded_ledger
    by_column: Counter[tuple[int, bool]] = Counter()

    @settings(max_examples=1500, database=None, derandomize=True, deadline=None)
    @given(_parity_cases())
    def draw(case: tuple[int, Any]) -> None:
        by_column[(case[0], _parity(conn, document_id, *case))] += 1

    draw()
    for column in _PARITY:
        name = _COLUMN_NAMES[column]
        assert by_column[(column, True)] >= 10, (name, dict(by_column))
        assert by_column[(column, False)] >= 10, (name, dict(by_column))
