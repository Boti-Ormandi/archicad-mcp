"""Schema activation, discovery interleaving and lifespan cancellation."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from mcp.client import Client

import archicad_mcp.server as server
from archicad_mcp.core.connection import ArchicadConnection
from archicad_mcp.core.manager import ConnectionManager
from archicad_mcp.schemas import cache_store as cs
from archicad_mcp.schemas import updater as upd
from archicad_mcp.schemas.github_release import FetchOutcome
from tests.unit.test_direct_updater import FakeGitHub, cache_document_bytes, routes_for, source_js


@pytest.fixture(autouse=True)
def cache_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.delenv("ARCHICAD_MCP_OFFLINE", raising=False)
    monkeypatch.delenv("ARCHICAD_MCP_AUTO_UPDATE", raising=False)

    async def no_archicad(_: ConnectionManager) -> None:
        pass

    monkeypatch.setattr(ConnectionManager, "scan_and_connect", no_archicad)


def packaged_version() -> str:
    path = Path(__file__).parents[2] / "src/archicad_mcp/schemas/tapir.json"
    return json.loads(path.read_bytes())["_metadata"]["provider_version"]


def newer_version(version: str) -> str:
    return f"{int(version.split('.')[0]) + 1}.0.0"


async def test_offline_startup_selects_only_a_valid_newer_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    baseline = packaged_version()
    newer = newer_version(baseline)
    for cache_version, expected in (
        ("0.1.0", baseline),
        (baseline, baseline),
        (None, baseline),
        (newer, newer),
    ):
        payload = (
            b"{corrupt" if cache_version is None else cache_document_bytes(version=cache_version)[0]
        )
        cs.atomically_replace(cs.snapshot_path(), payload)
        async with Client(server.create_server()) as client:
            response = await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
            assert not response.is_error
            assert response.structured_content["provider_version"] == expected
            assert response.structured_content["provider_distribution"] == (
                "user-cache schema-cache/tapir.json"
                if expected == newer
                else "packaged archicad_mcp/schemas/tapir.json"
            )
        assert upd.schemas_status(upd.load_packaged_tapir())["active"] == {
            "origin": "cache" if expected == newer else "packaged",
            "version": expected,
        }
        assert cs.snapshot_path().read_bytes() == payload


@pytest.mark.parametrize(
    ("offline", "auto"),
    [("1", "1"), ("0", "0"), ("yes", "1"), ("0", "true")],
)
async def test_startup_does_not_schedule_for_disabled_or_invalid_update_settings(
    monkeypatch: pytest.MonkeyPatch, offline: str, auto: str
) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", offline)
    monkeypatch.setenv("ARCHICAD_MCP_AUTO_UPDATE", auto)
    calls = []

    async def unexpected_update(*args: Any, **kwargs: Any) -> upd.UpdateOutcome:
        calls.append(True)
        return upd.UpdateOutcome("current")

    monkeypatch.setattr(server, "run_update_check", unexpected_update)
    async with Client(server.create_server()) as client:
        await client.call_tool("get_docs")
    assert calls == []
    assert not cs.snapshot_path().exists()


async def test_accepted_update_reprojects_latest_discovery_without_another_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    baseline = packaged_version()
    candidate = newer_version(baseline)
    accepted, proceed = asyncio.Event(), asyncio.Event()
    fake = FakeGitHub(routes_for(candidate))
    calls = []

    async def gated_update(
        packaged: upd.PackagedTapir, session: aiohttp.ClientSession, **kwargs: Any
    ) -> upd.UpdateOutcome:
        calls.append(True)
        outcome = await upd.run_update_check(packaged, session, fetch=fake, **kwargs)
        accepted.set()
        await proceed.wait()
        return outcome

    stage = "initial"

    async def discover(manager: ConnectionManager) -> None:
        manager.connections.clear()
        if stage == "gone":
            return
        manager.connections[19723] = ArchicadConnection(
            19723,
            manager.session,
            {"version": "28.0.0", "projectName": "Native", "tapirAvailable": False},
        )
        manager.connections[19724] = ArchicadConnection(
            19724,
            manager.session,
            {
                "version": "29.0.0" if stage == "initial" else "30.0.0",
                "projectName": "Tapir",
                "tapirAvailable": stage != "unavailable",
            },
        )

    monkeypatch.setattr(server, "run_update_check", gated_update)
    monkeypatch.setattr(ConnectionManager, "scan_and_connect", discover)
    monkeypatch.setattr(ConnectionManager, "refresh", discover)
    async with Client(server.create_server()) as client:
        await asyncio.wait_for(accepted.wait(), timeout=10)
        before = (await client.call_tool("get_docs")).structured_content
        assert before["target_identity"] == "29.0.0"
        initial = (
            await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
        ).structured_content
        assert initial["provider_version"] == baseline
        assert cs.read_cached_snapshot().cached.version == candidate

        # Acceptance is durable, but a discovery refresh lands before the new view.
        stage = "available"
        await client.call_tool("list_instances")
        proceed.set()
        async with asyncio.timeout(10):
            while True:
                doc = (
                    await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
                ).structured_content
                if doc["provider_version"] == candidate:
                    break
                await asyncio.sleep(0.01)
        current = (await client.call_tool("get_docs")).structured_content
        assert current["target_identity"] == "30.0.0"
        assert current["view_revision"] != before["view_revision"]
        assert current["status"] == "tapir_available"
        assert (
            await client.call_tool("get_docs", {"command": "native:API.GetProductInfo"})
        ).structured_content["id"] == "native:API.GetProductInfo"

        stage = "unavailable"
        await client.call_tool("list_instances")
        hidden = (await client.call_tool("get_docs")).structured_content
        assert hidden["status"] == "tapir_unavailable"
        assert hidden["provider_counts"]["tapir"] == 0

        stage = "available"
        await client.call_tool("list_instances")
        restored = (
            await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
        ).structured_content
        assert restored == doc
        stage = "gone"
        await client.call_tool("list_instances")
        unknown = (await client.call_tool("get_docs")).structured_content
        assert unknown["status"] == "compatibility_unknown"
        assert (
            await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
        ).structured_content == doc

    assert calls == [True]


async def test_concurrent_close_drains_real_update_even_when_one_caller_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def hanging_fetch(url: str, maximum: int) -> FetchOutcome:
        entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelling.set()
            await release.wait()
            raise
        raise AssertionError("fetch was not cancelled")

    async def fetched_update(
        packaged: upd.PackagedTapir, session: aiohttp.ClientSession, **kwargs: Any
    ) -> upd.UpdateOutcome:
        return await upd.run_update_check(packaged, session, fetch=hanging_fetch, **kwargs)

    monkeypatch.setattr(server, "run_update_check", fetched_update)
    async with server.lifespan(server.create_server()) as state:
        await asyncio.wait_for(entered.wait(), timeout=5)
        assert cs.load_check_state().lease is not None
        original_view = state["schemas"]
        coordinator = state["coordinator"]
        first = asyncio.create_task(coordinator.close())
        try:
            await asyncio.wait_for(cancelling.wait(), timeout=5)
            second = asyncio.create_task(coordinator.close())
            first.cancel()
            await asyncio.sleep(0)
            first.cancel()
            await asyncio.sleep(0)
            assert not first.done() and not second.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(first, timeout=10)
        await asyncio.wait_for(second, timeout=10)
        assert cs.load_check_state().lease is None
        assert not cs.snapshot_path().exists()
        assert state["schemas"] is original_view


async def test_failed_automatic_candidate_warns_and_preserves_active_docs_and_cache(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    active = newer_version(packaged_version())
    previous, _ = cache_document_bytes(version=active)
    cs.atomically_replace(cs.snapshot_path(), previous)
    malformed = source_js().replace(b"#/Angle", b"https://example.invalid/secret-marker")
    fake = FakeGitHub(routes_for(newer_version(active), commands_js=malformed))
    finished = asyncio.Event()

    async def fetched_update(
        packaged: upd.PackagedTapir, session: aiohttp.ClientSession, **kwargs: Any
    ) -> upd.UpdateOutcome:
        outcome = await upd.run_update_check(packaged, session, fetch=fake, **kwargs)
        finished.set()
        return outcome

    monkeypatch.setattr(server, "run_update_check", fetched_update)
    async with Client(server.create_server()) as client:
        await asyncio.wait_for(finished.wait(), timeout=10)
        response = await client.call_tool("get_docs", {"command": "tapir:Zed"})
        assert not response.is_error
        assert response.structured_content["provider_version"] == active

    assert cs.snapshot_path().read_bytes() == previous
    assert cs.load_check_state().last_error == "external-reference"
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "Automatic schema update" in record.getMessage()
    ]
    assert len(warnings) == 1
    assert "external-reference" in warnings[0]
    assert "schemas status --json" in warnings[0]
    assert "secret-marker" not in caplog.text
