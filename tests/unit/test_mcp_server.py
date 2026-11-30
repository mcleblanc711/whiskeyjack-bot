"""The ledger MCP server (M5-809): an MCP client lists and calls every tool, offline.

Two transports. The SDK's in-memory pair drives the server in process, which is where the
error-path tests live. One test also starts ``whiskeyjack-bot mcp-serve`` as a **separate
process** and talks to it over its real standard input and output, because a server that only
works when the test builds it in process has not shown that the command works (the
witness-outside-the-program rule): stdout is the protocol channel, and one stray ``print``
would corrupt it in a way no in-process test can see.
"""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.memory import create_connected_server_and_client_session
from query_rows import SOURCE_RECORD, build_query_ledger

from tests.unit.test_ledger_query import SWEEP
from whiskeyjack_bot import cli
from whiskeyjack_bot.mcp_server import UNEXPECTED_FAILURE, build_server
from whiskeyjack_bot.query.tools import LedgerQuery

ROOT = Path(__file__).resolve().parents[2]
CANARY = "sk-mcp-canary-5809"


@pytest.fixture(scope="module")
def mcp_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = build_query_ledger(tmp_path_factory.mktemp("mcp-template") / "ledger.sqlite3")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    return path


def _session_run(query: LedgerQuery, body: Any) -> Any:
    async def main() -> Any:
        async with create_connected_server_and_client_session(build_server(query)) as client:
            return await body(client)

    return anyio.run(main)


def test_a_client_lists_every_tool_with_a_schema_and_read_only_hints(mcp_template: Path) -> None:
    async def body(client: ClientSession) -> Any:
        return await client.list_tools()

    listed = _session_run(LedgerQuery(mcp_template), body)
    names = [tool.name for tool in listed.tools]
    assert names == [
        "find_forecasts",
        "get_forecast",
        "forecast_sources",
        "forecast_outcome",
        "question_history",
        "attribution_summary",
    ]
    for tool in listed.tools:
        assert tool.inputSchema["type"] == "object"
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.openWorldHint is False


def test_a_client_calls_every_tool_and_reads_the_same_object_twice(mcp_template: Path) -> None:
    async def body(client: ClientSession) -> list[Any]:
        return [await client.call_tool(name, arguments) for name, arguments in SWEEP]

    results = _session_run(LedgerQuery(mcp_template), body)
    for (name, _), result in zip(SWEEP, results, strict=True):
        assert result.isError is False, name
        (content,) = result.content
        assert json.loads(content.text) == result.structuredContent
        assert result.structuredContent["tool"] == name


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("get_forecast", {"record_id": CANARY}),
        ("find_forecasts", {CANARY: True}),
        ("find_forecasts", {"limit": CANARY}),
        ("get_forecast", {"record_id": 7}),
        (CANARY, {}),
    ],
)
def test_a_refusal_is_an_error_result_that_echoes_nothing(
    mcp_template: Path, name: str, arguments: dict[str, Any]
) -> None:
    async def body(client: ClientSession) -> Any:
        return await client.call_tool(name, arguments)

    result = _session_run(LedgerQuery(mcp_template), body)
    assert result.isError is True
    (content,) = result.content
    assert content.text.startswith("refused: ")
    assert CANARY not in content.text


def test_an_unexpected_failure_is_answered_by_a_constant(
    mcp_template: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simulates a bug in a tool body: the exception's text must not reach the client."""

    def broken(self: LedgerQuery, name: object, arguments: object) -> dict[str, Any]:
        raise RuntimeError(CANARY)

    monkeypatch.setattr(LedgerQuery, "call", broken)

    async def body(client: ClientSession) -> Any:
        return await client.call_tool("find_forecasts", {})

    result = _session_run(LedgerQuery(mcp_template), body)
    assert result.isError is True
    assert result.content[0].text == UNEXPECTED_FAILURE


# --- the command, as a separate process ----------------------------------------------------


def _config(tmp_path: Path, ledger: Path) -> Path:
    data = copy.deepcopy(yaml.safe_load((ROOT / "config.example.yaml").read_text("utf-8")))
    data["model"]["name"] = "openrouter/test-model"
    data["storage"]["sqlite_path"] = str(ledger)
    data["storage"]["artifact_root"] = str(tmp_path / "data" / "artifacts")
    data["storage"]["export_root"] = str(tmp_path / "data" / "exports")
    data["logging"]["file"] = str(tmp_path / "data" / "logs" / "bot.jsonl")
    data["forecast"]["prompt_path"] = str(ROOT / "prompts" / "forecaster.md")
    data["retrieval"]["social"]["account_allowlist_path"] = str(ROOT / "config" / "x_accounts.yaml")
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def test_the_command_serves_over_its_own_stdio(mcp_template: Path, tmp_path: Path) -> None:
    ledger = tmp_path / "data" / "bot.sqlite3"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(mcp_template.read_bytes())
    config = _config(tmp_path, ledger)
    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "whiskeyjack_bot.cli", "mcp-serve", "--config", str(config)],
        cwd=str(ROOT),
    )

    async def main() -> tuple[list[str], Any, Any]:
        # A deadline, so a corrupted protocol fails the test instead of hanging the suite.
        async with (
            stdio_client(parameters) as (read, write),
            ClientSession(read, write, read_timeout_seconds=timedelta(seconds=60)) as client,
        ):
            await client.initialize()
            listed = await client.list_tools()
            # compare_arms imports the pinned SDK lazily, and that import prints warnings; the
            # call after it shows the session survives. What reached stdout is checked byte for
            # byte by the raw test below: this client skips a non-JSON line silently.
            arms = await client.call_tool("compare_arms", {"source": "shadow"})
            result = await client.call_tool("forecast_sources", {"record_id": SOURCE_RECORD})
            return [tool.name for tool in listed.tools], arms, result

    names, arms, result = anyio.run(main)
    assert names[-1] == "compare_arms", "a configured server also serves compare_arms"
    assert arms.isError is False
    assert arms.structuredContent["report"]["d62_comparison"] is False
    assert result.isError is False
    assert result.structuredContent["counts"]["uncited"] == 1
    assert not (tmp_path / "data" / "logs").exists(), "the command writes no log file"


def _protocol_message(line: str) -> Any:
    try:
        return json.loads(line)
    except ValueError:
        pytest.fail("a line that is not a JSON-RPC message reached the protocol channel")


def test_stdout_carries_json_rpc_and_nothing_else(mcp_template: Path, tmp_path: Path) -> None:
    """Every byte the command writes to stdout is a JSON-RPC message.

    Read raw rather than through the SDK client, because that client drops a line that is not
    JSON without failing: a stray ``print``, or an SDK warning reaching stdout, passed the test
    above when the mutation was tried (2026-11-30). A stricter client would fail on that line.
    ``compare_arms`` goes first because its lazy import is what prints warnings.
    """
    ledger = tmp_path / "data" / "bot.sqlite3"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(mcp_template.read_bytes())
    config = _config(tmp_path, ledger)
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "compare_arms", "arguments": {"source": "shadow"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "forecast_sources", "arguments": {"record_id": SOURCE_RECORD}},
        },
    ]
    process = subprocess.Popen(
        [sys.executable, "-m", "whiskeyjack_bot.cli", "mcp-serve", "--config", str(config)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        cwd=ROOT,
        # Unbuffered, so a stray write reaches the pipe when it happens. Buffered, a short one
        # is lost at exit -- the SDK's stdio wrapper closes the shared buffer first -- and the
        # mutation check passed for that reason; a long one would still land mid-stream.
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    assert process.stdin is not None and process.stdout is not None
    # A deadline, so a server that stops answering fails the test instead of hanging the suite.
    watchdog = threading.Timer(120, process.kill)
    watchdog.start()
    lines: list[str] = []
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
        answered: set[int] = set()
        while answered != {1, 2, 3}:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line)
            parsed = _protocol_message(line)
            if isinstance(parsed, dict) and "id" in parsed:
                answered.add(parsed["id"])
        # Then everything else until EOF: stdout to a pipe is block-buffered, so a stray line
        # can sit in the buffer and only reach the pipe when the process exits. Stopping at the
        # last answer would never see it (the first version of this test did exactly that).
        process.stdin.close()
        lines.extend(process.stdout.read().splitlines(keepends=True))
        process.wait(timeout=60)
    finally:
        watchdog.cancel()
        process.kill()
    assert answered == {1, 2, 3}
    for line in lines:
        message = _protocol_message(line)
        assert message["jsonrpc"] == "2.0"
        assert "error" not in message
        assert message.get("result", {}).get("isError") in (None, False)


def test_a_missing_ledger_is_refused_on_stderr_with_stdout_left_clean(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, tmp_path / "absent" / "bot.sqlite3")
    assert cli.main(["mcp-serve", "--config", str(config)]) == cli.EXIT_REFUSED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no ledger database" in captured.err
    assert not (tmp_path / "absent").exists()


def test_a_missing_experiment_store_is_refused_before_serving(
    mcp_template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path, mcp_template)
    argv = ["mcp-serve", "--config", str(config), "--experiment-store", str(tmp_path / "x.db")]
    assert cli.main(argv) == cli.EXIT_REFUSED
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no experiment store" in captured.err
