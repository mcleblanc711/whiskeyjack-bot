"""Packet-local syndication for replay and the descriptive census (M1-321, D63)."""

from __future__ import annotations

import re
from collections.abc import Sequence
from types import MappingProxyType
from typing import Final

from whiskeyjack_bot.experiment.errors import ExperimentError
from whiskeyjack_bot.experiment.transforms import ArmDocument, Labellers, id_order

RULE: Final = "syndication-v1"
_MIN_TITLE: Final = 40


def joining_title(title: str | None) -> str | None:
    """The normalized title that joins documents, or None when it is too short to."""
    normalized = " ".join((title or "").casefold().split())
    return normalized if len(normalized) >= _MIN_TITLE else None


def clusters(documents: Sequence[ArmDocument]) -> dict[str, str]:
    """Connected components of equal content digests or equal long normalized titles.

    The lowest numbered original source names a component. Never renumber a packet or
    compare sources across questions. The name is also the seed key for subset draws.
    """
    parent: dict[str, str] = {}
    first: dict[tuple[str, str], str] = {}

    def root(key: str) -> str:
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    def link(key: str, feature: tuple[str, str]) -> None:
        a, b = sorted((root(key), root(first.setdefault(feature, key))), key=id_order)
        parent[b] = a

    try:
        for doc in documents:
            key = doc.source_id
            title = doc.rendered.title
            digest = doc.content_sha256
            if (
                type(key) is not str
                or not key.strip()
                or key in parent
                or doc.rendered.source_id != key
                or type(digest) is not str
                or not re.fullmatch("[a-fA-F0-9]{64}", digest)
                or (title is not None and type(title) is not str)
            ):
                raise ExperimentError("invalid source identity, digest or title")
            parent[key] = key
            link(key, ("hash", digest.lower()))
            joining = joining_title(title)
            if joining is not None:
                link(key, ("title", joining))
        return {key: root(key) for key in sorted(parent, key=id_order)}
    except Exception:
        raise ExperimentError("invalid syndication input") from None


REPLAY_LABELLERS: Final = Labellers(clusters=MappingProxyType({RULE: clusters}))
