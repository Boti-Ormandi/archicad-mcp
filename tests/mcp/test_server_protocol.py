"""Focused protocol tests for the native MCP SDK v2 server."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from mcp.client import Client

from archicad_mcp import server as server_module
from archicad_mcp.core.connection import ArchicadConnection
from archicad_mcp.core.manager import ConnectionManager
from archicad_mcp.schemas import updater as upd
from archicad_mcp.schemas.github_release import FetchOutcome
from tests.loopback import loopback
from tests.unit.test_direct_updater import FakeGitHub, routes_for


async def _no_archicad_scan(_: ConnectionManager) -> None:
    """Keep protocol tests independent of a live Archicad instance."""


async def _one_local_instance(manager: ConnectionManager) -> None:
    manager.connections[19723] = ArchicadConnection(
        19723,
        manager.session,
        {"version": "test", "projectName": "Test", "tapirAvailable": False},
    )


async def _one_tapir_instance(manager: ConnectionManager) -> None:
    manager.connections[19723] = ArchicadConnection(
        19723,
        manager.session,
        {"version": "29.0.0", "projectName": "Test", "tapirAvailable": True},
    )


@pytest.fixture(autouse=True)
def _offline_lifespans(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Protocol tests isolate the cache and default to no update networking."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")


async def test_discovery_and_missing_targets_without_archicad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ConnectionManager, "scan_and_connect", _no_archicad_scan)

    async with Client(server_module.create_server()) as client:
        instances = await client.call_tool("list_instances")
        assert not instances.is_error
        assert instances.structured_content == {"result": []}

        for tool, arguments in (
            ("get_properties", {"port": 19723}),
            ("execute_script", {"port": 19723, "script": "result = 1"}),
        ):
            response = await client.call_tool(tool, arguments)
            assert response.is_error
            assert response.structured_content is None


async def test_packaged_docs_through_public_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ConnectionManager, "scan_and_connect", _no_archicad_scan)
    schema_dir = Path(__file__).resolve().parents[2] / "src/archicad_mcp/schemas"
    native = json.loads((schema_dir / "builtin.json").read_text(encoding="utf-8"))
    tapir = json.loads((schema_dir / "tapir.json").read_text(encoding="utf-8"))
    metadata = tapir["_metadata"]

    async with Client(server_module.create_server()) as client:
        overview = (await client.call_tool("get_docs")).structured_content
        category = (
            await client.call_tool("get_docs", {"category": "Element Listing Commands"})
        ).structured_content
        search = (
            await client.call_tool("get_docs", {"search": "GetAllElements"})
        ).structured_content
        native_doc = (
            await client.call_tool("get_docs", {"command": "API.GetAllElements"})
        ).structured_content
        batch = (
            await client.call_tool(
                "get_docs",
                {
                    "commands": [
                        "native:API.GetAllElements",
                        "tapir:GetAddOnVersion",
                        "MissingCapability",
                    ]
                },
            )
        ).structured_content
        missing = (
            await client.call_tool("get_docs", {"command": "MissingCapability"})
        ).structured_content

    assert overview["status"] == "compatibility_unknown"
    assert overview["provider_counts"] == {
        "native": len(native["commands"]),
        "tapir": len(tapir["commands"]),
    }
    assert overview["total"] == sum(overview["provider_counts"].values())
    assert sum(item["count"] for item in overview["categories"]) == overview["total"]
    assert "API.GetAllElements" in category["capability_names"]
    assert search["results"][0]["id"] == "native:API.GetAllElements"

    assert native_doc["provider_version"] == native["version"]
    assert native_doc["command"] == native["commands"]["API.GetAllElements"]
    assert native_doc["$defs"]["Elements"] == native["$defs"]["Elements"]
    assert batch["documents"][0] == native_doc
    tapir_doc = batch["documents"][1]
    assert tapir_doc["id"] == "tapir:GetAddOnVersion"
    assert tapir_doc["provider_version"] == metadata["provider_version"]
    assert tapir_doc["provider_distribution"] == "packaged archicad_mcp/schemas/tapir.json"
    assert tapir_doc["command"] == tapir["commands"]["GetAddOnVersion"]
    assert f"commit:{metadata['upstream_commit']}" in tapir_doc["provenance"]
    assert f"tag:{metadata['upstream_tag']}" in tapir_doc["provenance"]
    assert all(
        f"input-sha256:{name}={digest}" in tapir_doc["provenance"]
        for name, digest in metadata["inputs"].items()
    )
    assert batch["missing"] == ["MissingCapability"]
    assert missing["error"] == "capability_not_found"


@pytest.mark.parametrize("tapir_available", [False, True])
async def test_docs_follow_observed_tapir_availability_without_live_schema_fetch(
    monkeypatch: pytest.MonkeyPatch, tapir_available: bool
) -> None:
    async def reject_live_schema_fetch(*args: object, **kwargs: object) -> None:
        raise AssertionError("server must not ingest live schema bytes")

    monkeypatch.setattr(
        ConnectionManager,
        "scan_and_connect",
        _one_tapir_instance if tapir_available else _one_local_instance,
    )
    monkeypatch.setattr(ArchicadConnection, "execute", reject_live_schema_fetch)

    async with Client(server_module.create_server()) as client:
        overview = (await client.call_tool("get_docs")).structured_content
        document = (
            await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
        ).structured_content

    if tapir_available:
        assert overview["status"] == "tapir_available"
        assert document["id"] == "tapir:GetAddOnVersion"
        assert document["provider_distribution"] == "packaged archicad_mcp/schemas/tapir.json"
    else:
        assert overview["status"] == "tapir_unavailable"
        assert overview["provider_counts"]["tapir"] == 0
        assert document["error"] == "capability_not_found"


async def test_concurrent_client_lifecycles_have_isolated_managers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both_entered = asyncio.Event()
    managers: list[ConnectionManager] = []

    async def overlapping_scan(manager: ConnectionManager) -> None:
        managers.append(manager)
        if len(managers) == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=5)

    monkeypatch.setattr(ConnectionManager, "scan_and_connect", overlapping_scan)
    server = server_module.create_server()

    async def use_server() -> None:
        async with Client(server) as client:
            response = await client.call_tool("list_instances")
            assert not response.is_error
            assert response.structured_content == {"result": []}

    await asyncio.gather(use_server(), use_server())

    assert len({id(manager) for manager in managers}) == 2
    assert all(manager.session.closed for manager in managers)


@pytest.mark.asyncio
async def test_execute_script_prevents_native_crash_inputs_over_real_http(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wall = {"elementId": {"guid": "abcdef01-1234-0000-0000-1234567890ab"}}
    line = {"elementId": {"guid": "00000000-0000-0000-0000-000000000022"}}
    property_id = {"propertyId": {"guid": "00000000-0000-0000-0000-000000000033"}}
    component_id = {"guid": "00000000-0000-0000-0000-000000000044"}
    property_params = {"elements": [wall], "properties": [property_id]}
    empty_properties = {"elements": [wall], "properties": []}
    mixed_components = {"elements": [wall, line]}
    valid_components = {"elements": [wall]}
    wall_type = {"typeOfElement": {**wall, "elementType": "Wall"}}
    property_result = {
        "propertyValuesForElements": [
            {
                "propertyValues": [
                    {"propertyValue": {"type": "string", "status": "normal", "value": "Wall A"}}
                ]
            }
        ]
    }
    component_result = {
        "componentsOfElements": [
            {"elementComponents": [{"elementComponentId": {**wall, "componentId": component_id}}]}
        ]
    }
    tapir_property = {"propertyValuesForElements": [{"propertyValues": []}]}
    tapir_component = {
        "componentsOfElements": [
            {"elementComponents": []},
            {"error": {"code": 1, "message": "Line has no components"}},
        ]
    }
    product = {"version": "test-version"}
    requests: list[dict[str, Any]] = []

    async def respond(payload: dict[str, Any]) -> web.Response:
        match payload["command"]:
            case "API.GetTypesOfElements":
                rows = [wall_type]
                if payload["parameters"] == mixed_components:
                    rows.append({"error": {"code": 1, "message": "Element not supported"}})
                result = {"typesOfElements": rows}
            case "API.GetPropertyValuesOfElements":
                result = property_result
            case "API.GetComponentsOfElements":
                result = component_result
            case "API.GetProductInfo":
                result = product
            case "API.ExecuteAddOnCommand":
                name = payload["parameters"]["addOnCommandId"]["commandName"]
                result = {
                    "addOnCommandResponse": {
                        "GetPropertyValuesOfElements": tapir_property,
                        "GetComponentsOfElements": tapir_component,
                    }[name]
                }
            case _:
                return web.Response(status=500)
        return web.json_response({"succeeded": True, "result": result})

    async with loopback(respond, requests) as port:

        async def register(manager: ConnectionManager) -> None:
            manager.connections[port] = ArchicadConnection(
                port, manager.session, {"version": "test"}
            )

        monkeypatch.setattr(ConnectionManager, "scan_and_connect", register)
        async with Client(server_module.create_server()) as client:
            for name, params, reason, expected_requests in [
                ("GetPropertyValuesOfElements", empty_properties, "GetPropertyIds", []),
                (
                    "API.GetComponentsOfElements",
                    mixed_components,
                    "Tapir",
                    [{"command": "API.GetTypesOfElements", "parameters": mixed_components}],
                ),
            ]:
                response = await client.call_tool(
                    "execute_script",
                    {
                        "port": port,
                        "script": f"result = await archicad.command({name!r}, {params!r})",
                    },
                )
                assert not response.is_error
                failure = response.structured_content
                assert failure is not None
                assert failure["success"] is False
                assert failure["result"] is None
                assert failure["error_code"] == "runtime_error"
                assert "Line 1: CommandError:" in failure["error"]
                assert f"{name.removeprefix('API.')} was not sent" in failure["error"]
                assert reason in failure["error"]
                assert requests == expected_requests

            script = f"""
properties = await archicad.command("API.GetPropertyValuesOfElements", {{"elements": ({wall!r},), "properties": ({property_id!r},)}})
components = await archicad.command("GetComponentsOfElements", {valid_components!r})
product = await archicad.command("GetProductInfo")
tapir_property = await archicad.tapir("GetPropertyValuesOfElements", {empty_properties!r})
tapir_component = await archicad.tapir("GetComponentsOfElements", {mixed_components!r})
result = [properties, components, product, tapir_property, tapir_component]
"""
            response = await client.call_tool("execute_script", {"port": port, "script": script})
            invalid_type = await client.call_tool(
                "execute_script", {"port": port, "script": "result = 1", "timeout_seconds": True}
            )
            invalid_range = await client.call_tool(
                "execute_script", {"port": port, "script": "result = 1", "timeout_seconds": 0}
            )

    assert not response.is_error
    assert response.structured_content is not None
    assert response.structured_content["success"] is True
    assert response.structured_content["result"] == [
        property_result,
        component_result,
        product,
        tapir_property,
        tapir_component,
    ]
    assert response.structured_content["stdout"] == ""
    assert response.structured_content["stderr"] == ""
    assert response.structured_content["error"] is None
    assert response.structured_content["error_code"] is None
    assert response.structured_content["execution_model"] == "local_user"
    assert isinstance(response.structured_content["execution_time_ms"], int)
    assert invalid_type.is_error
    assert invalid_range.is_error
    assert requests == [
        {"command": "API.GetTypesOfElements", "parameters": mixed_components},
        {"command": "API.GetPropertyValuesOfElements", "parameters": property_params},
        {"command": "API.GetTypesOfElements", "parameters": valid_components},
        {"command": "API.GetComponentsOfElements", "parameters": valid_components},
        {"command": "API.GetProductInfo", "parameters": {}},
        *[
            {
                "command": "API.ExecuteAddOnCommand",
                "parameters": {
                    "addOnCommandId": {"commandNamespace": "TapirCommand", "commandName": name},
                    "addOnCommandParameters": params,
                },
            }
            for name, params in [
                ("GetPropertyValuesOfElements", empty_properties),
                ("GetComponentsOfElements", mixed_components),
            ]
        ],
    ]


@pytest.mark.asyncio
async def test_live_fractional_update_through_official_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "0")
    monkeypatch.setenv("ARCHICAD_MCP_AUTO_UPDATE", "1")
    monkeypatch.setattr(ConnectionManager, "scan_and_connect", _one_tapir_instance)
    baseline = upd.load_packaged_tapir().provider_version
    candidate = f"{int(baseline.split('.')[0]) + 1}.0.0"
    started, release = asyncio.Event(), asyncio.Event()
    fake = FakeGitHub(routes_for(candidate))

    async def gated_fetch(url: str, maximum: int) -> FetchOutcome:
        started.set()
        await release.wait()
        return await fake(url, maximum)

    async def fetched_update(
        packaged: upd.PackagedTapir, session: aiohttp.ClientSession, **kwargs: Any
    ) -> upd.UpdateOutcome:
        del session
        return await upd.run_update_check(packaged, fetch=gated_fetch, **kwargs)

    monkeypatch.setattr(server_module, "run_update_check", fetched_update)
    async with Client(server_module.create_server()) as client:
        await asyncio.wait_for(started.wait(), timeout=5)
        initial = await client.call_tool("get_docs", {"command": "tapir:GetAddOnVersion"})
        assert initial.structured_content is not None
        assert initial.structured_content["provider_version"] == baseline
        release.set()
        async with asyncio.timeout(10):
            while True:
                result = await client.call_tool("get_docs", {"command": "tapir:ModifyShells"})
                if (
                    result.structured_content
                    and result.structured_content.get("provider_version") == candidate
                ):
                    break
                await asyncio.sleep(0.01)
        assert not result.is_error
        document = result.structured_content
        wire = next(
            json.loads(part.text, parse_float=Decimal)
            for part in result.content
            if part.type == "text"
        )
        angle = wire["command"]["parameters"]["properties"]["shellsWithDetails"]["items"][
            "properties"
        ]["revolutionAngle"]
        assert angle["maximum"] == Decimal("6.283185307179587")
        assert wire["$defs"]["Angle"]["multipleOf"] == Decimal("0.5")
        newer = await client.call_tool("get_docs", {"command": "tapir:GetComponentsOfElements"})
        assert newer.structured_content is not None
        assert newer.structured_content["provider_version"] == candidate
        calls = list(fake.calls)

    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    async with Client(server_module.create_server()) as client:
        restarted = await client.call_tool("get_docs", {"command": "tapir:ModifyShells"})
        assert restarted.structured_content == document
    assert fake.calls == calls
