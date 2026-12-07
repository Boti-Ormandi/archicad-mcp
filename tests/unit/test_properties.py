"""Property discovery through the MCP tool and real Tapir HTTP dispatch."""

from pathlib import Path
from typing import Any

import pytest
from aiohttp import web
from mcp.client import Client

from archicad_mcp import server
from archicad_mcp.core import manager
from tests.loopback import loopback


async def test_property_discovery_uses_guids_filters_and_session_cache(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    requests: list[dict[str, Any]] = []

    def prop(
        guid: str, name: str, group: str, measure: str, kind: str = "StaticBuiltIn"
    ) -> dict[str, Any]:
        return {
            "propertyId": {"guid": guid},
            "propertyName": name,
            "propertyGroupName": group,
            "propertyMeasureType": measure,
            "propertyValueType": "Real",
            "propertyType": kind,
            "propertyIsEditable": kind == "Custom",
        }

    properties = [
        prop("00000000-0000-0000-0000-000000000001", "Face Surface Area", "Wall", "Area"),
        prop("00000000-0000-0000-0000-000000000002", "Length", "Wall", "Length"),
        prop("00000000-0000-0000-0000-000000000003", "Area", "Slab", "Area"),
        prop("00000000-0000-0000-0000-000000000004", "Unit Cost", "Wall", "Default", "Custom"),
        prop("00000000-0000-0000-0000-000000000005", "Area", "Wall", "Area", "Custom"),
    ]

    async def respond(payload: dict[str, Any]) -> web.Response:
        if payload["command"] == "API.GetProductInfo":
            result = {"version": 29, "buildNumber": 4006, "languageCode": "INT"}
        else:
            assert payload["command"] == "API.ExecuteAddOnCommand"
            name = payload["parameters"]["addOnCommandId"]["commandName"]
            result = {
                "addOnCommandResponse": {
                    "GetAddOnVersion": {"version": "3.2.1"},
                    "GetProjectInfo": {"isUntitled": True, "isTeamwork": False},
                    "GetAllProperties": {"properties": properties},
                }[name]
            }
        return web.json_response({"succeeded": True, "result": result})

    async with loopback(respond, requests) as port:
        monkeypatch.setattr(manager, "OFFICIAL_PORTS", (port,))
        async with Client(server.create_server()) as client:

            async def discover(**arguments: Any) -> dict[str, Any]:
                response = await client.call_tool("get_properties", {"port": port, **arguments})
                assert not response.is_error
                assert response.structured_content is not None
                return response.structured_content

            overview = await discover()
            assert overview["total_properties"] == 5
            assert overview["groups"] == [
                {"name": "Wall", "count": 4},
                {"name": "Slab", "count": 1},
            ]
            assert overview["property_types"] == {"StaticBuiltIn": 3, "Custom": 2}

            ranked = await discover(group="wall", measure_type="Area", search="area", limit=1)
            assert ranked["total"] == 2
            assert ranked["showing"] == 1
            assert ranked["properties"][0]["guid"] == "00000000-0000-0000-0000-000000000005"

            filtered = await discover(
                group="wall", property_type="StaticBuiltIn", measure_type="Area"
            )
            assert filtered["properties"] == [
                {
                    "name": "Face Surface Area",
                    "group": "Wall",
                    "guid": "00000000-0000-0000-0000-000000000001",
                    "type": "StaticBuiltIn",
                    "value_type": "Real",
                    "measure_type": "Area",
                    "editable": False,
                }
            ]

            exact = await discover(property="UNIT COST")
            assert exact["found"] is True
            assert exact["property"]["guid"] == "00000000-0000-0000-0000-000000000004"
            assert exact["property"]["editable"] is True
            assert exact["property"]["guid"] in exact["usage"]["example"]
            assert (await discover(property="Cost"))["found"] is False
            missing = await discover(group="Walls")
            assert missing["properties"] == []
            assert "Wall" in missing["suggestion"]

    property_requests = [
        request
        for request in requests
        if request.get("parameters", {}).get("addOnCommandId", {}).get("commandName")
        == "GetAllProperties"
    ]
    assert property_requests == [
        {
            "command": "API.ExecuteAddOnCommand",
            "parameters": {
                "addOnCommandId": {
                    "commandNamespace": "TapirCommand",
                    "commandName": "GetAllProperties",
                },
                "addOnCommandParameters": {},
            },
        }
    ]
