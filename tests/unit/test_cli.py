"""Unit tests for the Archicad MCP command-line interface."""

from __future__ import annotations

import importlib
import json
import logging
import sys
from pathlib import Path

import aiohttp
import pytest

import archicad_mcp.schemas.cache as schema_cache_module
from archicad_mcp import __version__, cli
from archicad_mcp.core.manager import ConnectionManager
from archicad_mcp.schemas import SchemaCache
from archicad_mcp.schemas import cache_store as cs
from archicad_mcp.schemas.cache_store import atomically_replace
from tests.unit.test_direct_updater import cache_document_bytes


@pytest.fixture(autouse=True)
def isolated_cache_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the OS user-cache root at a per-test directory."""
    root = tmp_path / "cache-root"
    root.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    return root


@pytest.fixture(autouse=True)
def clean_update_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ARCHICAD_MCP_OFFLINE", raising=False)
    monkeypatch.delenv("ARCHICAD_MCP_AUTO_UPDATE", raising=False)


def forbid_network_sessions(monkeypatch: pytest.MonkeyPatch) -> None:
    class _NoNetwork:
        def __init__(self, *args: object, **kwargs: object) -> None:
            raise AssertionError("this command must never open a network session")

    monkeypatch.setattr(aiohttp, "ClientSession", _NoNetwork)


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as version_exit:
        cli.main(["--version"])
    version_output = capsys.readouterr()
    assert version_exit.value.code == 0
    assert version_output.out == f"archicad-mcp {__version__}\n"
    assert version_output.err == ""


def test_doctor_reports_no_archicad_and_corrupt_cache(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def no_archicad() -> dict[str, object]:
        return {
            "status": "warning",
            "code": "ARCHICAD_NOT_FOUND",
            "message": "No Archicad found for test.",
            "ports": [],
            "tapir_ports": [],
            "native_only_ports": [],
        }

    monkeypatch.setattr(cli, "_discover_local_archicad", no_archicad)
    cs.schema_cache_dir().mkdir(parents=True)
    cs.snapshot_path().write_bytes(b"{corrupt garbage")

    assert cli.main(["doctor", "--json"]) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["status"] == "warning"
    assert {check["code"] for check in payload["checks"]} >= {
        "SCHEMA_CACHE_ERROR",
        "ARCHICAD_NOT_FOUND",
    }
    assert "corrupt garbage" not in output


def _packaged_version() -> str:
    snapshot = Path(__file__).resolve().parents[2] / "src/archicad_mcp/schemas/tapir.json"
    return json.loads(snapshot.read_text(encoding="utf-8"))["_metadata"]["provider_version"]


def test_doctor_reports_cached_snapshot_readable_without_claiming_active(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cached_version = _packaged_version()
    document_bytes, _inputs = cache_document_bytes(version=cached_version)
    cs.schema_cache_dir().mkdir(parents=True)
    atomically_replace(cs.snapshot_path(), document_bytes)

    assert cli.main(["doctor", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    cache_check = payload["checks"][2]
    assert cache_check["code"] == "SCHEMA_CACHE_OK"
    assert cache_check["status"] == "ok"
    message = str(cache_check["message"])
    assert cached_version in message
    assert "active" not in message.lower()


def _file_snapshot(root: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}


def test_setup_is_output_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    sentinel = tmp_path / "client.json"
    sentinel.write_text("unchanged", encoding="utf-8")
    before = _file_snapshot(tmp_path)
    monkeypatch.chdir(tmp_path)

    assert cli.main(["setup"]) == 0

    output = capsys.readouterr().out
    after = _file_snapshot(tmp_path)
    assert before == after
    json_start = output.index("{")
    snippet, _end = json.JSONDecoder().raw_decode(output[json_start:])
    assert snippet == {
        "mcpServers": {
            "archicad": {
                "command": "uvx",
                "args": ["archicad-mcp"],
            }
        }
    }


def test_config_reports_effective_settings_without_network(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forbid_network_sessions(monkeypatch)
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    monkeypatch.setenv("ARCHICAD_MCP_AUTO_UPDATE", "0")

    assert cli.main(["config", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["execution_model"] == "local_user"
    assert payload["transport"] == "stdio"
    assert payload["update_environment"] == {
        "auto_update": {"enabled": False, "error": None},
        "offline": True,
    }


def test_config_reports_invalid_update_environment_as_bounded_nulls(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "yes")
    monkeypatch.setenv("ARCHICAD_MCP_AUTO_UPDATE", "2")

    assert cli.main(["config", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    environment = payload["update_environment"]
    assert environment["offline"] is None
    assert environment["auto_update"]["enabled"] is None
    assert (
        environment["auto_update"]["error"] == "ARCHICAD_MCP_AUTO_UPDATE must be exactly '0' or '1'"
    )
    assert "yes" not in capsys.readouterr().out


def test_schemas_status_is_local_only_even_with_stale_state(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forbid_network_sessions(monkeypatch)
    cs.schema_cache_dir().mkdir(parents=True)
    cs.store_check_state(cs.CheckState(release_etag='"stale"'))

    assert cli.main(["schemas", "status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    version = _packaged_version()
    assert payload["packaged_version"] == version
    assert payload["active"] == {"origin": "packaged", "version": version}
    assert payload["cache"]["present"] is False
    assert payload["cache"]["error"] is None
    assert payload["check_state"]["etag_present"] is True


def test_schemas_status_surfaces_corrupt_cache_as_packaged_fallback(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cs.schema_cache_dir().mkdir(parents=True)
    cs.snapshot_path().write_bytes(b"{corrupt")

    assert cli.main(["schemas", "status", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["cache"]["present"] is False
    assert payload["cache"]["error"] == "malformed_tapir_json"
    assert payload["active"]["origin"] == "packaged"


def test_schemas_update_honors_offline_before_any_network(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forbid_network_sessions(monkeypatch)
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")

    assert cli.main(["schemas", "update", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload == {"status": "offline-network-forbidden", "error": None}
    assert not cs.snapshot_path().exists()


def test_schemas_update_reports_invalid_environment_as_bounded_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    forbid_network_sessions(monkeypatch)
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "maybe")

    assert cli.main(["schemas", "update", "--json"]) == 1

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "failed"
    assert payload["error"] == "ARCHICAD_MCP_OFFLINE must be exactly '0' or '1'"
    assert "maybe" not in capsys.readouterr().out


def test_schemas_reset_deletes_cached_state_but_keeps_permanent_lock(
    capsys: pytest.CaptureFixture[str],
) -> None:
    cs.schema_cache_dir().mkdir(parents=True)
    cs.snapshot_path().write_bytes(b"{stale snapshot")
    cs.store_check_state(cs.CheckState(last_outcome="updated", release_etag='"e"'))
    permanent_lock = cs.acquire_cache_lock(timeout=10.0)
    cs.release_cache_lock(permanent_lock)
    assert cs.cache_lock_path().exists()

    assert cli.main(["schemas", "reset", "--json"]) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "reset"
    assert payload["removed"] == ["check-state.json", "tapir.json"]
    assert not cs.snapshot_path().exists()
    assert not cs.check_state_path().exists()
    assert cs.cache_lock_path().exists(), "the permanent lock file is never deleted"
    assert cs.read_cached_snapshot().cached is None, "reset is the intentional downgrade"


def test_doctor_json_does_not_expose_import_or_schema_exception_text(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = r"C:\Users\private\project\schema.json"

    def fail_import(_: str) -> object:
        raise ImportError(secret)

    def fail_schema(_: object) -> None:
        raise OSError(secret)

    async def no_archicad() -> dict[str, object]:
        return {
            "status": "warning",
            "code": "ARCHICAD_NOT_FOUND",
            "message": "No Archicad found for test.",
            "ports": [],
            "tapir_ports": [],
            "native_only_ports": [],
        }

    monkeypatch.setattr(importlib, "import_module", fail_import)
    monkeypatch.setattr(SchemaCache, "load_embedded", fail_schema)
    monkeypatch.setattr(cli, "_discover_local_archicad", no_archicad)

    assert cli.main(["doctor", "--json"]) == 1

    output = capsys.readouterr().out
    payload = json.loads(output)
    assert secret not in output
    assert payload["checks"][0]["code"] == "PACKAGE_IMPORT_ERROR"
    assert "ImportError" in payload["checks"][0]["message"]
    assert payload["checks"][1]["code"] == "SCHEMA_READ_ERROR"
    assert "OSError" in payload["checks"][1]["message"]


def test_doctor_missing_embedded_schema_warnings_do_not_expose_paths(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    schema_dir = Path(schema_cache_module.__file__).resolve().parent
    tapir_path = schema_dir / "tapir.json"
    builtin_path = schema_dir / "builtin.json"
    original_exists = Path.exists

    def hide_embedded_schemas(path: Path) -> bool:
        if path.name in {"tapir.json", "builtin.json"}:
            return False
        return original_exists(path)

    async def no_archicad() -> dict[str, object]:
        return {
            "status": "warning",
            "code": "ARCHICAD_NOT_FOUND",
            "message": "No Archicad found for test.",
            "ports": [],
            "tapir_ports": [],
            "native_only_ports": [],
        }

    monkeypatch.setattr(Path, "exists", hide_embedded_schemas)
    monkeypatch.setattr(cli, "_discover_local_archicad", no_archicad)

    logger = schema_cache_module.logger
    original_level = logger.level
    handler = logging.StreamHandler(sys.stderr)
    logger.addHandler(handler)
    logger.setLevel(logging.WARNING)
    try:
        assert cli.main(["doctor", "--json"]) == 1
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)

    captured = capsys.readouterr()
    for output in (captured.out, captured.err):
        assert str(schema_dir) not in output
        assert str(tapir_path) not in output
        assert str(builtin_path) not in output
    assert "Embedded Tapir schema is missing" in captured.err
    assert "Embedded builtin schema is missing" in captured.err


async def test_discovery_error_does_not_expose_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = r"C:\Users\private\Archicad\connection.json"

    async def fail_scan(_: object) -> None:
        raise OSError(secret)

    monkeypatch.setattr(ConnectionManager, "scan_and_connect", fail_scan)

    check = await cli._discover_local_archicad()
    assert check["code"] == "ARCHICAD_DISCOVERY_ERROR"
    assert "OSError" in str(check["message"])
    assert secret not in str(check["message"])
