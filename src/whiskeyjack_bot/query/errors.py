"""The ledger query layer's own error type (M5-809).

One type for the whole package, so the MCP adapter handles exactly one: every collaborator's
sanitized error is re-raised as this one with ``from None``, and every refusal this package
authors is a constant sentence. Same hygiene rule as every other module's error: the message
never echoes a stored value or a tool argument. The ledger path is the M1-401 carve-out and is
rendered, as :mod:`whiskeyjack_bot.ledger` already renders it.
"""

from __future__ import annotations


class LedgerQueryError(Exception):
    """A ledger query cannot be answered; the message names a rule, never a value."""
