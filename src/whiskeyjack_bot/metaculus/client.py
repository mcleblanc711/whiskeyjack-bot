"""Single construction point for the forecasting-tools MetaculusClient (M0-101, M2-704).

Everything that talks to Metaculus goes through :func:`build_client`; nothing
else in the codebase may instantiate ``MetaculusClient`` directly. The token
is read from the configured environment variable at construction time, passed
to the SDK, and never stored, logged, or echoed by this module. Constructing
the SDK client performs no network I/O (verified against the pinned
forecasting-tools==0.2.92 source).

**M2-704 added :class:`SingleAttemptPoster`, and it is the only place in the tree that
knows the pinned SDK retries.** ``MetaculusClient._post_question_prediction`` carries
``@retry_with_exponential_backoff()`` (``max_retries=3``) whose ``retry_on_exceptions`` is
``requests.exceptions.RequestException`` -- which ``HTTPError`` subclasses. Measured
against ``forecasting-tools==0.2.92`` with ``requests.post`` stubbed: **four POSTs on a
timeout, four on a 400.** A timed-out post that actually landed is re-posted three more
times under one idempotency key with no refetch in between, which is the blind retry
M2-704's acceptance criterion forbids, arriving from inside the dependency.

The line this module draws is **reads may retry, writes must not**. A GET is idempotent
and its retry is kept exactly as the SDK ships it; the POST is made through the
undecorated function the decorator wrapped, so exactly one request is sent and the real
exception propagates. That is a *guarded* dependency on a private name, which is what
``M2-705``'s acceptance criterion contemplates ("no private package method dependency
without a guard") -- and it is not the dependency D28 rejected, which was on a private
method to *capture a response body*. Nothing here reads a response; it only declines to
have the request repeated. The guards are :func:`_assert_single_post_is_reachable` at
import and ``tests/unit/test_metaculus_poster.py``, which drives the real SDK class with a
counted stub and asserts four-without / one-with. A version bump that changes the shape is
a red build, not a silent return to four posts.
"""

from __future__ import annotations

import inspect
import os
import threading
import types
import weakref
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from forecasting_tools.helpers.metaculus_client import MetaculusClient

from whiskeyjack_bot.config import AppConfig
from whiskeyjack_bot.credentials import MissingCredentialError

if TYPE_CHECKING:  # pragma: no cover - import-time typing only, never at runtime
    from whiskeyjack_bot.submission_live import MetaculusPoster


class QuestionIdentityError(Exception):
    """Metaculus sent an id that is not a positive integer (M1-379). Carries no value."""


def require_exact_ids(post: object) -> None:
    """Refuse a raw post whose own id, or any question's in it, is not a positive integer.

    The pinned SDK builds both ids with pydantic's lax integer coercion, so a JSON ``true``
    arrives as question 1, and nothing on the parsed object can tell. Every member of a group is
    checked, the closed ones too: the whole post is kept in the snapshot.
    """
    if type(post) is not dict:
        raise QuestionIdentityError("a fetched post is not an object")
    _require_exact_id(post, "a fetched post's id is not a positive integer")
    group = post.get("group_of_questions")
    members = group.get("questions") if type(group) is dict else None
    alone = [post[key] for key in ("question", "conditional") if post.get(key) is not None]
    for question in [*alone, *(members if type(members) is list else [])]:
        _require_exact_id(question, "a fetched question's id is not a positive integer")


def _require_exact_id(block: object, message: str) -> None:
    value = block.get("id") if type(block) is dict else None
    if type(value) is not int or value <= 0:
        raise QuestionIdentityError(message)


# The refusals met while the SDK parses one page of posts, or None outside a page.
_PAGE_REFUSALS: ContextVar[list[str] | None] = ContextVar("metaculus_page_refusals", default=None)


class ExactIdClient(MetaculusClient):  # type: ignore[misc]
    """The SDK client, with every raw id checked before the SDK parses it (M1-379).

    Before, because afterwards is too late: by the time a public fetch returns, the SDK has
    dropped the closed members of a group and refused two ids that coerce to one number.

    The check sits at the one method both fetches parse a post through. The list fetch catches
    whatever that raises, logs a warning and drops the post, which would be a question missed in
    silence. So on a page the refusal is noted, and raised once the page is done.
    """

    def _post_json_to_questions_while_handling_groups(
        self, post_json_from_api: Any, group_question_mode: Any
    ) -> Any:
        refusals = _PAGE_REFUSALS.get()
        try:
            require_exact_ids(post_json_from_api)
        except QuestionIdentityError as refusal:
            if refusals is None:
                raise
            refusals.append(str(refusal))
            return []
        return super()._post_json_to_questions_while_handling_groups(
            post_json_from_api, group_question_mode
        )

    def _get_questions_from_api(self, params: Any, group_question_mode: Any) -> Any:
        refusals: list[str] = []
        token = _PAGE_REFUSALS.set(refusals)
        try:
            questions = super()._get_questions_from_api(params, group_question_mode)
        finally:
            _PAGE_REFUSALS.reset(token)
        if refusals:
            raise QuestionIdentityError(refusals[0])
        return questions


def build_client(config: AppConfig) -> MetaculusClient:
    """Construct the one configured MetaculusClient.

    Raises :class:`MissingCredentialError` when the configured token variable
    is unset or empty — callers on fixture-only paths must not call this at
    all, so reaching here without a token is always an operator error worth
    failing loudly on.
    """
    token_env = config.metaculus.token_env
    token = os.environ.get(token_env)
    if not token:
        raise MissingCredentialError(token_env)
    return ExactIdClient(
        base_url=config.metaculus.base_url,
        timeout=int(config.metaculus.request_timeout_seconds),
        sleep_seconds_between_requests=config.metaculus.request_spacing_seconds,
        sleep_jitter_seconds=config.metaculus.request_jitter_seconds,
        token=token,
    )


class PosterContractError(Exception):
    """The pinned SDK no longer has the shape :class:`SingleAttemptPoster` depends on.

    Raised at **import** rather than at first use, for the reason
    ``submission._assert_prefix_matches_version`` gives: a guard only a test enforces is a
    guard the next module to import this one does not have. Failing to import is the
    correct outcome -- the alternative is a build that silently posts four times.

    Same hygiene rule as the rest of the package: the message names only this module's own
    expectations about the dependency, never a value.

    Also raised by :meth:`SingleAttemptPoster._json_request` for any failed request, and
    there it carries two value-free attributes (M1-374): ``cause_type``, the class name of
    the exception it replaced, and ``http_status``, the response's status code when that
    exception was an HTTP status error. A class name is code, not content, and a status
    code is the one number of a response that says nothing about its body. Before these,
    every failed comment POST on live read as the same constant -- record ``01a22db5`` on
    question 47094 failed on 2026-11-30 and nothing in the ledger or the log says how.
    """

    def __init__(
        self,
        message: str,
        *,
        cause_type: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.cause_type = cause_type
        self.http_status = http_status


# The undecorated function `@retry_with_exponential_backoff()` wrapped. `functools.wraps`
# sets `__wrapped__`, so this is the documented way back to the original -- not a reach
# into the decorator's closure.
_RAW_POST_PREDICTION: Any = getattr(MetaculusClient._post_question_prediction, "__wrapped__", None)

# The signature that function must have for the shadowing below to be a pass-through rather
# than a re-implementation. `post_binary_question_prediction` and its two siblings build
# `forecast_payload` and call it with exactly these two arguments.
_EXPECTED_POST_PARAMETERS = ("self", "question_id", "forecast_payload")


def _assert_single_post_is_reachable() -> None:
    """Fail at import unless exactly one post can still be made through the public methods.

    Three checks, and each one closes a different way the guard could quietly stop working:

    1. ``__wrapped__`` exists -- the retry decorator is still applied and still uses
       ``functools.wraps``. If a future version drops the decorator entirely this fails,
       which is the right outcome: the guard's premise would be gone and its absence should
       be a decision, not a discovery.
    2. It is not the decorated attribute itself, so the unwrapping is real.
    3. Its parameters are the ones the public post methods pass. A renamed or re-ordered
       parameter would make the shadowed call a different call, and a *silently* different
       call is the failure mode this whole adapter exists to prevent.
    """
    if _RAW_POST_PREDICTION is None:
        raise PosterContractError(
            "the pinned forecasting-tools MetaculusClient no longer exposes an unwrapped "
            "_post_question_prediction; a single-attempt post cannot be guaranteed"
        )
    if _RAW_POST_PREDICTION is MetaculusClient._post_question_prediction:
        raise PosterContractError(
            "the pinned forecasting-tools MetaculusClient's _post_question_prediction is "
            "its own __wrapped__, so unwrapping it removes no retry"
        )
    try:
        parameters = tuple(inspect.signature(_RAW_POST_PREDICTION).parameters)
    except (TypeError, ValueError):  # pragma: no cover - a builtin would land here
        raise PosterContractError(
            "the pinned forecasting-tools MetaculusClient's unwrapped "
            "_post_question_prediction has no readable signature"
        ) from None
    if parameters != _EXPECTED_POST_PARAMETERS:
        raise PosterContractError(
            "the pinned forecasting-tools MetaculusClient's unwrapped "
            f"_post_question_prediction takes {parameters!r}, not "
            f"{_EXPECTED_POST_PARAMETERS!r}; the single-attempt guard cannot be applied"
        )


_assert_single_post_is_reachable()


# The two private methods `ExactIdClient` overrides, with the parameters the SDK passes them.
_EXPECTED_PARSE_PARAMETERS = {
    "_post_json_to_questions_while_handling_groups": (
        "self",
        "post_json_from_api",
        "group_question_mode",
    ),
    "_get_questions_from_api": ("self", "params", "group_question_mode"),
}


def _assert_ids_are_checked_before_parsing() -> None:
    """Fail at import if the SDK renamed a method `ExactIdClient` overrides: the override would
    then be dead code, and an unchecked id would pass in silence."""
    for name, expected in _EXPECTED_PARSE_PARAMETERS.items():
        method = getattr(MetaculusClient, name, None)
        if method is None or tuple(inspect.signature(method).parameters) != expected:
            raise PosterContractError(
                f"the pinned forecasting-tools MetaculusClient's {name} is missing or takes other "
                "parameters; raw question ids cannot be checked before it parses them"
            )


_assert_ids_are_checked_before_parsing()


# The override window shadows an attribute on the *client*, so the mutual exclusion that
# makes it safe has to be keyed on the client too. A per-adapter lock does not do it: two
# `SingleAttemptPoster`s over one `MetaculusClient` each hold their own, so B's `finally`
# can restore the class method while A is still inside its window -- and A's post then
# resolves the decorated attribute and is retried four times. That is the exact blind
# retry this class exists to prevent, and it was found by M2-704 round-1 cross-model
# review (reproduced: one logical post, four POSTs).
#
# A `WeakKeyDictionary` so a client that goes out of scope takes its lock with it. It is
# guarded by a plain module lock because `setdefault` on a `WeakKeyDictionary` is not
# atomic under free-threading, and two adapters constructed concurrently over one client
# must not each be handed a different lock -- which would reopen the very race this
# closes.
_CLIENT_LOCKS: MutableMapping[MetaculusClient, threading.RLock] = weakref.WeakKeyDictionary()
_CLIENT_LOCKS_GUARD = threading.Lock()


def _lock_for_client(client: MetaculusClient) -> threading.RLock:
    """The one lock guarding every override window on *client*, created on first use."""
    with _CLIENT_LOCKS_GUARD:
        existing = _CLIENT_LOCKS.get(client)
        if existing is None:
            existing = threading.RLock()
            _CLIENT_LOCKS[client] = existing
        return existing


class SingleAttemptPoster:
    """A Metaculus client that posts **once** per call and refetches with the SDK's retry.

    Satisfies ``submission_live.MetaculusPoster``. The three post methods are pass-throughs
    to the SDK's public ones -- so every bound and every payload shape those enforce still
    applies, and this is not the narrow HTTP adapter M2-705 spikes -- wrapped in a window
    where ``_post_question_prediction`` resolves to the function the retry decorator wraps
    rather than to the decorator. Instance attributes shadow class attributes, so the
    public method's own ``self._post_question_prediction(...)`` finds it.

    ``get_question_by_post_id`` is a plain pass-through **with its retry intact**. A GET is
    idempotent, retrying it is free of consequence, and it is what makes the "refetch could
    not be performed" case rare enough to be an edge rather than a routine outcome.

    The window is held under a lock. The pipeline is single-threaded today
    (``run_limits.max_parallel_questions`` is 1), so this is not fixing a live bug -- it is
    that a shadow-and-restore window shared between two callers would restore the class
    method while the other was still inside it, and the cost of preventing that is one
    lock.
    """

    def __init__(self, client: MetaculusClient) -> None:
        if not isinstance(client, MetaculusClient):
            raise PosterContractError("client must be a MetaculusClient")
        self._client = client
        self._lock = _lock_for_client(client)

    def post_binary_question_prediction(
        self, question_id: int, prediction_in_decimal: float
    ) -> None:
        with self._single_attempt():
            self._client.post_binary_question_prediction(question_id, prediction_in_decimal)

    def post_numeric_question_prediction(self, question_id: int, cdf_values: list[float]) -> None:
        with self._single_attempt():
            self._client.post_numeric_question_prediction(question_id, cdf_values)

    def post_multiple_choice_question_prediction(
        self, question_id: int, options_with_probabilities: dict[str, float]
    ) -> None:
        with self._single_attempt():
            self._client.post_multiple_choice_question_prediction(
                question_id, options_with_probabilities
            )

    def get_question_by_post_id(self, post_id: int) -> object:
        return self._client.get_question_by_post_id(
            post_id, group_question_mode="unpack_subquestions"
        )

    def get_current_user_id(self) -> int:
        return int(self._client.get_current_user_id())

    def _json_request(self, method: str, path: str, **kwargs: Any) -> Any:
        import httpx

        # No write retries. httpx defaults to zero transport retries.
        try:
            with httpx.Client(timeout=self._client.timeout) as client:
                response = client.request(
                    method,
                    f"{self._client.base_url}/{path}",
                    **self._client._get_auth_headers(),
                    **kwargs,
                )
                response.raise_for_status()
                return response.json()
        except Exception as exc:
            # M1-374: the cause's class name and, for a status error, the status code --
            # never its text, which can carry the response body or the request URL.
            status: int | None = None
            if isinstance(exc, httpx.HTTPStatusError):
                code = exc.response.status_code
                status = code if type(code) is int else None
            raise PosterContractError(
                "Metaculus request failed; outcome may be uncertain",
                cause_type=type(exc).__name__,
                http_status=status,
            ) from None

    def create_private_comment(self, post_id: int, text: str) -> object:
        return self._json_request(
            "POST",
            "comments/create/",
            json={"on_post": post_id, "text": text, "is_private": True, "included_forecast": False},
        )

    def get_current_user_id_exact(self) -> int:
        """The bot account's id, refused unless the response carries it as an exact int.

        M1-374. ``get_current_user_id`` goes through the SDK, which applies ``int()`` to the
        payload, so ``{"id": 42.5}`` or ``{"id": "42"}`` reads as account 42. The comment-
        absence acknowledgement binds an append-only attestation to this account, so it
        reads the raw payload instead. Same endpoint (with the trailing slash the API redirects
        to), same auth, no retry.
        """
        # The trailing slash is required: Metaculus answers `users/me` with a 301, which the
        # SDK's `requests` follows and httpx does not (the first live run, 2026-12-02).
        data = self._json_request("GET", "users/me/")
        identifier = data.get("id") if isinstance(data, dict) else None
        if type(identifier) is not int or identifier <= 0:
            raise PosterContractError("Metaculus account identity is unreadable")
        return identifier

    def list_my_comments(
        self, post_id: int, account_id: int, *, require_complete: bool = False
    ) -> list[dict[str, Any]]:
        """Every private comment by ``account_id`` on ``post_id``, across pages.

        ``require_complete`` (M1-374) is for a caller that will treat an empty result as
        proof of absence. Every paginated page must carry the ``next`` key, terminal or not.
        A ``count``, where a page supplies one, must be an int and agree with
        every other page's. The first one seen is kept, so a later page that omits it cannot
        discard it, and at the end it must equal what was collected. Without the flag a page
        with no ``next`` is read as the last one, which is the recovery path's behaviour and
        unchanged: there a negative read leaves the record pending. In strict mode the next
        offset is the number of results collected so far, so a server whose pages are smaller
        than the requested 100 is read in full, and a non-terminal empty page refuses.
        """
        results: list[dict[str, Any]] = []
        offset = 0
        expected: int | None = None
        while True:
            data = self._json_request(
                "GET",
                "comments/",
                params={
                    "post": post_id,
                    "is_private": "true",
                    "use_root_comments_pagination": "true",
                    "author": account_id,
                    "limit": 100,
                    "offset": offset,
                },
            )
            page = data.get("results") if isinstance(data, dict) else data
            if not isinstance(page, list) or any(not isinstance(item, dict) for item in page):
                raise PosterContractError("Metaculus comments are unreadable")
            results.extend(page)
            if require_complete and isinstance(data, dict):
                if "next" not in data:
                    raise PosterContractError("Metaculus comment listing is incomplete")
                if "count" in data:
                    count = data["count"]
                    # A negative count needs no clause: it can never equal what was collected.
                    if type(count) is not int:
                        raise PosterContractError("Metaculus comment listing is incomplete")
                    if expected is not None and count != expected:
                        raise PosterContractError("Metaculus comment listing is incomplete")
                    expected = count
            terminal = (isinstance(data, dict) and data.get("next") is None) or (
                isinstance(data, list) and len(page) < 100
            )
            if terminal:
                # Round 3: one check before either terminal return, so a page in the other
                # shape (a bare array after a counted page) cannot skip the kept count.
                if require_complete and expected is not None and expected != len(results):
                    raise PosterContractError("Metaculus comment listing is incomplete")
                return results
            if require_complete:
                # Round 4: step by what the pages actually held, not by the requested 100. A
                # server with smaller pages would otherwise have its later results skipped,
                # and with no `count` nothing would show it. A page that says there is more
                # but holds nothing cannot advance, so it is not evidence of anything.
                if not page:
                    raise PosterContractError("Metaculus comment listing is incomplete")
                offset = len(results)
            else:
                offset += 100
            if offset >= 10000:
                raise PosterContractError("Metaculus comment pagination exceeded its bound")

    @contextmanager
    def _single_attempt(self) -> Iterator[None]:
        """Bind the undecorated post for the duration of one call, then unbind it.

        ``setattr``/``delattr`` by name rather than attribute syntax: the target is a bound
        method on a third-party class, and naming it as an attribute would be a type error
        for what is deliberately a runtime shadow.

        The lock is shared by every adapter over this client (:func:`_lock_for_client`),
        not owned by this adapter: the attribute being shadowed belongs to the client, so
        anything less lets one adapter's ``finally`` restore the class method while another
        is still inside its window -- and that adapter's post is then retried four times.

        The ``finally`` restores the attribute's **exact prior state** rather than
        unconditionally deleting it: whatever was in the instance ``__dict__`` on the way in
        is what is there on the way out, and if nothing was, nothing is. Deleting
        unconditionally was correct only while no window could ever nest inside another, and
        that is a property of the lock rather than of this function -- so the restore does
        not depend on it. ``delattr`` stays guarded because a caller who reached in and
        removed it first must not turn a completed post into an exception.
        """
        with self._lock:
            sentinel = object()
            previous: object = self._client.__dict__.get("_post_question_prediction", sentinel)
            setattr(
                self._client,
                "_post_question_prediction",
                types.MethodType(_RAW_POST_PREDICTION, self._client),
            )
            try:
                yield
            finally:
                if previous is sentinel:
                    try:
                        delattr(self._client, "_post_question_prediction")
                    except AttributeError:  # pragma: no cover - only if a caller removed it
                        pass
                else:
                    setattr(self._client, "_post_question_prediction", previous)


def build_poster(config: AppConfig) -> SingleAttemptPoster:
    """Construct the one configured single-attempt poster.

    The seam the CLI calls. It goes through :func:`build_client`, so the token still has
    exactly one construction point and the ``MissingCredentialError`` contract is unchanged.
    """
    return SingleAttemptPoster(build_client(config))


if TYPE_CHECKING:  # pragma: no cover - a static conformance check, never executed

    def _poster_conforms(poster: SingleAttemptPoster) -> MetaculusPoster:
        """Fail ``mypy --strict`` if the adapter drifts from the protocol it promises.

        In ``src`` rather than in a test because the gate type-checks ``src`` only, and a
        protocol conformance nobody checks is a protocol nobody keeps.
        """
        return poster
