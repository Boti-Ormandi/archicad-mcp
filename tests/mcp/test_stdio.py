"""Subprocess tests for the installed MCP stdio console entry point."""

from __future__ import annotations

import json
import os
import queue
import subprocess
import sysconfig
import threading
from contextlib import suppress
from pathlib import Path
from typing import Any

import pytest
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters, stdio_client


def _console_script() -> Path:
    name = "archicad-mcp.exe" if os.name == "nt" else "archicad-mcp"
    return Path(sysconfig.get_path("scripts")) / name


def _isolated_child_environment(root: Path) -> dict[str, str]:
    return {
        "ARCHICAD_MCP_OFFLINE": "1",
        "ARCHICAD_MCP_AUTO_UPDATE": "0",
        "LOCALAPPDATA": str(root),
        "XDG_CACHE_HOME": str(root),
        "HOME": str(root),
        "USERPROFILE": str(root),
        "PYTHONPATH": "",
        "PYTHONNOUSERSITE": "1",
        "PYTHONSAFEPATH": "1",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "protocol_version"),
    [("auto", "2026-07-28"), ("legacy", "2025-11-25")],
)
async def test_installed_console_serves_modern_and_legacy_clients(
    mode: str,
    protocol_version: str,
    tmp_path: Path,
) -> None:
    """Public SDK clients exercise the exact active console script in both protocol eras."""
    parameters = StdioServerParameters(
        command=str(_console_script()),
        cwd=tmp_path,
        env=_isolated_child_environment(tmp_path),
    )

    stderr_path = tmp_path / "server-stderr.log"
    with stderr_path.open("w+", encoding="utf-8") as stderr:
        async with Client(
            stdio_client(parameters, errlog=stderr),
            mode=mode,
            read_timeout_seconds=30,
        ) as client:
            assert client.protocol_version == protocol_version

            tools = {tool.name: tool for tool in (await client.list_tools()).tools}
            assert set(tools) == {"list_instances", "get_docs", "get_properties", "execute_script"}
            assert all(tool.output_schema is not None for tool in tools.values())
            description = tools["execute_script"].description or ""
            assert "local_user" in description
            assert "not hostile-code isolation" in description
            assert "destructive" in description

            instances = await client.call_tool("list_instances")
            assert not instances.is_error
            assert isinstance(instances.structured_content["result"], list)

            doc = await client.call_tool("get_docs", {"command": "native:API.GetProductInfo"})
            assert not doc.is_error
            assert doc.structured_content["id"] == "native:API.GetProductInfo"
            assert "version" in doc.structured_content["command"]["returns"]["properties"]


def test_installed_console_raw_legacy_framing_eof_and_stdout_cleanliness(
    tmp_path: Path,
) -> None:
    """The exact console launcher emits only framed JSON and exits after stdin EOF."""
    protocol_version = "2024-11-05"
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "stdio-smoke", "version": "test"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    process = subprocess.Popen(
        [_console_script()],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=tmp_path,
        env={**os.environ, **_isolated_child_environment(tmp_path)},
    )
    stdin = process.stdin
    stdout = process.stdout
    stderr_stream = process.stderr
    assert stdin is not None
    assert stdout is not None
    assert stderr_stream is not None

    stdout_lines: list[str] = []
    stderr_parts: list[str] = []
    responses: queue.Queue[str | None] = queue.Queue()

    def read_stdout() -> None:
        try:
            for line in stdout:
                stdout_lines.append(line)
                responses.put(line)
        finally:
            responses.put(None)

    def read_stderr() -> None:
        stderr_parts.append(stderr_stream.read())

    stdout_thread = threading.Thread(target=read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=read_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    failure: Exception | None = None
    initialize_response: dict[str, Any] | None = None
    forced_cleanup = False
    try:
        stdin.write(json.dumps(messages[0]) + "\n")
        stdin.flush()
        response_line = responses.get(timeout=30)
        if response_line is None:
            raise EOFError("stdout closed before the initialize response")
        initialize_response = json.loads(response_line)

        for message in messages[1:]:
            stdin.write(json.dumps(message) + "\n")
        stdin.flush()
        stdin.close()
        process.wait(timeout=30)
    except Exception as caught:
        failure = caught
    finally:
        if not stdin.closed:
            try:
                stdin.close()
            except OSError as caught:
                if failure is None:
                    failure = caught
        if failure is not None and process.poll() is None:
            with suppress(subprocess.TimeoutExpired):
                process.wait(timeout=2)
        if process.poll() is None:
            forced_cleanup = True
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)

    stderr = "".join(stderr_parts)
    if failure is not None:
        raise AssertionError(
            f"console exchange failed ({type(failure).__name__}: {failure}); "
            f"returncode={process.returncode}; forced_cleanup={forced_cleanup}; "
            f"stdout={''.join(stdout_lines)!r}; stderr={stderr!r}"
        ) from failure

    wire_messages: list[dict[str, Any]] = [json.loads(line) for line in stdout_lines]
    assert process.returncode == 0, stderr
    assert initialize_response is not None
    assert not stdout_thread.is_alive()
    assert not stderr_thread.is_alive()
    assert len(wire_messages) == 2
    assert wire_messages[0] == initialize_response
    assert [message["id"] for message in wire_messages] == [1, 2]
    assert wire_messages[0]["result"]["protocolVersion"] == protocol_version
    assert "tools" in wire_messages[1]["result"]
