"""Publisher-class registry: a reviewed map from registrable domain to publisher type (M1-369).

D63's RQ2 asks whether a *class* of source carries value. That needs a statement, for each
document, of what kind of publisher it came from, and the ledger had none. This module answers
it from ``config/publisher_classes.yaml`` and from nothing else:

- **The registry is a reviewed file, never a runtime model call.** Its classes were drafted
  once and reviewed by the owner before commit; a domain it does not list is
  ``unlabelled``, never guessed.
- **A class is a type of publisher, not a verdict on one (D53).** The vocabulary is
  :data:`labels.PUBLISHER_CLASS_V1`; no value scores credibility or judges by nationality or
  regime. A state news agency is a ``wire`` like any other agency.
- **The key is the registrable domain** (the public-suffix list's ``privatesuffix``) of the
  document host's DNS identity (:func:`canonical.dns_host_identity`: IDNA A-label, case, the
  terminal root dot). Not :func:`quality.comparable_host`: its ``www.`` strip is wrong exactly
  when ``www`` is the registrable label (``www.gov.uk``), and the public-suffix reduction
  already drops a ``www.`` that is a subdomain. An IP literal has no registrable domain.

The registry is deliberately **not** ``AppConfig``: a new config field moves
``config_sha256`` and retires the live activation. Its identity is :attr:`PublisherRegistry.sha256`
over the file's raw bytes, ``locales.py``'s rule, and every labelling written from it names that
digest in :attr:`PublisherRegistry.labeller_program_version`, so a relabelling under an edited
registry is a visibly different labeller.

Error hygiene is the project's: :class:`PublisherRegistryError` never echoes file content and
never names a domain. The path is rendered (the M1-401 carve-out); validation problems go
through :func:`validation_errors.sanitized_problems`.
"""

from __future__ import annotations

import bisect
import hashlib
import ipaddress
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

import idna
import yaml
from pydantic import Field, ValidationError, field_validator, model_validator

from whiskeyjack_bot.config import _StrictModel
from whiskeyjack_bot.labels import (
    LABEL_REGISTRY,
    PUBLISHER_CLASS_KEY,
    PUBLISHER_CLASS_SET,
    UNLABELLED_CLASS,
)
from whiskeyjack_bot.research.canonical import dns_host_identity
from whiskeyjack_bot.research.locales import privatesuffix
from whiskeyjack_bot.research.quality import host
from whiskeyjack_bot.validation_errors import authored_error, sanitized_problems

# Relative to the working directory, like every other configured path: the worker's systemd
# unit runs from the repository root.
DEFAULT_REGISTRY_PATH: Final = Path("config/publisher_classes.yaml")

# A domain entry is a lowercase ASCII host in A-label form (``locales.py``'s shape, without
# the path prefix: a class belongs to a whole registrable domain).
_DOMAIN = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}")
_SHA256 = re.compile(r"[0-9a-f]{64}")


class PublisherRegistryError(Exception):
    """The publisher registry could not be loaded, or a caller passed the wrong shape.

    ``is_filesystem_error`` separates "there is no file here to validate" from "the file's
    content does not validate", as :class:`locales.LocaleError` does.
    """

    def __init__(self, problems: list[str], *, is_filesystem_error: bool = False) -> None:
        self.problems = problems
        self.is_filesystem_error = is_filesystem_error
        super().__init__("invalid publisher registry:\n" + "\n".join(f"  - {p}" for p in problems))


def _assignable_classes(version: int) -> frozenset[str]:
    """The classes a registry entry may name: the vocabulary, less the runtime-only value."""
    entry = LABEL_REGISTRY.get(PUBLISHER_CLASS_SET, version)
    values = () if entry is None else (entry.values_for(PUBLISHER_CLASS_KEY) or ())
    return frozenset(values) - {UNLABELLED_CLASS}


_ANY_ASSIGNABLE: Final[frozenset[str]] = frozenset(
    value
    for entry in LABEL_REGISTRY.entries
    if entry.name == PUBLISHER_CLASS_SET
    for value in _assignable_classes(entry.version)
)


def registrable_domain(value: object) -> str | None:
    """The registry key of a host: its registrable domain, or ``None``. Total: never raises.

    ``None`` for a non-string, an IP literal, a bare public suffix and anything the public
    suffix list cannot reduce. See the module docstring for why the DNS identity, not the
    ``www.``-stripped comparison form, is what gets reduced.
    """
    if type(value) is not str or not value:
        return None
    # ``dns_host_identity`` has already removed a terminal root dot in each of its spellings.
    identity = dns_host_identity(value)
    try:
        ipaddress.ip_address(identity.removeprefix("[").removesuffix("]"))
    except ValueError:
        pass
    else:
        return None
    try:
        return privatesuffix(identity)
    except Exception:
        # The list is third-party and untyped; a host is provider text. Its contract is a
        # string or None, so anything else it does is "cannot reduce".
        return None


def _is_idna_hostname(value: str) -> bool:
    """Whether IDNA 2008 accepts ``value`` and encodes it to exactly itself. Total."""
    try:
        return bool(idna.encode(value).decode("ascii") == value)
    except (idna.IDNAError, UnicodeError):
        return False


class _UniqueKeyLoader(yaml.SafeLoader):
    """``yaml.SafeLoader`` that refuses a mapping with a repeated key (review round 1, B2).

    PyYAML keeps the last of two equal keys, so ``publisher_class: credible`` followed by
    ``publisher_class: wire`` in one entry reached validation as a valid ``wire``: the
    first value was never seen. A repeated key anywhere in the file is refused instead.
    """


class _DuplicateKey(Exception):
    """A mapping in the registry repeats a key. Carries nothing: the key is not echoed."""


def _construct_unique_mapping(
    loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    seen: list[Any] = []
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise _DuplicateKey
        seen.append(key)
    return loader.construct_mapping(node, deep=deep)


_UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping
)


class PublisherEntry(_StrictModel):
    """One registrable domain and the one class of publisher it is."""

    domain: str
    publisher_class: str

    @field_validator("domain")
    @classmethod
    def _domain_is_registrable(cls, value: str) -> str:
        if not _DOMAIN.fullmatch(value):
            raise authored_error(
                "publisher_domain_invalid", "must be a lowercase ASCII hostname in A-label form"
            )
        if not _is_idna_hostname(value):
            # Review round 1, B2: ``xn--a.com`` passes the pattern, and the comparison helper
            # falls back to the text when IDNA refuses it, so the suffix lookup returned it as
            # its own key. An entry must be a hostname IDNA 2008 accepts and spells the same.
            raise authored_error(
                "publisher_domain_not_idna",
                "must be a hostname IDNA 2008 accepts, spelled as its A-label",
            )
        if registrable_domain(value) != value:
            raise authored_error(
                "publisher_domain_not_registrable",
                "must be exactly a registrable domain: no subdomain, not a bare public suffix",
            )
        return value

    @field_validator("publisher_class")
    @classmethod
    def _class_is_assignable(cls, value: str) -> str:
        # Against every registered version here, so the refusal can name the entry; the file's
        # own version is held to its vocabulary by ``_RegistryFile``.
        if value not in _ANY_ASSIGNABLE:
            raise authored_error(
                "publisher_class_unknown",
                "must be a publisher_class in the vocabulary; unlabelled is not assignable",
            )
        return value


class _RegistryFile(_StrictModel):
    schema_version: Literal[1]
    registry_version: int = Field(ge=1, strict=True)
    label_set_version: int = Field(ge=1, strict=True)
    entries: list[PublisherEntry] = Field(min_length=1)

    @model_validator(mode="after")
    def _consistent(self) -> _RegistryFile:
        allowed = _assignable_classes(self.label_set_version)
        if not allowed:
            raise authored_error(
                "publisher_vocabulary_unknown",
                "label_set_version must name a registered publisher_class vocabulary",
            )
        if any(entry.publisher_class not in allowed for entry in self.entries):
            raise authored_error(
                "publisher_class_not_in_version",
                "every class must be in the vocabulary that label_set_version names",
            )
        domains = [entry.domain for entry in self.entries]
        if len(set(domains)) != len(domains):
            raise authored_error("publisher_domain_duplicate", "a domain may be listed once")
        return self


@dataclass(frozen=True)
class PublisherRegistry:
    """A validated registry and its byte identity."""

    registry_version: int
    label_set_version: int
    classes: tuple[tuple[str, str], ...]
    sha256: str

    def __post_init__(self) -> None:
        if type(self.sha256) is not str or not _SHA256.fullmatch(self.sha256):
            raise PublisherRegistryError(["registry sha256 must be 64 lowercase hex characters"])

    @property
    def labeller_program_version(self) -> str:
        """The labeller string every labelling from this registry carries."""
        return f"publisher-class-registry/v{self.registry_version}/sha256:{self.sha256}"

    def class_of(self, domain: str) -> str | None:
        """The class listed for exactly ``domain``, or ``None``. ``classes`` is sorted."""
        index = bisect.bisect_left(self.classes, (domain, ""))
        if index < len(self.classes) and self.classes[index][0] == domain:
            return self.classes[index][1]
        return None


def build_registry(data: object, *, sha256: str) -> PublisherRegistry:
    """Validate an already-parsed payload; raises :class:`PublisherRegistryError`.

    Separate from :func:`load_registry` so tests and the property suite run exactly the
    validation step without the file I/O around it.
    """
    try:
        parsed = _RegistryFile.model_validate(data)
    except ValidationError as exc:
        raise PublisherRegistryError(sanitized_problems(exc, _RegistryFile)) from None
    return PublisherRegistry(
        registry_version=parsed.registry_version,
        label_set_version=parsed.label_set_version,
        classes=tuple(sorted((entry.domain, entry.publisher_class) for entry in parsed.entries)),
        sha256=sha256,
    )


def _read_regular_file(path: Path) -> bytes:
    """Read ``path``, refusing anything but a regular file (``locales.py``'s reasoning)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as exc:
        raise PublisherRegistryError(
            [f"cannot read publisher registry {path}: {exc.strerror or exc}"],
            is_filesystem_error=True,
        ) from None
    except ValueError:
        raise PublisherRegistryError(
            ["the publisher registry path is not a usable filename (path withheld)"],
            is_filesystem_error=True,
        ) from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PublisherRegistryError(
                [f"publisher registry {path} is not a regular file"], is_filesystem_error=True
            )
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)
    except OSError as exc:
        raise PublisherRegistryError(
            [f"cannot read publisher registry {path}: {exc.strerror or exc}"],
            is_filesystem_error=True,
        ) from None
    finally:
        os.close(fd)


def load_registry(path: Path | str = DEFAULT_REGISTRY_PATH) -> PublisherRegistry:
    """Load and validate the publisher registry; raises :class:`PublisherRegistryError`."""
    if not isinstance(path, (str, Path)):
        raise PublisherRegistryError(["the publisher registry path must be a path"])
    path = Path(path)
    raw = _read_regular_file(path)
    digest = hashlib.sha256(raw).hexdigest()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PublisherRegistryError(
            [f"publisher registry {path} is not valid UTF-8 (detail withheld: it can echo content)"]
        ) from None
    try:
        data: Any = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 -- a SafeLoader
    except _DuplicateKey:
        raise PublisherRegistryError(
            [f"publisher registry {path} repeats a key in one mapping (key withheld)"]
        ) from None
    except Exception:
        # Deliberately broad and scoped to this one call, as in ``locales.load_registry``:
        # PyYAML's construction stage raises outside its own hierarchy, and several of those
        # messages quote the offending value.
        raise PublisherRegistryError(
            [f"publisher registry {path} is not valid YAML (detail withheld: it can echo content)"]
        ) from None
    if not isinstance(data, dict):
        raise PublisherRegistryError(
            [f"publisher registry {path} must contain a YAML mapping at the top level"]
        )
    return build_registry(data, sha256=digest)


def publisher_class(url: object, registry: PublisherRegistry) -> str:
    """The class of the publisher at ``url``: the registry's, else ``unlabelled``. Total.

    ``url`` is provider text, so every shape is accepted and none raises; one whose host
    cannot be read, or whose registrable domain the registry does not list, is
    ``unlabelled``. Raises :class:`PublisherRegistryError` only for a registry that is not one.
    """
    if not isinstance(registry, PublisherRegistry):
        raise PublisherRegistryError(["registry must be a PublisherRegistry"])
    if type(url) is not str:
        return UNLABELLED_CLASS
    named = host(url)
    domain = None if named is None else registrable_domain(named)
    if domain is None:
        return UNLABELLED_CLASS
    return registry.class_of(domain) or UNLABELLED_CLASS
