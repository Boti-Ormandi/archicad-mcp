"""Discovery and capability projection through MCP against real local HTTP."""

from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from mcp.client import Client

from archicad_mcp import server
from archicad_mcp.core import manager
from tests.loopback import loopback

_PRODUCT = {"version": 29, "buildNumber": 4006, "languageCode": "INT"}


def success(result: dict[str, Any]) -> web.Response:
    return web.json_response({"succeeded": True, "result": result})


def addon(response: dict[str, Any]) -> web.Response:
    return success({"addOnCommandResponse": response})


def failure(code: int, message: str) -> web.Response:
    return web.json_response({"succeeded": False, "error": {"code": code, "message": message}})


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))


async def test_discovery_projects_each_instance_and_refresh_drops_stale_connections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_requests: list[dict[str, Any]] = []
    second_requests: list[dict[str, Any]] = []
    first_live = second_live = True
    second_has_tapir = True

    async def first(payload: dict[str, Any]) -> web.Response:
        if payload["command"] == "API.GetProductInfo":
            return success(_PRODUCT if first_live else {**_PRODUCT, "version": "29"})
        name = payload["parameters"]["addOnCommandId"]["commandName"]
        if name == "GetAddOnVersion":
            return addon({"version": "3.2.1"})
        assert name == "GetProjectInfo"
        return addon(
            {
                "projectName": "Project A",
                "projectPath": "C:/A.pln",
                "isUntitled": False,
                "isTeamwork": False,
            }
        )

    async def second(payload: dict[str, Any]) -> web.Response:
        if payload["command"] == "API.GetProductInfo":
            if not second_live:
                return failure(1, "Closed")
            return success({**_PRODUCT, "version": 28})
        name = payload["parameters"]["addOnCommandId"]["commandName"]
        if name == "GetAddOnVersion":
            return (
                addon({"version": "2.4.0"})
                if second_has_tapir
                else failure(8000, "AddOn is not registered")
            )
        assert name == "GetProjectInfo"
        return addon({"projectName": "Project B", "isUntitled": False, "isTeamwork": True})

    async with (
        loopback(first, first_requests) as first_port,
        loopback(second, second_requests) as second_port,
    ):
        monkeypatch.setattr(manager, "OFFICIAL_PORTS", (first_port, second_port))
        async with Client(server.create_server()) as client:
            response = await client.call_tool("list_instances")
            assert not response.is_error
            assert response.structured_content is not None
            instances = {item["port"]: item for item in response.structured_content["result"]}
            assert instances == {
                first_port: {
                    "port": first_port,
                    "project_name": "Project A",
                    "project_path": "C:/A.pln",
                    "project_type": "solo",
                    "archicad_version": "29",
                    "is_tapir_available": True,
                    "tapir_version": "3.2.1",
                },
                second_port: {
                    "port": second_port,
                    "project_name": "Project B",
                    "project_path": None,
                    "project_type": "teamwork",
                    "archicad_version": "28",
                    "is_tapir_available": True,
                    "tapir_version": "2.4.0",
                },
            }
            first_live = False
            second_has_tapir = False
            response = await client.call_tool("list_instances")
            assert response.structured_content == {
                "result": [
                    {
                        "port": second_port,
                        "project_name": "Unknown",
                        "project_path": None,
                        "project_type": "untitled",
                        "archicad_version": "28",
                        "is_tapir_available": False,
                        "tapir_version": None,
                    }
                ]
            }
            docs = (await client.call_tool("get_docs")).structured_content
            assert docs["status"] == "tapir_unavailable"
            assert docs["provider_counts"]["tapir"] == 0

            second_live = False
            response = await client.call_tool("list_instances")
            assert response.structured_content == {"result": []}


@pytest.mark.parametrize(
    ("probe", "status"),
    [
        (
            {"succeeded": False, "error": {"code": 4010, "message": "not registered"}},
            "tapir_available",
        ),
        (
            {
                "succeeded": True,
                "result": {"addOnCommandResponse": {"error": {"code": 7, "message": "failed"}}},
            },
            "tapir_available",
        ),
        (
            {
                "succeeded": True,
                "result": {"addOnCommandResponse": {"version": "3.2.1", "extra": True}},
            },
            "compatibility_unknown",
        ),
        (
            {"succeeded": False, "error": {"code": True, "message": "not registered"}},
            "compatibility_unknown",
        ),
        (
            {"succeeded": True, "result": {"addOnCommandResponse": {"version": 321}}},
            "compatibility_unknown",
        ),
        (None, "compatibility_unknown"),
    ],
)
async def test_probe_only_claims_availability_on_exact_evidence(
    monkeypatch: pytest.MonkeyPatch,
    probe: dict[str, Any] | None,
    status: str,
) -> None:
    requests: list[dict[str, Any]] = []

    async def respond(payload: dict[str, Any]) -> web.Response:
        if payload["command"] == "API.GetProductInfo":
            return success(_PRODUCT)
        name = payload["parameters"]["addOnCommandId"]["commandName"]
        if name == "GetAddOnVersion":
            return web.Response(text="{") if probe is None else web.json_response(probe)
        assert name == "GetProjectInfo"
        return failure(77, "No project")

    async with loopback(respond, requests) as port:
        monkeypatch.setattr(manager, "OFFICIAL_PORTS", (port,))
        async with Client(server.create_server()) as client:
            instances = (await client.call_tool("list_instances")).structured_content
            docs = (await client.call_tool("get_docs")).structured_content

    assert instances == {
        "result": [
            {
                "port": port,
                "project_name": "Unknown",
                "project_path": None,
                "project_type": "untitled",
                "archicad_version": "29",
                "is_tapir_available": status == "tapir_available",
                "tapir_version": None,
            }
        ]
    }
    assert docs["status"] == status
    project_probes = [
        request
        for request in requests
        if request.get("parameters", {}).get("addOnCommandId", {}).get("commandName")
        == "GetProjectInfo"
    ]
    assert bool(project_probes) == (status == "tapir_available")
