"""Launch release contracts: real SDK parsing, durable retries, and policy isolation."""

from __future__ import annotations

import copy
import json
import logging
import math
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import requests
from forecasting_tools.data_models.data_organizer import DataOrganizer
from asknews_sdk.dto.news import SearchResponse

from whiskeyjack_bot.config import validate_config_data
from whiskeyjack_bot.forecast.priced import (
    MAX_OUTPUT_TOKENS,
    PRICED_MODELS,
    reservation_estimate_usd,
)
from whiskeyjack_bot.ledger import connect, initialize_ledger
from whiskeyjack_bot.questions.normalize import normalize_questions
from whiskeyjack_bot import tournament as whiskeyjack_tournament
from whiskeyjack_bot import tournament_state
from whiskeyjack_bot.tournament import MAX_TRANSIENT_ATTEMPTS, run_once
from whiskeyjack_bot.tournament import status
from whiskeyjack_bot.tournament_state import (
    Budget,
    StorageFailure,
    TournamentError,
    append,
    events,
    check_storage,
    disable,
    enable,
    question_fingerprint,
    require_activation,
    spending,
    utcnow,
)
from tests.unit.test_pipeline_live import config as base_config, _article, reply_for

ROOT = Path(__file__).resolve().parents[2]


class Platform:
    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        self.posts = 0
        self.comment_posts = 0
        self.comments: list[dict[str, Any]] = []
        self.hide_forecast = False
        self.lose_forecast_response = False
        self.lose_comment_response = False
        self.hide_comments = False
        self.account = 42
        self.empty = False
        self.before_post_fetch: Any = None
        # M1-374. `comment_error` raises *before* the comment exists, which is the live
        # 2026-11-30 case: the POST failed and nothing was created. `comment_response`
        # replaces the response without creating a comment. `list_calls` counts reads.
        self.comment_error: BaseException | None = None
        self.comment_response: Any = None
        self.list_calls = 0
        self.list_error = False
        self.list_override: Any = None

    def get_current_user_id(self) -> int:
        return self.account

    def get_current_user_id_exact(self) -> int:
        return self.account

    def get_all_open_questions_from_tournament(self, project: int, **kwargs: Any) -> list[Any]:
        assert project == 32977
        return (
            []
            if self.empty
            else [DataOrganizer.get_question_from_post_json(copy.deepcopy(self.raw))]
        )

    def get_question_by_post_id(self, post_id: int) -> Any:
        raw = copy.deepcopy(self.raw)
        if self.before_post_fetch:
            self.before_post_fetch(raw)
        if self.posts and not self.hide_forecast:
            raw["question"]["my_forecasts"] = {
                "history": [{"start_time": utcnow().timestamp(), "forecast_values": [0.65, 0.35]}]
            }
        return DataOrganizer.get_question_from_post_json(raw)

    def post_binary_question_prediction(self, question_id: int, prediction: float) -> None:
        assert question_id == self.raw["question"]["id"]
        assert prediction == 0.35
        self.posts += 1
        if self.lose_forecast_response:
            raise TimeoutError

    def create_private_comment(self, post_id: int, text: str) -> object:
        self.comment_posts += 1
        if self.comment_error is not None:
            raise self.comment_error
        if self.comment_response is not None:
            return self.comment_response
        comment = {
            "id": 1,
            "on_post": post_id,
            "text": text,
            "author": {"id": self.account},
            "is_private": True,
        }
        self.comments.append(comment)
        if self.lose_comment_response:
            raise TimeoutError
        return comment

    def list_my_comments(
        self, post_id: int, account_id: int, *, require_complete: bool = False
    ) -> list[dict[str, Any]]:
        self.list_calls += 1
        if self.list_error:
            raise requests.ConnectionError("comment listing unavailable")
        if self.list_override is not None:
            return self.list_override  # type: ignore[no-any-return]
        return [] if self.hide_comments else self.comments


class News:
    def __init__(self, raw: dict[str, Any]):
        self.news = self
        self.raw = raw
        self.calls = 0
        self.future = False
        self.stale = False

    def search_news(self, **kwargs: Any) -> SearchResponse:
        self.calls += 1
        docs = [_article("https://example.org/first"), _article("https://example.org/second")]
        now = utcnow() - timedelta(seconds=2)
        if self.future:
            now += timedelta(days=2)
        if self.stale:
            now -= timedelta(days=365)
        for doc in docs:
            doc.pub_date = now
            doc.crawl_date = now
            doc.eng_title = self.raw["question"]["title"]
            doc.title = doc.eng_title
            doc.summary = "The example agency July data release is scheduled for publication."
        return SearchResponse.model_construct(as_dicts=docs)


class Model:
    model = "openrouter/openai/gpt-5.6-sol"

    def __init__(self, raw: dict[str, Any]):
        self.raw = raw
        self.calls = 0
        self.wrong_time = False
        self.requests: list[dict[str, Any]] = []

    async def invoke(self, prompt: Any, system_prompt: str | None = None) -> str:
        self.calls += 1
        request = json.loads(prompt[1]["content"])
        q = normalize_questions([DataOrganizer.get_question_from_post_json(self.raw)]).questions[0]
        reply = json.loads(reply_for(q))
        reply["as_of_utc"] = "2000-01-01T00:00:00Z" if self.wrong_time else request["as_of_utc"]
        self.requests.append(request)
        if not request["research_documents"]:
            # What a well-behaved model does with an empty packet (M1-349): it cannot cite
            # a document it was never shown, so every citation list is empty.
            reply["base_rate"]["source_ids"] = []
            for field in ("evidence_adjustments", "load_bearing_facts"):
                for entry in reply.get(field) or []:
                    entry["source_ids"] = []
        return json.dumps(reply)


@pytest.fixture
def case(tmp_path: Path) -> Any:
    config = base_config.__wrapped__(tmp_path)
    data = config.model_dump(mode="json")
    prompt = tmp_path / "forecaster.md"
    prompt.write_bytes(config.forecast.prompt_path.read_bytes())
    data["forecast"]["prompt_path"] = str(prompt)
    data["metaculus"]["tournament"].update(id=32977, use_sdk_current_id=False)
    data["model"].update(
        name=Model.model, max_output_tokens=6000, timeout_seconds=120, temperature=None
    )
    data["submission"].update(
        enabled=True, dry_run=False, no_submit=False, post_private_reasoning_comment=True
    )
    data["retrieval"]["primary"]["retries"] = 0
    data["retrieval"]["fallback"]["retries"] = 0
    config = validate_config_data(data)
    initialize_ledger(config.storage.sqlite_path)
    conn = connect(config.storage.sqlite_path)
    raw = json.loads((ROOT / "tests/fixtures/api_posts/binary_post.json").read_text())
    raw["projects"]["default_project"]["id"] = 32977
    raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(hours=2)).isoformat()
    platform, news, model = Platform(raw), News(raw), Model(raw)
    enable(
        conn,
        config,
        account_id=42,
        project_id=32977,
        starts=utcnow() - timedelta(minutes=1),
        ends=utcnow() + timedelta(days=1),
    )
    yield conn, config, platform, news, model
    conn.close()


def poll(case: Any) -> dict[str, Any]:
    conn, config, platform, news, model = case
    return run_once(
        conn,
        config,
        client=platform,
        poster=platform,
        news_client=news,
        web_client=object(),
        forecaster=model,
    )


def test_one_command_confirms_forecast_and_private_comment_and_repeat_is_idle(case: Any) -> None:
    result = poll(case)
    assert result["forecast_confirmed"] == result["comment_completed"] == 1
    assert result["unresolved"] == 0
    assert result["heartbeat"]["failures"] == 0
    repeated = poll(case)
    assert repeated["comment_completed"] == 1
    # posts, comments, AskNews calls (one per retrieval since M1-352), model calls.
    assert (case[2].posts, case[2].comment_posts, case[3].calls, case[4].calls) == (1, 1, 1, 1)
    approval = case[0].execute("SELECT actor FROM approval_events").fetchone()[0]
    assert approval.startswith("policy:launch-v1:")
    # AskNews charges are estimates, never free. 0.025 for the one `latest news` call since
    # M1-352; it was 0.15 while the `news knowledge` pass (0.125) was also issued.
    assert result["reserved_cost_usd"] == 0.025


def test_empty_tournament_is_successful_idle_poll(case: Any) -> None:
    case[2].empty = True
    result = poll(case)
    assert result["heartbeat"]["complete"] and result["heartbeat"]["failures"] == 0
    assert case[3].calls == case[4].calls == 0


@pytest.mark.parametrize("field", ["future", "stale"])
def test_unusable_evidence_never_purchases_a_forecast(case: Any, field: str) -> None:
    setattr(case[3], field, True)
    assert poll(case)["heartbeat"]["failures"] == 1
    assert case[4].calls == case[2].posts == 0


@pytest.mark.parametrize(
    "field,expected_code", [("future", "stale_evidence"), ("stale", "stale_evidence")]
)
def test_deterministic_refusal_is_recorded_and_never_re_purchased(
    case: Any, field: str, expected_code: str
) -> None:
    """M1-326: the second poll declines for free.

    Asserted on ``News.calls`` -- billed provider calls -- and never on ``research_runs``
    rows, which are wrong in both directions: ``started_at_utc`` is the *pinned* ``now``
    rather than wall clock, so distinct timestamps undercount retrievals, while the row
    count overcounts billed calls because a within-window repeat is served from
    ``durable.py``'s dedup without billing. Live, question 45452 spent 33 billed AskNews
    calls re-deriving one unchanging verdict.
    """
    conn, _config, platform, news, model = case
    setattr(news, field, True)

    assert poll(case)["heartbeat"]["failures"] == 1
    first = news.calls
    assert first == 1, "one retrieval is one AskNews call since M1-352 dropped the historical pass"

    row = conn.execute("SELECT event_type, detail_code FROM pipeline_failure_events").fetchone()
    assert tuple(row) == ("research_failed", expected_code), (
        "the verdict must reach pipeline_failure_events; before M1-326 it was raised "
        "straight past the recorder and left no row at all"
    )

    second = poll(case)
    assert news.calls == first, "a deterministic verdict must never be re-purchased"
    assert model.calls == platform.posts == 0
    assert second["heartbeat"]["blocked"] == 1
    assert second["heartbeat"]["failures"] == 0, "declining is not failing"


def test_editing_the_question_re_qualifies_a_blocked_question(case: Any) -> None:
    """The block is keyed on the fingerprint, so a changed question is a new question."""
    conn, _config, _platform, news, _model = case
    news.stale = True
    poll(case)
    blocked = conn.execute(
        "SELECT COUNT(*) FROM tournament_events WHERE kind='question_blocked'"
    ).fetchone()[0]
    assert blocked == 1 and news.calls == 1

    poll(case)
    assert news.calls == 1, "unchanged question: still blocked"

    news.raw["question"]["title"] += " (revised)"
    poll(case)
    assert news.calls == 2, "an edited question must be retrieved again"


def test_transient_exhaustion_records_the_blocked_question(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round-1 finding B1: exhaustion must name the question, not just count it.

    A provider outage is transient, so the question is retried -- bounded. When the bound is
    reached the skip has to append a fingerprint-bound `question_blocked` row; before the fix
    it left only an aggregate ``heartbeat["exhausted"]``, so the exhausted question was
    unidentifiable in the ledger.

    The clock advances 31 minutes between polls because attempts are counted in
    `question_started` events, and those are appended only once the 1800s checkpoint has
    expired -- inside one window `now` is pinned and four polls consume a single attempt.
    That is the checkpoint-round semantics the cap is deliberately built on.
    """
    conn, _config, platform, news, _model = case
    real_now = utcnow()
    platform.raw["question"]["scheduled_close_time"] = (real_now + timedelta(hours=8)).isoformat()

    clock = {"now": real_now}
    monkeypatch.setattr(tournament_state, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(whiskeyjack_tournament, "utcnow", lambda: clock["now"])

    def outage(**kwargs: Any) -> SearchResponse:
        news.calls += 1
        raise RuntimeError("provider outage")

    monkeypatch.setattr(news, "search_news", outage)

    # M1-349: the last transient attempt of a provider outage now forecasts evidence-poor
    # instead of failing, so to reach exhaustion the model has to fail transiently too.
    async def model_outage(prompt: Any, system_prompt: str | None = None) -> str:
        raise RuntimeError("model outage")

    monkeypatch.setattr(_model, "invoke", model_outage)

    for _ in range(MAX_TRANSIENT_ATTEMPTS):
        assert poll(case)["heartbeat"]["failures"] == 1
        clock["now"] += timedelta(minutes=31)

    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tournament_events WHERE kind='question_blocked'"
        ).fetchone()[0]
        == 0
    ), "a transient failure must not block before the bound"

    exhausted = poll(case)
    assert exhausted["heartbeat"]["exhausted"] == 1
    rows = [
        json.loads(r[0])
        for r in conn.execute("SELECT data FROM tournament_events WHERE kind='question_blocked'")
    ]
    assert len(rows) == 1, "exhaustion must record exactly one block, at the transition"
    assert rows[0]["reason"] == "transient_attempts_exhausted"
    assert rows[0]["attempts"] == MAX_TRANSIENT_ATTEMPTS
    assert rows[0]["fingerprint"], "the block must be fingerprint-bound"

    billed = news.calls
    clock["now"] += timedelta(minutes=31)
    again = poll(case)
    assert again["heartbeat"]["blocked"] == 1 and news.calls == billed
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tournament_events WHERE kind='question_blocked'"
        ).fetchone()[0]
        == 1
    ), "the block is appended at the transition, not on every later poll"


def test_wrong_timestamp_is_repaired_at_most_once_and_never_posted(case: Any) -> None:
    case[4].wrong_time = True
    assert poll(case)["heartbeat"]["failures"] == 1
    assert case[4].calls == 2 and case[2].posts == 0


def test_lost_forecast_response_reconciles_without_another_post(case: Any) -> None:
    case[2].lose_forecast_response = True
    case[2].hide_forecast = True
    assert poll(case)["unresolved"] == 1
    assert poll(case)["unresolved"] == 1
    assert case[2].posts == 1
    case[2].hide_forecast = False
    result = poll(case)
    assert result["unresolved"] == 0 and result["comment_completed"] == 1
    assert case[2].posts == case[4].calls == 1


def test_comment_response_loss_resumes_only_comment_verification(case: Any) -> None:
    case[2].lose_comment_response = True
    case[2].hide_comments = True
    first = poll(case)
    assert first["forecast_confirmed"] == 1 and first["comment_completed"] == 0
    assert poll(case)["unresolved"] == 1
    case[2].hide_comments = False
    assert poll(case)["comment_completed"] == 1
    assert case[2].posts == case[2].comment_posts == case[4].calls == 1


@pytest.mark.parametrize("change", ["bounds", "state", "deadline", "destination"])
def test_changed_or_unreadable_question_refuses_before_post(case: Any, change: str) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        if change == "bounds":
            raw["question"]["resolution_criteria"] = "Changed resolution rule"
        elif change == "state":
            raw["question"]["status"] = "closed"
        elif change == "deadline":
            raw["question"]["scheduled_close_time"] = "2020-01-01T00:00:00Z"
        else:
            raw["projects"]["default_project"]["id"] = 33122

    case[2].before_post_fetch = mutate
    assert poll(case)["heartbeat"]["failures"] == 1
    assert case[2].posts == 0


def test_activation_disable_account_and_config_bindings(case: Any) -> None:
    conn, config, platform, _, _ = case
    with pytest.raises(TournamentError):
        require_activation(conn, config, account_id=43, project_id="32977")
    with pytest.raises(TournamentError):
        require_activation(conn, config, account_id=42, project_id="33122")
    config.forecast.prompt_version = "9.9.9"
    with pytest.raises(TournamentError):
        require_activation(conn, config, account_id=42, project_id="32977")
    disable(conn)
    with pytest.raises(TournamentError):
        poll(case)
    assert platform.posts == 0


def test_testing_profile_cannot_activate_production(case: Any) -> None:
    conn, config, _, _, _ = case
    config.metaculus.tournament.id = 33122
    with pytest.raises(TournamentError, match="testing profiles"):
        enable(
            conn,
            config,
            account_id=42,
            project_id=33122,
            starts=utcnow(),
            ends=utcnow() + timedelta(days=1),
        )


def test_unknown_budget_reservations_survive_restart_and_reactivation(case: Any) -> None:
    conn, config, _, _, _ = case
    budget = Budget(conn, config.storage.artifact_root, "42:32977", 1_000_000)
    reservation = budget.reserve("provider", 0.75, {"query": "test"})
    budget.settle(reservation, None)
    with connect(config.storage.sqlite_path) as second:
        restarted = Budget(second, config.storage.artifact_root, "42:32977", 1_000_000)
        with pytest.raises(TournamentError, match="budget exhausted"):
            restarted.reserve("provider", 0.26, {})
        assert spending(second, "42:32977") == (0, 750_000)
    budget.settle(reservation, 0.25)
    assert spending(conn, "42:32977") == (250_000, 0)


def test_restored_database_and_missing_witnesses_fail_closed(case: Any, tmp_path: Path) -> None:
    conn, config, _, _, _ = case
    backup = tmp_path / "backup.sqlite"
    copied = sqlite3.connect(backup)
    conn.backup(copied)
    copied.close()
    Budget(conn, config.storage.artifact_root, "42:32977", 1_000_000).reserve("provider", 0.1, {})
    old = connect(backup)
    with pytest.raises(StorageFailure, match="restore"):
        check_storage(old, config.storage.artifact_root)
    old.close()
    next((config.storage.artifact_root / "operations").glob("*.json")).unlink()
    with pytest.raises(StorageFailure, match="missing"):
        check_storage(conn, config.storage.artifact_root)


def _prepare_version(case: Any) -> str:
    from whiskeyjack_bot.pipeline_live import _attempt_question
    from whiskeyjack_bot.prompt import load_prompt
    from whiskeyjack_bot.approval import approve

    conn, config, platform, news, model = case
    q = normalize_questions(platform.get_all_open_questions_from_tournament(32977)).questions[0]
    outcome = _attempt_question(
        conn,
        config,
        question=q,
        tournament_id="32977",
        prompt=load_prompt(
            config.forecast.prompt_path,
            config.forecast.prompt_version,
            min_probability=config.forecast.min_probability,
            max_probability=config.forecast.max_probability,
        ),
        now=utcnow(),
        refresh=False,
        news_client=news,
        web_client=object(),
        forecaster=model,
    )
    assert outcome.record_id
    approve(
        conn,
        record_id=outcome.record_id,
        actor="policy:test",
        occurred_at=utcnow(),
        calibration=config.numeric_calibration,
    )
    return outcome.record_id


def _process_submit(
    config: Any, raw: dict[str, Any], record_id: str, counter: Any, start: Any, crash: bool = False
) -> None:
    import os
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_payload import authorized_payload
    from whiskeyjack_bot.submission_live import post_approved_forecast

    class CountedPlatform(Platform):
        def post_binary_question_prediction(self, question_id: int, prediction: float) -> None:
            with counter.get_lock():
                counter.value += 1
            super().post_binary_question_prediction(question_id, prediction)
            if crash:
                os._exit(7)  # Server accepted; receipt never reaches SQLite.

    conn = connect(config.storage.sqlite_path)
    record = read_forecast_record(conn, record_id)
    payload = authorized_payload(record, calibration=config.numeric_calibration).payload
    start.wait(10)
    try:
        post_approved_forecast(
            conn,
            config=config,
            record_id=record_id,
            payload=payload,
            poster=CountedPlatform(raw),
            occurred_at=utcnow(),
        )
    except Exception:
        pass  # The parent measures POSTs and the durable reservation, not exception text.
    finally:
        conn.close()


def test_two_processes_and_two_versions_allow_at_most_one_post(case: Any) -> None:
    import multiprocessing

    first, second = _prepare_version(case), _prepare_version(case)
    ctx = multiprocessing.get_context("fork")
    counter, start = ctx.Value("i", 0), ctx.Event()
    children = [
        ctx.Process(target=_process_submit, args=(case[1], case[2].raw, rid, counter, start))
        for rid in [first, second]
    ]
    for child in children:
        child.start()
    start.set()
    for child in children:
        child.join(20)
        if child.is_alive():
            child.kill()
            pytest.fail("submission process exceeded its bound")
    assert counter.value == 1
    assert case[0].execute("SELECT count(*) FROM submission_key_reservations").fetchone()[0] == 1


def test_process_death_after_acceptance_recovers_without_post_or_paid_work(case: Any) -> None:
    import multiprocessing

    record_id = _prepare_version(case)
    ctx = multiprocessing.get_context("fork")
    counter, start = ctx.Value("i", 0), ctx.Event()
    child = ctx.Process(
        target=_process_submit, args=(case[1], case[2].raw, record_id, counter, start, True)
    )
    child.start()
    start.set()
    child.join(20)
    assert child.exitcode == 7 and counter.value == 1
    assert case[0].execute("SELECT count(*) FROM submission_attempts").fetchone()[0] == 0
    case[2].posts = 1  # Read-only platform state survived the process.
    result = poll(case)
    assert result["forecast_confirmed"] == result["comment_completed"] == 1
    assert case[2].posts == case[2].comment_posts == case[4].calls == 1


def test_missing_model_artifact_refuses_even_manual_submission(case: Any) -> None:
    from whiskeyjack_bot.forecast.store import read_forecast_record, read_model_call
    from whiskeyjack_bot.submission_payload import authorized_payload
    from whiskeyjack_bot.submission_live import LiveSubmissionError, post_approved_forecast

    record_id = _prepare_version(case)
    conn, config, platform, _, _ = case
    call = read_model_call(conn, record_id)
    (config.storage.artifact_root / call.raw_output_path).unlink()
    record = read_forecast_record(conn, record_id)
    with pytest.raises(LiveSubmissionError):
        post_approved_forecast(
            conn,
            config=config,
            record_id=record_id,
            poster=platform,
            payload=authorized_payload(record, calibration=config.numeric_calibration).payload,
        )
    assert platform.posts == 0


def test_manual_submit_requires_activation(case: Any) -> None:
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_payload import authorized_payload
    from whiskeyjack_bot.submission_live import LiveSubmissionError, post_approved_forecast

    record_id = _prepare_version(case)
    conn, config, platform, _, _ = case
    disable(conn)
    with pytest.raises(LiveSubmissionError, match="disabled"):
        post_approved_forecast(
            conn,
            config=config,
            record_id=record_id,
            poster=platform,
            payload=authorized_payload(
                read_forecast_record(conn, record_id), calibration=config.numeric_calibration
            ).payload,
        )
    assert platform.posts == 0


def test_real_sdk_group_refetch_selects_exact_subquestion(monkeypatch: pytest.MonkeyPatch) -> None:
    import requests
    from forecasting_tools.helpers.metaculus_client import MetaculusClient
    from whiskeyjack_bot.metaculus.client import SingleAttemptPoster
    from whiskeyjack_bot.submission_live import select_subquestion

    raw = json.loads((ROOT / "tests/fixtures/api_posts/group/minibench_group.json").read_text())
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(raw).encode()
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response)
    client = MetaculusClient(
        token="synthetic", sleep_seconds_between_requests=0, sleep_jitter_seconds=0
    )
    result = SingleAttemptPoster(client).get_question_by_post_id(raw["id"])
    assert isinstance(result, list) and len(result) > 1
    target = result[-1].id_of_question
    selected = select_subquestion(result, target)
    assert selected.id_of_question == target
    assert normalize_questions([selected]).questions[0].question_id == target


def test_missing_research_artifact_blocks_post(case: Any) -> None:
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_policy import require_research_artifacts

    rid = _prepare_version(case)
    record = read_forecast_record(case[0], rid)
    run = (
        case[0]
        .execute(
            "SELECT raw_response_path FROM research_runs WHERE retrieval_run_id=?",
            (record.retrieval_run_id,),
        )
        .fetchone()
    )
    (case[1].storage.artifact_root / run[0]).unlink()
    with pytest.raises(StorageFailure, match="artifact missing"):
        require_research_artifacts(case[0], case[1], record)


def test_consistent_backup_rollback_still_requires_live_reconciliation(
    case: Any, tmp_path: Path
) -> None:
    import shutil
    from whiskeyjack_bot.restore import reconcile_restored

    conn, config, platform, _, _ = case
    backup = tmp_path / "saved.sqlite"
    copy_conn = sqlite3.connect(backup)
    conn.backup(copy_conn)
    copy_conn.close()
    budget = Budget(conn, config.storage.artifact_root, "42:32977", 1_000_000)
    budget.reserve("provider", 0.2, {})
    # Roll back BOTH the database and its artifacts; the host guard is outside that backup.
    for path in (config.storage.artifact_root / "operations").glob("*.json"):
        path.unlink()
    restored_path = tmp_path / "restored.sqlite"
    shutil.copyfile(backup, restored_path)
    restored = connect(restored_path)
    with pytest.raises(StorageFailure, match="restore"):
        check_storage(restored, config.storage.artifact_root)
    result = reconcile_restored(restored, config, platform)
    assert result["imported_witnesses"] == 1
    assert spending(restored, "42:32977") == (0, 200_000)
    check_storage(restored, config.storage.artifact_root)
    restored.close()


def test_completed_retrieval_call_survives_restart_and_unknown_call_is_held(case: Any) -> None:
    from whiskeyjack_bot.research.durable import begin_call, complete_call
    from whiskeyjack_bot.tournament_state import budget_context

    conn, config, *_ = case
    request = {"query": "contemporary evidence", "strategy": "current"}
    budget = Budget(conn, config.storage.artifact_root, "42:32977", 200_000)
    with budget_context(budget):
        scope, cached = begin_call("asknews", 0.025, request, 1, "cutoff")
        assert cached is None
        complete_call(scope, {"articles": ["saved evidence"]})
    with connect(config.storage.sqlite_path) as restored:
        with budget_context(Budget(restored, budget.root, budget.scope, budget.ceiling)):
            _, cached = begin_call("asknews", 0.025, request, 1, "cutoff")
            assert cached == {"articles": ["saved evidence"]}
            begin_call("asknews", 0.125, {"query": "archive"}, 1, "cutoff")
            with pytest.raises(TournamentError, match="unknown"):
                begin_call("asknews", 0.125, {"query": "archive"}, 1, "cutoff")
            assert spending(restored, budget.scope) == (0, 150_000)


def test_sol_price_parameters_response_recovery_and_unknown_cost(
    case: Any, monkeypatch: Any
) -> None:
    import asyncio
    import httpx
    from whiskeyjack_bot.forecast.priced import PricedClient
    from whiskeyjack_bot.tournament_state import budget_context

    conn, config, *_ = case
    calls = []

    def request(req: Any) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body)
        assert body["reasoning"]["effort"] == "high"  # M1-367, D59
        assert body["max_tokens"] == 6000 and "temperature" not in body
        assert body["provider"]["max_price"] == {"prompt": 5, "completion": 30}  # M1-413
        return httpx.Response(200, json={"choices": [{"message": {"content": "saved output"}}]})

    original = httpx.AsyncClient
    monkeypatch.setenv(config.model.api_key_env, "test-secret")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(request), **kw)
    )
    budget = Budget(conn, config.storage.artifact_root, "42:32977", 1_000_000)
    with budget_context(budget):
        prompt = [{"role": "user", "content": "test"}]
        assert asyncio.run(PricedClient(config).invoke(prompt)) == "saved output"
        assert asyncio.run(PricedClient(config).invoke(prompt)) == "saved output"
    assert len(calls) == 1
    assert spending(conn, budget.scope)[0] == 0
    assert spending(conn, budget.scope)[1] > 60_000


def _with_model(config: Any, name: str) -> Any:
    data = config.model_dump(mode="json")
    data["model"]["name"] = name
    return validate_config_data(data)


def _fake_openrouter(monkeypatch: Any, config: Any) -> list[dict[str, Any]]:
    """Answer every OpenRouter call with content and **no cost**, recording each body.

    Patched once per test: patching again would wrap the already-patched constructor.
    """
    import httpx

    sent: list[dict[str, Any]] = []

    def request(req: Any) -> httpx.Response:
        sent.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    original = httpx.AsyncClient
    monkeypatch.setenv(config.model.api_key_env, "test-secret")
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(request), **kw)
    )
    return sent


def _held_for_one_unpriced_call(conn: Any, config: Any, scope: str) -> int:
    """Make one call whose response carries no cost, and return what stays held.

    With no `usage.cost` the reservation is never settled down, so what stays held is
    exactly the reservation the client made -- the number M1-408 is about.
    """
    import asyncio
    from whiskeyjack_bot.forecast.priced import PricedClient
    from whiskeyjack_bot.tournament_state import budget_context

    budget = Budget(conn, config.storage.artifact_root, scope, 10_000_000)
    with budget_context(budget):
        prompt = [{"role": "user", "content": "the same prompt for every model " * 40}]
        assert asyncio.run(PricedClient(config).invoke(prompt)) == "ok"
    actual, held = spending(conn, scope)
    assert actual == 0
    return held


@pytest.mark.parametrize("name", sorted(PRICED_MODELS))
def test_every_priced_model_pins_its_id_and_price_and_reserves_from_them(
    case: Any, monkeypatch: Any, name: str
) -> None:
    """M1-408: the three numbers that must move together, checked on the wire.

    The request names the registered OpenRouter ID and a `max_price` equal to the registered
    prices, and the held reservation is the estimate derived from those same prices --
    so a registry entry cannot raise what a call may bill without raising what it reserves.
    """
    conn, config, *_ = case
    config = _with_model(config, name)
    priced = PRICED_MODELS[name]
    sent = _fake_openrouter(monkeypatch, config)
    held = _held_for_one_unpriced_call(conn, config, f"42:{name}")
    (body,) = sent
    assert body["model"] == priced.openrouter_id
    assert body["provider"]["max_price"] == {
        "prompt": priced.prompt_usd_per_mtok,
        "completion": priced.completion_usd_per_mtok,
    }
    assert body["provider"]["allow_fallbacks"] is False
    assert body["max_tokens"] == MAX_OUTPUT_TOKENS and "temperature" not in body
    assert held == math.ceil(reservation_estimate_usd(body, priced) * 1_000_000)


def test_astra_reserves_at_least_five_thirds_of_what_sol_does_for_the_same_prompt(
    case: Any, monkeypatch: Any
) -> None:
    """Astra's prices are at least 5/3 of Sol's on both sides (M1-413: Sol is 5/30, Astra
    10/50), and so must its reservation be.

    This is the regression M1-408 exists to prevent: a registry entry whose `max_price` was
    raised to Astra's while the reservation still came from Sol's hard-coded prices would hold
    too little of what the call can bill, and the budget ceiling -- which is what stops the
    worker -- would be too permissive by the same factor.
    """
    conn, config, *_ = case
    sent = _fake_openrouter(monkeypatch, config)
    sol = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-5.6-sol"), "42:sol"
    )
    astra = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-6-astra"), "42:astra"
    )
    assert [body["model"] for body in sent] == ["openai/gpt-5.6-sol", "openai/gpt-6-astra"]
    assert sol > 60_000
    # At least, not exactly: each side is ceil()ed to a whole microdollar, so 3 * astra may
    # fall short of 5 * sol by up to 3 microdollars per side. Astra's body is a byte longer
    # (`"prompt":10` against `"prompt":5`), which only adds to its side. The exact figure per
    # model is pinned by test_every_priced_model_pins_its_id_and_price_and_reserves_from_them.
    assert 3 * astra >= 5 * sol - 15


def test_gpt_6_2_astra_holds_four_fifths_of_astra_plus_its_extra_byte(
    case: Any, monkeypatch: Any
) -> None:
    """M1-412 AC1 as amended after review round 1, on the real reservation path.

    8/40 is 0.8 of 10/50, but the estimator bounds every request byte, and the 6.2 body is one
    byte longer (`gpt-6.2-astra` is two bytes longer than `gpt-6-astra`; `8`/`40` one shorter than
    `10`/`50`). So the hold is 0.8 of Astra's plus that byte at $8/M -- 8 microdollars --
    within the ceil() of each side, and always strictly less than Astra's.
    """
    conn, config, *_ = case
    sent = _fake_openrouter(monkeypatch, config)
    astra = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-6-astra"), "42:astra"
    )
    newer = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-6.2-astra"), "42:astra-6.2"
    )
    assert [body["model"] for body in sent] == ["openai/gpt-6-astra", "openai/gpt-6.2-astra"]
    assert 0.8 * astra + 8 - 1 <= newer <= 0.8 * astra + 8 + 1
    assert newer < astra


def test_gpt_6_3_astra_holds_exactly_what_gpt_6_2_astra_does(case: Any, monkeypatch: Any) -> None:
    """M1-414 AC1 on the real reservation path: the same prices and a body of the same length,
    so the same hold to the microdollar, sent under its own ID."""
    conn, config, *_ = case
    sent = _fake_openrouter(monkeypatch, config)
    older = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-6.2-astra"), "42:astra-6.2"
    )
    newer = _held_for_one_unpriced_call(
        conn, _with_model(config, "openrouter/openai/gpt-6.3-astra"), "42:astra-6.3"
    )
    assert [body["model"] for body in sent] == ["openai/gpt-6.2-astra", "openai/gpt-6.3-astra"]
    assert newer == older


def test_the_activation_ceiling_is_eighty_dollars_exactly(case: Any) -> None:
    """M1-408 raised the Launch maximum to $40 for the Astra switch; M1-354 raises it to $80
    under D51, the owner's approval with the funding grant (2026-09-27).

    Both sides of the boundary, because a ceiling tested only from below is not a ceiling:
    $80 activates, and a cent over is refused without appending an activation.
    """
    conn, config, *_ = case
    window = {
        "account_id": 42,
        "project_id": 32977,
        "starts": utcnow() - timedelta(minutes=1),
        "ends": utcnow() + timedelta(days=1),
    }
    assert tournament_state.MAX_ACTIVATION_BUDGET_USD == 80
    before = len(tournament_state.events(conn, "activation", "account"))
    with pytest.raises(TournamentError, match=r"maximum USD 80\b"):
        enable(conn, config, budget_usd=80.01, **window)
    assert len(tournament_state.events(conn, "activation", "account")) == before
    enable(conn, config, budget_usd=80, **window)
    latest = tournament_state.events(conn, "activation", "account")[-1]
    assert latest["budget_microusd"] == 80_000_000


def test_a_poll_on_astra_confirms_a_forecast(case: Any) -> None:
    """The positive half of the gate: a registered model other than Sol runs a whole poll.

    Without this, reverting `run_once`'s gate to the Sol-only string would survive every
    other test here, and the first sign would be the live worker refusing every poll.
    """
    conn, config, platform, news, model = case
    astra = _with_model(config, "openrouter/openai/gpt-6-astra")
    model.model = astra.model.name
    enable(
        conn,
        astra,
        account_id=42,
        project_id=32977,
        starts=utcnow() - timedelta(minutes=1),
        ends=utcnow() + timedelta(days=1),
    )
    result = run_once(
        conn,
        astra,
        client=platform,
        poster=platform,
        news_client=news,
        web_client=object(),
        forecaster=model,
    )
    assert result["refusal_reason"] is None
    assert result["forecast_confirmed"] == 1 and model.calls == 1
    recorded = conn.execute("SELECT model_name FROM forecast_records").fetchone()[0]
    assert recorded == "openrouter/openai/gpt-6-astra"


def test_a_model_outside_the_registry_is_refused_before_any_purchase(case: Any) -> None:
    """`gpt-6-astra-pro` is real on OpenRouter and not registered, so it must not run.

    Refused twice over: `run_once` will not start a poll, and the client will not build.
    Neither falls through to `GeneralLlm`, which reserves nothing against the budget.
    """
    from whiskeyjack_bot.forecast.priced import PricedClient

    conn, config, platform, news, model = case
    unregistered = _with_model(config, "openrouter/openai/gpt-6-astra-pro")
    with pytest.raises(TournamentError, match="tournament model"):
        run_once(
            conn,
            unregistered,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=object(),
            forecaster=model,
        )
    assert (platform.posts, news.calls, model.calls) == (0, 0, 0)
    with pytest.raises(TournamentError, match="not a registered priced model"):
        PricedClient(unregistered)


@pytest.mark.parametrize("name", sorted(PRICED_MODELS))
def test_every_registered_model_builds_the_priced_client(
    case: Any, monkeypatch: Any, name: str
) -> None:
    """The wiring: `build_forecaster_client` routes every registry model to the priced
    client, and so never to `GeneralLlm`."""
    from whiskeyjack_bot.forecast.generate import build_forecaster_client
    from whiskeyjack_bot.forecast.priced import PricedClient

    _, config, *_ = case
    config = _with_model(config, name)
    monkeypatch.setenv(config.model.api_key_env, "test-secret")
    client = build_forecaster_client(config)
    assert type(client) is PricedClient
    assert client.priced is PRICED_MODELS[name]


def test_rehearsal_filter_does_not_purchase_another_question(case: Any) -> None:
    conn, config, platform, news, model = case
    result = run_once(
        conn,
        config,
        client=platform,
        poster=platform,
        news_client=news,
        web_client=object(),
        forecaster=model,
        question_id=999999,
    )
    assert result["heartbeat"]["processed"] == 0
    assert news.calls == model.calls == platform.posts == 0


def test_uncertain_version_blocks_a_new_version_before_live_post(case: Any) -> None:
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_live import post_approved_forecast, LiveSubmissionError
    from whiskeyjack_bot.submission_payload import authorized_payload

    first, second = _prepare_version(case), _prepare_version(case)
    conn, config, platform, *_ = case
    platform.lose_forecast_response = platform.hide_forecast = True

    def submit(rid: str) -> Any:
        record = read_forecast_record(conn, rid)
        return post_approved_forecast(
            conn,
            config=config,
            record_id=rid,
            poster=platform,
            payload=authorized_payload(record, calibration=config.numeric_calibration).payload,
        )

    submit(first)
    with pytest.raises(LiveSubmissionError, match="durable submission intent"):
        submit(second)
    assert platform.posts == 1


@pytest.mark.parametrize(
    "fixture,field,value",
    [
        ("numeric_post.json", "scaling", {"range_min": 0, "range_max": 900, "zero_point": None}),
        ("multiple_choice_post.json", "options", ["Changed A", "Changed B"]),
    ],
)
def test_submission_policy_revalidates_numeric_bounds_and_mc_options(
    case: Any, fixture: str, field: str, value: Any
) -> None:
    from whiskeyjack_bot.submission_policy import prepare_live_policy
    from whiskeyjack_bot.submission_live import LiveSubmissionError, ForecastHistory
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_payload import authorized_payload

    conn, config, platform, news, model = case
    raw = json.loads((ROOT / "tests/fixtures/api_posts" / fixture).read_text())
    raw["projects"]["default_project"]["id"] = 32977
    raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(hours=2)).isoformat()
    platform.raw = news.raw = model.raw = raw
    rid = _prepare_version(case)
    record = read_forecast_record(conn, rid)
    payload = authorized_payload(record, calibration=config.numeric_calibration)
    callback = prepare_live_policy(conn, config, platform, record, payload.payload, payload.sha256)
    raw = copy.deepcopy(raw)
    if field == "scaling":
        raw["question"][field].update(value)
    else:
        raw["question"][field] = value
    changed = DataOrganizer.get_question_from_post_json(raw)
    with pytest.raises(LiveSubmissionError, match="resolution inputs changed"):
        callback(changed, ForecastHistory(()))
    assert platform.posts == 0


@pytest.mark.parametrize(
    "options,refused",
    [
        (["Other", "Option Beta", "Option Alpha"], False),  # reversed: the same members
        (["Option Beta", "Option Alpha", "Other"], False),
        (["Option Alpha", "Option Beta", "Other", "Option Gamma"], True),  # one added
        (["Option Alpha", "Other"], True),  # one dropped
        (["Other", "Option Beta", "Option Alpha "], True),  # reordered AND one relabelled
    ],
)
def test_the_live_option_check_reads_membership_not_order(
    case: Any, options: list[str], refused: bool
) -> None:
    """M1-340, through the real ``before_post``. Options are matched by label everywhere else
    (M1-331), so a refetch returning the same labels in another order is the same question and
    must reach the intent write; a changed membership must still refuse, which is what a fix
    that merely *ignored* ``options`` would fail."""
    from whiskeyjack_bot.submission_policy import prepare_live_policy
    from whiskeyjack_bot.submission_live import LiveSubmissionError, ForecastHistory
    from whiskeyjack_bot.forecast.store import read_forecast_record
    from whiskeyjack_bot.submission_payload import authorized_payload

    conn, config, platform, news, model = case
    raw = json.loads((ROOT / "tests/fixtures/api_posts/multiple_choice_post.json").read_text())
    raw["projects"]["default_project"]["id"] = 32977
    raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(hours=2)).isoformat()
    platform.raw = news.raw = model.raw = raw
    rid = _prepare_version(case)
    record = read_forecast_record(conn, rid)
    payload = authorized_payload(record, calibration=config.numeric_calibration)
    callback = prepare_live_policy(conn, config, platform, record, payload.payload, payload.sha256)
    raw = copy.deepcopy(raw)
    raw["question"]["options"] = options
    refetched = DataOrganizer.get_question_from_post_json(raw)
    if refused:
        with pytest.raises(LiveSubmissionError, match="resolution inputs changed"):
            callback(refetched, ForecastHistory(()))
        assert not tournament_state.events(conn, "forecast_intent", rid)
    else:
        callback(refetched, ForecastHistory(()))
        assert len(tournament_state.events(conn, "forecast_intent", rid)) == 1
    assert platform.posts == 0


def test_archived_resolution_url_names_the_original_publisher(case: Any) -> None:
    from whiskeyjack_bot.research.quality import source_domains

    q = normalize_questions(case[2].get_all_open_questions_from_tournament(32977)).questions[0]
    q = q.model_copy(
        update={
            "resolution_criteria": "Use https://web.archive.org/web/20240112150444/https://www.forbes.com/profile/example/",
            "fine_print": None,
        }
    )
    assert source_domains(q) == ("www.forbes.com",)


def test_budget_transaction_failure_is_fatal_before_provider_invocation(case: Any) -> None:
    conn, config, *_ = case
    closed = connect(config.storage.sqlite_path)
    closed.close()
    with pytest.raises(StorageFailure, match="spending transaction"):
        Budget(closed, config.storage.artifact_root, "42:32977", 1_000_000).reserve(
            "provider", 0.1, {}
        )


def test_a_named_resolution_source_no_longer_refuses_the_forecast(case: Any) -> None:
    """M1-327: the forecast is made, and the ledger says what it was made without.

    The Cup's question 45452 in miniature. It names `https://results.cik.bg/`, the
    Bulgarian election commission's results portal for an election on 2026-10-25; AskNews
    and Exa are news retrievers, so no document they return can carry that host before the
    event it exists to report. Thirteen usable documents were discarded on each of 17
    retrievals and the question was never forecast. `News` here returns `example.org`
    documents and never the named host, which is the same situation exactly.
    """
    conn, _config, platform, news, model = case
    platform.raw["question"]["resolution_criteria"] = (
        "Resolves to the count published at https://results.example.gov/2026/ ."
    )

    result = poll(case)

    assert result["heartbeat"]["failures"] == 0, "a missing resolution source is not a failure"
    assert platform.posts == 1 and model.calls == 1, "the forecast must actually be made"
    assert news.calls == 1, "one retrieval, one AskNews call since M1-352"

    rows = [
        (scope, json.loads(data))
        for scope, data in conn.execute(
            "SELECT scope, data FROM tournament_events WHERE kind='evidence_gap'"
        )
    ]
    assert len(rows) == 1, "one forecast, one recorded gap"
    scope, gap = rows[0]
    record_id, forecast_sha = conn.execute(
        "SELECT record_id, forecast_sha256 FROM forecast_records"
    ).fetchone()
    assert scope == record_id, "the gap is scoped to the attribution record it describes"
    assert gap["code"] == "named_source_absent"
    assert gap["domains"] == ["results.example.gov"]
    assert gap["forecast_sha256"] == forecast_sha
    assert conn.execute("SELECT COUNT(*) FROM pipeline_failure_events").fetchone()[0] == 0, (
        "a recorded gap is not a recorded failure"
    )
    assert status(conn, _config)["evidence_gaps"] == 1


def test_a_forecast_from_the_named_source_records_no_gap(case: Any) -> None:
    """The other half: naming a source the retrieval *did* reach records nothing.

    Without this the test above passes on code that records a gap unconditionally, which
    would be a claim about every forecast rather than about this one.
    """
    conn, _config, platform, news, _model = case
    platform.raw["question"]["resolution_criteria"] = "Resolves per https://www.example.org/x ."

    assert poll(case)["heartbeat"]["failures"] == 0
    assert platform.posts == 1 and news.calls == 1
    assert (
        conn.execute("SELECT COUNT(*) FROM tournament_events WHERE kind='evidence_gap'").fetchone()[
            0
        ]
        == 0
    ), "a document from the named host is exactly what the gate asked for"


def test_pre_activation_attempts_do_not_retire_a_question(case: Any) -> None:
    """M1-327: `question_started` rows from before M1-326 are not attempts.

    Question 45452's ledger holds 17 of them under one fingerprint against a cap of 3,
    written by the launch-readiness checkpoint months before M1-326 gave that event a
    second meaning. Reading them as attempts retires the question permanently, before the
    gate this branch fixes is ever reached -- so the seeded rows here carry the exact
    pre-M1-326 shape: a fingerprint and an `at`, and no `activation_id`.
    """
    conn, config, platform, news, _model = case
    question = normalize_questions(
        platform.get_all_open_questions_from_tournament(32977)
    ).questions[0]
    fingerprint = question_fingerprint(question)
    for _ in range(MAX_TRANSIENT_ATTEMPTS + 2):
        append(
            conn,
            "question_started",
            f"32977:{question.question_id}",
            {"at": utcnow().isoformat(), "fingerprint": fingerprint},
        )

    result = poll(case)

    assert news.calls == 1, "legacy checkpoints must not read as exhausted attempts"
    assert platform.posts == 1 and result["heartbeat"]["failures"] == 0
    assert result["heartbeat"].get("exhausted", 0) == 0


def test_re_enabling_the_tournament_re_arms_a_blocked_question(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A verdict expires with the activation that produced it (M1-327).

    A deterministic block claims the answer cannot change, which is only ever true of a
    fixed question *and* fixed code. `tournament enable` is the operator's existing,
    recorded "go", so it is what retires the verdicts a code change invalidated -- the
    situation this whole branch is: 45452's recorded refusal is wrong now, and nothing
    else could clear it without editing an append-only journal.

    The clock advances 31 minutes so the re-attempt is a real one. Inside the 1800s
    window `now` is pinned and the research checkpoint serves the same packet back, which
    would re-derive the same verdict off cached evidence and prove nothing about the gate.
    """
    conn, config, platform, news, _model = case
    real_now = utcnow()
    platform.raw["question"]["scheduled_close_time"] = (real_now + timedelta(hours=8)).isoformat()
    clock = {"now": real_now}
    monkeypatch.setattr(tournament_state, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(whiskeyjack_tournament, "utcnow", lambda: clock["now"])

    news.stale = True
    assert poll(case)["heartbeat"]["failures"] == 1
    billed = news.calls
    clock["now"] += timedelta(minutes=31)
    assert poll(case)["heartbeat"]["blocked"] == 1 and news.calls == billed

    enable(
        conn,
        config,
        account_id=42,
        project_id=32977,
        starts=clock["now"] - timedelta(minutes=1),
        ends=clock["now"] + timedelta(days=1),
    )
    news.stale = False
    clock["now"] += timedelta(minutes=31)

    result = poll(case)
    assert result["heartbeat"].get("blocked", 0) == 0, "the block belonged to the old activation"
    assert news.calls > billed, "a fresh activation re-arms the question"
    assert platform.posts == 1 and result["heartbeat"]["failures"] == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tournament_events WHERE kind='question_blocked'"
        ).fetchone()[0]
        == 1
    ), "the stale block stays in the journal; it is superseded, never deleted"


# ── M1-329: which operational alerts a real poll actually pushes ──────────────
#
# The module's own contract is unit- and property-tested in `tests/unit/test_notify.py`
# and `tests/property/test_notify_properties.py`. What is left, and what the acceptance
# criterion is actually about, is *where* the five events are wired: "fires only after a
# submission is CONFIRMED" and "does not re-alert every poll" are claims about call sites,
# and no test of the notifier in isolation can hold them up. These run the whole poll.


class _Pushes:
    """A MockTransport handler that records what a poll pushed, by event."""

    def __init__(self) -> None:
        self.sent: list[dict[str, str]] = []

    def __call__(self, request: Any) -> Any:
        import httpx

        headers = dict(request.headers)
        self.sent.append(
            {
                "title": headers.get("title", ""),
                "priority": headers.get("priority", ""),
                "tags": headers.get("tags", ""),
                "body": request.content.decode("utf-8"),
            }
        )
        return httpx.Response(200)

    def titles(self) -> list[str]:
        return [entry["title"] for entry in self.sent]

    def matching(self, fragment: str) -> list[dict[str, str]]:
        return [entry for entry in self.sent if fragment in entry["title"]]


def _recording(monkeypatch: pytest.MonkeyPatch, config: Any, state: Path | None = None) -> _Pushes:
    """Install a notifier whose transport is a recorder, for the duration of a poll.

    ``build_notifier`` is patched rather than the environment because the point here is
    which call sites fire, not how the client is built -- that is covered where it belongs.
    Everything downstream reads ``CURRENT_NOTIFIER``, which ``run_once`` sets from this.

    ``state`` gives the notifier a private, empty throttle directory. That matters more
    than it looks: with the shared one, "the second poll pushed nothing" is satisfied by a
    *throttled* push just as well as by a call site that correctly stayed quiet, so a test
    of where the hooks are would silently become a test of the throttle. The mutation pass
    found exactly that -- a `_notify_blocked` call added to M1-326's read gate survived,
    because the second poll ran inside the first one's 30-minute window. Durability is
    proven in `tests/unit/test_notify.py`; these tests are about the wiring.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier

    pushes = _Pushes()
    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(pushes)),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=state or config.storage.artifact_root,
            secret_names=tuple(config.secret_env_var_names()),
        ),
    )
    return pushes


def test_a_confirmed_forecast_pushes_one_prediction_posted_and_never_a_rationale(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fires once, after CONFIRMED, and carries nothing the platform does not already show.

    The "once" half is the part a hook in the wrong place gets wrong. ``reconcile_forecast``
    runs on every poll that re-reconciles a standing intent, so a hook at its ``return True``
    would push every five minutes for a forecast that landed days ago; the hook is inside
    the ``forecast_confirmed`` write guard, which is by construction the first confirmation.

    The "no rationale" half is why ntfy being a third party matters. The posted value is
    public the moment it lands on Metaculus. The reasoning never becomes public, so it must
    not be handed to a push service -- and that is asserted against the record's own stored
    rationale rather than against a hand-written string, which would only prove that one
    sentence is absent.
    """
    conn, config, _platform, _news, _model = case
    pushes = _recording(monkeypatch, config)
    result = poll(case)
    assert result["forecast_confirmed"] == 1

    posted = pushes.matching("forecast confirmed")
    assert len(posted) == 1
    body = posted[0]["body"]

    record_id, record_json = conn.execute(
        "SELECT record_id, record_json FROM forecast_records"
    ).fetchone()
    stored = json.loads(record_json)
    assert str(stored["question"]["question_id"]) in body

    # Walked rather than named: the assertion has to survive the forecast schema growing a
    # field, and a check against one known key would not. Every string the record stores
    # that is long enough to be prose must be absent from what left the process.
    def _strings(node: Any) -> Any:
        if isinstance(node, dict):
            for value in node.values():
                yield from _strings(value)
        elif isinstance(node, list):
            for value in node:
                yield from _strings(value)
        elif isinstance(node, str):
            yield node

    prose = [text for text in _strings(stored["forecast"]) if len(text) > 24]
    assert prose, "the strategy never reached a record with prose in it"
    for text in prose:
        assert text not in body
    assert "rationale" not in body.lower()
    assert record_id
    assert record_id


def test_a_re_reconciled_forecast_does_not_push_prediction_posted_again(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The half that decides where the hook goes, exercised on the path that reaches it.

    ``reconcile_forecast`` runs again only when a *later* phase is still outstanding, so
    the scenario has to be built: the comment response is lost and the comment is hidden,
    which leaves a standing ``forecast_intent`` with no ``comment_confirmed``. The next
    poll's recovery pass then re-reconciles a record that is already confirmed -- and that
    is the poll a hook at ``reconcile_forecast``'s ``return True`` would push from, every
    five minutes, forever.

    Without this the plain repeat poll looks like it proves the same thing and does not:
    it skips the question before ``reconcile_forecast`` is ever called, so it holds no
    matter where the hook sits. The mutation pass is what said so.
    """
    _conn, config, platform, _news, _model = case
    platform.lose_comment_response = True
    platform.hide_comments = True

    first = _recording(monkeypatch, config, tmp_path / "first-poll")
    assert poll(case)["forecast_confirmed"] == 1
    assert len(first.matching("forecast confirmed")) == 1

    # A fresh throttle directory: silence must mean the call site stayed quiet, not that
    # the 24-hour window suppressed a push the hook did make.
    again = _recording(monkeypatch, config, tmp_path / "second-poll")
    assert poll(case)["unresolved"] == 1
    assert again.matching("forecast confirmed") == []


@pytest.mark.parametrize("field", ["future", "stale"])
def test_a_deterministic_block_pushes_once_and_the_next_poll_is_silent(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, field: str
) -> None:
    """The alert is on the transition, never on the gate that reads it.

    M1-326's read gate skips an already-blocked question on every poll, so hooking there
    would re-page every five minutes about a verdict recorded once -- the precise failure
    the durable throttle exists to prevent, reintroduced above it.
    """
    conn, config, _platform, news, _model = case
    setattr(news, field, True)
    pushes = _recording(monkeypatch, config)
    poll(case)

    blocked = pushes.matching("question blocked")
    assert len(blocked) == 1
    assert "deterministic_verdict" in blocked[0]["body"]
    # M1-366: a blocked question is lost, not delayed -- it pages like WORKER DOWN.
    assert blocked[0]["priority"] == "urgent"
    assert blocked[0]["tags"] == "rotating_light"
    assert (
        conn.execute(
            "SELECT count(*) FROM tournament_events WHERE kind='question_blocked'"
        ).fetchone()[0]
        == 1
    )

    silent = _recording(monkeypatch, config, tmp_path / "second-poll")
    poll(case)
    assert silent.matching("question blocked") == []


def test_a_question_no_reply_could_convert_is_blocked_before_anything_is_bought(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """M1-364, on the live payload: q46095 (33129, 2026-10-05), frozen from the poll snapshot.

    Moved one outcome finer by M1-365, because the payload as it arrived now converts: 202
    inbound outcomes, so ``cdf_size`` 203, above the envelope ``cdf._cdf_rules`` admits. Live,
    the refusal came after research was bought and was recorded ``internal_error``: three
    counted attempts 35 minutes apart, three AskNews and Exa purchases, a failed poll and a
    page each time. Now it is refused before any provider call, recorded as a deterministic
    verdict, alerted in that one poll, and declined for free afterwards -- including after
    the checkpoint window that used to start a fresh, billed attempt.
    """
    conn, config, platform, news, model = case
    raw = json.loads(
        (ROOT / "tests/fixtures/api_posts/discrete_shapes/post_45913.json").read_text("utf-8")
    )
    raw["question"]["scaling"]["inbound_outcome_count"] = 202
    raw["projects"]["default_project"]["id"] = 32977
    real_now = utcnow()
    raw["question"]["scheduled_close_time"] = (real_now + timedelta(hours=8)).isoformat()
    platform.raw = news.raw = model.raw = raw
    clock = {"now": real_now}
    monkeypatch.setattr(tournament_state, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(whiskeyjack_tournament, "utcnow", lambda: clock["now"])

    # Exa is a tripwire rather than ``poll``'s ``object()``: an Exa call on ``object()`` is an
    # AttributeError recorded as a failure, which the blocking poll -- expected to fail --
    # would hide (round 1's observation).
    from tests.unit.test_pipeline_live import _Tripwire

    web = _Tripwire()

    def counted_poll() -> dict[str, Any]:
        return run_once(
            conn,
            config,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=web,
            forecaster=model,
        )

    pushes = _recording(monkeypatch, config)
    first = counted_poll()
    assert web.touched == [], "no Exa call either"
    assert news.calls == 0, "nothing may be bought for a question no reply can convert"
    assert model.calls == platform.posts == 0
    assert first["heartbeat"]["failures"] == 1, "the blocking poll still fails, as M1-326's do"
    failures = [
        tuple(row)
        for row in conn.execute(
            "SELECT event_type, detail_code, retrieval_run_id FROM pipeline_failure_events"
        )
    ]
    assert failures == [("research_failed", "calibration_invalid", None)]
    blocked = [
        json.loads(row[0])
        for row in conn.execute("SELECT data FROM tournament_events WHERE kind='question_blocked'")
    ]
    assert [(b["reason"], b["detail_code"]) for b in blocked] == [
        ("deterministic_verdict", "calibration_invalid")
    ]
    assert len(pushes.matching("question blocked")) == 1
    assert (
        conn.execute("SELECT COUNT(*) FROM tournament_events WHERE kind='retry_wait'").fetchone()[0]
        == 0
    ), "a deterministic verdict is not paced as a transient failure"

    for minutes in (5, 31, 62):
        clock["now"] = real_now + timedelta(minutes=minutes)
        silent = _recording(monkeypatch, config, tmp_path / f"poll-{minutes}")
        later = counted_poll()
        assert news.calls == 0 and model.calls == 0 and web.touched == []
        assert later["heartbeat"]["failures"] == 0, "declining is not failing"
        assert later["heartbeat"]["blocked"] == 1
        assert silent.matching("question blocked") == []
    assert conn.execute("SELECT COUNT(*) FROM pipeline_failure_events").fetchone()[0] == 1


class _CdfPlatform(Platform):
    """Records a CDF post, which the base platform's binary-only surface has no method for."""

    def __init__(self, raw: dict[str, Any]):
        super().__init__(raw)
        self.cdfs: list[list[float]] = []

    def post_numeric_question_prediction(self, question_id: int, cdf_values: list[float]) -> None:
        assert question_id == self.raw["question"]["id"]
        self.cdfs.append(list(cdf_values))
        self.posts += 1

    def get_question_by_post_id(self, post_id: int) -> Any:
        """The read-back carries the array that was posted, as the platform's would."""
        raw = copy.deepcopy(self.raw)
        if self.cdfs:
            raw["question"]["my_forecasts"] = {
                "history": [{"start_time": utcnow().timestamp(), "forecast_values": self.cdfs[-1]}]
            }
        return DataOrganizer.get_question_from_post_json(raw)


@pytest.mark.parametrize("post", ["post_45913.json", "post_46390.json"])
def test_a_question_with_201_outcomes_reaches_exactly_one_post_of_202_values(
    case: Any, post: str
) -> None:
    """M1-365 AC4, on both live payloads: q46095 (33129) and q46623 (33135).

    Each was refused live, so each lost its question. Counts billed model calls and platform
    posts rather than recorded rows, and reads the length off the array that reached the wire.
    """
    conn, config, _platform, news, model = case
    raw = json.loads((ROOT / "tests/fixtures/api_posts/discrete_shapes" / post).read_text("utf-8"))
    raw["projects"]["default_project"]["id"] = 32977
    raw["question"]["status"] = "open"
    raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(hours=8)).isoformat()
    platform = _CdfPlatform(raw)
    news.raw = model.raw = raw

    result = poll((conn, config, platform, news, model))

    assert result["heartbeat"]["failures"] == 0
    assert model.calls == 1
    assert platform.posts == 1
    assert [len(cdf) for cdf in platform.cdfs] == [202]
    assert result["forecast_confirmed"] == 1
    assert conn.execute("SELECT COUNT(*) FROM pipeline_failure_events").fetchone()[0] == 0, (
        "no refusal on the way to the post"
    )


class _RefusingPlatform(_CdfPlatform):
    """Metaculus answering a post with an HTTP error, with nothing landing."""

    status_code = 400

    def post_numeric_question_prediction(self, question_id: int, cdf_values: list[float]) -> None:
        self.posts += 1
        response = requests.Response()
        response.status_code = self.status_code
        raise requests.HTTPError(str(self.status_code), response=response)


def _polling_a_refused_post(case: Any, status_code: int) -> tuple[Any, _RefusingPlatform]:
    conn, config, _platform, news, model = case
    raw = json.loads(
        (ROOT / "tests/fixtures/api_posts/discrete_shapes/post_46390.json").read_text("utf-8")
    )
    raw["projects"]["default_project"]["id"] = 32977
    raw["question"]["status"] = "open"
    raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(hours=8)).isoformat()
    platform = _RefusingPlatform(raw)
    platform.status_code = status_code
    news.raw = model.raw = raw
    return (conn, config, platform, news, model), platform


def test_a_refused_post_pages_once_and_does_not_fail_every_later_poll(case: Any) -> None:
    """M1-365 AC11. A 202-point post is unproven on the wire, so its refusal must be survivable.

    ``failed`` is terminal and the journal is append-only, so nothing could ever clear this.
    Before this item, ``unresolved`` counted it forever: the poll exited 1 and the unit failed
    and paged every five minutes. Counts posts and billed calls, because the other wrong answer
    to a refused post is to try again and spend again.
    """
    polls, platform = _polling_a_refused_post(case, 400)
    conn, _config, _platform, news, model = polls

    first = poll(polls)
    assert first["heartbeat"]["failures"] == 1, "the poll that met the refusal fails and pages"
    assert first["refused_posts"] == 1
    assert first["unresolved"] == 0
    assert [failure["reason"] for failure in first["recent_question_failures"]] == [
        "the platform refused the forecast post"
    ]
    statuses = [
        tuple(row) for row in conn.execute("SELECT to_status, detail_code FROM lifecycle_events")
    ]
    assert statuses[-1] == ("failed", "http_error")

    for _ in range(2):
        later = poll(polls)
        assert later["heartbeat"]["failures"] == 0, "a standing refusal is not a failing poll"
        assert later["unresolved"] == 0
        assert later["refused_posts"] == 1
    assert platform.posts == 1, "never posted again"
    assert model.calls == 1 and news.calls == 1, "never bought again"
    assert platform.comment_posts == 0


@pytest.mark.parametrize("status_code", [408, 425, 429, 500, 503])
def test_a_status_that_is_not_a_refusal_stays_unresolved(case: Any, status_code: int) -> None:
    """The narrow half of AC11: these can still land, and later polls are what would record it.

    An absent refetch after one of these is not a conclusion, the same reason
    ``test_lost_forecast_response_reconciles_without_another_post`` holds for a timeout.
    """
    polls, platform = _polling_a_refused_post(case, status_code)
    first = poll(polls)
    assert first["refused_posts"] == 0
    assert first["unresolved"] == 1
    assert poll(polls)["unresolved"] == 1
    assert platform.posts == 1


def test_the_daily_digest_fires_on_a_normal_poll(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn, config, _platform, _news, _model = case
    pushes = _recording(monkeypatch, config)
    result = poll(case)
    digests = pushes.matching("daily worker digest")
    assert len(digests) == 1
    body = digests[0]["body"]
    assert f"confirmed_total={result['forecast_confirmed']}" in body
    assert "remaining_usd=" in body
    assert digests[0]["priority"] == "low"
    assert conn is not None


def test_the_daily_digest_also_fires_on_the_spending_hold_exit(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``run_once`` has two exits, and the early one is the more alarming state.

    A digest hooked only to the normal return would go quiet exactly when spending is
    held -- that is, when the worker has stopped doing anything and most needs to say so.
    """
    conn, config, _platform, _news, _model = case
    append(conn, "restored_spending_hold", "42:32977", {})
    pushes = _recording(monkeypatch, config)
    poll(case)
    assert len(pushes.matching("daily worker digest")) == 1


def test_a_reservation_that_crosses_a_budget_level_pushes_from_inside_the_poll(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reported from ``Budget.reserve``, the only place spend and ceiling are both in hand.

    Emitted after the transaction commits, never inside it: that block holds BEGIN
    IMMEDIATE, and an HTTP POST under it would serialize every other process's budget
    check behind a third party's latency.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier, notifier_context

    conn, config, _platform, _news, _model = case
    pushes = _Pushes()
    notifier = Notifier(
        client=httpx.Client(transport=httpx.MockTransport(pushes)),
        topic_url="https://ntfy.invalid/wj-fake-topic-0001",
        state_root=tmp_path / "notify-state",
    )
    # A ceiling of USD 1.00 against a USD 0.60 reservation: 60%, over the 50% level.
    budget = Budget(conn, config.storage.artifact_root, "42:32977", 1_000_000)
    with notifier_context(notifier):
        budget.reserve("asknews", 0.60, {"query": "test"})
        crossed = pushes.matching("budget at")
        assert len(crossed) == 1
        assert "50%" in crossed[0]["title"]
        # Held and still counted: that is the whole point of the field choice. (It used to
        # say AskNews never settles; since M1-336 it does, and a held estimate is the
        # general case the body describes.)
        assert "held at its full estimate" in crossed[0]["body"]

        # The refusal itself is the alert an operator most needs, and it is only
        # reachable on the raising path.
        with pytest.raises(TournamentError, match="budget exhausted"):
            budget.reserve("asknews", 0.60, {"query": "again"})
    exhausted = pushes.matching("budget at 100%")
    assert len(exhausted) == 1
    assert "paid calls are being refused" in exhausted[0]["body"]


def test_a_push_failure_never_costs_the_forecast(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance criterion, run end to end against a poll that really posts.

    Every transport call fails, and the poll must still confirm the forecast, complete the
    private comment and record everything. This is the one assertion that cannot be made
    against the notifier alone.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier

    conn, config, platform, _news, _model = case

    def always_fails(request: Any) -> Any:
        raise httpx.ConnectError("the topic host is gone")

    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(always_fails)),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=config.storage.artifact_root,
        ),
    )
    result = poll(case)
    assert result["forecast_confirmed"] == result["comment_completed"] == 1
    assert result["unresolved"] == 0
    assert result["heartbeat"]["failures"] == 0
    assert platform.posts == 1
    assert conn.execute("SELECT count(*) FROM forecast_records").fetchone()[0] == 1


def test_a_notifier_that_raises_never_costs_the_forecast(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other absorb boundary: ``emit`` swallows ``NotifyError`` too.

    A failing *transport* is handled inside ``Notifier``; this is the case where the
    notifier itself raises before it ever gets to the network -- a broken clock here, a
    caller mistake in general. Nothing about that is worth losing a forecast for, and the
    only place that can be decided is ``emit``, which every call site goes through.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier

    conn, config, platform, _news, _model = case

    def broken_clock() -> Any:
        raise RuntimeError("the clock is gone")

    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(_Pushes())),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=config.storage.artifact_root,
            clock=broken_clock,
        ),
    )
    result = poll(case)
    assert result["forecast_confirmed"] == result["comment_completed"] == 1
    assert result["heartbeat"]["failures"] == 0
    assert platform.posts == 1
    assert conn.execute("SELECT count(*) FROM forecast_records").fetchone()[0] == 1


def test_a_poll_pushes_nothing_when_notifications_are_not_configured(case: Any) -> None:
    """The committed default. Notifications are opt-in and never load-bearing.

    No patching here on purpose: the fixture's config has ``notify.enabled`` false, so
    ``run_once`` builds no notifier and every ``emit`` is inert. If that ever stopped being
    true the suite's own network guards would say so, loudly.
    """
    conn, config, _platform, _news, _model = case
    assert config.notify.enabled is False
    result = poll(case)
    assert result["forecast_confirmed"] == 1
    assert not (config.storage.artifact_root / "notifications").exists()
    assert conn is not None


def test_a_primary_provider_failure_pushes_provider_failed(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Half of a pair; the other half is the test below, and neither is sufficient alone.

    This one would pass against code that pushes on *every* fallback, which is the wrong
    behaviour -- see the negative arm for why.
    """
    _conn, config, _platform, news, _model = case

    def outage(**kwargs: Any) -> Any:
        news.calls += 1
        raise RuntimeError("provider outage")

    monkeypatch.setattr(news, "search_news", outage)
    loud = _recording(monkeypatch, config)
    poll(case)

    failures = loud.matching("failed")
    assert len(failures) == 1
    assert "asknews" in failures[0]["title"]
    # A class the adapter does not recognize is `transient`, and the body does not pretend
    # to know more (M1-332): never a quota claim for what may be a dropped socket.
    assert "(transient)" in failures[0]["title"]
    assert "not known beyond that" in failures[0]["body"]
    assert "quota" not in failures[0]["body"].lower()


def test_a_rate_limit_response_is_named_in_the_provider_failed_push(
    case: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """M1-332: an SDK 429 names the rate-limit-or-quota class, and nothing of its text.

    The real SDK class, raised the way ``raise_from_response`` raises it, with a sentinel
    in every field an exception carries: the detail, the code the response supplied, and
    the response object. None of them may reach the push.
    """
    from asknews_sdk.errors import RateLimitExceededError

    caplog.set_level(logging.DEBUG)
    conn, config, _platform, news, _model = case
    sentinel = "SENTINEL-quota-body-0001"

    def limited(**kwargs: Any) -> Any:
        news.calls += 1
        raise RateLimitExceededError(sentinel, sentinel, 429000)  # type: ignore[arg-type]

    monkeypatch.setattr(news, "search_news", limited)
    loud = _recording(monkeypatch, config)
    poll(case)

    (failure,) = loud.matching("failed")
    assert "(rate_or_quota_limited)" in failure["title"]
    assert "quota" in failure["body"] and "HTTP 429" in failure["body"]
    assert sentinel not in json.dumps(failure)
    # It reaches the run row too, and nothing of the exception reaches any stored row.
    summaries = [
        row[0]
        for row in conn.execute("SELECT error_summary FROM research_runs WHERE provider='asknews'")
    ]
    assert summaries and all("(rate_or_quota_limited)" in text for text in summaries)
    assert sentinel not in "\n".join(conn.iterdump())
    assert sentinel not in caplog.text


def test_a_named_source_fallback_pushes_nothing(case: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The negative arm, and the whole reason the alert reads the reason LIST.

    A fallback on ``official_source_required`` is the system working as intended: the
    question named a resolution authority, and Exa is how the run looks for it. Paging on
    it would fire on ordinary healthy forecasts and train the operator to ignore the
    channel -- which reports exactly as much as having no channel.

    A fresh ledger rather than a second poll in the test above: once a forecast exists the
    next poll skips the question before any retrieval, so the fallback would never run and
    the assertion would hold for the wrong reason.
    """
    _conn, config, platform, _news, _model = case
    platform.raw["question"]["resolution_criteria"] = (
        "Resolves to the count published at https://results.example.gov/2026/ ."
    )
    quiet = _recording(monkeypatch, config)
    assert poll(case)["heartbeat"]["failures"] == 0, "a missing resolution source is not a failure"
    assert platform.posts == 1, "and the forecast is still made"
    assert quiet.matching("failed") == []


# M1-334: a retired activation pages, naming which binding moved. ---------------------


def _retire(case: Any, binding: str) -> Any:
    """Move one binding out from under the fixture's activation; return the poll config."""
    conn, config, platform, *_ = case
    if binding == "account":
        platform.account = 43
        return config
    if binding == "prompt":
        config.forecast.prompt_path.write_bytes(
            config.forecast.prompt_path.read_bytes() + b"\n<!-- edited -->\n"
        )
        return config
    data = config.model_dump(mode="json")
    if binding == "configuration":
        # A value no gate cares about: the point is the hash, as on 2026-09-09.
        data["logging"]["level"] = "DEBUG" if data["logging"]["level"] != "DEBUG" else "INFO"
    else:  # destination: another project, which is also a configuration change
        data["metaculus"]["tournament"]["id"] = 32978
    return validate_config_data(data)


@pytest.mark.parametrize(
    ("binding", "expected"),
    [
        ("account", ("account",)),
        ("prompt", ("prompt",)),
        ("configuration", ("configuration",)),
        ("destination", ("destination", "configuration")),
    ],
)
def test_a_retired_activation_pages_naming_what_moved_and_nothing_else(
    case: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    binding: str,
    expected: tuple[str, ...],
) -> None:
    """The 2026-09-09 outage, with the page it never sent.

    The push names the moved binding by its key and carries no digest -- neither the
    stored nor the computed one -- and no config value. The refusal itself is unchanged:
    still a `TournamentError`, still raised, nothing bought.
    """
    from whiskeyjack_bot.tournament_state import ActivationRetired, bindings

    conn, _config, platform, news, model = case
    stored = tournament_state.events(conn, "activation", "account")[-1]
    retired_config = _retire(case, binding)
    pushes = _recording(monkeypatch, retired_config, tmp_path / "notify-state")
    with pytest.raises(ActivationRetired) as excinfo:
        run_once(
            conn,
            retired_config,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=object(),
            forecaster=model,
        )
    assert excinfo.value.changed == expected
    assert isinstance(excinfo.value, TournamentError)
    assert (platform.posts, news.calls, model.calls) == (0, 0, 0)
    (push,) = pushes.matching("activation retired")
    assert push["priority"] == "high"
    for key in expected:
        assert key in push["body"]
    rendered = push["title"] + push["body"] + str(excinfo.value)
    for digest_value in (
        stored["config_sha256"],
        stored["prompt_sha256"],
        *bindings(retired_config).values(),
    ):
        assert digest_value[:12] not in rendered
    # The configured project ID is a config value as much as a digest is, and round 1
    # found it interpolated into the title. Both the stored and the moved-to project.
    assert "32977" not in rendered and "32978" not in rendered
    assert "DEBUG" not in rendered and "INFO" not in rendered


def test_a_disabled_or_out_of_window_activation_does_not_page(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Silent by design: both are ordinary resting states, and paging on them would page
    every night a window closes."""
    from whiskeyjack_bot.tournament_state import ActivationInactive

    conn, config, *_ = case
    pushes = _recording(monkeypatch, config, tmp_path / "notify-state")
    disable(conn)
    with pytest.raises(ActivationInactive):
        poll(case)
    enable(
        conn,
        config,
        account_id=42,
        project_id=32977,
        starts=utcnow() + timedelta(hours=1),
        ends=utcnow() + timedelta(hours=2),
    )
    with pytest.raises(ActivationInactive):
        poll(case)
    assert pushes.sent == []


@pytest.mark.parametrize("resting", ["disabled", "out of window"])
def test_a_resting_activation_stays_silent_even_when_a_binding_also_moved(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, resting: str
) -> None:
    """Round 1, finding 1: `require_activation` evaluated retirement before the resting
    states, so a paused profile paged as soon as a binding moved.

    The resting-state test above holds the bindings *intact*, which means it never reaches
    the retirement branch at all and could not have seen the ordering. Here the profile is
    resting *and* retired -- what an ordinary config deployment against a paused profile
    looks like -- and it must stay silent. Restoring the old order fails this.
    """
    from whiskeyjack_bot.tournament_state import ActivationInactive

    conn, config, platform, news, model = case
    if resting == "disabled":
        disable(conn)
    else:
        enable(
            conn,
            config,
            account_id=42,
            project_id=32977,
            starts=utcnow() + timedelta(hours=1),
            ends=utcnow() + timedelta(hours=2),
        )
    retired_config = _retire(case, "configuration")
    pushes = _recording(monkeypatch, retired_config, tmp_path / "notify-state")
    with pytest.raises(ActivationInactive):
        run_once(
            conn,
            retired_config,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=object(),
            forecaster=model,
        )
    assert pushes.sent == []


def _retired_profile_polled_for_an_hour(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, start: datetime
) -> _Pushes:
    """Twelve five-minute polls of one retired profile, from ``start``, clock injected.

    ``start`` is a parameter and never ``utcnow()`` (T-909): `activation_retired` throttles in
    a **tumbling** window, so how many pages an hour of polling produces is decided by where in
    the window it begins, and a test that begins wherever the suite happened to run asserts a
    number it does not control. The two callers below pin both answers.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier
    from whiskeyjack_bot.tournament_state import ActivationRetired

    conn, _config, platform, news, model = case
    retired_config = _retire(case, "configuration")
    pushes = _Pushes()
    instant = [start]
    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(pushes)),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=tmp_path / "notify-state",
            clock=lambda: instant[0],
        ),
    )
    for _ in range(12):
        with pytest.raises(ActivationRetired):
            run_once(
                conn,
                retired_config,
                client=platform,
                poster=platform,
                news_client=news,
                web_client=object(),
                forecaster=model,
            )
        instant[0] += timedelta(minutes=5)
    return pushes


def test_a_retired_profile_polled_every_five_minutes_pages_once(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An hour of five-minute polls on one retired profile is one page, not twelve.

    The clock is injected and advanced per poll, so this distinguishes the day-long window
    from the 30-minute incident window: under 1800 seconds the same hour pages twice.

    Anchored at the window's own opening instant, so the fifty-five minutes these polls span
    sit 23h05m clear of the next boundary and "once" is a statement about the window length.
    Started at wall-clock ``utcnow()`` instead, the same body pages **twice** whenever the run
    begins in the last hour of a UTC day -- reproduced by execution at 2026-09-15 22:36 MDT
    (`assert 2 == 1`) before this line was written. That was T-909.
    """
    pushes = _retired_profile_polled_for_an_hour(
        case, monkeypatch, tmp_path, _window_start("activation_retired")
    )
    assert len(pushes.matching("activation retired")) == 1


def test_a_retired_profile_polled_across_a_window_boundary_pages_twice(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The same hour, begun thirty minutes before the boundary, pages exactly twice.

    A tumbling window paging twice across its boundary is the documented behaviour
    (`Notifier._stamp_path`), so it is pinned here rather than left to be met as a flake in the
    test above. Two is the whole count and not a floor: twelve polls span fifty-five minutes,
    which can cross one boundary and never two.
    """
    pushes = _retired_profile_polled_for_an_hour(
        case,
        monkeypatch,
        tmp_path,
        _window_start("activation_retired", offset=timedelta(days=1) - timedelta(minutes=30)),
    )
    assert len(pushes.matching("activation retired")) == 2


def test_two_retired_profiles_each_page(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The subject is the profile's project, so a second profile retiring in the same
    window still pages. Driven through `run_once` for both, so it pins the wiring --
    a constant subject at the call site would throttle the second page away."""
    from whiskeyjack_bot.tournament_state import ActivationRetired

    conn, _config, platform, news, model = case
    one = _retire(case, "configuration")
    other = _retire(case, "destination")
    pushes = _recording(monkeypatch, one, tmp_path / "shared-notify-state")
    for profile in (one, other, one):
        with pytest.raises(ActivationRetired):
            run_once(
                conn,
                profile,
                client=platform,
                poster=platform,
                news_client=news,
                web_client=object(),
                forecaster=model,
            )
    pages = pushes.matching("activation retired")
    # Two pages and not one: the subject is the profile's project, so the second profile
    # is not throttled away by the first, and the third poll -- profile `one` again -- is.
    # Since round 1 the title is static, so the *count* is the whole witness here: a
    # constant subject at the call site collapses these three polls to a single page.
    assert len(pages) == 2
    rendered = "".join(push["title"] + push["body"] for push in pages)
    assert "32977" not in rendered and "32978" not in rendered


def test_a_failed_push_leaves_the_refusal_exactly_as_it_was(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The page is a side effect of the refusal, never a replacement for it."""
    import httpx

    from whiskeyjack_bot.notify import Notifier
    from whiskeyjack_bot.tournament_state import ActivationRetired

    conn, _config, platform, news, model = case
    retired_config = _retire(case, "configuration")

    def always_fails(request: Any) -> Any:
        raise httpx.ConnectError("the topic host is gone")

    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(always_fails)),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=retired_config.storage.artifact_root,
        ),
    )
    with pytest.raises(ActivationRetired) as excinfo:
        run_once(
            conn,
            retired_config,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=object(),
            forecaster=model,
        )
    assert str(excinfo.value) == (
        "activation retired: configuration changed; re-run tournament enable"
    )


def test_every_binding_the_activation_stores_is_compared_by_name(case: Any) -> None:
    """`retired_bindings` names each binding explicitly, so a new key in `bindings()` would
    be compared by nobody. This pins the set it was written against: add a binding and this
    fails until `retired_bindings` (and `RetiredBinding`) learn it."""
    from typing import get_args

    from whiskeyjack_bot.tournament_state import RetiredBinding, bindings

    _conn, config, *_ = case
    assert set(bindings(config)) == {"config_sha256", "prompt_sha256"}
    assert get_args(RetiredBinding) == ("account", "destination", "configuration", "prompt")


# --- M1-335: every combination of moved bindings, not one at a time -------------------------

# Each stored key is independently unchanged, changed, or absent (a journal row read back from
# the ledger is untrusted, so "absent" is a real shape). The changed values are chosen so a
# leak would be findable in the result's repr.
_STORED = {
    "account_id": 424242,
    "project_id": 90909,
    "config_sha256": "c" * 64,
    "prompt_sha256": "d" * 64,
}
_STATES = ("unchanged", "changed", "absent")
# The config side of "destination": the configured project may move away from the activated
# one, or hand its choice to the SDK. Either also changes config_sha256, which is the pair
# config_sha256 forces and why "configuration" is expected alongside it.
_CONFIG_SIDE = ("unchanged", "other_project", "sdk_current_id")
_ORDER = ("account", "destination", "configuration", "prompt")
_KEY_BINDING = {
    "account_id": "account",
    "project_id": "destination",
    "config_sha256": "configuration",
    "prompt_sha256": "prompt",
}


@pytest.fixture(scope="module")
def binding_configs(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    config = base_config.__wrapped__(tmp_path_factory.mktemp("bindings"))
    data = config.model_dump(mode="json")
    data["metaculus"]["tournament"].update(id=32977, use_sdk_current_id=False)
    variants: dict[str, Any] = {"unchanged": validate_config_data(data)}
    other = copy.deepcopy(data)
    other["metaculus"]["tournament"]["id"] = 32978
    variants["other_project"] = validate_config_data(other)
    sdk = copy.deepcopy(data)
    sdk["metaculus"]["tournament"]["use_sdk_current_id"] = True
    variants["sdk_current_id"] = validate_config_data(sdk)
    return variants


def _combinations() -> list[Any]:
    import itertools

    return [
        pytest.param(dict(zip(_STORED, states)), side, id="-".join((*states, side)))
        for states in itertools.product(_STATES, repeat=len(_STORED))
        for side in _CONFIG_SIDE
    ]


@pytest.mark.parametrize("states,config_side", _combinations())
def test_retired_bindings_over_every_combination_of_moved_keys(
    binding_configs: dict[str, Any], states: dict[str, str], config_side: str
) -> None:
    from typing import get_args

    from whiskeyjack_bot.tournament_state import RetiredBinding, bindings, retired_bindings

    base = binding_configs["unchanged"]
    config = binding_configs[config_side]
    activation: dict[str, Any] = {
        "activation_id": "a" * 32,
        "account_id": 42,
        "project_id": 32977,
        **bindings(base),
    }
    for key, state in states.items():
        if state == "changed":
            activation[key] = _STORED[key]
        elif state == "absent":
            del activation[key]

    moved = {_KEY_BINDING[key] for key, state in states.items() if state != "unchanged"}
    if config_side != "unchanged":
        moved |= {"destination", "configuration"}
    expected = tuple(name for name in _ORDER if name in moved)

    result = retired_bindings(activation, config, account_id=42, project_id="32977")
    assert result == expected
    # Deterministic: again, and across the round-trip a stored activation actually takes.
    assert retired_bindings(activation, config, account_id=42, project_id="32977") == result
    replayed = json.loads(json.dumps(activation, ensure_ascii=True, sort_keys=True))
    assert retired_bindings(replayed, config, account_id=42, project_id="32977") == result
    # Key-only: binding names, never a stored or computed value.
    assert set(result) <= set(get_args(RetiredBinding))
    rendered = repr(result)
    for value in (*_STORED.values(), *bindings(base).values(), *bindings(config).values()):
        assert str(value) not in rendered


def test_the_combination_table_reaches_every_multi_key_shape() -> None:
    """Anti-vacuity for the table above: it must hold every subset of the four bindings as an
    expected result, including all two- and three-key moves the one-at-a-time tests missed."""
    import itertools

    reached = set()
    for states in itertools.product(_STATES, repeat=len(_STORED)):
        reached.add(frozenset(_KEY_BINDING[k] for k, s in zip(_STORED, states) if s != "unchanged"))
    assert len(reached) == 2 ** len(_ORDER)


def test_an_activation_retired_refusal_needs_a_known_binding() -> None:
    from whiskeyjack_bot.tournament_state import ActivationRetired

    with pytest.raises(ValueError):
        ActivationRetired(())
    with pytest.raises(ValueError):
        ActivationRetired(("the moon",))  # type: ignore[arg-type]


@pytest.mark.parametrize("kind", ["retired", "inactive"])
def test_a_refusal_reaches_the_log_the_operator_tails(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, caplog: Any
) -> None:
    """The monitor half. A refusal used to reach only stdout, so the JSONL tail went
    silent -- indistinguishable from a tournament between question batches."""
    import logging

    import yaml

    from whiskeyjack_bot import cli, logging_setup
    from whiskeyjack_bot.tournament_state import ActivationInactive, ActivationRetired

    _conn, config, *_ = case
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    refusal = (
        ActivationRetired(("configuration",))
        if kind == "retired"
        else ActivationInactive("tournament activation is disabled")
    )

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise refusal

    monkeypatch.setattr(whiskeyjack_tournament, "run_once", refuse)
    monkeypatch.setattr(logging_setup, "configure_logging", lambda _config: None)
    with caplog.at_level(logging.INFO, logger="whiskeyjack_bot.tournament"):
        assert cli.main(["tournament", "run-once", "--config", str(path)]) == 1
    (record,) = [r for r in caplog.records if r.getMessage().startswith("tournament refused")]
    assert record.levelno == (logging.ERROR if kind == "retired" else logging.WARNING)
    assert str(refusal) in record.getMessage()


# ── M1-342: a live forecast the lifecycle ledger never recorded ───────────────
#
# The state M2-713 made recoverable and nobody could see. The poll's recovery loop confirms
# the forecast in the *journal*, pushes "forecast confirmed" and posts the private comment,
# while `lifecycle_events` never records the post -- so M4-801 ingestion, which selects
# `to_status = 'submitted'`, never resolves or scores it, and the operator is told success.
#
# These drive the whole poll for M1-329's reason: "pages once" and "stops once someone
# reconciles it" are claims about a *call site* and a *throttle window*, and no test of the
# notifier in isolation can hold either up.


def _crashed_after_acceptance(case: Any) -> str:
    """Post for real in a child that dies after the server accepted. Returns the record."""
    import multiprocessing

    record_id = _prepare_version(case)
    ctx = multiprocessing.get_context("fork")
    counter, start = ctx.Value("i", 0), ctx.Event()
    child = ctx.Process(
        target=_process_submit, args=(case[1], case[2].raw, record_id, counter, start, True)
    )
    child.start()
    start.set()
    child.join(20)
    assert child.exitcode == 7 and counter.value == 1
    assert case[0].execute("SELECT count(*) FROM submission_attempts").fetchone()[0] == 0
    case[2].posts = 1  # The platform state the child's accepted POST left behind.
    return record_id


def _clocked(
    monkeypatch: pytest.MonkeyPatch, config: Any, state: Path, start: datetime | None = None
) -> tuple[_Pushes, list]:
    """`_recording`, with the notifier's throttle clock under the test's control.

    The clock has to be injectable rather than advanced by `monkeypatch`ing `utcnow`, because
    the window this is about is the notifier's, and `Notifier` reads its own `clock`.

    ``start`` defaults to now, which is right for a test that only ever steps *across* a window.
    A test that must keep several polls *inside* one window has to say where in the window it
    begins -- see `_window_start` below.
    """
    import httpx

    from whiskeyjack_bot.notify import Notifier

    pushes = _Pushes()
    instant = [utcnow() if start is None else start]
    monkeypatch.setattr(
        whiskeyjack_tournament,
        "build_notifier",
        lambda _config: Notifier(
            client=httpx.Client(transport=httpx.MockTransport(pushes)),
            topic_url="https://ntfy.invalid/wj-fake-topic-0001",
            state_root=state,
            secret_names=tuple(config.secret_env_var_names()),
            clock=lambda: instant[0],
        ),
    )
    return pushes, instant


def _window_start(event: str, *, offset: timedelta = timedelta(0)) -> datetime:
    """The instant an event's current throttle window opened, plus ``offset``.

    `Notifier._stamp_path` keys on a **tumbling** window -- `floor(epoch / seconds)` -- so where
    in the window a test begins decides how many windows its polls span. Anchoring is what makes
    "twelve polls, one page" a statement about the window length rather than about the hour of
    day the suite happened to run in: from wall-clock now, a run starting in the last 55 minutes
    of a UTC day straddles the boundary and pages twice. Round 1 caught that as a non-blocking
    observation; the arithmetic was reproduced before this was written.
    """
    from whiskeyjack_bot.notify import _WINDOW_SECONDS

    window = _WINDOW_SECONDS[event]
    opened = (int(utcnow().timestamp()) // window) * window
    return datetime.fromtimestamp(opened, tz=timezone.utc) + offset


def test_a_live_forecast_the_ledger_never_recorded_pages_and_clears_once_reconciled(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The acceptance criterion, driven through a real process death and real polls.

    The shape of the assertions is the point, and it is built against this project's recurring
    vacuous-test defect. "The alert clears after reconciliation" is only a claim if the alert
    would otherwise still be firing, so the middle poll -- a day later, nothing reconciled --
    has to page *again*. Without it, the final silence is satisfied just as well by the throttle,
    or by an alert wired to a transition that can only ever fire once, and the test would be
    asserting nothing about reconciliation at all.
    """
    from whiskeyjack_bot.lifecycle import current_status
    from whiskeyjack_bot.submission_reconcile import reconcile_unrecorded_post

    conn, config, platform, *_ = case
    record_id = _crashed_after_acceptance(case)
    pushes, instant = _clocked(monkeypatch, config, tmp_path / "notify-state")

    # One poll. The journal confirms and comments, exactly as it does on the live worker...
    first = poll(case)
    assert first["forecast_confirmed"] == first["comment_completed"] == 1
    assert first["unresolved"] == 0, "the journal is satisfied; that is why this state is silent"
    assert current_status(conn, record_id) == "approved"

    # ...and this is what says so: a count in `tournament status`, and one push naming it.
    assert first["unrecorded_posts"] == 1
    paged = pushes.matching("missing from the ledger")
    assert len(paged) == 1
    assert record_id in paged[0]["body"]
    assert str(platform.raw["question"]["id"]) in paged[0]["body"]

    # Nothing was written to the lifecycle ledger and nothing was posted for it.
    assert conn.execute("SELECT count(*) FROM submission_attempts").fetchone()[0] == 0
    assert current_status(conn, record_id) == "approved"
    assert platform.posts == 1

    # A day later, still unreconciled: it pages again. This is the discriminator -- without it
    # the silence below would be indistinguishable from a throttled or a once-only alert.
    instant[0] += timedelta(hours=25)
    second = poll(case)
    assert second["unrecorded_posts"] == 1
    assert len(pushes.matching("missing from the ledger")) == 2

    # The operator records the post. One GET, no POST.
    reconcile_unrecorded_post(
        conn,
        config,
        record_id=record_id,
        observed_by="chris",
        note="the question page shows our 35%",
        poster=platform,
        sleep=lambda _: None,
    )
    assert current_status(conn, record_id) == "submitted"

    # And the alert stops -- in a fresh window, so silence is the condition clearing.
    instant[0] += timedelta(hours=25)
    third = poll(case)
    assert third["unrecorded_posts"] == 0
    assert len(pushes.matching("missing from the ledger")) == 2
    assert platform.posts == 1


def test_an_unrecorded_forecast_polled_every_five_minutes_pages_once(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An hour of five-minute polls on one unrecorded post is one page, not twelve.

    The clock is the notifier's and is advanced per poll, so this distinguishes the day-long
    window from the 30-minute incident window: under 1800 seconds the same hour pages twice.

    Anchored to the window's own start, so the hour cannot straddle a tumbling-window boundary
    and the claim is about the window length rather than the time of day the suite ran.
    """
    _conn, config, *_ = case
    _crashed_after_acceptance(case)
    pushes, instant = _clocked(
        monkeypatch, config, tmp_path / "notify-state", start=_window_start("unrecorded_post")
    )
    for _ in range(12):
        poll(case)
        instant[0] += timedelta(minutes=5)
    assert len(pushes.matching("missing from the ledger")) == 1


def test_an_hour_of_polls_across_a_window_boundary_pages_twice(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The other side of the anchor, pinned rather than left as the flake it used to be.

    A tumbling window is a deliberate choice in `notify.py` -- a sliding one would need
    read-then-write and reintroduce the race `os.link` closes -- and its documented cost is that
    two pushes can land either side of a boundary. Starting the same twelve polls 55 minutes
    before the boundary makes that cost visible and deterministic, where before it arrived as a
    ~4% chance of the test above going red for reasons that had nothing to do with the code.
    """
    _conn, config, *_ = case
    _crashed_after_acceptance(case)
    pushes, instant = _clocked(
        monkeypatch,
        config,
        tmp_path / "notify-state",
        start=_window_start("unrecorded_post", offset=timedelta(days=1) - timedelta(minutes=55)),
    )
    for _ in range(12):
        poll(case)
        instant[0] += timedelta(minutes=5)
    assert len(pushes.matching("missing from the ledger")) == 2, (
        "a duplicate across a boundary is the tumbling window's documented cost, and a "
        "duplicate alert is a far better failure than a lost one"
    )


def test_an_ordinary_confirmed_forecast_never_pages_as_unrecorded(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The happy path, through resolution and scoring, is silent -- and that is not free.

    The criterion says "its lifecycle status is not submitted". Implemented literally that is a
    false-positive generator: `_LEGAL_TRANSITIONS` moves a healthy record submitted -> resolved
    -> scored, so the first ingest would page for every forecast the worker ever posted. Twenty
    of them stand on the live ledger. This walks a record all the way to `scored` and asserts
    silence at each step, which a current-status predicate fails at the second.
    """
    from whiskeyjack_bot.lifecycle import current_status
    from whiskeyjack_bot.resolution_ingest import ingest_resolutions
    from whiskeyjack_bot.score_records import score_records

    conn, config, platform, *_ = case
    pushes, instant = _clocked(monkeypatch, config, tmp_path / "notify-state")

    result = poll(case)
    assert result["forecast_confirmed"] == 1 and result["unrecorded_posts"] == 0
    (record_id,) = [row[0] for row in conn.execute("SELECT record_id FROM forecast_records")]
    assert current_status(conn, record_id) == "submitted"

    # A copy, so the poll below still discovers the ordinary open question.
    resolved = copy.deepcopy(platform.raw)
    resolved["question"]["status"] = "resolved"
    resolved["question"]["resolution"] = "yes"
    assert [r.record_id for r in ingest_resolutions(conn, lambda _post: resolved)] == [record_id]
    assert current_status(conn, record_id) == "resolved"
    instant[0] += timedelta(hours=25)
    assert poll(case)["unrecorded_posts"] == 0

    assert [r.status for r in score_records(conn)] == ["appended"]
    assert current_status(conn, record_id) == "scored"
    instant[0] += timedelta(hours=25)
    assert poll(case)["unrecorded_posts"] == 0
    assert pushes.matching("missing from the ledger") == []


def test_the_unrecorded_page_names_the_record_and_nothing_the_platform_does_not_show(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """ntfy is a third party (M1-329), and a title is transmitted (M1-334 round 1).

    The rationale is walked out of the stored record rather than named, so the assertion
    survives the forecast schema growing a field; a check against one known sentence would only
    prove that sentence is absent.
    """
    conn, config, *_ = case
    record_id = _crashed_after_acceptance(case)
    pushes, _instant = _clocked(monkeypatch, config, tmp_path / "notify-state")
    poll(case)
    (paged,) = pushes.matching("missing from the ledger")

    assert paged["priority"] == "high"
    assert paged["title"] == "whiskeyjack: a live forecast is missing from the ledger"
    assert str(config.metaculus.tournament.id) not in paged["title"]
    assert config.model.name not in paged["body"]
    assert str(config.storage.artifact_root) not in paged["body"]

    stored = json.loads(
        conn.execute(
            "SELECT record_json FROM forecast_records WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
    )

    def strings(value: Any) -> Any:
        if isinstance(value, dict):
            for item in value.values():
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)
        elif isinstance(value, str) and len(value) > 24:
            yield value

    # The record id is deliberately in the body -- it is what `reconcile-submission` takes --
    # so the walk is of everything else the record stores.
    leaked = [text for text in strings(stored) if text != record_id and text in paged["body"]]
    assert leaked == [], "the reasoning never becomes public and must not leave the machine"


def test_each_unrecorded_record_pages_separately(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The throttle subject is the record, so a second record in the same window also pages.

    Driven at the helper rather than through two polls because the fixture's tournament holds
    one question: what a constant `subject=` at the call site would break is exactly this, and
    a single-record poll cannot see it.
    """
    from whiskeyjack_bot.notify import notifier_context
    from whiskeyjack_bot.submission_reconcile import UnrecordedConfirmedPost

    _conn, config, *_ = case
    pushes, _instant = _clocked(monkeypatch, config, tmp_path / "notify-state")
    found = (
        UnrecordedConfirmedPost(record_id="wj-record-one", question_id=45754),
        UnrecordedConfirmedPost(record_id="wj-record-two", question_id=45764),
    )
    with notifier_context(whiskeyjack_tournament.build_notifier(config)):
        whiskeyjack_tournament._notify_unrecorded_posts(found)
        whiskeyjack_tournament._notify_unrecorded_posts(found)
    paged = pushes.matching("missing from the ledger")
    assert len(paged) == 2, "two records page; the same two again inside the window do not"
    assert {"wj-record-one", "wj-record-two"} == {
        entry.record_id for entry in found if any(entry.record_id in p["body"] for p in paged)
    }


def test_the_unrecorded_alert_also_fires_on_the_spending_hold_exit(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``run_once`` has two exits, and the early one does not skip the recovery loop.

    A spending hold stops purchases, not the pending-intent loop that confirms a forecast in
    the journal -- so the state this alert is about is reachable on that exit too, and an alert
    hooked only to the normal return would be silent for it. The digest makes the same argument
    two tests above; this is the same claim for the page that matters more.
    """
    _conn, config, *_ = case
    _crashed_after_acceptance(case)
    append(case[0], "restored_spending_hold", "42:32977", {})
    pushes, _instant = _clocked(monkeypatch, config, tmp_path / "notify-state")
    held = poll(case)
    assert held["spending_held"] and held["unrecorded_posts"] == 1
    assert len(pushes.matching("missing from the ledger")) == 1


def test_the_poll_passes_the_derived_conversion_record_to_the_post(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """M1-508 (D45): the worker hands ``post_approved_forecast`` exactly the conversion
    record the payload derivation produced, which is what lands beside the posted CDF.

    The harness question is binary, which has no conversion, so the derivation's result is
    replaced with a sentinel and the real post is called without it; only the wiring is
    under test here. ``tests/unit/test_submission_live.py`` covers what is written.
    """
    import dataclasses

    import whiskeyjack_bot.tournament as worker

    sentinel = {"sentinel": "m1-508"}
    real_derive = worker.authorized_payload
    monkeypatch.setattr(
        worker,
        "authorized_payload",
        lambda record, *, calibration: dataclasses.replace(
            real_derive(record, calibration=calibration), conversion=sentinel
        ),
    )
    seen: list[Any] = []
    real_post = worker.post_approved_forecast

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("conversion", "argument not passed"))
        return real_post(*args, **{**kwargs, "conversion": None})

    monkeypatch.setattr(worker, "post_approved_forecast", spy)
    result = poll(case)
    assert result["forecast_confirmed"] == 1
    assert seen == [sentinel]


# -- M1-366: questions this worker will never answer page at once, once per question ------


class _DeferringPlatform(Platform):
    """The case's binary question plus extra open questions of a type v1 defers (D21)."""

    def __init__(self, raw: dict[str, Any], extra: list[Any]):
        super().__init__(raw)
        self.extra = extra

    def get_all_open_questions_from_tournament(self, project: int, **kwargs: Any) -> list[Any]:
        return [*super().get_all_open_questions_from_tournament(project, **kwargs), *self.extra]


# A title that must never reach a push (D58): pushes carry ids, URLs built from them and our
# own codes only.
_SENTINEL_TITLE = "[SENTINEL-TITLE-M1-366] never in a push"


def _date_question(question_id: int | None, post_id: int | None) -> Any:
    from forecasting_tools.data_models.questions import DateQuestion

    question = DateQuestion(
        question_text=_SENTINEL_TITLE,
        lower_bound=datetime(2026, 1, 1, tzinfo=timezone.utc),
        upper_bound=datetime(2027, 1, 1, tzinfo=timezone.utc),
        open_lower_bound=False,
        open_upper_bound=False,
    )
    question.id_of_question = question_id
    question.id_of_post = post_id
    return question


def _deferring_poll(case: Any, extra: list[Any]) -> dict[str, Any]:
    conn, config, platform, news, model = case
    deferring = _DeferringPlatform(platform.raw, extra)
    return run_once(
        conn,
        config,
        client=deferring,
        poster=platform,
        news_client=news,
        web_client=object(),
        forecaster=model,
    )


def _unanswerable_rows(conn: Any) -> list[tuple[str, dict[str, Any]]]:
    return [
        (scope, json.loads(data))
        for scope, data in conn.execute(
            "SELECT scope, data FROM tournament_events WHERE kind='question_unanswerable' "
            "ORDER BY seq"
        )
    ]


def test_a_deferred_type_pages_urgent_once_and_records_one_row(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC10. Before M1-366 a deferral was logged and dropped, leaving no trace (RUNBOOK R5).

    The second poll runs on a FRESH throttle directory, so its silence is the ledger row's
    doing and not the notifier window's -- the T-907 lesson `_recording` documents.
    """
    conn, config, _platform, _news, _model = case
    first = _recording(monkeypatch, config, tmp_path / "first")
    _deferring_poll(case, [_date_question(77001, 76001)])

    pages = first.matching("QUESTION UNANSWERABLE")
    assert len(pages) == 1
    assert pages[0]["title"] == "whiskeyjack: QUESTION UNANSWERABLE (unsupported_type)"
    assert pages[0]["priority"] == "urgent"
    assert pages[0]["tags"] == "rotating_light"
    assert "32977:77001" in pages[0]["body"]
    assert "https://www.metaculus.com/questions/76001/" in pages[0]["body"]
    assert "detail=deferred_v1_type" in pages[0]["body"]
    rows = _unanswerable_rows(conn)
    assert [scope for scope, _ in rows] == ["32977:77001"]
    assert rows[0][1]["reason"] == "unsupported_type"
    assert rows[0][1]["post_id"] == 76001

    again = _recording(monkeypatch, config, tmp_path / "second")
    _deferring_poll(case, [_date_question(77001, 76001)])
    assert again.matching("QUESTION UNANSWERABLE") == []
    assert len(_unanswerable_rows(conn)) == 1
    for push in [*first.sent, *again.sent]:
        assert "SENTINEL" not in push["title"] + push["body"]


def test_a_deferral_with_no_usable_id_pages_without_a_row(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No scope means no row to de-dup on; the notifier's day window is the backstop."""
    conn, config, _platform, _news, _model = case
    pushes = _recording(monkeypatch, config, tmp_path / "first")
    _deferring_poll(case, [_date_question(None, None)])

    pages = pushes.matching("QUESTION UNANSWERABLE")
    assert len(pages) == 1 and pages[0]["priority"] == "urgent"
    assert "no usable question id" in pages[0]["body"]
    assert _unanswerable_rows(conn) == []
    # Same throttle directory: the backstop window holds it to one page.
    _deferring_poll(case, [_date_question(None, None)])
    assert len(pushes.matching("QUESTION UNANSWERABLE")) == 1


def test_an_unanswered_question_inside_the_close_margin_pages_once(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AC10: first reached inside the five-minute margin, so it is skipped -- and lost."""
    conn, config, platform, _news, _model = case
    platform.raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(minutes=3)).isoformat()
    first = _recording(monkeypatch, config, tmp_path / "first")
    assert poll(case)["heartbeat"]["skipped"] == 1

    pages = first.matching("QUESTION UNANSWERABLE")
    assert len(pages) == 1
    assert pages[0]["title"] == "whiskeyjack: QUESTION UNANSWERABLE (close_margin)"
    assert pages[0]["priority"] == "urgent"
    question_id = platform.raw["question"]["id"]
    post_id = platform.raw["id"]
    assert f"32977:{question_id}" in pages[0]["body"]
    assert f"https://www.metaculus.com/questions/{post_id}/" in pages[0]["body"]
    assert platform.posts == 0

    again = _recording(monkeypatch, config, tmp_path / "second")
    poll(case)
    assert again.matching("QUESTION UNANSWERABLE") == []
    assert len(_unanswerable_rows(conn)) == 1


def test_an_answered_question_reaching_its_close_margin_is_silent(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every answered question passes through the close-margin skip once: never a page."""
    conn, config, platform, _news, _model = case
    assert poll(case)["forecast_confirmed"] == 1
    platform.raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(minutes=3)).isoformat()
    pushes = _recording(monkeypatch, config, tmp_path / "close")
    poll(case)
    assert pushes.matching("QUESTION UNANSWERABLE") == []
    assert _unanswerable_rows(conn) == []


def test_a_blocked_question_reaching_its_close_margin_is_silent(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """It already paged urgently with its real reason when it was blocked."""
    conn, config, platform, news, _model = case
    news.stale = True
    blocked = _recording(monkeypatch, config, tmp_path / "block")
    poll(case)
    assert len(blocked.matching("question blocked")) == 1
    platform.raw["question"]["scheduled_close_time"] = (utcnow() + timedelta(minutes=3)).isoformat()
    pushes = _recording(monkeypatch, config, tmp_path / "close")
    poll(case)
    assert pushes.matching("QUESTION UNANSWERABLE") == []
    assert _unanswerable_rows(conn) == []


def test_a_question_with_no_close_time_pages_as_its_own_reason(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The same skip's other arm, equally silent before M1-366."""
    conn, config, platform, _news, _model = case
    platform.raw["question"]["scheduled_close_time"] = None
    pushes = _recording(monkeypatch, config, tmp_path / "first")
    poll(case)
    pages = pushes.matching("QUESTION UNANSWERABLE")
    assert [page["title"] for page in pages] == [
        "whiskeyjack: QUESTION UNANSWERABLE (no_close_time)"
    ]
    assert _unanswerable_rows(conn)[0][1]["reason"] == "no_close_time"


# ── M1-374: acknowledging a private comment confirmed absent ──────────────────

ACK_ACTOR = "operator-zq7"
ACK_NOTE = "Inspected the post as the bot account; no comment carries the marker zq7note"


def _stuck_comment(case: Any) -> str:
    """The live 47094 state: forecast confirmed, a comment intent, no receipt, no comment.

    The POST raises before the comment exists, exactly as live, so no later read finds it.
    Returns the record id, and asserts the poll fails both ways the live unit did.
    """
    conn, _config, platform, _news, _model = case
    platform.comment_error = TimeoutError("comment post lost zq7exc")
    first = poll(case)
    assert first["forecast_confirmed"] == 1 and first["comment_completed"] == 0
    assert first["unresolved"] == 1 and first["heartbeat"]["failures"] == 1
    (record_id,) = [
        row[0]
        for row in conn.execute(
            "SELECT DISTINCT scope FROM tournament_events WHERE kind='comment_intent'"
        )
    ]
    return str(record_id)


def _acknowledge(case: Any, record_id: str, **overrides: Any) -> dict[str, Any]:
    conn, config, platform, _news, _model = case
    arguments: dict[str, Any] = {"actor": ACK_ACTOR, "note": ACK_NOTE, "attested": True}
    arguments.update(overrides)
    return whiskeyjack_tournament.acknowledge_comment_absence(
        conn, config, platform, record_id, **arguments
    )


def _journal_size(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT count(*) FROM tournament_events").fetchone()[0])


def test_the_stuck_comment_fails_every_poll_without_an_acknowledgement(case: Any) -> None:
    """The defect as it was live: unresolved, a failed poll, and no re-post -- forever."""
    _stuck_comment(case)
    for _ in range(2):
        later = poll(case)
        assert later["unresolved"] == 1 and later["heartbeat"]["failures"] == 1
    assert case[2].comment_posts == 1


@pytest.mark.parametrize("closed", [False, True])
def test_an_acknowledged_absence_recovers_the_poll_and_is_never_posted(
    case: Any, closed: bool
) -> None:
    """AC3. Both exits recover -- `unresolved` and `heartbeat.failures` -- across several
    polls, and the recovery loop makes no call for the record: no POST and no listing.

    ``closed`` is 47094's case: the question has left discovery, so only the recovery loop
    ever sees the record.
    """
    conn, _config, platform, _news, _model = case
    record_id = _stuck_comment(case)
    result = _acknowledge(case, record_id)
    assert result["acknowledged"] is True and result["record_id"] == record_id
    platform.empty = closed
    posts, lists = platform.comment_posts, platform.list_calls
    for _ in range(3):
        later = poll(case)
        assert later["heartbeat"]["failures"] == 0
        assert later["unresolved"] == 0
        assert later["comment_absences_acknowledged"] == 1
        assert later["comment_completed"] == 0, "an acknowledgement is not a confirmed comment"
    assert platform.comment_posts == posts == 1, "never posted again"
    assert platform.list_calls == lists, "the loop makes no call for an acknowledged record"
    (row,) = [
        json.loads(data)
        for (data,) in conn.execute(
            "SELECT data FROM tournament_events WHERE kind='comment_absence_acknowledged'"
        )
    ]
    intent = json.loads(
        conn.execute(
            "SELECT data FROM tournament_events WHERE kind='comment_intent' AND scope=?",
            (record_id,),
        ).fetchone()[0]
    )
    assert row["actor"] == ACK_ACTOR and row["note"] == ACK_NOTE
    assert row["attestation"] == "metaculus_inspected_no_marker_comment"
    assert row["marker"] == f"[whiskeyjack:{record_id}]"
    assert (row["account_id"], row["post_id"]) == (intent["account_id"], intent["post_id"])
    assert row["intent_sha256"] == tournament_state.digest(intent)
    assert row["comments_listed"] == 0
    datetime.fromisoformat(row["at"])


def test_complete_comment_never_posts_an_acknowledged_record(case: Any) -> None:
    """The guard for any caller besides the loop: False, and not one poster call."""
    conn, config, _platform, _news, _model = case
    record_id = _stuck_comment(case)
    _acknowledge(case, record_id)

    class Untouchable:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError(f"poster.{name} was used")

    assert whiskeyjack_tournament.complete_comment(conn, config, Untouchable(), record_id) is False


def _refuses(case: Any, record_id: str, **overrides: Any) -> TournamentError:
    conn = case[0]
    before = _journal_size(conn)
    with pytest.raises(TournamentError) as raised:
        _acknowledge(case, record_id, **overrides)
    assert _journal_size(conn) == before, "a refusal writes nothing"
    message = str(raised.value)
    for value in (record_id, ACK_ACTOR, ACK_NOTE, "zq7"):
        if value:
            assert value not in message
    assert raised.value.__cause__ is None
    return raised.value


@pytest.mark.parametrize(
    "overrides",
    [
        {"attested": False},
        {"attested": 1},
        {"attested": "yes"},
        {"actor": ""},
        {"actor": " zq7 "},
        {"actor": "zq7\nnext"},
        {"actor": "z" * 65},
        {"actor": None},
        {"note": ""},
        {"note": "   "},
        {"note": "zq7\x00"},
        {"note": "zq7 line\nline"},
        {"note": "z" * 501},
        {"note": 7},
    ],
)
def test_malformed_operator_arguments_refuse(case: Any, overrides: dict[str, Any]) -> None:
    record_id = _stuck_comment(case)
    _refuses(case, record_id, **overrides)


@pytest.mark.parametrize(
    "spelling",
    ["", "zq7", "not-a-uuid", "upper", "braces", "hex-only"],
)
def test_a_record_id_that_is_not_a_canonical_uuid_refuses(case: Any, spelling: str) -> None:
    record_id = _stuck_comment(case)
    candidate = {
        "upper": record_id.upper(),
        "braces": "{" + record_id + "}",
        "hex-only": record_id.replace("-", ""),
    }.get(spelling, spelling)
    error = _refuses(case, candidate)
    assert "canonical" in str(error)


def test_the_boundary_lengths_are_accepted(case: Any) -> None:
    record_id = _stuck_comment(case)
    assert _acknowledge(case, record_id, actor="a" * 64, note="n" * 500)["acknowledged"]


def _fresh(conn: sqlite3.Connection, *kinds: tuple[str, dict[str, Any]]) -> str:
    """A record id unknown to the forecast store, with only the named journal rows."""
    from uuid import uuid4

    record_id = str(uuid4())
    for kind, data in kinds:
        append(conn, kind, record_id, data)
    return record_id


def _intent_for(record_id: str, account: int = 42) -> dict[str, Any]:
    return {
        "account_id": account,
        "post_id": 1,
        "text": "x",
        "is_private": True,
        "marker": f"[whiskeyjack:{record_id}]",
    }


def test_an_unknown_record_refuses(case: Any) -> None:
    conn = case[0]
    _stuck_comment(case)
    error = _refuses(case, _fresh(conn))
    assert "no confirmed forecast" in str(error)


def test_an_intent_without_a_confirmed_forecast_refuses(case: Any) -> None:
    """One half of the two-part precondition: the intent is there, the forecast is not."""
    from uuid import uuid4

    conn = case[0]
    record_id = str(uuid4())
    append(conn, "comment_intent", record_id, _intent_for(record_id))
    error = _refuses(case, record_id)
    assert "no confirmed forecast" in str(error)


def test_a_confirmed_forecast_without_an_intent_refuses(case: Any) -> None:
    """The other half: the forecast is confirmed, and no comment was ever attempted."""
    conn = case[0]
    record_id = _fresh(conn, ("forecast_confirmed", {}))
    error = _refuses(case, record_id)
    assert "no comment intent" in str(error)


def test_two_intents_refuse(case: Any) -> None:
    conn = case[0]
    record_id = _stuck_comment(case)
    append(conn, "comment_intent", record_id, _intent_for(record_id))
    assert "more than one comment intent" in str(_refuses(case, record_id))


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("comment_confirmed", "already confirmed"),
        ("comment_receipt", "returned a comment id"),
    ],
)
def test_a_confirmed_or_receipted_comment_refuses(case: Any, kind: str, expected: str) -> None:
    conn = case[0]
    record_id = _stuck_comment(case)
    append(conn, kind, record_id, {"comment_id": 1})
    assert expected in str(_refuses(case, record_id))


def test_a_second_acknowledgement_refuses(case: Any) -> None:
    record_id = _stuck_comment(case)
    _acknowledge(case, record_id)
    assert "already acknowledged" in str(_refuses(case, record_id))


@pytest.mark.parametrize(
    "intent_change",
    [
        {"account_id": "42"},
        {"post_id": None},
        {"marker": "[whiskeyjack:other]"},
        "not-an-object",
    ],
)
def test_a_malformed_intent_row_refuses_as_storage_failure(
    case: Any, intent_change: dict[str, Any] | str
) -> None:
    conn = case[0]
    _stuck_comment(case)
    from uuid import uuid4

    record_id = str(uuid4())
    intent: Any = (
        intent_change
        if isinstance(intent_change, str)
        else {**_intent_for(record_id), **intent_change}
    )
    append(conn, "forecast_confirmed", record_id, {})
    conn.execute(
        "INSERT INTO tournament_events(event_id,kind,scope,data,created_at_utc) VALUES(?,?,?,?,?)",
        (uuid4().hex, "comment_intent", record_id, json.dumps(intent), utcnow().isoformat()),
    )
    conn.commit()
    error = _refuses(case, record_id)
    assert isinstance(error, StorageFailure)


def test_an_intent_for_another_account_than_the_activation_refuses(case: Any) -> None:
    conn, _config, platform, _news, _model = case
    _stuck_comment(case)
    platform.account = 43
    from uuid import uuid4

    record_id = str(uuid4())
    append(conn, "forecast_confirmed", record_id, {})
    append(conn, "comment_intent", record_id, _intent_for(record_id, account=43))
    assert "ledger activation" in str(_refuses(case, record_id))


def test_a_different_bot_account_refuses(case: Any) -> None:
    record_id = _stuck_comment(case)
    case[2].account = 43
    assert "bot account does not match" in str(_refuses(case, record_id))


def test_an_unreadable_bot_account_refuses(case: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    record_id = _stuck_comment(case)

    def broken() -> int:
        raise requests.ConnectionError("account read zq7")

    monkeypatch.setattr(case[2], "get_current_user_id_exact", broken)
    assert "cannot read the bot account" in str(_refuses(case, record_id))


def _comment(record_id: str, **changes: Any) -> dict[str, Any]:
    comment: dict[str, Any] = {
        "id": 9,
        "on_post": 0,
        "text": f"Record: [whiskeyjack:{record_id}]",
        "author": {"id": 42},
        "is_private": True,
    }
    comment.update(changes)
    return comment


def test_a_matching_comment_refuses(case: Any) -> None:
    """AC2's purpose: it can never acknowledge a comment that exists."""
    conn, _config, platform, _news, _model = case
    record_id = _stuck_comment(case)
    post_id = json.loads(
        conn.execute("SELECT data FROM tournament_events WHERE kind='comment_intent'").fetchone()[0]
    )["post_id"]
    platform.comments = [_comment(record_id, on_post=post_id)]
    lists = platform.list_calls
    assert "marker exists" in str(_refuses(case, record_id))
    assert platform.list_calls == lists + 1, "the re-list runs on every acknowledgement"


@pytest.mark.parametrize(
    "changes",
    [{"is_private": False}, {"id": "9"}, {"author": {"id": 7}}, {"on_post": -1}],
)
def test_a_marker_comment_that_fails_the_matcher_still_refuses(
    case: Any, changes: dict[str, Any]
) -> None:
    """Stricter than the matcher: a comment carrying the marker exists, verified or not."""
    record_id = _stuck_comment(case)
    case[2].comments = [_comment(record_id, **changes)]
    assert "could not be verified" in str(_refuses(case, record_id))


def test_a_comment_on_another_record_does_not_block(case: Any) -> None:
    record_id = _stuck_comment(case)
    case[2].comments = [_comment("01a22db5-0000-7000-8000-000000000000")]
    result = _acknowledge(case, record_id)
    assert result["acknowledged"] is True
    row = json.loads(
        case[0]
        .execute("SELECT data FROM tournament_events WHERE kind='comment_absence_acknowledged'")
        .fetchone()[0]
    )
    assert row["comments_listed"] == 1


@pytest.mark.parametrize("listing", ["error", "a string", [1], [{"id": 1}, "x"], {"results": []}])
def test_an_inconclusive_re_list_refuses(case: Any, listing: Any) -> None:
    record_id = _stuck_comment(case)
    if listing == "error":
        case[2].list_error = True
    else:
        case[2].list_override = listing
    assert "inconclusive" in str(_refuses(case, record_id))


def test_a_running_worker_refuses(case: Any) -> None:
    """Under the worker lock: no poll can confirm the comment between the checks and the write."""
    record_id = _stuck_comment(case)
    config = case[1]
    with whiskeyjack_tournament.worker_lock(config.storage.sqlite_path.with_suffix(".worker.lock")):
        assert "already running" in str(_refuses(case, record_id))


def test_a_restored_ledger_refuses(case: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    record_id = _stuck_comment(case)

    def restored(*_args: Any) -> None:
        raise StorageFailure("storage restore detected; platform reconciliation required")

    monkeypatch.setattr(whiskeyjack_tournament, "check_storage", restored)
    assert isinstance(_refuses(case, record_id), StorageFailure)


def test_a_comment_confirmed_during_the_re_list_refuses(case: Any) -> None:
    """The in-transaction re-read: a row that lands after the checks blocks the write."""
    conn, _config, platform, _news, _model = case
    record_id = _stuck_comment(case)
    real = platform.list_my_comments

    def confirm_then_list(post_id: int, account_id: int, **kwargs: Any) -> list[dict[str, Any]]:
        append(conn, "comment_confirmed", record_id, {"comment_id": 1})
        return real(post_id, account_id, **kwargs)

    platform.list_my_comments = confirm_then_list  # type: ignore[method-assign]
    with pytest.raises(TournamentError, match="changed during acknowledgement"):
        _acknowledge(case, record_id)
    assert not conn.execute(
        "SELECT 1 FROM tournament_events WHERE kind='comment_absence_acknowledged'"
    ).fetchone()


def test_the_command_line_exit_code_recovers(
    case: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    """AC3/AC7 through the unit's own exit code, not only through `status()`'s count."""
    import yaml

    from whiskeyjack_bot import cli, logging_setup
    from whiskeyjack_bot.metaculus import client as metaculus_client

    _conn, config, platform, news, model = case
    record_id = _stuck_comment(case)
    path = tmp_path / "profile.yaml"
    path.write_text(yaml.safe_dump(config.model_dump(mode="json")), encoding="utf-8")
    real_run_once = whiskeyjack_tournament.run_once

    def run_with_fakes(conn: sqlite3.Connection, config: Any, **kwargs: Any) -> dict[str, Any]:
        return real_run_once(
            conn,
            config,
            client=platform,
            poster=platform,
            news_client=news,
            web_client=object(),
            forecaster=model,
            **kwargs,
        )

    monkeypatch.setattr(whiskeyjack_tournament, "run_once", run_with_fakes)
    monkeypatch.setattr(metaculus_client, "build_poster", lambda _config: platform)
    monkeypatch.setattr(logging_setup, "configure_logging", lambda _config: None)
    run = ["tournament", "run-once", "--config", str(path)]
    acknowledge = [
        "tournament",
        "acknowledge-comment-absence",
        "--config",
        str(path),
        "--record-id",
        record_id,
        "--actor",
        ACK_ACTOR,
        "--note",
        ACK_NOTE,
    ]
    assert cli.main(run) == 1
    assert cli.main(acknowledge) == 1, "without --attest-no-comment it refuses"
    refusal = capsys.readouterr().out
    assert "Tournament refused" in refusal and ACK_NOTE not in refusal
    assert cli.main([*acknowledge, "--attest-no-comment"]) == 0
    assert json.loads(capsys.readouterr().out)["acknowledged"] is True
    assert cli.main(run) == 0
    assert cli.main(run) == 0
    assert platform.comment_posts == 1


def _comment_rows(conn: sqlite3.Connection, kind: str) -> list[dict[str, Any]]:
    return [
        json.loads(data)
        for (data,) in conn.execute("SELECT data FROM tournament_events WHERE kind=?", (kind,))
    ]


def test_a_failed_comment_post_records_its_type_and_nothing_else(case: Any, caplog: Any) -> None:
    """AC4. The type, never the message, the response or the comment."""
    conn = case[0]
    with caplog.at_level(logging.WARNING, logger="whiskeyjack_bot.tournament"):
        record_id = _stuck_comment(case)
    (row,) = _comment_rows(conn, "comment_post_failed")
    assert row["error_type"] == "TimeoutError"
    assert row["cause_type"] is None and row["http_status"] is None
    assert set(row) == {"error_type", "cause_type", "http_status", "at"}
    stored = conn.execute(
        "SELECT data FROM tournament_events WHERE kind='comment_post_failed'"
    ).fetchone()[0]
    assert "zq7" not in stored and "whiskeyjack:" not in stored and record_id not in stored
    assert any("TimeoutError" in r.getMessage() for r in caplog.records)
    assert not any("zq7" in r.getMessage() for r in caplog.records)
    # A later poll does not re-post, so it does not record a second failure.
    poll(case)
    assert len(_comment_rows(conn, "comment_post_failed")) == 1


def _refused(status: int | None = 429) -> BaseException:
    """What the live poster raises when Metaculus answers a comment POST with ``status``."""
    from whiskeyjack_bot.metaculus.client import PosterContractError

    return PosterContractError(
        "Metaculus request failed; outcome may be uncertain",
        cause_type="HTTPStatusError",
        http_status=status,
    )


def _throttled_comment(case: Any) -> str:
    """The live 47615 state (2026-12-28): forecast confirmed, comment POST answered 429."""
    conn, _config, platform, _news, _model = case
    platform.comment_error = _refused()
    first = poll(case)
    assert first["unresolved"] == 1 and first["heartbeat"]["failures"] == 1
    (row,) = conn.execute(
        "SELECT DISTINCT scope FROM tournament_events WHERE kind='comment_intent'"
    ).fetchall()
    return str(row[0])


@pytest.mark.parametrize("closed", [False, True])
def test_a_throttled_comment_is_posted_again_and_the_poll_recovers(case: Any, closed: bool) -> None:
    """M1-380. ``closed`` is 47615's case: only the recovery loop sees the record."""
    conn, _config, platform, _news, model = case
    record_id = _throttled_comment(case)
    platform.comment_error, platform.empty = None, closed
    later = poll(case)
    assert later["comment_completed"] == 1 and later["unresolved"] == 0
    assert later["heartbeat"]["failures"] == 0
    assert platform.comment_posts == 2 and platform.posts == model.calls == 1
    (repost,) = _comment_rows(conn, "comment_repost")
    (intent,) = _comment_rows(conn, "comment_intent")
    assert repost["attempt"] == 2 and repost["comments_listed"] == 0
    assert repost["intent_sha256"] == tournament_state.digest(intent)
    assert set(repost) == {"attempt", "intent_sha256", "comments_listed", "at"}
    (comment,) = platform.comments
    assert comment["text"] == intent["text"] and f"[whiskeyjack:{record_id}]" in comment["text"]
    poll(case)
    assert platform.comment_posts == 2, "a confirmed comment is never posted again"


def test_reposting_stops_at_the_bound_and_leaves_the_record_to_an_operator(case: Any) -> None:
    conn, _config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    bound = whiskeyjack_tournament.MAX_COMMENT_REPOSTS
    for _ in range(bound + 3):
        assert poll(case)["unresolved"] == 1
    assert platform.comment_posts == bound + 1
    assert [row["attempt"] for row in _comment_rows(conn, "comment_repost")] == list(
        range(2, bound + 2)
    )
    # The M1-374 repair still applies: reposts share one intent.
    assert _acknowledge(case, record_id)["acknowledged"] is True
    assert poll(case)["heartbeat"]["failures"] == 0


@pytest.mark.parametrize(
    "error", [_refused(s) for s in (400, 403, 408, 425, 500, 503, None)] + [TimeoutError()]
)
def test_only_a_429_is_ever_posted_again(case: Any, error: BaseException) -> None:
    case[2].comment_error = error
    poll(case)
    case[2].comment_error = None
    assert poll(case)["unresolved"] == 1
    assert case[2].comment_posts == 1


@pytest.mark.parametrize("second", ["timeout", "no_id", "lost_response"])
def test_an_uncertain_attempt_after_a_429_ends_the_reposting(case: Any, second: str) -> None:
    """The next failure is uncertain, so what the first one said no longer decides."""
    conn, _config, platform, _news, _model = case
    _throttled_comment(case)
    platform.hide_comments = True
    if second == "timeout":
        platform.comment_error = TimeoutError()
    else:
        platform.comment_error = None
        platform.comment_response = {} if second == "no_id" else None
        platform.lose_comment_response = second == "lost_response"
    poll(case)
    assert platform.comment_posts == 2
    platform.comment_error, platform.lose_comment_response = _refused(), False
    for _ in range(2):
        assert poll(case)["unresolved"] == 1
    assert platform.comment_posts == 2
    assert len(_comment_rows(conn, "comment_repost")) == 1


def test_a_process_killed_during_a_repost_never_posts_a_third_time(case: Any) -> None:
    """The row is written before the POST, so a missing outcome reads as uncertain."""
    conn, _config, platform, _news, _model = case
    _throttled_comment(case)
    platform.comment_error = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        poll(case)
    assert platform.comment_posts == 2
    platform.comment_error = None
    assert poll(case)["unresolved"] == 1
    assert platform.comment_posts == 2


@pytest.mark.parametrize("state", ["public_marker", "unreadable", "incomplete", "not_a_list"])
def test_a_throttled_comment_is_not_reposted_unless_the_list_shows_it_absent(
    case: Any, state: str
) -> None:
    """The second witness. A comment carrying the marker that the matcher rejects still exists."""
    from whiskeyjack_bot.metaculus.client import PosterContractError

    conn, _config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    platform.comment_error = None
    if state == "public_marker":
        platform.list_override = [
            {
                "id": 7,
                "text": f"[whiskeyjack:{record_id}]",
                "author": 42,
                "on_post": 1,
                "is_private": False,
            }
        ]
    elif state == "unreadable":
        platform.list_override = [{"id": 7, "text": None}]
    elif state == "not_a_list":
        platform.list_override = ()
    else:
        real = platform.list_my_comments

        def incomplete(post_id: int, account_id: int, *, require_complete: bool = False) -> Any:
            if require_complete:
                raise PosterContractError("Metaculus comment listing is incomplete")
            return real(post_id, account_id)

        platform.list_my_comments = incomplete
    assert poll(case)["unresolved"] == 1
    assert platform.comment_posts == 1
    assert _comment_rows(conn, "comment_repost") == []


@pytest.mark.parametrize("complete_read", [False, True])
@pytest.mark.parametrize("shape", ["string_id", "public", "unreadable"])
def test_a_marker_seen_by_either_read_stops_the_repost(
    case: Any, shape: str, complete_read: bool
) -> None:
    """Review r1, B1. The poll's own read is evidence too: a comment it saw is not unseen
    because the complete listing that follows comes back empty."""
    conn, _config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    platform.comment_error = None
    seen = {
        "id": "7" if shape == "string_id" else 7,
        "text": None if shape == "unreadable" else f"[whiskeyjack:{record_id}]",
        "author": 42,
        "on_post": 1,
        "is_private": shape != "public",
    }

    def disagreeing(post_id: int, account_id: int, *, require_complete: bool = False) -> Any:
        return [seen] if require_complete is complete_read else []

    platform.list_my_comments = disagreeing
    assert poll(case)["unresolved"] == 1
    assert platform.comment_posts == 1
    assert _comment_rows(conn, "comment_repost") == []


@pytest.mark.parametrize("lost", ["timeout", "bound", "killed_before_the_row"])
def test_a_restored_backup_never_reposts_past_an_attempt_it_lost(
    case: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch, lost: str
) -> None:
    """Review r1, B2. The history lives in the ledger, and a restore rolls the ledger back. Each
    repeat therefore leaves a witness outside it, and one the restored history lacks ends the
    reposting: it can neither forget an uncertain attempt nor start the count again."""
    from whiskeyjack_bot.restore import reconcile_restored

    conn, config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    backup = tmp_path / "backup.sqlite"
    with sqlite3.connect(backup) as snapshot:
        conn.backup(snapshot)
    if lost == "bound":
        for _ in range(whiskeyjack_tournament.MAX_COMMENT_REPOSTS):
            poll(case)
    elif lost == "timeout":
        platform.comment_error = TimeoutError()
        poll(case)
    else:
        real = whiskeyjack_tournament.append

        def killed(connection: Any, kind: str, scope: str, data: Any) -> str:
            if kind == "comment_repost":
                raise KeyboardInterrupt
            return real(connection, kind, scope, data)

        with monkeypatch.context() as patch:
            patch.setattr(whiskeyjack_tournament, "append", killed)
            with pytest.raises(KeyboardInterrupt):
                poll(case)
    before = platform.comment_posts
    platform.comment_error = None
    with connect(backup) as restored:
        assert reconcile_restored(restored, config, platform)["imported_witnesses"] >= 1
        for _ in range(2):
            assert (
                whiskeyjack_tournament.complete_comment(restored, config, platform, record_id)
                is False
            )
        assert events(restored, "comment_repost", record_id) == []
    assert platform.comment_posts == before


def test_a_restored_backup_that_lost_nothing_may_still_repost(case: Any, tmp_path: Any) -> None:
    """The other half: the witness rule closes a lost attempt, not every restored ledger."""
    conn, config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    poll(case)  # one repeat, refused again, and in the backup with its witness
    backup = tmp_path / "backup.sqlite"
    with sqlite3.connect(backup) as snapshot:
        conn.backup(snapshot)
    platform.comment_error = None
    with connect(backup) as restored:
        assert whiskeyjack_tournament.complete_comment(restored, config, platform, record_id)
        assert [row["attempt"] for row in events(restored, "comment_repost", record_id)] == [2, 3]


@pytest.mark.parametrize(
    ("kind", "stored"),
    [
        ("comment_post_failed", "[]"),
        ("comment_post_failed", "7"),
        ("comment_repost", "null"),
        ("comment_intent", "[]"),
        ("comment_intent", '{"text": null}'),
        ("comment_intent", '{"text": 7}'),
        ("comment_intent", '{"text": "zq7 without its marker"}'),
        ("comment_intent", '{"account_id": true}'),
        ("comment_intent", '{"post_id": "1"}'),
        ("comment_intent", '{"marker": 7}'),
        ("comment_intent", '{"is_private": false}'),
        # Review r2: valid JSON to SQLite, infinity to Python, and a raw ValueError to the digest.
        ("comment_intent", '{"extra": 1e999}'),
        ("comment_intent", '{"extra": 1}'),
        ("comment_intent", '{"account_id": 1e999}'),
    ],
)
def test_a_malformed_stored_history_is_refused_before_anything_is_recorded_or_sent(
    case: Any, kind: str, stored: str
) -> None:
    """Review r1, B3. The journal admits any JSON, so a shape it should not hold is refused as
    ``StorageFailure`` with a constant message, never a raw ``KeyError``."""
    conn, config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    platform.comment_error = None
    if kind == "comment_repost":
        append(conn, kind, record_id, {})
    conn.execute("DROP TRIGGER tournament_events_no_update")
    if stored.startswith("{"):
        conn.execute(
            "UPDATE tournament_events SET data = json_patch(data, ?) WHERE kind = ?",
            (stored, kind),
        )
    else:
        conn.execute("UPDATE tournament_events SET data = ? WHERE kind = ?", (stored, kind))
    reposts = len(events(conn, "comment_repost", record_id))
    with pytest.raises(StorageFailure) as caught:
        whiskeyjack_tournament.complete_comment(conn, config, platform, record_id)
    assert "zq7" not in str(caught.value) and caught.value.__cause__ is None
    assert str(caught.value) == "the stored comment history is malformed; nothing posted"
    assert platform.comment_posts == 1
    assert len(events(conn, "comment_repost", record_id)) == reposts


@pytest.mark.parametrize("kind", ["comment_intent", "comment_post_failed"])
def test_a_history_nested_past_the_decoder_is_a_storage_failure(case: Any, kind: str) -> None:
    """Review r2's sibling: SQLite's JSON depth limit is above what Python's decoder reaches
    from inside a call stack, and ``RecursionError`` is not a ``ValueError``."""
    conn, config, platform, _news, _model = case
    record_id = _throttled_comment(case)
    platform.comment_error = None
    conn.execute("DROP TRIGGER tournament_events_no_update")
    conn.execute(
        "UPDATE tournament_events SET data = ? WHERE kind = ?", ("[" * 999 + "]" * 999, kind)
    )
    with pytest.raises(StorageFailure) as caught:
        whiskeyjack_tournament.complete_comment(conn, config, platform, record_id)
    assert caught.value.__suppress_context__
    assert platform.comment_posts == 1


def test_the_repost_decision_reads_the_complete_listing(case: Any) -> None:
    conn, _config, platform, _news, _model = case
    _throttled_comment(case)
    platform.comment_error = None
    seen: list[bool] = []
    real = platform.list_my_comments

    def listing(post_id: int, account_id: int, *, require_complete: bool = False) -> Any:
        seen.append(require_complete)
        return real(post_id, account_id)

    platform.list_my_comments = listing
    assert poll(case)["comment_completed"] == 1
    assert True in seen


def test_a_failed_live_comment_post_records_its_value_free_cause(case: Any) -> None:
    from whiskeyjack_bot.metaculus.client import PosterContractError

    conn = case[0]
    case[2].comment_error = PosterContractError(
        "Metaculus request failed; outcome may be uncertain",
        cause_type="HTTPStatusError",
        http_status=503,
    )
    poll(case)
    (row,) = _comment_rows(conn, "comment_post_failed")
    assert row == {
        "error_type": "PosterContractError",
        "cause_type": "HTTPStatusError",
        "http_status": 503,
        "at": row["at"],
    }


@pytest.mark.parametrize(
    "response,reason",
    [
        ({}, "no_id"),
        ({"id": "1"}, "id_not_int"),
        ({"id": None}, "id_not_int"),
        ("ok", "not_object"),
    ],
)
def test_a_comment_response_without_an_int_id_is_recorded(
    case: Any, response: Any, reason: str
) -> None:
    conn = case[0]
    case[2].comment_response = response
    result = poll(case)
    assert result["unresolved"] == 1, "the verified read still decides; nothing was created"
    (row,) = _comment_rows(conn, "comment_receipt_missing")
    assert set(row) == {"reason", "at"} and row["reason"] == reason
    assert _comment_rows(conn, "comment_receipt") == []


def test_a_receipted_comment_records_no_diagnostic(case: Any) -> None:
    conn = case[0]
    poll(case)
    assert _comment_rows(conn, "comment_receipt_missing") == []
    assert _comment_rows(conn, "comment_post_failed") == []


# Round 1: the same refusals through the real poster adapter, against mocked HTTP.


def _real_poster(monkeypatch: pytest.MonkeyPatch, user: Any, comments: Any) -> Any:
    """`SingleAttemptPoster` over a fake-token client, serving `user` and `comments`."""
    import httpx
    from forecasting_tools.helpers.metaculus_client import MetaculusClient

    from whiskeyjack_bot.metaculus.client import SingleAttemptPoster

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/users/me"):
            # What Metaculus does live: the unslashed path redirects, and httpx stops there.
            return httpx.Response(301, headers={"Location": str(request.url) + "/"})
        if request.url.path.endswith("/users/me/"):
            body = user
        else:
            # A callable serves pages by offset (round 2); anything else is every page.
            body = comments(int(request.url.params["offset"])) if callable(comments) else comments
        return httpx.Response(200, content=json.dumps(body).encode())

    real_client = httpx.Client

    def mocked(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(httpx, "Client", mocked)
    client = MetaculusClient(token="fake-token-for-tests")
    client.sleep_time_between_requests_min = 0.0
    client.sleep_jitter_seconds = 0.0
    return SingleAttemptPoster(client)


def _post_of(conn: sqlite3.Connection) -> int:
    return int(
        json.loads(
            conn.execute(
                "SELECT data FROM tournament_events WHERE kind='comment_intent'"
            ).fetchone()[0]
        )["post_id"]
    )


def _real_refuses(case: Any, poster: Any, record_id: str) -> TournamentError:
    conn, config, *_ = case
    before = _journal_size(conn)
    with pytest.raises(TournamentError) as raised:
        whiskeyjack_tournament.acknowledge_comment_absence(
            conn, config, poster, record_id, actor=ACK_ACTOR, note=ACK_NOTE, attested=True
        )
    assert _journal_size(conn) == before
    assert record_id not in str(raised.value) and ACK_NOTE not in str(raised.value)
    return raised.value


def test_a_complete_empty_listing_through_the_real_adapter_acknowledges(
    case: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The positive control for the refusals below: the shape a real negative read has."""
    conn, config, *_ = case
    record_id = _stuck_comment(case)
    poster = _real_poster(
        monkeypatch, {"id": 42}, {"count": 0, "next": None, "previous": None, "results": []}
    )
    result = whiskeyjack_tournament.acknowledge_comment_absence(
        conn, config, poster, record_id, actor=ACK_ACTOR, note=ACK_NOTE, attested=True
    )
    assert result["acknowledged"] is True


@pytest.mark.parametrize(
    "shape",
    [
        "no_text",
        "text_not_str",
        "no_next",
        "count_disagrees",
        "count_not_int",
        "count_bool",
        "count_negative",
        "count_dropped_later",
        "count_changes_later",
        "bare_array_after_count",
        "small_pages_no_count",
    ],
)
def test_an_incomplete_listing_through_the_real_adapter_refuses(
    case: Any, monkeypatch: pytest.MonkeyPatch, shape: str
) -> None:
    """Round 1, B1. Each of these read as an empty or marker-free listing and acknowledged."""
    conn = case[0]
    record_id = _stuck_comment(case)
    comment = {"id": 9, "author": {"id": 42}, "on_post": _post_of(conn), "is_private": True}
    other = {**comment, "text": "an unrelated comment"}

    def paged(first_count: int, last: dict[str, Any]) -> Any:
        # Round 2: a first page that says there are two, one of them served, then a terminal
        # page that drops or changes the count. The adapter steps by 100, so a server that
        # pages by one would hide the second comment.
        def serve(offset: int) -> dict[str, Any]:
            if offset == 0:
                return {"count": first_count, "next": "page-2", "results": [other]}
            return {"next": None, "results": [], **last}

        return serve

    comments: Any = {
        "no_text": {"count": 1, "next": None, "results": [comment]},
        "text_not_str": {"count": 1, "next": None, "results": [{**comment, "text": None}]},
        "no_next": {"count": 1, "results": []},
        "count_disagrees": {"count": 1, "next": None, "results": []},
        "count_not_int": {"count": "1", "next": None, "results": []},
        "count_bool": {"count": False, "next": None, "results": []},
        "count_negative": {"count": -1, "next": None, "results": []},
        "count_dropped_later": paged(2, {}),
        "count_changes_later": paged(2, {"count": 1}),
        "bare_array_after_count": lambda offset: (
            {"count": 2, "next": "page-2", "results": [other]} if offset == 0 else []
        ),
        # Round 4: no count anywhere, a page size of one, and the marker on the second page.
        "small_pages_no_count": lambda offset: (
            {"next": "?limit=1&offset=1", "results": [other]}
            if offset == 0
            else {"next": None, "results": [{**comment, "text": f"[whiskeyjack:{record_id}]"}]}
            if offset == 1
            else {"next": None, "results": []}
        ),
    }[shape]
    error = _real_refuses(case, _real_poster(monkeypatch, {"id": 42}, comments), record_id)
    expected = "marker exists" if shape == "small_pages_no_count" else "inconclusive"
    assert expected in str(error)


@pytest.mark.parametrize(
    "identity", [{"id": 42.5}, {"id": "42"}, {"id": True}, {}, [42], {"id": 0}]
)
def test_a_malformed_account_id_through_the_real_adapter_refuses(
    case: Any, monkeypatch: pytest.MonkeyPatch, identity: Any
) -> None:
    """Round 1, B2. The SDK's `int()` read 42.5 as account 42 and the command acknowledged."""
    record_id = _stuck_comment(case)
    poster = _real_poster(monkeypatch, identity, {"count": 0, "next": None, "results": []})
    assert "cannot read the bot account" in str(_real_refuses(case, poster, record_id))


@pytest.mark.parametrize(
    "tail",
    [
        ["--note", "Inspected", "zq7-SENTINEL"],
        ["--note", "Inspected", "--zq7-SENTINEL"],
        ["--note"],
    ],
)
def test_a_command_line_syntax_error_withholds_the_note(capsys: Any, tail: list[str]) -> None:
    """Round 1, B3. argparse named the unquoted remainder of a note in its error."""
    from whiskeyjack_bot import cli

    argv = [
        "tournament",
        "acknowledge-comment-absence",
        "--record-id",
        "01a22db5-5cb0-75b7-817a-f651e90b437a",
        "--actor",
        ACK_ACTOR,
        "--attest-no-comment",
        *tail,
    ]
    with pytest.raises(SystemExit) as raised:
        cli.main(argv)
    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert "values withheld" in captured.err
    for value in ("zq7", "SENTINEL", ACK_ACTOR, "01a22db5"):
        assert value not in captured.err and value not in captured.out


def test_the_public_parser_withholds_the_note_too(capsys: Any) -> None:
    """Round 2. `build_parser().parse_args` is a public path (the runbook test walks it)."""
    from whiskeyjack_bot.cli import build_parser

    with pytest.raises(SystemExit) as raised:
        build_parser().parse_args(
            [
                "tournament",
                "acknowledge-comment-absence",
                "--record-id",
                "01a22db5-5cb0-75b7-817a-f651e90b437a",
                "--actor",
                ACK_ACTOR,
                "--attest-no-comment",
                "--note",
                "Inspected",
                "zq7-SENTINEL",
            ]
        )
    assert raised.value.code == 2
    err = capsys.readouterr().err
    assert "values withheld" in err and "zq7" not in err


def test_a_config_path_named_like_the_command_does_not_change_another_command(
    capsys: Any,
) -> None:
    """Round 2. The decision is the parsed subcommand, never a token anywhere in argv."""
    from whiskeyjack_bot import cli

    with pytest.raises(SystemExit):
        cli.main(["tournament", "status", "--config", "acknowledge-comment-absence", "--zq7"])
    err = capsys.readouterr().err
    assert "unrecognized arguments: --zq7" in err and "values withheld" not in err


def test_another_command_keeps_argparse_s_own_message(capsys: Any) -> None:
    """The withholding is this subcommand's only, so other errors stay as specific as before."""
    from whiskeyjack_bot import cli

    with pytest.raises(SystemExit):
        cli.main(["tournament", "status", "--zq7-unknown"])
    assert "unrecognized arguments: --zq7-unknown" in capsys.readouterr().err


# --- M1-369 review round 1, B1: the poll labels its documents after the question's phases ----


def _label_rows(conn: sqlite3.Connection, label_set: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM document_labels WHERE label_set = ?", (label_set,)
        ).fetchone()[0]
    )


def _poll_documents(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM research_documents").fetchone()[0])


def test_a_poll_labels_the_documents_its_research_stored(case: Any) -> None:
    result = poll(case)
    conn = case[0]
    assert result["heartbeat"]["failures"] == 0
    stored = _poll_documents(conn)
    assert stored > 0
    labelled = conn.execute(
        "SELECT COUNT(DISTINCT document_id) FROM document_labels WHERE label_set = ?",
        ("publisher_class",),
    ).fetchone()[0]
    assert labelled == stored


@pytest.mark.parametrize("failure", ["raises", "deadline"])
def test_a_labelling_failure_or_deadline_never_fails_the_poll(
    case: Any, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Round 1, B1. Labelling ran inside the question's phase, and a deadline that fell during
    it failed the question before its research checkpoint. Now it runs after, under its own
    deadline, and neither a failure nor that deadline reaches the question."""
    import functools
    import time

    import whiskeyjack_bot.research.document_labels as document_labels

    real_load = document_labels.load_registry
    if failure == "raises":

        def broken(path: Any) -> Any:
            raise RuntimeError("zq7-registry-detail")

        monkeypatch.setattr(document_labels, "load_registry", broken)
    else:

        def slow(path: Any) -> Any:
            time.sleep(0.5)
            return real_load(path)

        monkeypatch.setattr(document_labels, "load_registry", slow)
        monkeypatch.setattr(
            document_labels,
            "label_run_documents",
            functools.partial(document_labels.label_run_documents, timeout_seconds=0.05),
        )
    result = poll(case)
    conn = case[0]
    assert result["heartbeat"]["failures"] == 0
    assert _poll_documents(conn) > 0
    assert _label_rows(conn, "publisher_class") == 0
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tournament_events WHERE kind = 'research_checkpoint'"
        ).fetchone()[0]
        >= 1
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tournament_events WHERE kind = 'question_failure'"
        ).fetchone()[0]
        == 0
    )


# --- M1-377: an ordinary lock-file failure is StorageFailure, never a raw OSError -----------

_LOCK_DETAIL = "zq7-lock-detail"  # an OSError's own text; it must reach no message or traceback


def _lock_path(config: Any) -> Path:
    return Path(config.storage.sqlite_path.with_suffix(".worker.lock"))


def _fail_lock_stage(monkeypatch: pytest.MonkeyPatch, config: Any, stage: str) -> None:
    """Simulate one ordinary failure of the lock file, as an unwritable directory, a
    permission change or an I/O error produces, and nothing else."""
    lock = _lock_path(config)
    error = OSError(5, _LOCK_DETAIL)
    if stage == "mkdir":
        real_mkdir = Path.mkdir

        def mkdir(self: Path, *args: Any, **kwargs: Any) -> None:
            if self == lock.parent:
                raise PermissionError(13, _LOCK_DETAIL)
            real_mkdir(self, *args, **kwargs)

        monkeypatch.setattr(Path, "mkdir", mkdir)
    elif stage == "open":
        real_open = Path.open

        def open_(self: Path, *args: Any, **kwargs: Any) -> Any:
            if self == lock:
                raise PermissionError(13, _LOCK_DETAIL)
            return real_open(self, *args, **kwargs)

        monkeypatch.setattr(Path, "open", open_)
    else:
        real_flock = whiskeyjack_tournament.fcntl.flock
        wanted = whiskeyjack_tournament.fcntl.LOCK_UN if stage == "unlock" else None

        def flock(stream: Any, operation: int) -> None:
            if (wanted is None and operation != whiskeyjack_tournament.fcntl.LOCK_UN) or (
                operation == wanted
            ):
                raise error
            real_flock(stream, operation)

        monkeypatch.setattr(whiskeyjack_tournament.fcntl, "flock", flock)


_STAGE_MESSAGE = {
    "mkdir": "cannot open the tournament worker lock",
    "open": "cannot open the tournament worker lock",
    "flock": "cannot take the tournament worker lock",
    "unlock": "cannot release the tournament worker lock",
}


def _assert_storage_failure(raised: BaseException, stage: str) -> None:
    import traceback

    assert type(raised) is StorageFailure
    # Constant, the path included, and exactly the one for the stage that failed: M1-325
    # persists a TournamentError's text as the question's failure reason, and
    # test_question_failure_reason's source scan holds every raise to a constant.
    assert str(raised) == _STAGE_MESSAGE[stage]
    assert raised.__cause__ is None and raised.__suppress_context__
    rendered = "".join(traceback.format_exception(type(raised), raised, raised.__traceback__))
    assert _LOCK_DETAIL not in str(raised) and _LOCK_DETAIL not in rendered


def _call_run_once(case: Any) -> Any:
    return poll(case)


def _call_reconcile_restored(case: Any) -> Any:
    from whiskeyjack_bot.restore import reconcile_restored

    conn, config, platform, _news, _model = case
    return reconcile_restored(conn, config, platform)


def _call_acknowledge(case: Any) -> Any:
    return _acknowledge(case, _stuck_comment(case))


@pytest.mark.parametrize("stage", ["mkdir", "open", "flock"])
@pytest.mark.parametrize(
    "call",
    [_call_run_once, _call_reconcile_restored, _call_acknowledge],
    ids=["run_once", "reconcile_restored", "acknowledge_comment_absence"],
)
def test_a_lock_file_failure_reaches_every_caller_as_storage_failure(
    case: Any, monkeypatch: pytest.MonkeyPatch, stage: str, call: Any
) -> None:
    """M1-377. Only lock contention was turned into a TournamentError; every other OSError
    from creating the directory, opening the file or taking the lock escaped raw, and the
    CLI then printed only its type name."""
    if call is _call_acknowledge:
        record_id = _stuck_comment(case)
        _fail_lock_stage(monkeypatch, case[1], stage)
        with pytest.raises(TournamentError) as raised:
            _acknowledge(case, record_id)
    else:
        _fail_lock_stage(monkeypatch, case[1], stage)
        with pytest.raises(TournamentError) as raised:
            call(case)
    _assert_storage_failure(raised.value, stage)


def test_contention_keeps_its_refusal_and_is_not_a_storage_failure(case: Any) -> None:
    with whiskeyjack_tournament.worker_lock(_lock_path(case[1])):
        with pytest.raises(
            TournamentError, match="^a tournament worker is already running$"
        ) as raised:
            poll(case)
    assert type(raised.value) is TournamentError


def test_an_unlock_failure_after_a_completed_body_is_storage_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lock = tmp_path / "ledger.worker.lock"

    class _Config:
        class storage:
            sqlite_path = tmp_path / "ledger.sqlite3"

    _fail_lock_stage(monkeypatch, _Config, "unlock")
    with pytest.raises(TournamentError) as raised:
        with whiskeyjack_tournament.worker_lock(lock):
            pass
    _assert_storage_failure(raised.value, "unlock")


def test_an_unlock_failure_never_replaces_the_bodys_own_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the file releases the lock regardless; the error the caller needs is the one
    the body raised, not the unlock's."""
    lock = tmp_path / "ledger.worker.lock"

    class _Config:
        class storage:
            sqlite_path = tmp_path / "ledger.sqlite3"

    _fail_lock_stage(monkeypatch, _Config, "unlock")
    with pytest.raises(StorageFailure, match="^the body's own failure$"):
        with whiskeyjack_tournament.worker_lock(lock):
            raise StorageFailure("the body's own failure")
    # The lock was released by the close: a second holder takes it at once.
    monkeypatch.undo()
    with whiskeyjack_tournament.worker_lock(lock):
        pass
