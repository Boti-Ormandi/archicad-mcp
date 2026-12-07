"""Real local-user worker execution and failure contracts."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

import pytest

from archicad_mcp.scripting.executor import ScriptExecutor


async def test_worker_executes_async_code_and_captures_output_without_truncation() -> None:
    script = """
import asyncio
import os
import sys
await asyncio.sleep(0)
os.write(1, b"raw stdout\\n")
os.write(2, b"raw stderr\\n")
print("captured stdout")
print("captured stderr", file=sys.stderr)
result = list(range(1000))
"""
    response = await ScriptExecutor().run(script, 19723, timeout_seconds=None)

    assert response.success is True
    assert response.result == list(range(1000))
    assert response.stdout.splitlines() == ["raw stdout", "captured stdout"]
    assert response.stderr.splitlines() == ["raw stderr", "captured stderr"]
    assert response.execution_model == "local_user"
    assert response.error_code is None


@pytest.mark.parametrize(
    ("script", "error_code", "message"),
    [
        ("x =\n", "syntax_error", "SyntaxError"),
        ("value = 1 / 0\nresult = value", "runtime_error", "ZeroDivisionError"),
        ("result = {1, 2, 3}", "result_not_json", "Script result is not JSON-compatible"),
        ("import os\nos._exit(7)", "worker_exit", "exited abnormally with code 7"),
    ],
)
async def test_worker_reports_distinct_failures_without_internal_paths(
    script: str,
    error_code: str,
    message: str,
) -> None:
    response = await ScriptExecutor().run(script, 19723)

    assert response.success is False
    assert response.result is None
    assert response.error_code == error_code
    assert response.error is not None
    assert message in response.error
    if error_code in {"syntax_error", "runtime_error"}:
        assert "Line 1" in response.error
        assert "worker.py" not in response.error
        assert "executor.py" not in response.error


async def test_cpu_loop_times_out() -> None:
    response = await ScriptExecutor().run("while True:\n    pass", 19723, timeout_seconds=0.1)
    assert response.success is False
    assert response.error_code == "timeout"
    assert response.error == "Script timed out after 0.1 seconds"
    assert response.execution_time_ms < 5000


async def test_cancellation_terminates_exact_owned_child(monkeypatch: pytest.MonkeyPatch) -> None:
    original_create = asyncio.create_subprocess_exec
    owned: list[asyncio.subprocess.Process] = []
    child_started = asyncio.Event()

    async def capture_create(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        process = await original_create(*args, **kwargs)
        owned.append(process)
        child_started.set()
        return process

    monkeypatch.setattr(asyncio, "create_subprocess_exec", capture_create)
    task = asyncio.create_task(
        ScriptExecutor().run(
            "import asyncio\nawait asyncio.sleep(60)\nresult = 'late'",
            19723,
            timeout_seconds=None,
        )
    )
    await asyncio.wait_for(child_started.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(owned) == 1
    assert owned[0].returncode is not None


async def test_worker_start_failure_does_not_expose_os_details(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = r"E:\private\python.exe"

    async def fail_create(*args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        raise FileNotFoundError(secret)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail_create)
    response = await ScriptExecutor().run("result = 1", 19723)
    assert response.success is False
    assert response.error_code == "worker_start"
    assert response.error == "Script worker could not be started"
    assert secret not in response.error


async def test_nonstandard_json_from_child_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = ScriptExecutor()
    payload = '{"success":true,"result":NaN,"stdout":"","stderr":"","error":null,"error_code":null,"execution_model":"local_user","execution_time_ms":1}'
    command = (
        sys.executable,
        "-c",
        f"import sys; sys.stdin.buffer.read(); sys.stdout.write({payload!r})",
    )
    monkeypatch.setattr(executor, "_worker_command", lambda: command)

    response = await executor.run("result = 1", 19723)
    assert response.success is False
    assert response.error_code == "worker_protocol"
    assert response.error == "Script worker returned a malformed response"


async def test_surrogate_source_returns_structured_script_failure() -> None:
    response = await ScriptExecutor().run("raise ValueError('\ud800')", 19723)
    assert response.success is False
    assert response.error_code in {"syntax_error", "runtime_error"}
    assert response.error is not None
