"""An id Metaculus sends as anything but a positive integer is refused (M1-379).

Every case goes through the configured client and the pinned SDK's own fetch and parser, because
the defect is in what that parser hands over: its lax integer coercion turns a JSON ``true`` into question 1.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import requests
import yaml
from forecasting_tools import MetaculusQuestion
from forecasting_tools.helpers.metaculus_client import MetaculusClient

from whiskeyjack_bot.config import validate_config_data
from whiskeyjack_bot.metaculus import client as client_module
from whiskeyjack_bot.metaculus.client import (
    QuestionIdentityError,
    build_client,
    require_exact_ids,
)
from whiskeyjack_bot.questions.normalize import normalize_questions

REPO_ROOT = Path(__file__).resolve().parents[2]

QUESTION: dict[str, Any] = {
    "id": 901,
    "title": "Will it?",
    "type": "binary",
    "status": "open",
    "label": "",
    "description": "d",
    "resolution_criteria": "r",
    "fine_print": "f",
    "open_time": "2026-12-01T00:00:00Z",
    "scheduled_close_time": "2027-01-05T00:00:00Z",
    "scheduled_resolve_time": "2027-01-06T00:00:00Z",
    "my_forecasts": {"latest": None},
}
POST: dict[str, Any] = {
    "id": 501,
    "title": "Parent",
    "status": "open",
    "published_at": "2026-12-01T00:00:00Z",
    "nr_forecasters": 1,
    "forecasts_count": 1,
    "projects": {"default_project": {"id": 33234}, "category": [], "tournament": []},
}
# What the SDK accepts and turns into an integer, or passes through as a useless one.
COERCED = [True, False, 901.0, "901", " 901 ", 0, -1]


def config_data() -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((REPO_ROOT / "config.example.yaml").read_text("utf-8"))
    data["model"]["name"] = "openrouter/test-model"
    return data


class Response:
    status_code = 200
    ok = True
    text = ""

    def __init__(self, body: object) -> None:
        self.content = json.dumps(body).encode()

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Any:
        return json.loads(self.content)


@contextmanager
def platform(post: dict[str, Any]) -> Iterator[MetaculusClient]:
    """The configured client, against a Metaculus that holds one post."""

    def get(url: str, *args: Any, params: Any = None, **kwargs: Any) -> Response:
        if not url.endswith("/posts/"):
            return Response(post)
        first = not (params or {}).get("offset")
        return Response({"count": 1, "results": [post] if first else []})

    config = validate_config_data(config_data())
    pacing = {"request_spacing_seconds": 0.0, "request_jitter_seconds": 0.0}
    config = config.model_copy(update={"metaculus": config.metaculus.model_copy(update=pacing)})
    with pytest.MonkeyPatch.context() as patched:
        patched.setenv(config.metaculus.token_env, "not-a-token")
        patched.setattr(requests, "get", get)
        yield build_client(config)


def fetch(route: str, post: dict[str, Any]) -> list[MetaculusQuestion]:
    """The two public calls every live path uses: the worker's list, and one post by id."""
    with platform(post) as client:
        if route == "list":
            return client.get_all_open_questions_from_tournament(33234)
        found = client.get_question_by_post_id(501, group_question_mode="unpack_subquestions")
        return found if isinstance(found, list) else [found]


def single(**question: Any) -> dict[str, Any]:
    return {**POST, "question": {**QUESTION, **question}}


def group(first: object, **question: Any) -> dict[str, Any]:
    members = [
        {**QUESTION, "id": first, "label": "A", **question},
        {**QUESTION, "id": 902, "label": "B"},
    ]
    shared = {"fine_print": "f", "description": "d", "resolution_criteria": "r"}
    return {**POST, "group_of_questions": {"id": 7, **shared, "questions": members}}


ROUTES = pytest.mark.parametrize("route", ["list", "post"])
DATE: dict[str, Any] = {
    "type": "date",
    "scaling": {"range_min": 1767225600, "range_max": 1798761600, "zero_point": None},
    "open_lower_bound": False,
    "open_upper_bound": False,
}


@ROUTES
def test_valid_payloads_are_unchanged(route: str) -> None:
    (only,) = normalize_questions(fetch(route, single())).questions
    assert (only.question_id, only.post_id) == (901, 501)
    members = normalize_questions(fetch(route, group(901))).questions
    assert [(m.question_id, m.post_id) for m in members] == [(901, 501), (902, 501)]
    (event,) = normalize_questions(fetch(route, single(**DATE))).deferrals
    assert (event.question_id, event.post_id) == (901, 501)


@ROUTES
@pytest.mark.parametrize("value", COERCED, ids=repr)
@pytest.mark.parametrize("field", ["question", "post", "group_member", "group_post", "deferred"])
def test_an_id_that_is_not_a_positive_integer_is_refused(
    field: str, value: object, route: str
) -> None:
    """``deferred``: the worker writes a deferred question's id to the ledger, so an unsupported
    question sent as ``true`` would have been recorded against question 1."""
    payload = {
        "question": single(id=value),
        "post": {**single(), "id": value},
        "group_member": group(value),
        "group_post": {**group(901), "id": value},
        "deferred": single(**DATE, id=value),
    }[field]
    with pytest.raises(QuestionIdentityError) as caught:
        fetch(route, payload)
    kind = "post" if field.endswith("post") else "question"
    assert str(caught.value) == f"a fetched {kind}'s id is not a positive integer"
    assert caught.value.__cause__ is None and caught.value.__context__ is None


@ROUTES
@pytest.mark.parametrize("value", [True, 902.0, "902", None], ids=repr)
@pytest.mark.parametrize("status", ["open", "closed"])
def test_a_member_the_sdk_would_drop_or_collide_is_still_checked(
    route: str, value: object, status: str
) -> None:
    """The SDK drops a closed member before it returns, and refuses two ids that coerce to one
    number with its own error. The payload it keeps holds the bad id either way."""
    payload = group(value, status=status)
    if value is True:
        payload["group_of_questions"]["questions"][1]["id"] = 1
    with pytest.raises(QuestionIdentityError, match="fetched question's id"):
        fetch(route, payload)


def test_a_page_with_one_bad_post_is_refused_whole_and_the_next_page_is_not() -> None:
    page = [single(), {**single(id=True), "id": 502}, {**single(id=903), "id": 503}]

    def get(url: str, *args: Any, **kwargs: Any) -> Response:
        return Response({"results": page})

    with platform(single()) as client, pytest.MonkeyPatch.context() as patched:
        patched.setattr(requests, "get", get)
        with pytest.raises(QuestionIdentityError) as caught:
            client.get_all_open_questions_from_tournament(33234)
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        page.pop(1)
        found = client.get_all_open_questions_from_tournament(33234)
    assert [question.id_of_question for question in found] == [901, 903]


@pytest.mark.parametrize(
    "post",
    [
        None,
        [],
        {},
        {"question": {"id": 901}},
        {"id": 501, "question": {}},
        {"id": 501, "question": []},
        {"id": 501, "conditional": {"id": True}},
        {"id": 501, "group_of_questions": {"questions": [{"id": 901}, None]}},
    ],
)
def test_a_post_with_a_missing_or_misshapen_id_is_refused(post: object) -> None:
    with pytest.raises(QuestionIdentityError):
        require_exact_ids(post)


@pytest.mark.parametrize("name", sorted(client_module._EXPECTED_PARSE_PARAMETERS))
def test_an_sdk_without_the_overridden_methods_fails_the_import_guard(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setattr(MetaculusClient, name, lambda self, renamed: None)
    with pytest.raises(client_module.PosterContractError, match=name):
        client_module._assert_ids_are_checked_before_parsing()
    monkeypatch.delattr(MetaculusClient, name)
    with pytest.raises(client_module.PosterContractError, match=name):
        client_module._assert_ids_are_checked_before_parsing()


def test_the_fetch_command_refuses_with_a_sentence(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from whiskeyjack_bot import cli
    from whiskeyjack_bot.metaculus import fetch as fetch_module

    def refuse(*args: object) -> None:
        raise QuestionIdentityError("a fetched post's id is not a positive integer")

    monkeypatch.setattr(fetch_module, "fetch_open_questions_live", refuse)
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.yaml"
    data = config_data()
    data["logging"]["file"] = str(tmp_path / "bot.jsonl")
    config.write_text(yaml.safe_dump(data), encoding="utf-8")
    monkeypatch.setattr(cli, "_load_verified_config", lambda path: validate_config_data(data))
    assert cli.main(["questions", "fetch", "--config", str(config), "--live"]) == 2
    assert "a fetched post's id is not a positive integer" in capsys.readouterr().out
