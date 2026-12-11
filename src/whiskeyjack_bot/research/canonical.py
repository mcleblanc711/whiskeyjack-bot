"""URL canonicalization and the consolidated URL-validation policy (M1-305).

``canonicalize_url`` derives the ``canonical_url`` that
``UNIQUE(retrieval_run_id, canonical_url, content_sha256)`` (M1-601) keys dedup
on. Adapters (M1-302 AskNews, M1-303 Exa, M1-304 structured router, M1-307 X
agent) call it once per document; until M1-305 they set ``canonical_url`` equal
to ``original_url`` (M1-301 note). ``original_url`` is preserved on the schema,
so canonicalization is never an attribution loss: the as-retrieved URL survives.

**This module owns URL-validation policy beyond bare syntax** (backlog M1-305).
``model._require_http_url`` was kept deliberately minimal after three consecutive
cross-model review regressions came out of extending it (a blanket Unicode-``Cf``
ban broke valid IDN hostnames; the IDNA check that replaced it broke IPv6
literals -- see ``docs/M1-301-NOTES.md``). The lesson banked there governs every
line below: **delegate host classification to the authority** (``ipaddress``
first, ``idna`` only for what is not an IP literal) and **do not speculatively
transform** what a provider sent. So query parameters keep their order and their
bytes, percent-encoding is only case-normalized (never decoded), and the one
lossy step -- dropping a documented tracking-parameter allowlist -- exists solely
because dedup keys on ``canonical_url`` and two reports differing only by a
``utm_*`` tag must collapse.

A **terminal DNS root dot is removed** from the host (D32, backlog M1-310), in
**any of its four IDNA-equivalent spellings** -- ASCII ``.`` plus the U+3002,
U+FF0E and U+FF61 separators that UTS-46 maps onto it. It is not a second lossy
step in that sense: ``bls.gov.``, ``bls.gov。`` and ``bls.gov`` are spellings of
one host under the DNS standards, so removing it discards a spelling rather than
an identity -- and ``original_url`` keeps that spelling regardless. The same dedup
argument as ``utm_*`` applies, plus one the tracking tags do not have: the
duplicate identity was also reaching *attribution*, where two spellings of one
official domain failed to match each other (M1-303, review round 5). Recognizing
only the ASCII spelling reproduced that same attribution failure through the
Unicode separators (M1-310, review round 1) -- see ``_canonical_host``.

The gate is *reused*, not re-implemented: ``canonicalize_url`` runs
``model._require_http_url`` before normalizing, so there is one definition of
"is this a URL at all", and a second hand-rolled copy cannot drift from it.

Canonicalization is pure: no network, no wall-clock, string operations only. Its
output is itself a valid ``HttpUrlString`` -- it round-trips the schema's own gate.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import unquote, urlsplit, urlunsplit

import idna

from whiskeyjack_bot.research.model import _require_http_url

# Query keys removed during canonicalization. Analytics/click-tracking tags that
# name the referrer, not the resource: two provider reports of one article differ
# only by these, so keying dedup on a URL that keeps them would never collapse
# them. Everything else is preserved byte-for-byte -- an ordinary query parameter
# can select the resource (``?id=42``), so only this closed, documented set goes.
# Matched case-insensitively against the percent-decoded key.
_TRACKING_PARAMS: frozenset[str] = frozenset(
    {
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_term",
        "utm_content",
        "utm_id",
        "utm_name",
        "utm_cid",
        "utm_reader",
        "utm_source_platform",
        "gclid",
        "gclsrc",
        "dclid",
        "wbraid",
        "gbraid",
        "fbclid",
        "fb_action_ids",
        "fb_action_types",
        "fb_ref",
        "fb_source",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
        "igshid",
        "yclid",
        "twclid",
        "ttclid",
        "vero_id",
        "vero_conv",
        "oly_anon_id",
        "oly_enc_id",
        "spm",
    }
)

# Default port per scheme, dropped from the canonical authority.
_DEFAULT_PORT: dict[str, int] = {"http": 80, "https": 443}

# A percent-encoded octet; the hex digits are uppercased (RFC 3986 s6.2.2.1).
# Deliberately only case-normalized, never decoded: decoding an unreserved octet
# is where subtle equivalence bugs live, and this module does not take that risk.
_PERCENT_OCTET_RE = re.compile(r"%[0-9a-fA-F]{2}")


class CanonicalizationError(Exception):
    """A URL could not be canonicalized, with the offending input withheld.

    Same hygiene rule as ``ResearchSchemaError``/``ConfigError``: a URL is row
    content, so the message is a constant that never echoes it. Every raise here
    uses ``from None`` -- ``idna`` and ``urlsplit`` embed the offending value in
    their own exceptions, and a chained ``__cause__`` reprints it in a traceback.
    """


# Mirrors model._BAD_URL: constant, value-free, names no fragment of the input.
_BAD_URL = "not a canonicalizable http(s) URL (offending input withheld)"


def _canonical_host(host: str) -> str:
    """Return the canonical form of a validated host.

    Branched exactly as ``model._require_resolvable_hostname`` branches, for the
    reason recorded there: ``urlsplit().hostname`` returns IP literals as well as
    domain names, and ``idna`` refuses IP literals. So an IP literal answers to
    ``ipaddress`` (compressed, and re-bracketed for IPv6, which is how it must
    reassemble into an authority) and everything else to ``idna`` (IDNA 2008
    A-label, lowercased). ``uts46=True`` folds case/width so a mixed-case IDN host
    canonicalizes; a host that already passed the stricter gate cannot fail here.

    **One terminal DNS root dot is stripped** (D32, backlog M1-310).
    ``bls.gov.`` and ``bls.gov`` are two spellings of one host, and preserving the
    dot made them two dedup keys for one page -- and, in M1-303, two hosts that
    never matched each other for official-source attribution. Stripped ahead of
    the IP/domain split rather than inside the ``idna`` branch, so the dotted IPv4
    spelling (``127.0.0.1.``) collapses on the same rule instead of becoming a
    second, undocumented identity. IPv6 cannot carry one: ``urlsplit`` hands
    ``::1`` over unbracketed and ``::1.`` never passes the gate.

    **The separator is not only ASCII ``.``** (cross-model review round 1,
    finding 1). UTS-46 maps U+3002, U+FF0E and U+FF61 onto ``.`` as well, so
    ``bls.gov。`` is a fourth spelling of the same host. Stripping ASCII first and
    encoding afterwards got this exactly backwards: ``idna.encode(uts46=True)``
    applies that mapping *itself*, so the strip ran before the separator existed
    and ``https://bls.gov。/report`` canonicalized to ``https://bls.gov./report``
    -- not a fixed point, a second ledger identity, and ``web`` where the base
    branch said ``official``. So the mapping runs **first**, via ``idna``'s own
    ``uts46_remap``, and the strip then sees one settled spelling. The separator
    table stays inside ``idna`` deliberately: a hand-rolled copy here is the
    speculative host transform this module's header records losing to three times.
    ``std3_rules=False`` is passed explicitly because it is ``uts46_remap``'s
    non-default but exactly what ``idna.encode`` applies internally -- the two
    calls must not disagree about which codepoints survive.

    Exactly one dot, never a loop: every double-separator spelling
    (``bls.gov..``, ``bls.gov。。``, ``bls.gov。.``), ``.bls.gov`` and ``.`` are
    already refused upstream (``idna`` rejects an empty label), so a second
    separator is not a spelling this function has to have an opinion about. The
    ``"."`` guard is not defending a reachable input -- it keeps the function
    total on its own terms rather than on a promise made by its caller.

    **An IP literal is classified before UTS-46 runs** (cross-model review round
    2, finding 1). An IPv6 zone ID (``fe80::1%eth0``) is opaque per RFC 4007
    s11.2 -- it is not a DNS label -- but running it through ``uts46_remap``
    first case-folds it and strips a trailing dot from it as if it were one,
    turning two distinct scoped addresses (``%eth0`` and ``%ETH0``, or one with
    a trailing dot) into one. ``ipaddress`` is tried first and, on success,
    returned immediately with no further transform. A dotted IPv4 literal with a
    trailing separator (``127.0.0.1.``) is not an IP literal on this first
    attempt -- ``ipaddress`` rejects the trailing dot -- so it still falls
    through to the mapping/strip path below and is re-classified afterwards.
    """
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass  # Not an IP literal as given; try again after DNS-only normalization.
    else:
        return f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    try:
        host = idna.uts46_remap(host, std3_rules=False)
    except idna.IDNAError:
        raise CanonicalizationError(_BAD_URL) from None
    if host != "." and host.endswith("."):
        host = host[:-1]
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        pass  # Not an IP literal, so it must be a domain name.
    else:
        return f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    try:
        return idna.encode(host, uts46=True).decode("ascii")
    except idna.IDNAError:
        raise CanonicalizationError(_BAD_URL) from None


def host_identity(value: str) -> str:
    """One host reduced to the form its other spellings share, for comparison only.

    Added for M1-327, and living here rather than in ``research/quality.py`` because
    everything it knows is already this module's: the terminal DNS root dot in all four
    of its IDNA-equivalent spellings, the IDN A-label fold, and IP-literal compression.
    A hand-rolled separator table in the calling module is the speculative host transform
    this file's header records losing to three times.

    Two differences from :func:`_canonical_host`, both because the caller is a **verdict**
    function with no error type of its own:

    * It is **total**. A value that cannot be canonicalized is lower-cased and returned,
      so a comparison still happens and still means "these two strings are the same host
      as written". Nothing downstream stores this value, so a fallback cannot corrupt an
      identity -- the worst it does is decline to see two spellings as one.
    * It strips a leading ``www.``. That is a comparison convention rather than a host
      identity (``www.forbes.com`` and ``forbes.com`` are genuinely different hosts to
      DNS), which is exactly why it is confined to a function whose output is never
      persisted and never hashed.

    Not a canonicalizer: nothing may store this. :func:`canonicalize_url` remains the only
    thing that decides what a document's ``canonical_url`` is.
    """
    return dns_host_identity(value).removeprefix("www.")


def dns_host_identity(value: str) -> str:
    """:func:`host_identity` without the ``www.`` strip: every other fold, and total.

    Split out for M1-369's registrable-domain key. The ``www.`` strip is a comparison
    convention, and it is wrong exactly when ``www`` *is* the registrable label: ``gov.uk``,
    ``gov.pl``, ``gov.br`` and ``gob.pe`` are public suffixes, so ``www.gov.uk`` is the
    registrable domain of the UK government's site and ``gov.uk`` has none. The public-suffix
    reduction already drops a ``www.`` that is a subdomain (``www.forbes.com`` to
    ``forbes.com``), so the key needs no strip and is harmed by one. Like
    :func:`host_identity`, nothing may store this.
    """
    try:
        return _canonical_host(value)
    except CanonicalizationError:
        return value.lower()


def _strip_tracking(query: str) -> str:
    """Drop tracking pairs; keep everything else in order, byte-for-byte.

    Splits on the raw ``&`` rather than round-tripping through ``parse_qsl`` /
    ``urlencode`` so a preserved parameter is stored exactly as the provider sent
    it -- re-encoding could alter a value that is part of the resource identity.

    Tracking-key removal is the **only** query transform: empty segments
    (``a&&b``) and leading/trailing separators are preserved, because an endpoint
    that dispatches on or signs the raw query can distinguish them, and dropping
    them was a second, undocumented lossy step (cross-model review round 1,
    finding 3). A segment goes only if its percent-decoded key is a tracking tag.
    """
    if not query:
        return query
    kept: list[str] = []
    for pair in query.split("&"):
        key = pair.split("=", 1)[0]
        if unquote(key).lower() in _TRACKING_PARAMS:
            continue
        kept.append(pair)
    return "&".join(kept)


def _uppercase_percent_octets(text: str) -> str:
    return _PERCENT_OCTET_RE.sub(lambda m: m.group(0).upper(), text)


def canonicalize_url(url: str) -> str:
    """Return the canonical form of ``url`` for dedup, or raise on non-URLs.

    Reuses ``model._require_http_url`` as the syntactic gate, then normalizes the
    parts that vary cosmetically between reports of one resource: it lowercases
    the scheme, canonicalizes the host (IDN -> A-label, IPv6 compressed, one
    terminal DNS root dot removed -- D32), drops the default port, drops userinfo
    and the fragment, uppercases percent-octet hex, and strips tracking
    parameters. Query order and every non-tracking parameter are preserved. The
    result validates as an ``HttpUrlString``.

    The gate runs **first and unconditionally**, so this function accepts exactly
    what ``_require_http_url`` accepts: no normalization step can rescue a string
    that is not a URL, and the root-dot strip in particular cannot turn a refused
    host into an accepted one (``tests/property`` asserts it).
    """
    try:
        _require_http_url(url)
    except ValueError:
        # from None and a constant message: _require_http_url raises the sanitized
        # model._BAD_URL, but re-raising as this module's own error keeps callers
        # handling a single type, and drops any __cause__ that could reprint input.
        raise CanonicalizationError(_BAD_URL) from None

    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    # .hostname is guaranteed present by the gate; lower() is redundant with what
    # urlsplit already does but makes the canonical intent explicit for the reader.
    host = _canonical_host(parts.hostname or "")

    netloc = host
    port = parts.port
    if port is not None and port != _DEFAULT_PORT[scheme]:
        netloc = f"{host}:{port}"

    path = _uppercase_percent_octets(parts.path) or "/"
    query = _uppercase_percent_octets(_strip_tracking(parts.query))

    # Fragment dropped: it is never sent to the server, so it is not part of the
    # resource identity. Userinfo dropped by rebuilding netloc from host alone --
    # it is not resource identity either, and keeping it would write credentials
    # into the stored dedup key (original_url still preserves the as-retrieved URL).
    return urlunsplit((scheme, netloc, path, query, ""))
