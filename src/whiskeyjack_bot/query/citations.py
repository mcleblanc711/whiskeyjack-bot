"""Which supplied research documents a forecast's claims cite, and which they do not (M5-809).

The one place the supplied-versus-cited join is written. ``forecast_sources`` (M5-809) reports
it per record, and M5-807's source axis is meant to reuse :func:`join_citations` rather than
re-derive it: two derivations of "was this document cited" are two answers that can disagree.

**Pure and total over primitives.** It takes source ids and claim references, never a ledger
connection, so it is testable without a ledger and fuzzable directly. Only
:func:`claims_of` touches a forecast model, and it only reads ``source_ids`` lists.

What counts as a claim: the base rate, each evidence adjustment and each load-bearing fact --
the three places the response schema carries ``source_ids`` (``forecast/schema.py``). The
question's own background is citable as the reserved id
:data:`whiskeyjack_bot.forecast.attribution.BACKGROUND_SOURCE_ID` (M1-362, D55); it is never a
supplied document, so it is counted separately and never reported as "unsupplied".

A stored record is untrusted (CLAUDE.md threat boundary), so a citation of an id that was not
supplied is **reported**, not assumed away: the validator refuses one at write time, but the
join must still say so if a stored record carries one. A supplied list that repeats an id is
refused, because "cited" would then be ambiguous between the two entries.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from whiskeyjack_bot.forecast.attribution import BACKGROUND_SOURCE_ID, is_background_only
from whiskeyjack_bot.forecast.schema import _ForecastResponseBase
from whiskeyjack_bot.query.errors import LedgerQueryError

ClaimSection = Literal["base_rate", "evidence_adjustment", "load_bearing_fact"]


@dataclass(frozen=True)
class ClaimRef:
    """One claim that can cite sources: where it sits in the response, and what it cites."""

    section: ClaimSection
    index: int
    source_ids: tuple[str, ...]


@dataclass(frozen=True)
class ClaimLocation:
    """Where a claim sits, without what it says (the claim text is untrusted model output)."""

    section: ClaimSection
    index: int


@dataclass(frozen=True)
class SourceUse:
    """One supplied source and every claim that cites it."""

    source_id: str
    cited_by: tuple[ClaimLocation, ...]

    @property
    def cited(self) -> bool:
        return bool(self.cited_by)


@dataclass(frozen=True)
class UnsuppliedCitation:
    """A claim citing an id that was neither supplied nor the question background."""

    location: ClaimLocation
    source_id: str


@dataclass(frozen=True)
class CitationJoin:
    """The join for one forecast.

    ``sources`` has exactly one entry per supplied id, in supplied order. ``background`` lists
    every claim citing the question background; ``background_only`` the subset citing nothing
    else (:func:`forecast.attribution.is_background_only`'s reading).
    """

    sources: tuple[SourceUse, ...]
    background: tuple[ClaimLocation, ...]
    background_only: tuple[ClaimLocation, ...]
    unsupplied: tuple[UnsuppliedCitation, ...]

    @property
    def cited_source_ids(self) -> tuple[str, ...]:
        return tuple(use.source_id for use in self.sources if use.cited)

    @property
    def uncited_source_ids(self) -> tuple[str, ...]:
        return tuple(use.source_id for use in self.sources if not use.cited)


def _require_ids(values: object, what: str) -> tuple[str, ...]:
    # A bare str satisfies Sequence and would be read one character per id (M1-303 round 4).
    if isinstance(values, (str, bytes)) or not isinstance(values, (list, tuple)):
        raise LedgerQueryError(f"{what} must be a sequence of source ids")
    for value in values:
        # Exact type: a str subclass is unvetted (questions/normalize.py).
        if type(value) is not str:
            raise LedgerQueryError(f"{what} must be a sequence of source ids")
    return tuple(values)


def claims_of(forecast: _ForecastResponseBase) -> tuple[ClaimRef, ...]:
    """Every citing claim of one response, in schema order."""
    if not isinstance(forecast, _ForecastResponseBase):
        raise LedgerQueryError("a forecast's claims can only be read from a forecast response")
    return (
        ClaimRef("base_rate", 0, tuple(forecast.base_rate.source_ids)),
        *(
            ClaimRef("evidence_adjustment", index, tuple(item.source_ids))
            for index, item in enumerate(forecast.evidence_adjustments)
        ),
        *(
            ClaimRef("load_bearing_fact", index, tuple(item.source_ids))
            for index, item in enumerate(forecast.load_bearing_facts)
        ),
    )


def join_citations(supplied: Sequence[str], claims: Sequence[ClaimRef]) -> CitationJoin:
    """Join the ids a forecast was supplied with the ids its claims cite.

    Raises only :class:`LedgerQueryError`: for a supplied list of the wrong shape or with a
    repeated id, and for a claim that is not a :class:`ClaimRef`.
    """
    supplied_ids = _require_ids(supplied, "the supplied ids")
    if len(set(supplied_ids)) != len(supplied_ids):
        raise LedgerQueryError("a forecast's supplied source ids repeat an id")
    if isinstance(claims, (str, bytes)) or not isinstance(claims, (list, tuple)):
        raise LedgerQueryError("claims must be a sequence of claim references")
    cited_by: dict[str, list[ClaimLocation]] = {source_id: [] for source_id in supplied_ids}
    background: list[ClaimLocation] = []
    background_only: list[ClaimLocation] = []
    unsupplied: list[UnsuppliedCitation] = []
    for claim in claims:
        if type(claim) is not ClaimRef:
            raise LedgerQueryError("claims must be a sequence of claim references")
        cited = _require_ids(claim.source_ids, "a claim's source ids")
        location = ClaimLocation(claim.section, claim.index)
        if is_background_only(cited):
            background_only.append(location)
        # Each id at most once per claim: a claim that repeats an id cites it once.
        for source_id in dict.fromkeys(cited):
            if source_id == BACKGROUND_SOURCE_ID:
                background.append(location)
            elif source_id in cited_by:
                cited_by[source_id].append(location)
            else:
                unsupplied.append(UnsuppliedCitation(location, source_id))
    return CitationJoin(
        sources=tuple(
            SourceUse(source_id, tuple(cited_by[source_id])) for source_id in supplied_ids
        ),
        background=tuple(background),
        background_only=tuple(background_only),
        unsupplied=tuple(unsupplied),
    )
