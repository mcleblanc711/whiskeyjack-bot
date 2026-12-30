"""Properties of the priced client's request builder and reservation estimate (M1-408).

The estimate is what the tournament budget reserves before a paid model call, so it is the
number that decides when the worker stops. The properties: it never raises on any message
text the forecaster can send and is always a valid reservation (finite, positive); it is
**bit-identical** to Launch's hard-coded Sol formula, so the refactor moved no live number;
it never decreases as the request grows; and Astra's is at least 5x Sol's for the same
messages, because its prices are 5x on both sides.
"""

from __future__ import annotations

import math
from typing import Any

from hypothesis import given
from hypothesis import strategies as st

from whiskeyjack_bot.forecast.priced import (
    PRICED_MODELS,
    build_request,
    reservation_estimate_usd,
)
from whiskeyjack_bot.tournament_state import canonical

from strategies import HOSTILE_TEXT  # type: ignore[import-not-found]

SOL = PRICED_MODELS["openrouter/openai/gpt-5.6-sol"]
ASTRA = PRICED_MODELS["openrouter/openai/gpt-6-astra"]
ASTRA_6_2 = PRICED_MODELS["openrouter/openai/gpt-6.2-astra"]
ASTRA_6_3 = PRICED_MODELS["openrouter/openai/gpt-6.3-astra"]

MESSAGES = st.lists(
    st.fixed_dictionaries({"role": st.sampled_from(["system", "user"]), "content": HOSTILE_TEXT}),
    min_size=1,
    max_size=3,
)


def _launch_sol_estimate(request: dict[str, Any]) -> float:
    """Launch's formula from the pre-M1-408 `forecast/sol.py`, at M1-413's prices (5/30).

    Launch wrote `(bytes + 4096) * 2 / 1_000_000 + 0.06`. Only the two prices move; the
    expression's order of operations does not, which is what keeps the equality exact.
    """
    return (len(canonical(request).encode()) + 4096) * 5 / 1_000_000 + 6000 * 30 / 1_000_000


@given(messages=MESSAGES)
def test_every_registered_estimate_is_a_valid_reservation(messages: list[Any]) -> None:
    """`Budget.reserve` refuses a non-finite or non-positive bound, so this is the contract."""
    for model in PRICED_MODELS.values():
        estimate = reservation_estimate_usd(build_request(messages, model), model)
        assert math.isfinite(estimate) and estimate > 0


@given(messages=MESSAGES)
def test_the_sol_estimate_is_bit_identical_to_launchs_formula(messages: list[Any]) -> None:
    """Equality of floats, deliberately: the estimator is Launch's expression, and M1-413
    changed only the prices it is evaluated at."""
    request = build_request(messages, SOL)
    assert reservation_estimate_usd(request, SOL) == _launch_sol_estimate(request)


@given(messages=MESSAGES, extra=HOSTILE_TEXT)
def test_the_estimate_never_decreases_as_the_request_grows(messages: list[Any], extra: str) -> None:
    for model in PRICED_MODELS.values():
        smaller = reservation_estimate_usd(build_request(messages, model), model)
        grown = [*messages, {"role": "user", "content": extra}]
        assert reservation_estimate_usd(build_request(grown, model), model) >= smaller


@given(messages=MESSAGES)
def test_astra_reserves_at_least_five_thirds_of_sol_for_the_same_messages(
    messages: list[Any],
) -> None:
    """M1-413 re-priced Sol to 5/30. Astra's 10/50 is 2x Sol's prompt price and 5/3 of its
    completion price, so Astra's estimate is at least 5/3 of Sol's. It is a bound, not a
    ratio: the two bodies differ by the ID's and the prices' bytes. Before M1-413 Sol was
    2/10, and this held at 5x."""
    sol = reservation_estimate_usd(build_request(messages, SOL), SOL)
    astra = reservation_estimate_usd(build_request(messages, ASTRA), ASTRA)
    assert astra >= 5 / 3 * sol * (1 - 1e-12)


@given(messages=MESSAGES)
def test_gpt_6_2_astra_reserves_four_fifths_of_astra_for_the_same_messages(
    messages: list[Any],
) -> None:
    """M1-412: 8/40 is 0.8 of 10/50 on both sides. Not exactly 0.8 of the total, because the
    6.2 request is itself longer (its ID is two bytes longer, its prices one byte shorter) and
    its own input price charges for that; the difference is bounded by those bytes."""
    astra = reservation_estimate_usd(build_request(messages, ASTRA), ASTRA)
    request = build_request(messages, ASTRA_6_2)
    newer = reservation_estimate_usd(request, ASTRA_6_2)
    extra = len(canonical(request).encode()) - len(
        canonical(build_request(messages, ASTRA)).encode()
    )
    assert extra == 1
    assert math.isclose(newer, 0.8 * astra + extra * 8 / 1_000_000, rel_tol=1e-12)
    assert newer < astra


@given(messages=MESSAGES)
def test_gpt_6_3_astra_reserves_exactly_what_gpt_6_2_astra_does(messages: list[Any]) -> None:
    """M1-414 AC1: the same 8/40 prices and an ID of the same length, so the canonical bodies are
    the same length and the byte-bound estimate is equal, not merely close."""
    older = build_request(messages, ASTRA_6_2)
    newer = build_request(messages, ASTRA_6_3)
    assert len(canonical(newer).encode()) == len(canonical(older).encode())
    assert reservation_estimate_usd(newer, ASTRA_6_3) == reservation_estimate_usd(older, ASTRA_6_2)


@given(messages=MESSAGES)
def test_the_request_carries_the_registered_id_and_prices(messages: list[Any]) -> None:
    for model in PRICED_MODELS.values():
        request = build_request(messages, model)
        assert request["model"] == model.openrouter_id
        assert request["provider"]["max_price"] == {
            "prompt": model.prompt_usd_per_mtok,
            "completion": model.completion_usd_per_mtok,
        }
        assert request["provider"]["allow_fallbacks"] is False
        assert request["messages"] is messages


@given(messages=MESSAGES)
def test_a_sol_request_is_launchs_literal_with_only_the_effort_and_prices_moved(
    messages: list[Any],
) -> None:
    """The request's digest keys every `model_started`/`model_completed` cache scope in a
    live ledger. M1-408 kept Launch's bytes so a call made before it was still found after it
    -- neither re-bought nor orphaned mid-outcome. M1-367 (D59) moves the digest **on
    purpose**, for one field: `reasoning.effort` goes from Launch's "medium" to "high" and
    nothing else changes. A call journaled at medium is therefore not found by the new
    digest, which is why M1-367 deploys only in a window with no open question. M1-413 moves
    it again, for `max_price` alone: 2/10 to 5/30, Sol's listed base price on 2026-12-11."""
    launch = {
        "model": "openai/gpt-5.6-sol",
        "messages": messages,
        "reasoning": {"effort": "high", "exclude": True},
        "max_tokens": 6000,
        "provider": {
            "max_price": {"prompt": 5, "completion": 30},
            "require_parameters": True,
            "allow_fallbacks": False,
        },
    }
    assert canonical(build_request(messages, SOL)) == canonical(launch)
