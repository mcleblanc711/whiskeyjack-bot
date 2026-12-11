"""The publisher-class registry: its file, its loader's refusals and its lookup (M1-369, AC1/AC4)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from whiskeyjack_bot.labels import LABEL_REGISTRY, PUBLISHER_CLASS_V1
from whiskeyjack_bot.research.publishers import (
    DEFAULT_REGISTRY_PATH,
    PublisherRegistry,
    PublisherRegistryError,
    build_registry,
    load_registry,
    publisher_class,
    registrable_domain,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
COMMITTED = REPO_ROOT / DEFAULT_REGISTRY_PATH

# registry_version -> the sha256 of the committed file's bytes at that version. An edit to the
# file without a registry_version bump fails this table, and so does a bump without a pin:
# every labelling names (version, sha256), so two different files must never share a version.
REGISTRY_PINS: dict[int, str] = {
    1: "71058efba30b513bb37d421db78127edec7664aee0077ebb8572e23cc66a1c27",
}

# A domain no message may ever carry (the error-hygiene rule: no domain, ever).
SECRET = "zq-secret-publisher.com"
SHA = "a" * 64


def _file(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": 1,
        "registry_version": 1,
        "label_set_version": 1,
        "entries": [
            {"domain": "apnews.com", "publisher_class": "wire"},
            {"domain": SECRET, "publisher_class": "national_news"},
        ],
    }
    data.update(overrides)
    return data


def _entries(*pairs: tuple[Any, Any]) -> list[dict[str, Any]]:
    return [{"domain": domain, "publisher_class": value} for domain, value in pairs]


def _refused(data: object, *, slug: str | None = None) -> PublisherRegistryError:
    with pytest.raises(PublisherRegistryError) as caught:
        build_registry(data, sha256=SHA)
    text = str(caught.value)
    assert SECRET not in text and "zq-secret" not in text
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
    if slug is not None:
        assert slug in text, text
    return caught.value


# ── the committed file ───────────────────────────────────────────────────────


def test_the_committed_registry_loads_and_is_pinned() -> None:
    registry = load_registry(COMMITTED)
    assert registry.sha256 == hashlib.sha256(COMMITTED.read_bytes()).hexdigest()
    assert REGISTRY_PINS.get(registry.registry_version) == registry.sha256
    assert registry.label_set_version == PUBLISHER_CLASS_V1.version
    assert registry.labeller_program_version == (
        f"publisher-class-registry/v{registry.registry_version}/sha256:{registry.sha256}"
    )


def test_the_committed_registry_meets_the_coverage_it_was_built_for() -> None:
    """AC3 is measured on the live ledger (notes); this holds the file to the size it had."""
    registry = load_registry(COMMITTED)
    assert len(registry.classes) >= 533
    assert {value for _, value in registry.classes} <= set(
        PUBLISHER_CLASS_V1.values_for("class") or ()
    )
    assert "unlabelled" not in {value for _, value in registry.classes}


def test_the_boundary_cases_are_classed_as_the_owner_settled() -> None:
    registry = load_registry(COMMITTED)
    assert registry.class_of("yahoo.com") == "aggregator"
    assert registry.class_of("metaculus.com") == "forecasting_platform"
    assert registry.class_of("t.me") == "social"
    assert registry.class_of("wikipedia.org") == "reference"
    # A national news agency is a wire regardless of ownership (D53).
    assert {registry.class_of(d) for d in ("tass.com", "news.cn", "apnews.com")} == {"wire"}
    # The registrable label is ``www`` itself here: found only because the key keeps it.
    assert registry.class_of("www.gov.uk") == "official"


def test_the_registry_is_not_an_app_config_field() -> None:
    """A config field would move config_sha256 and retire the live activation."""
    text = (REPO_ROOT / "src" / "whiskeyjack_bot" / "config.py").read_text("utf-8")
    assert "publisher_classes" not in text


# ── the loader's refusals (AC1) ──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("data", "slug"),
    [
        (_file(entries=_entries((SECRET, "credible"))), "entries.0.publisher_class"),
        (_file(entries=_entries((SECRET, "unlabelled"))), "publisher_class_unknown"),
        (_file(entries=_entries((SECRET, "Wire"))), "publisher_class_unknown"),
        (_file(entries=_entries(("www." + SECRET, "wire"))), "publisher_domain_not_registrable"),
        (_file(entries=_entries(("news." + SECRET, "wire"))), "publisher_domain_not_registrable"),
        (_file(entries=_entries(("co.uk", "wire"))), "publisher_domain_not_registrable"),
        (_file(entries=_entries(("gov.uk", "official"))), "publisher_domain_not_registrable"),
        (_file(entries=_entries((SECRET.upper(), "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries((SECRET + ".", "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries((" " + SECRET, "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries(("127.0.0.1", "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries(("домены.рф", "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries((SECRET + "/path", "wire"))), "publisher_domain_invalid"),
        (_file(entries=_entries((SECRET, "wire"), (SECRET, "social"))), "domain_duplicate"),
        (_file(label_set_version=2), "publisher_vocabulary_unknown"),
        (_file(registry_version=0), "registry_version"),
        (_file(registry_version=True), "registry_version"),
        (_file(registry_version="1"), "registry_version"),
        (_file(schema_version=2), "schema_version"),
        (_file(entries=[]), "entries"),
        (_file(entries=[{"domain": SECRET}]), "entries.0.publisher_class"),
        (_file(entries=[{"domain": SECRET, "publisher_class": "wire", SECRET: 1}]), "extra"),
        (_file(entries=[{"domain": SECRET, "class": "wire"}]), "entries.0.publisher_class"),
        (_file(entries=[SECRET]), "entries.0"),
        (_file(entries=_entries((7, "wire"))), "entries.0.domain"),
        (_file(**{SECRET: 1}), "extra"),
        ({}, "schema_version"),
    ],
)
def test_a_malformed_registry_is_refused_as_its_own_error_without_a_domain(
    data: object, slug: str
) -> None:
    _refused(data, slug=slug)


@pytest.mark.parametrize("value", [None, [], "text", 7, ["schema_version"]])
def test_a_registry_that_is_not_a_mapping_is_refused(value: object) -> None:
    _refused(value)


@pytest.mark.parametrize("digest", ["", "A" * 64, "a" * 63, None, 7])
def test_a_registry_digest_must_be_lowercase_sha256(digest: object) -> None:
    with pytest.raises(PublisherRegistryError, match="sha256"):
        build_registry(_file(), sha256=digest)  # type: ignore[arg-type]


def test_the_loader_refuses_a_missing_file_as_a_filesystem_error(tmp_path: Path) -> None:
    with pytest.raises(PublisherRegistryError) as caught:
        load_registry(tmp_path / "absent.yaml")
    assert caught.value.is_filesystem_error
    assert "absent.yaml" in str(caught.value)  # a path is rendered (the M1-401 carve-out)


def test_the_loader_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(PublisherRegistryError, match="not a regular file") as caught:
        load_registry(tmp_path)
    assert caught.value.is_filesystem_error


@pytest.mark.parametrize(
    "raw",
    [
        b"\xff\xfe" + SECRET.encode(),
        f"entries: [{SECRET}\n".encode(),
        f"!!python/object:os.system {SECRET}".encode(),
        f"- {SECRET}\n".encode(),
    ],
)
def test_the_loader_refuses_bad_bytes_without_echoing_them(tmp_path: Path, raw: bytes) -> None:
    path = tmp_path / "registry.yaml"
    path.write_bytes(raw)
    with pytest.raises(PublisherRegistryError) as caught:
        load_registry(path)
    assert SECRET not in str(caught.value) and not caught.value.is_filesystem_error


def test_the_loader_refuses_a_non_path() -> None:
    with pytest.raises(PublisherRegistryError, match="must be a path"):
        load_registry(7)  # type: ignore[arg-type]


def test_the_digest_is_of_the_raw_bytes(tmp_path: Path) -> None:
    """A comment-only edit is a different registry: the identity is the bytes, not the parse."""
    path = tmp_path / "registry.yaml"
    path.write_text(yaml.safe_dump(_file()), encoding="utf-8")
    first = load_registry(path)
    path.write_text("# reviewed\n" + yaml.safe_dump(_file()), encoding="utf-8")
    second = load_registry(path)
    assert first.classes == second.classes and first.sha256 != second.sha256
    assert first.labeller_program_version != second.labeller_program_version


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_unreadable_file_is_a_filesystem_error(tmp_path: Path) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(yaml.safe_dump(_file()), encoding="utf-8")
    path.chmod(0)
    try:
        with pytest.raises(PublisherRegistryError) as caught:
            load_registry(path)
        assert caught.value.is_filesystem_error
    finally:
        path.chmod(0o600)


# ── the lookup ───────────────────────────────────────────────────────────────


def _registry() -> PublisherRegistry:
    return build_registry(
        _file(
            entries=_entries(
                ("apnews.com", "wire"),
                ("bbc.co.uk", "national_news"),
                ("www.gov.uk", "official"),
                ("xn--d1acufc5f.xn--p1ai", "local_news"),
                ("foo.blogspot.com", "social"),
            )
        ),
        sha256=SHA,
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://apnews.com/article/x", "wire"),
        ("https://www.apnews.com/article/x", "wire"),
        ("https://APNEWS.COM./x", "wire"),
        ("https://news.apnews.com/x", "wire"),
        ("https://user:pw@apnews.com:8443/x", "wire"),
        ("https://www.bbc.co.uk/news", "national_news"),
        ("https://www.gov.uk/government/x", "official"),
        ("https://WWW.GOV.UK./x", "official"),
        ("https://gov.uk/x", "unlabelled"),
        ("https://co.uk/", "unlabelled"),
        ("https://домены.рф/", "local_news"),
        ("https://xn--d1acufc5f.xn--p1ai/", "local_news"),
        ("https://foo.blogspot.com/post", "social"),
        ("https://bar.blogspot.com/post", "unlabelled"),
        ("https://apnews.com.evil.example/x", "unlabelled"),
        ("https://notapnews.com/x", "unlabelled"),
        ("https://apnews.co/x", "unlabelled"),
        ("https://127.0.0.1/x", "unlabelled"),
        ("https://[::1]/x", "unlabelled"),
        ("https://[abc/x", "unlabelled"),
        ("not a url", "unlabelled"),
        ("", "unlabelled"),
    ],
)
def test_publisher_class_reads_the_registrable_domain(url: str, expected: str) -> None:
    assert publisher_class(url, _registry()) == expected


@pytest.mark.parametrize("url", [None, 7, b"https://apnews.com/", ["https://apnews.com/"]])
def test_publisher_class_is_total_over_provider_shapes(url: object) -> None:
    assert publisher_class(url, _registry()) == "unlabelled"


def test_publisher_class_refuses_a_registry_that_is_not_one() -> None:
    with pytest.raises(PublisherRegistryError, match="PublisherRegistry"):
        publisher_class("https://apnews.com/", {"apnews.com": "wire"})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("www.forbes.com", "forbes.com"),
        ("forbes.com", "forbes.com"),
        ("www.gov.uk", "www.gov.uk"),
        ("gov.uk", None),
        ("www.com", "www.com"),
        ("127.0.0.1", None),
        ("127.0.0.1.", None),
        ("::1", None),
        ("[::1]", None),
        ("", None),
        (None, None),
    ],
)
def test_registrable_domain(host: object, expected: str | None) -> None:
    assert registrable_domain(host) == expected


def test_the_registry_imports_the_vocabulary_it_validates_against() -> None:
    assert LABEL_REGISTRY.get("publisher_class", 1) is PUBLISHER_CLASS_V1


# ── review round 1, B2: a repeated YAML key and an A-label IDNA refuses ────────────────────

_HEADER = "schema_version: 1\nregistry_version: 1\nlabel_set_version: 1\n"


@pytest.mark.parametrize(
    "body",
    [
        # Inside one entry: PyYAML kept the last value, so `credible` was never validated.
        _HEADER
        + "entries:\n  - domain: apnews.com\n    publisher_class: credible\n"
        + "    publisher_class: wire\n",
        # A repeated domain key inside one entry.
        _HEADER + f"entries:\n  - domain: {SECRET}\n    domain: apnews.com\n"
        "    publisher_class: wire\n",
        # At the top level: the second registry_version silently won.
        "schema_version: 1\nregistry_version: 1\nregistry_version: 2\nlabel_set_version: 1\n"
        "entries:\n  - {domain: apnews.com, publisher_class: wire}\n",
    ],
    ids=["entry-class", "entry-domain", "top-level"],
)
def test_a_repeated_key_is_refused_without_echoing_it(tmp_path: Path, body: str) -> None:
    path = tmp_path / "registry.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(PublisherRegistryError) as raised:
        load_registry(path)
    message = str(raised.value)
    assert "repeats a key" in message
    for value in ("credible", SECRET, "registry_version: 2"):
        assert value not in message
    assert raised.value.__cause__ is None


@pytest.mark.parametrize("domain", ["xn--a.com", "xn--zz.org"])
def test_a_domain_idna_refuses_is_refused(domain: str) -> None:
    error = _refused(_file(entries=_entries((domain, "wire"))), slug="publisher_domain_not_idna")
    assert domain not in str(error)


def test_a_valid_idn_entry_is_accepted() -> None:
    registry = build_registry(
        _file(entries=_entries(("xn--80aswg.xn--p1ai", "official"))), sha256=SHA
    )
    assert registry.class_of("xn--80aswg.xn--p1ai") == "official"


def test_every_committed_entry_survives_the_strict_loader() -> None:
    """The loader the committed file is read with is the strict one; it still loads whole."""
    assert len(load_registry(COMMITTED).classes) == 575
