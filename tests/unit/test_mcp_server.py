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
import errno
import io
import json
import logging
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

from tests.unit import test_paired_report as _paired
from tests.unit.test_ledger_query import CONFIGURED_SWEEP, SWEEP
from whiskeyjack_bot import cli
from whiskeyjack_bot.mcp_server import (
    UNEXPECTED_FAILURE,
    WITHHELD_DIAGNOSTIC,
    build_server,
    withhold_diagnostics,
)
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


def test_a_configured_client_lists_and_calls_all_seven_tools(mcp_template: Path) -> None:
    """AC7 on the configured server, compare_arms included (round 1, B4)."""

    async def body(client: ClientSession) -> tuple[Any, list[Any]]:
        listed = await client.list_tools()
        return listed, [
            await client.call_tool(name, arguments) for name, arguments in CONFIGURED_SWEEP
        ]

    listed, results = _session_run(LedgerQuery(mcp_template, config=_paired._config()), body)
    names = [tool.name for tool in listed.tools]
    assert len(names) == 7 and names[-1] == "compare_arms"
    assert {name for name, _ in CONFIGURED_SWEEP} == set(names)
    for (name, _), result in zip(CONFIGURED_SWEEP, results, strict=True):
        assert result.isError is False, name
        assert json.loads(result.content[0].text) == result.structuredContent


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


class _FirstWriteFails(io.StringIO):
    """A stderr whose first write fails as a full disk does, and whose later writes succeed."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False

    def write(self, text: str) -> int:
        if not self.failed:
            self.failed = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(text)


@pytest.mark.parametrize(
    ("logger_name", "message", "args"),
    [
        (
            "mcp.server.lowlevel.server",
            "Tool '%s' not listed, no validation will be performed",
            True,
        ),
        ("root", f"Failed to validate request: input_value='{CANARY}'", False),
    ],
)
def test_a_failed_diagnostic_write_does_not_fall_back_to_the_raw_record(
    monkeypatch: pytest.MonkeyPatch, logger_name: str, message: str, args: bool
) -> None:
    """Round 2, B2: ``Handler.handleError`` prints the record's message and arguments.

    Simulates a reachable condition -- stderr failing once, as on a full disk -- around the
    two shapes the SDK logs: a lazy ``%s`` argument and a pre-formatted f-string.
    """
    stream = _FirstWriteFails()
    monkeypatch.setattr(sys, "stderr", stream)
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    try:
        withhold_diagnostics()
        logger = root if logger_name == "root" else logging.getLogger(logger_name)
        logger.warning(message, *((CANARY,) if args else ()))
        logger.warning("a second, healthy write")
    finally:
        root.handlers[:], level = saved
        root.setLevel(level)
        logging.captureWarnings(False)
    assert stream.failed, "vacuity guard: the first write did fail"
    assert CANARY not in stream.getvalue()
    assert WITHHELD_DIAGNOSTIC in stream.getvalue(), "the healthy write still went through"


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
    """Every byte on stdout is a JSON-RPC message, and no request value reaches either stream.

    Read raw rather than through the SDK client, because that client drops a line that is not
    JSON without failing: a stray ``print``, or an SDK warning reaching stdout, passed the test
    above when the mutation was tried (2026-11-30). A stricter client would fail on that line.
    ``compare_arms`` goes first because its lazy import is what prints warnings.

    Requests 4-6 are a client's ordinary mistakes carrying a canary: an unknown tool name,
    arguments that are not an object, and a wrong-typed argument. The SDK's own diagnostics
    quote such requests (``Tool '<name>' not listed``, ``Failed to validate request: <e>``);
    round 1 (B2) found them on stderr, so stderr is read and checked too.
    """
    ledger = tmp_path / "data" / "bot.sqlite3"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(mcp_template.read_bytes())
    config = _config(tmp_path, ledger)

    def call(identifier: int, name: str, arguments: Any) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": identifier,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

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
        call(2, "compare_arms", {"source": "shadow"}),
        call(3, "forecast_sources", {"record_id": SOURCE_RECORD}),
        call(4, CANARY, {}),
        call(5, "find_forecasts", CANARY),
        call(6, "find_forecasts", {"limit": CANARY}),
    ]
    expected = {1, 2, 3, 4, 5, 6}
    process = subprocess.Popen(
        [sys.executable, "-m", "whiskeyjack_bot.cli", "mcp-serve", "--config", str(config)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=ROOT,
        # Unbuffered, so a stray write reaches the pipe when it happens. Buffered, a short one
        # is lost at exit -- the SDK's stdio wrapper closes the shared buffer first -- and the
        # mutation check passed for that reason; a long one would still land mid-stream.
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    assert process.stdin is not None and process.stdout is not None
    assert process.stderr is not None
    stderr_chunks: list[str] = []
    # Drained concurrently, so a chatty stderr can never fill its pipe and stall the server.
    drain = threading.Thread(target=lambda: stderr_chunks.append(process.stderr.read()))
    drain.start()
    # A deadline, so a server that stops answering fails the test instead of hanging the suite.
    watchdog = threading.Timer(120, process.kill)
    watchdog.start()
    lines: list[str] = []
    answers: dict[int, dict[str, Any]] = {}
    try:
        for message in messages:
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
        while set(answers) != expected:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line)
            parsed = _protocol_message(line)
            if isinstance(parsed, dict) and "id" in parsed:
                answers[parsed["id"]] = parsed
        # Then everything else until EOF: stdout to a pipe is block-buffered, so a stray line
        # can sit in the buffer and only reach the pipe when the process exits. Stopping at the
        # last answer would never see it (the first version of this test did exactly that).
        process.stdin.close()
        lines.extend(process.stdout.read().splitlines(keepends=True))
        process.wait(timeout=60)
        drain.join(timeout=60)
    finally:
        watchdog.cancel()
        process.kill()
    assert set(answers) == expected
    for line in lines:
        message = _protocol_message(line)
        assert message["jsonrpc"] == "2.0"
        assert CANARY not in line
    for identifier in (1, 2, 3):
        assert "error" not in answers[identifier]
        assert answers[identifier]["result"].get("isError") in (None, False)
    for identifier in (4, 5, 6):
        answer = answers[identifier]
        assert "error" in answer or answer["result"]["isError"] is True, identifier
    stderr = "".join(stderr_chunks)
    assert CANARY not in stderr
    assert WITHHELD_DIAGNOSTIC in stderr, "vacuity guard: the SDK did log, and it was withheld"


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
