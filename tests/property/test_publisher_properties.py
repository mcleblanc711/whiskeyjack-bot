"""Properties of the publisher-class host comparison and registry loader (M1-369, AC4).

**Random text matches nothing and proves nothing.** A property over arbitrary hosts passes on
a lookup that never matches, which is exactly the broken lookup it should catch. So the
strategies here are built from the registry's own domains: every *spelling* of a listed
domain (case, a terminal root dot in each of its four IDNA spellings, ``www.``, a subdomain,
the IDN U-label of an A-label entry, userinfo, a port, a path) must find its class, and every
*near miss* (a lookalike label, the domain as a subdomain of another, a changed suffix, the
bare public suffix, a sibling under a private suffix) must not. Each test asserts that its
strategy reached both outcomes, so a strategy change cannot quietly make it vacuous.

The match rule's refactor (``quality.matches_source_domain``) is held to the pre-refactor body
of ``missing_source_domains``, copied verbatim below as the oracle.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any

import yaml
from hypothesis import given
from hypothesis import strategies as st
from strategies import ENCODABLE_TEXT, ROOT_DOT_SUFFIXES

from whiskeyjack_bot.labels import PUBLISHER_CLASS_V1
from whiskeyjack_bot.questions.model import CanonicalBinaryQuestion, CanonicalQuestion
from whiskeyjack_bot.research.dedup import dedup_key
from whiskeyjack_bot.research.model import (
    ResearchDocument,
    ResearchSchemaError,
    validate_document,
    validate_run,
)
from whiskeyjack_bot.research.packet import ResearchPacket
from whiskeyjack_bot.research.publishers import (
    PublisherRegistry,
    PublisherRegistryError,
    build_registry,
    publisher_class,
    registrable_domain,
)
from whiskeyjack_bot.research.quality import (
    comparable_host,
    host,
    matches_source_domain,
    missing_source_domains,
    source_domains,
    usable,
)

MARKER = "zqmarkerpublisher"
SHA = "c" * 64
VOCABULARY = frozenset(PUBLISHER_CLASS_V1.values_for("class") or ())

# Registry entries chosen for the shapes that break a naive comparison: a two-label public
# suffix (``co.uk``), ``www`` as the registrable label itself (``www.gov.uk``), an A-label
# IDN (``домены.рф``), a private-section suffix (``blogspot.com``), and a plain ``.com``.
ENTRIES: dict[str, str] = {
    "apnews.com": "wire",
    "bbc.co.uk": "national_news",
    "www.gov.uk": "official",
    "xn--d1acufc5f.xn--p1ai": "local_news",
    "foo.blogspot.com": "social",
    "cik.bg": "official",
}
# The U-label spelling of each A-label entry, which a provider URL may carry instead.
U_LABELS = {"xn--d1acufc5f.xn--p1ai": "домены.рф"}
REGISTRY: PublisherRegistry = build_registry(
    {
        "schema_version": 1,
        "registry_version": 1,
        "label_set_version": 1,
        "entries": [{"domain": d, "publisher_class": c} for d, c in sorted(ENTRIES.items())],
    },
    sha256=SHA,
)
LABEL = st.from_regex(r"[a-z0-9]{1,10}", fullmatch=True)


def _case(draw: st.DrawFn, text: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(text), max_size=len(text)))
    return "".join(c.upper() if flip else c for c, flip in zip(text, flips, strict=True))


@st.composite
def spellings(draw: st.DrawFn) -> tuple[str, str]:
    """``(entry, url)``: a URL whose host is some spelling of a registry entry."""
    entry = draw(st.sampled_from(sorted(ENTRIES)))
    base = draw(st.sampled_from([entry, U_LABELS.get(entry, entry)]))
    prefix = draw(st.sampled_from(["", "www.", "sub."]))
    if prefix == "sub.":
        prefix = draw(LABEL) + "."
    spelled = _case(draw, prefix + base) + draw(ROOT_DOT_SUFFIXES)
    userinfo = draw(st.sampled_from(["", "user@", "user:pw@"]))
    port = draw(st.sampled_from(["", ":443", ":8080"]))
    path = draw(st.sampled_from(["", "/", "/a/b?x=1#f"]))
    return entry, f"https://{userinfo}{spelled}{port}{path}"


@st.composite
def near_misses(draw: st.DrawFn) -> str:
    """A URL whose host is *not* a spelling of any entry, but is one character or label off."""
    entry = draw(st.sampled_from(sorted(ENTRIES)))
    head, _, last = entry.rpartition(".")
    shapes = [
        "not" + entry,  # a lookalike first label
        entry.replace(".", "-", 1),  # a separator change
        f"{entry}.evil.example",  # the entry as a subdomain of another domain
        f"{head}.{'co' if last != 'co' else 'cc'}",  # a changed suffix
        entry.partition(".")[2],  # the entry's parent: a public suffix, or another domain
        "bar.blogspot.com",  # a sibling under a private suffix
        "gov.uk",  # the bare public suffix ``www.gov.uk`` sits under
        "co.uk",
        "127.0.0.1",
    ]
    return f"https://{_case(draw, draw(st.sampled_from(shapes)))}/x"


@given(spelled=spellings())
def test_every_spelling_of_a_listed_domain_finds_its_class(spelled: tuple[str, str]) -> None:
    entry, url = spelled
    named = host(url)
    assert named is not None
    assert registrable_domain(named) == entry
    assert publisher_class(url, REGISTRY) == ENTRIES[entry]


@given(url=near_misses())
def test_a_near_miss_is_never_classed(url: str) -> None:
    assert publisher_class(url, REGISTRY) == "unlabelled"


def test_the_strategies_reach_the_cases_that_matter() -> None:
    """The vacuity guard: the spelling pool covers each hard shape, the near misses each trap."""
    from hypothesis import find

    for needle in ("WWW.", "。", "．", "｡", "домены", ":8080", "user:pw@"):
        find(spellings(), lambda pair, n=needle: n in pair[1] or n.lower() in pair[1].lower())
    find(spellings(), lambda pair: pair[0] == "www.gov.uk" and "www.www" in pair[1].lower())
    for shape in ("evil.example", "bar.blogspot", "//gov.uk/", "//co.uk/", "127.0.0.1"):
        find(near_misses(), lambda url, s=shape: s in url.lower())


@given(value=st.one_of(ENCODABLE_TEXT, st.text(max_size=40), st.none(), st.integers()))
def test_registrable_domain_is_total(value: Any) -> None:
    result = registrable_domain(value)
    assert result is None or (type(result) is str and result)


@given(url=st.one_of(ENCODABLE_TEXT, st.text(max_size=60), spellings().map(lambda p: p[1])))
def test_publisher_class_is_total_and_answers_from_the_vocabulary(url: str) -> None:
    assert publisher_class(url, REGISTRY) in VOCABULARY


# ── the loader ───────────────────────────────────────────────────────────────

_VALID: dict[str, Any] = {
    "schema_version": 1,
    "registry_version": 1,
    "label_set_version": 1,
    "entries": [{"domain": "apnews.com", "publisher_class": "wire"}],
}
POISON = st.one_of(
    st.just(MARKER),
    st.just(f"{MARKER}.com"),
    st.just(f"www.{MARKER}.com"),
    st.just(MARKER.upper()),
    st.integers(-2, 3),
    st.booleans(),
    st.none(),
    st.just([MARKER]),
    st.just({MARKER: MARKER}),
    st.floats(allow_nan=True),
)


@st.composite
def mutated_files(draw: st.DrawFn) -> object:
    """A valid file with one field, one entry field, or one key replaced or added."""
    data = json.loads(json.dumps(_VALID))
    where = draw(st.sampled_from(["top", "entry", "extra_top", "extra_entry", "entries"]))
    poison = draw(POISON)
    if where == "top":
        data[draw(st.sampled_from(sorted(_VALID)))] = poison
    elif where == "entry":
        data["entries"][0][draw(st.sampled_from(["domain", "publisher_class"]))] = poison
    elif where == "extra_top":
        data[MARKER] = poison
    elif where == "extra_entry":
        data["entries"][0][MARKER] = poison
    else:
        data["entries"].append(poison)
    return data


@given(data=mutated_files())
def test_the_loader_never_raises_outside_its_error_or_echoes_a_value(data: object) -> None:
    try:
        registry = build_registry(data, sha256=SHA)
    except PublisherRegistryError as exc:
        assert MARKER not in str(exc) and MARKER.upper() not in str(exc)
        assert exc.__cause__ is None
        return
    # Accepted only when the poison is itself valid there: an int version of at least 1, or
    # ``<marker>.com`` (a registrable domain) as the entry's domain.
    assert {domain for domain, _ in registry.classes} <= {"apnews.com", f"{MARKER}.com"}


@given(
    picked=st.lists(st.sampled_from(sorted(ENTRIES)), min_size=1, unique=True),
    comment=st.sampled_from(["", "# reviewed\n"]),
)
def test_the_registry_replays_from_its_persisted_form(picked: list[str], comment: str) -> None:
    data = {**_VALID, "entries": [{"domain": d, "publisher_class": ENTRIES[d]} for d in picked]}
    first = build_registry(data, sha256=SHA)
    text = comment + yaml.safe_dump(json.loads(json.dumps(data, ensure_ascii=True)))
    second = build_registry(yaml.safe_load(text), sha256=SHA)
    assert first == second
    assert [domain for domain, _ in first.classes] == sorted(picked)


# ── the match rule's refactor is behaviour-preserving (AC5) ──────────────────

NOW = datetime(2026, 9, 9, 12, 0, tzinfo=timezone.utc)
DAYS = 14
TITLE = "Will the example agency publish the July release?"


def _oracle_missing_source_domains(
    packet: ResearchPacket, question: CanonicalQuestion, now: datetime, days: int
) -> tuple[str, ...]:
    """``missing_source_domains`` as it stood before M1-369, verbatim."""
    domains = source_domains(question)
    if not domains:
        return ()
    wanted = {comparable_host(named) for named in domains}
    for document in packet.documents:
        if not usable(document, question, now, days):
            continue
        carried = host(document.canonical_url)
        if carried is not None and comparable_host(carried) in wanted:
            return ()
    return domains


def _document(url: str, *, fresh: bool, index: int = 0) -> ResearchDocument:
    return validate_document(
        {
            "retrieval_run_id": "run-1",
            "original_url": url,
            "canonical_url": url,
            "retrieved_at_utc": NOW - timedelta(hours=1),
            "published_at_utc": NOW - timedelta(days=1 if fresh else DAYS + 5),
            "source_type": "news",
            "provenance": "direct_api",
            "content_sha256": f"{index:064x}",
            "title": TITLE,
            "snippet": TITLE,
            "summary": None,
        }
    )


def _packet(documents: tuple[ResearchDocument, ...]) -> ResearchPacket:
    run = validate_run(
        {
            "retrieval_run_id": "run-1",
            "question_id": 1,
            "provider": "asknews",
            "queries": ["q"],
            "started_at_utc": NOW - timedelta(hours=1),
        }
    )
    return ResearchPacket(question_id=1, runs=(run,), documents=documents)


HOST_URLS = st.one_of(spellings().map(lambda p: p[1]), near_misses())


@given(
    named=st.lists(HOST_URLS, max_size=3),
    documents=st.lists(st.tuples(HOST_URLS, st.booleans()), max_size=4),
)
def test_missing_source_domains_is_unchanged_by_the_refactor(
    named: list[str], documents: list[tuple[str, bool]]
) -> None:
    question = CanonicalBinaryQuestion(
        question_id=1,
        post_id=1,
        title=TITLE,
        resolution_criteria=" and ".join(named) or None,
        fine_print=None,
    )
    built = []
    for index, (url, fresh) in enumerate(documents):
        try:
            built.append(_document(url, fresh=fresh, index=index))
        except ResearchSchemaError:
            continue  # a URL the schema refuses is never a stored document's
    unique = {dedup_key(document): document for document in reversed(built)}
    packet = _packet(tuple(unique[key] for key in dict.fromkeys(map(dedup_key, built))))
    assert missing_source_domains(packet, question, NOW, DAYS) == (
        _oracle_missing_source_domains(packet, question, NOW, DAYS)
    )
    domains = source_domains(question)
    wanted = {comparable_host(d) for d in domains}
    for url, _ in documents:
        carried = host(url)
        expected = carried is not None and comparable_host(carried) in wanted
        assert matches_source_domain(url, domains) is expected


def test_the_refactor_oracle_reaches_both_verdicts() -> None:
    """The vacuity guard: a named host matched by a usable document, and one left missing."""
    question = CanonicalBinaryQuestion(
        question_id=1,
        post_id=1,
        title=TITLE,
        resolution_criteria="per https://www.apnews.com./x",
        fine_print=None,
    )
    hit = _packet((_document("https://APNEWS.com/y", fresh=True),))
    miss = _packet((_document("https://news.apnews.com/y", fresh=True),))
    assert missing_source_domains(hit, question, NOW, DAYS) == ()
    assert missing_source_domains(miss, question, NOW, DAYS) == ("www.apnews.com.",)
    assert _oracle_missing_source_domains(hit, question, NOW, DAYS) == ()
