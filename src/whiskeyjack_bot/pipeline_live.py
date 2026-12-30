"""One or more snapshot questions, through live retrieval and a live model call (M1-315).

The paid sibling of :mod:`whiskeyjack_bot.pipeline`, and a **separate module on purpose**.
That module's acceptance guarantee is structural -- none of this project's paid or posting
adapters is reachable by importing it, which is how T-903's two zeroes are pinned by an
import graph rather than by a mock count. M1-315's own criterion says the paid composition
must "live outside ``whiskeyjack_bot.pipeline`` or that module's import-graph test [must] be
restated". Restating a guarantee is strictly worse than keeping it, so ``pipeline.py`` is
not edited and not imported *from* here in the direction that would matter: this module may
import that one, never the reverse.

What is claimed for *this* module is narrower and is asserted the same way. It reaches
``research.asknews``, ``research.exa`` and ``forecast.generate`` -- it must, it spends money
through all three -- and it reaches **no submission module and no approval module**, so
``CODEX_HANDOFF.md`` § "Required CLI entry points"'s rule that ``run`` never submits
implicitly holds here for the same structural reason it holds there. Nor does it reach
``whiskeyjack_bot.metaculus.client``, which holds ``build_poster``: until M1-320 it did,
because every paid adapter took ``MissingCredentialError`` from that module, and the guard had
to name the coupling as an exception to itself. The error now lives in
``whiskeyjack_bot.credentials``, which imports nothing. Beyond the import graph, a post still
requires an approved record and a separate command (D23).

**The order of every decision below is "refuse before the money, report after it."** That is
M1-303 round 4's rule and M1-312's inversion of it, and the boundary between them is the
first billable call:

- Everything checkable is checked before the loop -- config, the two replay switches, the
  run limits, the prompt, and both clients (constructing a client *is* the credential check,
  and doing it once means a missing key fails before question one rather than during
  question three).
- Inside the loop nothing aborts the batch. A question whose research finds nothing, whose
  reply is unusable, or whose row the ledger refuses is recorded as that question's outcome
  and the next question runs. This is the criterion's "a per-question failure records its
  pipeline event and does not abort the batch".

**Retrying a later phase repeats no paid call unless asked** (``CODEX_HANDOFF.md`` §
"Pipeline and failure boundaries"). Research already completed for a question is reused from
the ledger by default; ``refresh_research=True`` pays for it again. That reuse is
deliberately **not** ``replay_research``: that function's ``retrieval.replay_saved_research``
gate means "this run never spends at all", which a live run has already contradicted by
existing. Reuse means something different -- this *phase* is already complete -- so it goes
through :func:`store.load_packet`, which is ungated and reads SQLite and nothing else, and
it is logged and named in the result rather than being a silent saving.

Saved *model output* is not reused here at all. A live run mints a fresh attempt id, so
there is nothing to address a saved reply by; replaying one is ``run-replay --attempt-id``,
which is a different command precisely so that the reader of a command line can tell which
of the two spends money.

Errors are :class:`LiveRunError`. Messages never echo a question title, a document, a model
reply or a stored field value; filesystem paths are the settled M1-401 carve-out.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from whiskeyjack_bot.config import AppConfig
from whiskeyjack_bot.forecast.generate import (
    ForecastGenerationError,
    build_forecaster_client,
    generate_forecast,
    question_refusal,
)
from whiskeyjack_bot.forecast.inputs import ForecastInputError
from whiskeyjack_bot.forecast.persist import ArtifactOutcome, persist_generation, persist_raw_output
from whiskeyjack_bot.forecast.record import (
    ForecastRecordError,
    build_forecast_record_draft,
    record_sha256,
)
from whiskeyjack_bot.forecast.schema import ForecastSchemaError
from whiskeyjack_bot.forecast.store import mint_record_id
from whiskeyjack_bot.lifecycle import (
    LifecycleError,
    PreForecastFailureCode,
    record_failure,
    record_pre_forecast_failure,
    record_validation,
    transaction,
)
from whiskeyjack_bot.credentials import MissingCredentialError
from whiskeyjack_bot.metaculus.snapshots import SnapshotError, load_snapshot
from whiskeyjack_bot.prompt import PromptError, load_prompt
from whiskeyjack_bot.questions.normalize import NormalizationError, normalize_questions
from whiskeyjack_bot.research.asknews import AskNewsRetrievalError, build_asknews_client
from whiskeyjack_bot.research.exa import ExaFallbackError, build_exa_client
from whiskeyjack_bot.research.freshness import freshness_cutoff
from whiskeyjack_bot.research.orchestrate import (
    OrchestrationError,
    PaidRetrievalError,
    ProviderRun,
    retrieve_for_question,
)
from whiskeyjack_bot.research.packet import packet_sha256
from whiskeyjack_bot.research.store import StoreError, load_packet
from whiskeyjack_bot.research.sufficiency import assess_sufficiency

if TYPE_CHECKING:
    from whiskeyjack_bot.forecast.parse import ForecastGeneration
    from whiskeyjack_bot.prompt import LoadedPrompt
    from whiskeyjack_bot.questions.model import CanonicalQuestion
    from whiskeyjack_bot.research.packet import ResearchPacket

_LOGGER = logging.getLogger(__name__)

# Why the batch stopped. ``completed`` means it ran out of questions, which is the only
# member that is not a cap biting.
StopReason = Literal["completed", "question_limit", "cost_limit"]

# What became of one question. ``not_recorded`` is the one that writes nothing to the
# ledger: see :func:`_forecast_one` on why a post-generation persistence failure has no
# honest event type to be written as. ``validation_failed`` is M1-504's: a draft *was*
# persisted, but the research sufficiency gate refused it (``forecast.fail_on_stale_research``)
# rather than moving it to ``validated`` -- the one status that, like ``recorded``, carries a
# record id, and, like ``research_failed``/``generation_failed``, carries a detail code.
QuestionStatus = Literal[
    "recorded", "research_failed", "generation_failed", "validation_failed", "not_recorded"
]

# Why a forecast was made from an explicit empty packet (M1-349). ``no_documents``: every
# provider answered and none found anything. ``provider_failed_exhausted``: a provider
# failed, the retries ran out, and the fallback found nothing either. Recorded on the
# `evidence_gap` row, whose code is ``evidence_poor`` in both cases.
EvidencePoorReason = Literal["no_documents", "provider_failed_exhausted"]


def any_provider_failed(runs: Sequence[ProviderRun]) -> bool:
    """Whether ANY provider in the retrieval chain failed (M1-349).

    Deliberately not :attr:`RetrievalOutcome.provider_failed`, which asks whether the LAST
    run failed -- "did anything recover after it". For an empty result the question is
    different: whether the emptiness is a fact about the question or about an outage, and
    a failed primary makes it the latter no matter what the fallback then answered.
    """
    return any(run.provider_failed for run in runs)


def evidence_poor_reason(
    *, provider_failed: bool, evidence_poor_fallback: bool, final_attempt: bool
) -> EvidencePoorReason | None:
    """What a retrieval that found no document becomes (M1-349), or None to fail as before.

    None leaves the old outcome in place: ``provider_error`` (transient, retried) when a
    provider failed, ``no_evidence`` otherwise. The owner-decided table:

    ============================  ===================  ==============================
    provider failed               last attempt          outcome
    ============================  ===================  ==============================
    no                            either                ``no_documents``
    yes                           no                    None (``provider_error``)
    yes                           yes                   ``provider_failed_exhausted``
    ============================  ===================  ==============================

    and None throughout when the caller did not ask for the fallback.
    """
    if not evidence_poor_fallback:
        return None
    if not provider_failed:
        return "no_documents"
    return "provider_failed_exhausted" if final_attempt else None


class LiveRunError(Exception):
    """A live run this module refused to start, or could not set up.

    Deliberately not :class:`whiskeyjack_bot.pipeline.PipelineError`: reusing it would make
    the replay module a dependency of the paid one for a class name, and the two commands
    fail for different reasons. Raised only *before* the per-question loop -- once the loop
    is running, a failure is a question's outcome rather than the batch's.
    """


@dataclass(frozen=True)
class QuestionOutcome:
    """What one question's live attempt produced, successful or not.

    The ``__post_init__`` refuses every pairing that would misdescribe what happened, the
    shape M1-312 gave :class:`PaidRunPersistence` and M1-406 gave
    :class:`GenerationPersistence`: a result object that cannot represent a lie is half of
    "reports the loss to its caller rather than swallowing it".

    ``artifact_outcome`` legitimately carries all three of its members here, which is the
    difference from ``pipeline.ReplayRun`` and is M1-312's rule rather than an oversight:
    for a **paid** attempt the cost and the invocation count are facts whether or not the
    evidence survived, so the row is written regardless. ``run_replay`` holds itself to the
    stricter bar because it spends nothing; this path cannot, and ``pipeline.py`` says so in
    ``_require_retained_output``'s own docstring.
    """

    question_id: int
    status: QuestionStatus
    attempt_id: str
    retrieval_run_ids: tuple[str, ...]
    document_count: int
    research_reused: bool
    record_id: str | None = None
    forecast_version: int | None = None
    forecast_sha256: str | None = None
    research_packet_sha256: str | None = None
    raw_output_path: str | None = None
    artifact_outcome: ArtifactOutcome | None = None
    detail_code: PreForecastFailureCode | None = None
    problems: tuple[str, ...] = ()
    cost_usd: float | None = None
    unpriced_calls: int = 0
    note: str | None = None
    # What the forecast was made *without* (M1-327). Codes only, never hostnames: this
    # rides back to `tournament.py` and into logs, while the ledger's `evidence_gap` row
    # is the half that carries the domains. Empty is the ordinary case.
    evidence_gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A draft was persisted for "recorded" (validated) and "validation_failed" (M1-504's
        # gate refused it) alike -- the two statuses that reached `persist_generation`. The
        # other three never got that far.
        has_record = self.status in ("recorded", "validation_failed")
        if has_record != (self.record_id is not None):
            raise LiveRunError(
                "a question whose draft was persisted carries a record id and no other does"
            )
        if has_record != (self.forecast_sha256 is not None):
            raise LiveRunError(
                "a question whose draft was persisted carries a forecast hash and no other does"
            )
        wrote_event = self.status in ("research_failed", "generation_failed", "validation_failed")
        if wrote_event != (self.detail_code is not None):
            raise LiveRunError(
                "a question whose failure was recorded carries a detail code and no other does"
            )
        if has_record and self.artifact_outcome is None:
            raise LiveRunError("a question whose draft was persisted reports its artifact outcome")
        if self.artifact_outcome is not None and self.status not in (
            "recorded",
            "generation_failed",
            "validation_failed",
        ):
            raise LiveRunError("only a question that reached the model reports an artifact outcome")
        # An evidence gap is a statement *about a forecast*, so it cannot be reported by an
        # attempt that produced no record to attach it to. Same shape as the rules above:
        # the object refuses to describe a forecast that was never written.
        if self.evidence_gaps and not has_record:
            raise LiveRunError("only a question whose draft was persisted reports an evidence gap")


@dataclass(frozen=True)
class BatchRun:
    """What one ``run`` invocation did, across every question it attempted.

    ``known_cost_usd`` and ``unpriced_calls`` are two fields rather than one total for the
    reason M1-303 round 3 settled: ``cost_usd is None`` means **unknown, never free**, so a
    single number would have to either invent a zero or refuse to answer. The pair says the
    true thing -- this much is known to have been spent, alongside this many calls nobody
    priced -- and :func:`run_live` never claims the cap bounded more than the first.
    """

    outcomes: tuple[QuestionOutcome, ...]
    stop_reason: StopReason
    known_cost_usd: float
    unpriced_calls: int

    @property
    def records_written(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status == "recorded")

    @property
    def failures(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.status != "recorded")


def _require_live_configuration(config: AppConfig) -> None:
    """Refuse a configuration this command cannot honestly run under. Before anything.

    One ``isinstance`` at the top, and the message says exactly what it checked. That is
    **M1-316's finding closed in the module it would otherwise have been copied into**:
    ``pipeline.py``'s guards read an attribute and then check the *value's* type while
    printing "config must be an AppConfig", so a ``SimpleNamespace`` satisfies them. I
    copied that shape once already without asking what it verified, which is exactly how the
    class propagates; ``pipeline.py``'s own guards are M1-316's row to fix, not this
    branch's to edit.

    The two replay switches must be **off**. A live run under a replay configuration is a
    contradiction rather than a preference: ``replay_saved_research`` says "this run never
    spends", and every path below this line does. Refusing is also what keeps the two
    commands legible -- a config edit cannot silently turn ``run`` into ``run-replay``.
    """
    if not isinstance(config, AppConfig):
        raise LiveRunError("config must be an AppConfig")
    if config.retrieval.replay_saved_research:
        raise LiveRunError(
            "retrieval.replay_saved_research is enabled; that configuration says this run "
            "must not spend, so the live command refuses it (use `run-replay`)"
        )
    if config.forecast.replay_saved_model_output:
        raise LiveRunError(
            "forecast.replay_saved_model_output is enabled; that configuration says this "
            "run must not spend, so the live command refuses it (use `run-replay`)"
        )
    if config.run_limits.max_parallel_questions != 1:
        # Refused rather than ignored. This loop is sequential, and a configuration asking
        # for parallelism that silently does not happen is a claim the operator would have
        # no way to check. Concurrency is not this item's, and the ledger's write path has
        # never been exercised under it.
        raise LiveRunError(
            "run_limits.max_parallel_questions must be 1; this command forecasts questions "
            "sequentially and will not pretend otherwise"
        )


def _effective_limit(config: AppConfig, limit: int | None) -> int:
    """How many questions this batch may attempt.

    ``run_limits.max_questions`` is the ceiling and ``--limit`` may only lower it. It is the
    first consumer that config field has ever had -- it, ``max_cost_usd`` and
    ``max_parallel_questions`` have been committed since M0 with no reader anywhere in
    ``src/`` -- and a paid batch loop is where it belongs: the committed default is 1, so an
    operator who has not thought about it gets one question, not the whole snapshot.
    """
    ceiling = config.run_limits.max_questions
    if limit is None:
        return ceiling
    if type(limit) is not int or limit < 1:
        raise LiveRunError("limit must be a positive integer")
    if limit > ceiling:
        raise LiveRunError(
            "limit exceeds run_limits.max_questions; raise the configured ceiling "
            "deliberately rather than passing a larger number on the command line"
        )
    return limit


def _select_questions(
    snapshot: Path, *, question_id: int | None
) -> tuple[tuple[CanonicalQuestion, ...], str]:
    """The questions this batch will attempt, with the snapshot's tournament id.

    Reads the snapshot with ``load_snapshot``, never ``metaculus.fetch``'s wrapper: that one
    is ``load_snapshot`` plus a log line but sits beside the live fetcher and imports
    ``metaculus.client``. T-903 recorded that as this project's most expensive defect class
    -- an assertion that cannot fail for the thing it names -- after a deferred,
    function-local import of it passed two of three guards.
    """
    if not isinstance(snapshot, Path):
        raise LiveRunError("snapshot must be a Path")
    if question_id is not None and type(question_id) is not int:
        raise LiveRunError("question_id must be an int")
    try:
        meta, loaded = load_snapshot(snapshot)
    except SnapshotError as exc:
        raise LiveRunError(str(exc)) from None
    _LOGGER.info(
        "loaded %d questions from snapshot %s (tournament %r, fetched %s)",
        len(loaded),
        snapshot,
        meta.tournament_id,
        meta.fetched_at_utc.isoformat(),
    )
    try:
        result = normalize_questions(loaded)
    except NormalizationError as exc:
        raise LiveRunError(str(exc)) from None
    for event in result.deferrals:
        _LOGGER.info("snapshot question deferred: %s", event.reason)

    tournament_id = str(meta.tournament_id)
    if not tournament_id.strip():
        raise LiveRunError("the snapshot records a blank tournament id")

    if question_id is not None:
        for question in result.questions:
            if question.question_id == question_id:
                return (question,), tournament_id
        # No id in the message: a question id is row content (M1-202's precedent).
        raise LiveRunError(
            "the snapshot holds no supported question with that id (offending value withheld)"
        )
    if not result.questions:
        raise LiveRunError("the snapshot holds no supported question to forecast")
    # Every supported question, unsliced. The caller applies the limit, so it can tell a
    # batch that ran out of questions from one a cap stopped -- two different stop reasons
    # that a pre-sliced tuple makes indistinguishable.
    return tuple(result.questions), tournament_id


@dataclass(frozen=True)
class _Research:
    """The research one question will be forecast from, however it was obtained.

    A local type rather than a reused :class:`RetrievalOutcome`, because that one's
    ``__post_init__`` requires every id it names to have a :class:`ProviderRun` beside it --
    it is the report of *calls this process made*, and reuse made none. Bending it to carry
    a reused packet would have meant weakening the one invariant that keeps an orchestration
    report from naming runs it did not perform. (It refused the attempt, which is what that
    invariant is for.)
    """

    packet: ResearchPacket | None
    retrieval_run_ids: tuple[str, ...]
    reused: bool
    provider_failed: bool
    cost_usd: float | None
    unpriced_calls: int


def _research(
    conn: sqlite3.Connection,
    config: AppConfig,
    *,
    question: CanonicalQuestion,
    now: datetime,
    refresh: bool,
    news_client: Any | None,
    web_client: Any | None,
) -> _Research:
    """Reuse the research already paid for, or pay for it.

    The default is reuse, and the rule it implements is ``CODEX_HANDOFF.md``'s: *"retrying a
    later phase must not repeat an earlier paid call unless explicitly requested."* A rerun
    after a model failure is the ordinary case this exists for -- without it, fixing a
    malformed reply costs the whole retrieval again.

    ``load_packet`` rather than ``replay_research`` for the reason in the module docstring:
    the latter is gated on a switch meaning "this run never spends", which this one does.
    Both read SQLite and issue zero provider calls; only one of them also asserts a mode this
    command is not in.

    ``completed_only`` is left at its default. An open run is a spend record, not evidence --
    reusing one would build a packet whose contents change when that run finishes, which is
    exactly the identity failure ``list_retrieval_run_ids`` was separated from ``load_packet``
    to prevent.
    """
    from whiskeyjack_bot.tournament_state import append, events, question_fingerprint

    fingerprint = question_fingerprint(question)
    saved = events(conn, "research_checkpoint", fingerprint)
    if not refresh and saved and saved[-1].get("retrieval_policy") == "launch-2":
        checkpoint = saved[-1]
        if 0 <= (now - datetime.fromisoformat(checkpoint["at"])).total_seconds() <= 1800:
            run_ids = tuple(checkpoint["run_ids"])
            packet = load_packet(conn, question_id=question.question_id, retrieval_run_ids=run_ids)
            if packet.documents:
                return _Research(
                    packet=packet,
                    retrieval_run_ids=run_ids,
                    reused=True,
                    provider_failed=False,
                    cost_usd=None,
                    unpriced_calls=0,
                )

    outcome = retrieve_for_question(
        conn,
        config,
        question=question,
        now=now,
        news_client=news_client,
        web_client=web_client,
    )
    from whiskeyjack_bot.tournament_state import CURRENT_BUDGET, StorageFailure

    if CURRENT_BUDGET.get() is not None and any(
        r.artifact_outcome == "failed" for r in outcome.runs
    ):
        raise StorageFailure("research artifact failed; worker stopped before forecasting")
    append(
        conn,
        "research_checkpoint",
        fingerprint,
        {
            "at": now.isoformat(),
            "run_ids": list(outcome.retrieval_run_ids),
            "retrieval_policy": "launch-2",
        },
    )
    return _Research(
        packet=outcome.packet,
        retrieval_run_ids=outcome.retrieval_run_ids,
        reused=False,
        # ANY run, not `outcome.provider_failed` (the LAST run) -- M1-349. When AskNews
        # failed and Exa then answered with nothing, the last run succeeded, so the old
        # reading called the empty result `no_evidence`: a deterministic verdict that
        # blocked the question for good over what was a provider outage. An empty answer
        # from the fallback says nothing about what the failed primary would have found.
        provider_failed=any_provider_failed(outcome.runs),
        cost_usd=outcome.cost_usd,
        unpriced_calls=outcome.unpriced_calls,
    )


def _record_pre_forecast(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    question_id: int,
    tournament_id: str,
    event_type: Literal["research_failed", "generation_failed"],
    detail_code: PreForecastFailureCode,
    retrieval_run_id: str | None,
    occurred_at: datetime,
) -> str | None:
    """Append one pipeline failure event, and report rather than raise if that fails too.

    A ledger that cannot record the failure must not also lose the rest of the batch. The
    returned note is sanitized ``LifecycleError`` text -- it names no stored value -- and it
    reaches the operator through the question's outcome instead of the ledger.
    """
    try:
        record_pre_forecast_failure(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type=event_type,
            detail_code=detail_code,
            occurred_at=occurred_at,
            retrieval_run_id=retrieval_run_id,
        )
    except LifecycleError as exc:
        _LOGGER.error(
            "could not record the %s event for question %d: %s", event_type, question_id, exc
        )
        return str(exc)
    return None


def _attempt_question(
    conn: sqlite3.Connection,
    config: AppConfig,
    *,
    question: CanonicalQuestion,
    tournament_id: str,
    prompt: LoadedPrompt,
    now: datetime,
    refresh: bool,
    news_client: Any | None,
    web_client: Any | None,
    forecaster: Any | None,
    evidence_poor_fallback: bool = False,
    final_attempt: bool = False,
) -> QuestionOutcome:
    """One question, end to end. **Never raises** -- every failure becomes this question's outcome.

    ``evidence_poor_fallback`` and ``final_attempt`` are M1-349's, and only the tournament
    worker passes them. With the first set, a retrieval that found no document is forecast
    from an explicit empty packet -- a base-rate-only forecast, marked ``evidence_poor`` in
    the ledger -- instead of failing, when either every provider answered with nothing or a
    provider failed and ``final_attempt`` says no retry is left. Validation, the approval
    policy and the submission path are the ordinary ones: nothing here is a bypass.

    That is the criterion's "a per-question failure ... does not abort the batch", and it is
    why the exception handling here is broad at the module boundaries rather than at the call
    sites: each of ``OrchestrationError``, ``ForecastGenerationError``, ``ForecastInputError``,
    ``ForecastSchemaError``, ``ForecastRecordError``, ``StoreError`` and ``LifecycleError``
    means "this question did not finish", and none of them means "stop the run".

    **That sentence was true of the persistence boundary and false of the research one until
    round 1 said so**, and the correction is worth keeping visible because the shape recurs:
    ``StoreError`` is caught by name where it is *raised* by name (the record/validation
    block below), while the research phase reaches it through another module -- so listing it
    here read as a guarantee that the ``except`` clause did not provide. Research failures now
    arrive as this composer can handle them: ``PaidRetrievalError`` for a ledger write that
    failed after the provider was billed, its parent ``OrchestrationError`` for a refusal that
    cost nothing. A raw ``StoreError`` from that phase would now be a bug in
    ``retrieve_for_question``'s boundary rather than a hole here.

    **Three failure shapes, three different ledger consequences**, and the differences are the
    substance of this function:

    - *Research found nothing, the provider failed, or the ledger refused a write.* A
      ``research_failed`` event (M1-606). This is that event type's **first production
      writer** -- ``pipeline.py`` writes only ``generation_failed`` -- and
      ``retrieval_run_id`` is optional on it for exactly the case where the refusal happened
      before any ``research_runs`` row existed. When the failure came *after* the spend the
      run id is not optional and is cited: ``PaidRetrievalError`` carries the row
      ``open_run`` put there, and the spend it carries is added to the batch's total, so a
      question that failed after paying is not free in the accounting.
    - *The model answered and the answer was unusable, or the call could not be made.* The
      raw text is written to disk first (``persist_raw_output``: the money bought that text,
      and the artifact is the only trace of what it bought), then a ``generation_failed``
      event carrying ``generation.failure_code`` -- which is already a
      ``PreForecastFailureCode``, so nothing is re-derived here.
    - *The forecast was good and the ledger refused the row.* **Nothing is written**, and
      that is deliberate rather than an omission. ``PreForecastEventType`` has two members
      and neither is true: the generation did not fail. Widening the vocabulary is a
      ``CHECK`` rebuild of an append-only table, which is not a thing to do sideways from a
      composition item, so it is filed as its own row. What survives is the artifact on disk
      (written before the row, M1-406's ordering) and ``status="not_recorded"`` with the
      sanitized reason on the outcome. T-903 settled the principle: recording a failure that
      did not happen puts a false claim in the ledger.
    """
    attempt_id = mint_record_id()
    question_id = question.question_id

    # M1-364: a question no reply could be forecast for is refused here, before anything is
    # bought. `generate_forecast` refuses the same question at its own preflight -- it still
    # does, as the spending site -- but that ran only after `_research` had paid, and the
    # handler below records every such raise as `internal_error`, a transient code, so the
    # worker paid again on each counted attempt (q46095, 2026-10-05: three attempts, three
    # AskNews and Exa purchases, three pages). Recorded as `research_failed` with no run,
    # the documented shape for a failure that precedes any `research_runs` row, and under a
    # deterministic code, so `tournament.py` blocks it and later polls decline it for free.
    try:
        refusal = question_refusal(config, question)
    except ForecastGenerationError:
        # A caller mistake, which `generate_forecast` would refuse identically further down;
        # left to it so this function's never-raises contract is not this check's to keep.
        refusal = None
    if refusal is not None:
        _LOGGER.error("question %d refused before research: %s", question_id, refusal.message)
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="research_failed",
            detail_code=refusal.detail_code,
            retrieval_run_id=None,
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="research_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=(),
            document_count=0,
            research_reused=False,
            detail_code=refusal.detail_code,
            problems=(refusal.message,),
            note=note,
        )

    try:
        research = _research(
            conn,
            config,
            question=question,
            now=now,
            refresh=refresh,
            news_client=news_client,
            web_client=web_client,
        )
    except PaidRetrievalError as exc:
        from whiskeyjack_bot.tournament_state import CURRENT_BUDGET, StorageFailure

        if CURRENT_BUDGET.get() is not None:
            raise StorageFailure(
                "research storage failed after a paid call; worker stopped"
            ) from None
        # The ledger refused a write *after* the provider was billed. Caught before its
        # parent class because the two cases differ in everything the ledger and the budget
        # care about: this one names the run row that says money was spent on this question,
        # and carries the spend forward so `run_live`'s accumulated figure is not understated
        # by a question that failed after paying. Round 1 found this shape escaping the batch
        # entirely, which lost the event *and* the remaining questions.
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="research_failed",
            detail_code="internal_error",
            retrieval_run_id=exc.retrieval_run_ids[0],
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="research_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=exc.retrieval_run_ids,
            document_count=0,
            research_reused=False,
            detail_code="internal_error",
            problems=(str(exc),),
            cost_usd=exc.cost_usd,
            unpriced_calls=exc.unpriced_calls,
            note=note,
        )
    except OrchestrationError as exc:
        # Refused before any provider call, so nothing was spent -- but the research phase
        # still did not happen for this question, which is what `research_failed` means.
        # `retrieval_run_id=None` is the documented shape for a failure that precedes any
        # `research_runs` row.
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="research_failed",
            detail_code="internal_error",
            retrieval_run_id=None,
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="research_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=(),
            document_count=0,
            research_reused=False,
            detail_code="internal_error",
            problems=(str(exc),),
            note=note,
        )

    # M1-349: whether this attempt forecasts from an explicit EMPTY packet instead of failing.
    # Opt-in (`tournament.py` is the only caller that asks), and only for the two cases the
    # owner decided: every provider answered and none found anything, or a provider failed
    # and this is the question's last transient attempt. Every other attempt keeps the
    # old shapes: a provider failure is still `provider_error` (retried), and nothing here
    # touches a packet that has documents.
    evidence_poor: EvidencePoorReason | None = None
    if research.packet is None and research.retrieval_run_ids:
        evidence_poor = evidence_poor_reason(
            provider_failed=research.provider_failed,
            evidence_poor_fallback=evidence_poor_fallback,
            final_attempt=final_attempt,
        )
    if evidence_poor is not None:
        try:
            # The same runs, read back through the same loader: an empty packet built from
            # the runs this attempt recorded, so its hash is reproducible from the
            # `research_checkpoint` `_research` just appended. That is what the approval
            # policy's `require_research_artifacts` re-derives before it will post.
            empty = load_packet(
                conn, question_id=question_id, retrieval_run_ids=research.retrieval_run_ids
            )
        except StoreError as exc:
            _LOGGER.error("could not read back the empty packet for question %d", question_id)
            note = _record_pre_forecast(
                conn,
                attempt_id=attempt_id,
                question_id=question_id,
                tournament_id=tournament_id,
                event_type="research_failed",
                detail_code="internal_error",
                retrieval_run_id=research.retrieval_run_ids[0],
                occurred_at=now,
            )
            return QuestionOutcome(
                question_id=question_id,
                status="research_failed",
                attempt_id=attempt_id,
                retrieval_run_ids=research.retrieval_run_ids,
                document_count=0,
                research_reused=research.reused,
                detail_code="internal_error",
                problems=(str(exc),),
                cost_usd=research.cost_usd,
                unpriced_calls=research.unpriced_calls,
                note=note,
            )
        if empty.documents:  # pragma: no cover - packet is None exactly when no document
            raise LiveRunError("an evidence-poor packet must carry no documents")
        research = replace(research, packet=empty)

    if research.packet is None:
        detail: PreForecastFailureCode = (
            "provider_error" if research.provider_failed else "no_evidence"
        )
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="research_failed",
            detail_code=detail,
            retrieval_run_id=research.retrieval_run_ids[0] if research.retrieval_run_ids else None,
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="research_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=research.retrieval_run_ids,
            document_count=0,
            research_reused=research.reused,
            detail_code=detail,
            cost_usd=research.cost_usd,
            unpriced_calls=research.unpriced_calls,
            note=note,
        )

    from whiskeyjack_bot.tournament_state import CURRENT_BUDGET, TournamentError, append
    from whiskeyjack_bot.research.quality import (
        missing_source_domains,
        quality_problem,
        usable_packet,
    )

    # Named resolution authorities this packet has no usable document from. Empty unless
    # the gate below runs, which is deliberate: it is derived from the UNFILTERED packet
    # and there is no unfiltered packet outside the tournament path.
    absent_sources: tuple[str, ...] = ()

    if CURRENT_BUDGET.get() is not None:
        from datetime import timedelta
        from whiskeyjack_bot.tournament_state import utcnow

        if question.close_time is None or question.close_time <= utcnow() + timedelta(minutes=5):
            raise TournamentError("less than five minutes remain; no new forecast purchased")
        # Judged on the UNFILTERED packet, then filtered for the model. The order matters:
        # `quality_problem` applies `usable` itself, so handing it an already-filtered
        # packet left it unable to tell "we retrieved nothing" from "everything we
        # retrieved had aged out" -- its `stale_evidence` branch could never be reached,
        # because the documents that would prove staleness had been dropped a line earlier.
        # The refusal decision is unchanged either way; only its recorded reason improves.
        problem = quality_problem(
            research.packet, question, now, config.retrieval.freshness_days_default
        )
        # Judged on the same unfiltered packet and for the same reason, but it is not a
        # refusal (M1-327). Carried down to the write below rather than acted on here:
        # the row it is recorded against does not exist yet.
        absent_sources = missing_source_domains(
            research.packet, question, now, config.retrieval.freshness_days_default
        )
        research = replace(
            research,
            packet=usable_packet(
                research.packet, question, now, config.retrieval.freshness_days_default
            ),
        )
        assert research.packet is not None
        if problem and evidence_poor is not None and problem.code == "no_evidence":
            # M1-349: an empty packet is `no_evidence` by definition, and forecasting from
            # one anyway is the whole point of evidence-poor mode -- so that one verdict,
            # and only for an attempt already judged evidence-poor above, stands down.
            # Any other code still refuses, and a packet with documents never gets here.
            problem = None
        if problem:
            # Recorded, not raised past the recorder. Until M1-326 this was
            # `raise TournamentError(problem)`, which propagated straight past
            # `_record_pre_forecast` -- so the verdict left no pipeline_failure_events row
            # at all, and the caller could not tell a deterministic refusal from a
            # transient provider error. Question 45452 refused 17 times and left exactly
            # one such row, and that one was AskNews returning nothing, not this gate.
            # `tournament.py` still turns this outcome into a TournamentError, so the
            # question fails exactly as before -- it is now merely legible, and cheap to
            # decline a second time.
            note = _record_pre_forecast(
                conn,
                attempt_id=attempt_id,
                question_id=question_id,
                tournament_id=tournament_id,
                event_type="research_failed",
                detail_code=problem.code,
                retrieval_run_id=research.retrieval_run_ids[0]
                if research.retrieval_run_ids
                else None,
                occurred_at=now,
            )
            return QuestionOutcome(
                question_id=question_id,
                status="research_failed",
                attempt_id=attempt_id,
                retrieval_run_ids=research.retrieval_run_ids,
                document_count=len(research.packet.documents),
                research_reused=research.reused,
                detail_code=problem.code,
                problems=(problem.message,),
                note=note,
            )

    if research.packet is None:
        raise TournamentError("filtered research packet is missing")
    run_ids = research.retrieval_run_ids
    try:
        generation: ForecastGeneration = generate_forecast(
            config=config,
            question=question,
            packet=research.packet,
            prompt=prompt,
            tournament_id=tournament_id,
            now=now,
            client=forecaster,
        )
    except (
        ForecastGenerationError,
        ForecastInputError,
        ForecastSchemaError,
        MissingCredentialError,
    ) as exc:
        # The reason, or it is lost (M1-323). `problems` rides on the returned
        # `QuestionOutcome` and is written to neither the ledger nor the log, and every
        # member of this except tuple collapses to the same `internal_error` detail code --
        # so without this line a refused generation leaves no account of *why* anywhere
        # durable. M1-205's discrete defect failed 8 consecutive live cycles, each one
        # billed, and every recorded trace of all 8 was the string "internal_error".
        # The type name and the message are module-owned and value-free by contract.
        _LOGGER.error(
            "generation refused for question %d: %s: %s", question_id, type(exc).__name__, exc
        )
        # Every one of these is raised *before* the spend, by contract. The forecast still
        # did not happen, so it is a recorded generation failure -- with no artifact, because
        # there is no reply to keep.
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="generation_failed",
            detail_code="internal_error",
            retrieval_run_id=run_ids[0],
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="generation_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=run_ids,
            document_count=len(research.packet.documents),
            research_reused=research.reused,
            detail_code="internal_error",
            problems=(str(exc),),
            cost_usd=research.cost_usd,
            unpriced_calls=research.unpriced_calls,
            note=note,
        )

    knowns = [value for value in (research.cost_usd, generation.cost_usd) if value is not None]
    cost = sum(knowns) if knowns else None
    unpriced = research.unpriced_calls + (
        generation.invocations if generation.cost_usd is None else 0
    )
    documents = len(research.packet.documents)

    if generation.forecast is None:
        # `ForecastGeneration` contracts that `forecast is None` exactly when `failure_code`
        # is set, but an `assert` would be stripped under `-O` and a crash is a worse answer
        # than a true-but-vague one. `internal_error` is what an unclassified failure is.
        failure_code: PreForecastFailureCode = generation.failure_code or "internal_error"
        # Same argument as the handler above (M1-323): `problems` is the only account of
        # why the reply was rejected and it reaches nothing durable. Its members are
        # schema-authored, value-free strings (`_parse` / `_repair_turn`).
        _LOGGER.error(
            "generation produced no forecast for question %d: code=%s invocations=%d problems=%s",
            question_id,
            failure_code,
            generation.invocations,
            list(generation.failure_problems),
        )
        artifact_outcome: ArtifactOutcome = "retention_disabled"
        artifact_path: str | None = None
        try:
            kept = persist_raw_output(
                config,
                attempt_id=attempt_id,
                question_id=question_id,
                generation=generation,
                written_at=now,
            )
            artifact_outcome = kept.artifact_outcome
            artifact_path = kept.raw_output_path
        except ForecastRecordError as exc:
            _LOGGER.error("could not file the failed reply for question %d: %s", question_id, exc)
        note = _record_pre_forecast(
            conn,
            attempt_id=attempt_id,
            question_id=question_id,
            tournament_id=tournament_id,
            event_type="generation_failed",
            detail_code=failure_code,
            retrieval_run_id=run_ids[0],
            occurred_at=now,
        )
        return QuestionOutcome(
            question_id=question_id,
            status="generation_failed",
            attempt_id=attempt_id,
            retrieval_run_ids=run_ids,
            document_count=documents,
            research_reused=research.reused,
            raw_output_path=artifact_path,
            artifact_outcome=artifact_outcome,
            detail_code=failure_code,
            problems=generation.failure_problems,
            cost_usd=cost,
            unpriced_calls=unpriced,
            note=note,
        )

    try:
        draft = build_forecast_record_draft(
            question=question,
            generation=generation,
            tournament_id=tournament_id,
            attempt_id=attempt_id,
            # The packet's first run, oldest first. The column is a single FK while a packet
            # may carry many runs; what pins the *whole* packet is `research_packet_sha256`,
            # a record field and therefore inside `forecast_sha256`. Widening a merged schema
            # is not this item's, and T-903 already filed the tension.
            retrieval_run_id=run_ids[0],
            research_packet_sha256=packet_sha256(research.packet),
            generated_at=now,
        )
        # The research sufficiency gate (M1-504): a packet with no documents, or with every
        # document stale, either fails the run or only flags it, per
        # `forecast.fail_on_stale_research`/`flag_on_stale_research`. Read before the
        # transaction opens -- it needs nothing the transaction produces.
        verdict = assess_sufficiency(
            research.packet, freshness_cutoff(now, config.retrieval.freshness_days_default)
        )
        gate_detail_code: PreForecastFailureCode | None = None
        if verdict == "no_evidence" and evidence_poor is not None:
            # M1-349: never silent. The empty packet is flagged here exactly as
            # `flag_on_stale_research` would, and the `evidence_poor` evidence_gap row
            # written below is the durable half of the flag. Only `no_evidence` and only
            # for an evidence-poor attempt: a stale packet has documents, so it can
            # never be one, and it still fails through the branch below.
            _LOGGER.warning(
                "question %d forecast from an empty packet (evidence-poor: %s)",
                question_id,
                evidence_poor,
            )
        elif verdict == "no_evidence" or verdict == "stale_evidence":
            if config.forecast.fail_on_stale_research:
                gate_detail_code = verdict
            elif config.forecast.flag_on_stale_research:
                _LOGGER.warning(
                    "question %d flagged by the research sufficiency gate: %s",
                    question_id,
                    verdict,
                )
            # else: unreachable under a validated config. `ForecastConfig
            # ._research_gate_is_never_silent` refuses `fail_on_stale_research` and
            # `flag_on_stale_research` both false, so this branch has nowhere to fall
            # through to -- a stale or empty packet is always either failed or flagged.

        # One unit: the row, its artifact and its validation (or validation-failed) event,
        # or none of them. T-903's round-1 finding 1, and `lifecycle.transaction` nests as a
        # SAVEPOINT so this caller can have exactly that. **What is deliberately absent is
        # `run_replay`'s refusal of a non-"written" artifact.** For a paid attempt the cost
        # and the invocation count are facts whether or not the evidence survived, so the
        # row is written regardless -- M1-312's rule, and
        # `pipeline._require_retained_output`'s own docstring names this caller as the one
        # that needs it. A gate failure is the same shape: the draft and its
        # `validation_failed` event are not rolled back, because a forecast built on
        # missing or stale-only evidence is still a real, billed attempt.
        with transaction(conn):
            persisted = persist_generation(
                conn, config, draft=draft, generation=generation, written_at=now
            )
            record = persisted.record
            if record is None:  # pragma: no cover - persist_generation raises instead
                raise ForecastRecordError("the forecast version was not appended")
            if gate_detail_code is not None:
                record_failure(
                    conn,
                    record_id=record.record_id,
                    event_type="validation_failed",
                    detail_code=gate_detail_code,
                    occurred_at=now,
                )
            else:
                record_validation(conn, record_id=record.record_id, occurred_at=now)
            if absent_sources:
                # M1-327: the evidence gap, scoped to the RECORD, which is the convention
                # `forecast_intent` and `witness` already use -- so the ledger says "this
                # forecast was made without direct resolution-source evidence" rather than
                # leaving the claim beside the record for a reader to join up. Inside this
                # transaction on purpose: `tournament_state.append` nests as a SAVEPOINT,
                # so the row, its validation event and this land as one unit or not at all.
                #
                # That does cut against M1-312's rule that a paid attempt's row is written
                # regardless -- a journal failure here rolls the forecast record back with
                # it. Taken deliberately, and the stricter reading: outside the transaction,
                # a crash between the commit and this append leaves a record whose silence
                # *asserts* it had resolution-source evidence. An understated attribution
                # claim is worse than a lost one, and a `StorageFailure` on the tournament
                # journal already stops the worker everywhere else in this pipeline.
                #
                # The hostnames are carried. They come out of the question's own
                # `resolution_criteria`, which `forecast_records.question` already stores
                # verbatim, so this is ledger *storage* and not a diagnostic message --
                # the error-hygiene rule binds the message path, and `QuestionOutcome
                # .evidence_gaps` below stays a bare code for exactly that reason.
                append(
                    conn,
                    "evidence_gap",
                    record.record_id,
                    {
                        "at": now.isoformat(),
                        "code": "named_source_absent",
                        "question_id": question_id,
                        "tournament_id": tournament_id,
                        "forecast_sha256": record_sha256(record),
                        "domains": list(absent_sources),
                    },
                )
            if evidence_poor is not None:
                # M1-349: the evidence-poor marker, in the same transaction and on the same
                # record scope as `named_source_absent` above and for the same reason -- a
                # record committed without it would silently claim it had evidence. Bound
                # to `forecast_sha256`: `tournament.comment_text` refuses to describe a
                # record whose hash no longer matches the marker, so a content change
                # invalidates it the way it invalidates an approval.
                append(
                    conn,
                    "evidence_gap",
                    record.record_id,
                    {
                        "at": now.isoformat(),
                        "code": "evidence_poor",
                        "reason": evidence_poor,
                        "question_id": question_id,
                        "tournament_id": tournament_id,
                        "forecast_sha256": record_sha256(record),
                    },
                )
    except (ForecastRecordError, StoreError, LifecycleError) as exc:
        _LOGGER.error("could not record the forecast for question %d: %s", question_id, exc)
        return QuestionOutcome(
            question_id=question_id,
            status="not_recorded",
            attempt_id=attempt_id,
            retrieval_run_ids=run_ids,
            document_count=documents,
            research_reused=research.reused,
            cost_usd=cost,
            unpriced_calls=unpriced,
            note=str(exc),
        )

    evidence_gaps: tuple[str, ...] = (("named_source_absent",) if absent_sources else ()) + (
        ("evidence_poor",) if evidence_poor is not None else ()
    )
    if gate_detail_code is not None:
        return QuestionOutcome(
            question_id=question_id,
            status="validation_failed",
            attempt_id=record.attempt_id,
            retrieval_run_ids=run_ids,
            document_count=documents,
            research_reused=research.reused,
            record_id=record.record_id,
            forecast_version=record.forecast_version,
            forecast_sha256=record_sha256(record),
            research_packet_sha256=record.research_packet_sha256,
            raw_output_path=persisted.raw_output_path,
            artifact_outcome=persisted.artifact_outcome,
            detail_code=gate_detail_code,
            cost_usd=cost,
            unpriced_calls=unpriced,
            evidence_gaps=evidence_gaps,
        )

    return QuestionOutcome(
        question_id=question_id,
        status="recorded",
        attempt_id=record.attempt_id,
        retrieval_run_ids=run_ids,
        document_count=documents,
        research_reused=research.reused,
        record_id=record.record_id,
        forecast_version=record.forecast_version,
        forecast_sha256=record_sha256(record),
        research_packet_sha256=record.research_packet_sha256,
        raw_output_path=persisted.raw_output_path,
        artifact_outcome=persisted.artifact_outcome,
        cost_usd=cost,
        unpriced_calls=unpriced,
        evidence_gaps=evidence_gaps,
    )


def _build_clients(
    config: AppConfig,
    *,
    news_client: Any | None,
    web_client: Any | None,
    forecaster: Any | None,
) -> tuple[Any, Any | None, Any | None]:
    """Construct every client once, before the loop. **This is the credential check.**

    Building a client is the only thing that reads a credential, so doing it here means a
    missing ``OPENROUTER_API_KEY`` or ``ASKNEWS_API_KEY`` fails before question one rather
    than during question three, with two questions' worth of retrieval already paid for.
    ``verify-env`` checks the same variables and is not a substitute: it runs at a different
    time, and a variable can be unset between the two.

    **The Exa key is the deliberate exception.** The fallback is optional -- an operator may
    reasonably have no Exa account -- so its absence marks the fallback unavailable and does
    not refuse the run. Probing it once here rather than per question keeps the log honest:
    one line saying the fallback cannot run, instead of one per question saying it again.
    """
    try:
        forecaster_client = (
            forecaster if forecaster is not None else build_forecaster_client(config)
        )
    except (MissingCredentialError, ForecastGenerationError) as exc:
        raise LiveRunError(str(exc)) from None
    try:
        primary = news_client if news_client is not None else build_asknews_client(config)
    except (MissingCredentialError, AskNewsRetrievalError) as exc:
        raise LiveRunError(str(exc)) from None

    fallback: Any | None = web_client
    if fallback is None:
        try:
            fallback = build_exa_client(config)
        except (MissingCredentialError, ExaFallbackError) as exc:
            _LOGGER.info(
                "the fallback provider is unavailable for this run; a question whose "
                "primary provider fails will be recorded as a research failure: %s",
                exc,
            )
            fallback = None
    return forecaster_client, primary, fallback


def run_live(
    conn: sqlite3.Connection,
    config: AppConfig,
    *,
    snapshot: Path,
    now: datetime,
    question_id: int | None = None,
    limit: int | None = None,
    refresh_research: bool = False,
    news_client: Any | None = None,
    web_client: Any | None = None,
    forecaster: Any | None = None,
) -> BatchRun:
    """Forecast one or more saved questions live, writing one validated record per question.

    **This function spends money.** Its replay-only sibling is
    :func:`whiskeyjack_bot.pipeline.run_replay`, reached by a different command.

    ``now`` is caller-supplied and is used for the **whole batch** rather than re-read per
    question: one invocation is one run, and its rows share its instant. That keeps the batch
    reproducible under test and keeps every ``started_at_utc`` in it comparable. The cost is
    that a long batch stamps its last question with the time the first one started, which is
    immaterial against a freshness window measured in days and is stated rather than hidden.

    **Both configured caps are enforced, and neither claims more than it can.**
    ``run_limits.max_questions`` bounds how many questions are attempted and ``--limit`` may
    only lower it. ``run_limits.max_cost_usd`` is checked against accumulated **known** cost
    before each question after the first -- a cap cannot be checked before the first spend,
    since nothing is known until something is bought.

    That word *known* is load-bearing and is the one place this function is weaker than it
    might look, so it is stated plainly: ``cost_usd is None`` means **unknown, never free**
    (M1-303 round 3), and unknown cost is counted in ``unpriced_calls`` rather than added as
    zero. It is not, however, treated as a reason to stop, and the reason is structural
    rather than a preference: the AskNews adapter records ``cost_usd: None`` on **every** run
    by design ("AskNews reports usage in credits, not currency, and no credit->USD rate is
    configured"), and ``forecast/generate.py`` publishes ``None`` for any model LiteLLM
    cannot price. A rule that stopped on unknown cost would therefore stop every batch after
    its first question and make ``--limit`` unusable. So the cap bounds the spend it can see,
    the rest is counted and reported, and this docstring is the claim: **``max_cost_usd``
    bounds known spend and cannot bound unknown spend.**

    Raises :class:`LiveRunError` for a refusal, always before the first billable call. Once
    the loop starts, nothing raises: each question's failure is its own outcome.
    """
    _require_live_configuration(config)
    if not isinstance(conn, sqlite3.Connection):
        raise LiveRunError("conn must be a sqlite3.Connection")
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise LiveRunError("now must be a timezone-aware datetime")
    if type(refresh_research) is not bool:
        raise LiveRunError("refresh_research must be a bool")
    if question_id is not None and limit is not None:
        raise LiveRunError(
            "pass either --question-id or --limit, not both: one names a question and the "
            "other bounds how many are taken from the snapshot in order"
        )

    ceiling = _effective_limit(config, limit)
    available, tournament_id = _select_questions(snapshot, question_id=question_id)
    selected = available[:ceiling]
    try:
        prompt = load_prompt(
            config.forecast.prompt_path,
            config.forecast.prompt_version,
            min_probability=config.forecast.min_probability,
            max_probability=config.forecast.max_probability,
        )
    except PromptError as exc:
        raise LiveRunError(str(exc)) from None
    forecaster_client, primary, fallback = _build_clients(
        config, news_client=news_client, web_client=web_client, forecaster=forecaster
    )

    budget = config.run_limits.max_cost_usd
    outcomes: list[QuestionOutcome] = []
    known_cost = 0.0
    unpriced = 0
    stop: StopReason = "question_limit" if len(selected) < len(available) else "completed"

    _LOGGER.info(
        "live run starting: %d question(s) of %d supported in the snapshot, budget %.2f USD",
        len(selected),
        len(available),
        budget,
    )
    for index, question in enumerate(selected):
        if index and known_cost >= budget:
            _LOGGER.warning(
                "stopping before question %d: %.4f USD of known spend has reached "
                "run_limits.max_cost_usd (%.2f)",
                question.question_id,
                known_cost,
                budget,
            )
            stop = "cost_limit"
            break
        outcome = _attempt_question(
            conn,
            config,
            question=question,
            tournament_id=tournament_id,
            prompt=prompt,
            now=now,
            refresh=refresh_research,
            news_client=primary,
            web_client=fallback,
            forecaster=forecaster_client,
        )
        outcomes.append(outcome)
        # M1-369 (review round 2, finding 2): label what this attempt's research stored, after
        # the attempt and outside any wall-clock phase. Never raises. ``run_once`` calls the
        # same helper after its own attempts; ``_attempt_question`` itself runs inside the
        # tournament's phase, so the call cannot live there.
        from whiskeyjack_bot.research.document_labels import label_checkpointed_runs

        label_checkpointed_runs(conn, question, now, artifact_root=config.storage.artifact_root)
        if outcome.cost_usd is not None:
            known_cost += outcome.cost_usd
        unpriced += outcome.unpriced_calls

    return BatchRun(
        outcomes=tuple(outcomes),
        stop_reason=stop,
        known_cost_usd=known_cost,
        unpriced_calls=unpriced,
    )
