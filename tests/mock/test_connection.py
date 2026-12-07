"""Observable connection behavior against a real loopback HTTP host."""

import asyncio
import json
import socket
from typing import Any

import aiohttp
import pytest
from aiohttp import web

from archicad_mcp.core.connection import ArchicadConnection
from archicad_mcp.core.errors import (
    ArchicadConnectionError,
    CommandError,
    TapirNotAvailableError,
)
from tests.loopback import loopback

PROPERTY = "API.GetPropertyValuesOfElements"
COMPONENTS = "API.GetComponentsOfElements"
TYPES = "API.GetTypesOfElements"
WALL = "ABCDEF01-1234-0000-0000-1234567890AB"
RAILING = "00000000-0000-0000-0000-000000000022"
OTHER = "00000000-0000-0000-0000-000000000033"
PROPERTY_ID = "00000000-0000-0000-0000-000000000044"


def element(guid: str) -> dict[str, Any]:
    return {"elementId": {"guid": guid}}


def type_row(guid: str, kind: str) -> dict[str, Any]:
    return {"typeOfElement": {"elementId": {"guid": guid}, "elementType": kind}}


def post(command: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {"command": command, "parameters": parameters}


def success(result: dict[str, Any]) -> web.Response:
    return web.json_response({"succeeded": True, "result": result})


async def test_guarded_inputs_and_explicit_empty_batches() -> None:
    requests: list[dict[str, Any]] = []

    async def respond(payload: dict[str, Any]) -> web.Response:
        key = (
            "componentsOfElements"
            if payload["command"] == COMPONENTS
            else "propertyValuesForElements"
        )
        return success({key: []})

    async with loopback(respond, requests) as port, aiohttp.ClientSession() as session:
        connection = ArchicadConnection(port, session, {})
        for command, parameters, reason in [
            (PROPERTY, {"elements": [element(WALL)]}, "properties"),
            (PROPERTY, {"elements": [], "properties": None}, "properties"),
            (
                PROPERTY,
                {"elements": [], "properties": [{"propertyId": {"guid": "bad"}}]},
                "propertyId",
            ),
            (PROPERTY, {"elements": [], "properties": [], "option": float("nan")}, "JSON"),
            (COMPONENTS, {}, "elements"),
            (COMPONENTS, {"elements": [{"elementId": {"guid": WALL, "extra": 1}}]}, "elementId"),
            (COMPONENTS, {"elements": [], "otherSelector": []}, "elements selector"),
        ]:
            with pytest.raises(CommandError, match=reason) as exc_info:
                await connection.execute(command, parameters)
            assert f"{command} was not sent" in str(exc_info.value)
        assert requests == []

        empty_property = {"elements": [], "properties": []}
        nonempty_property = {
            "elements": [],
            "properties": [{"propertyId": {"guid": PROPERTY_ID}}],
            "onlySupportedTypes": False,
        }
        assert await connection.execute(PROPERTY, empty_property) == {
            "propertyValuesForElements": []
        }
        assert await connection.execute(PROPERTY, nonempty_property) == {
            "propertyValuesForElements": []
        }
        assert await connection.execute(COMPONENTS, {"elements": []}) == {
            "componentsOfElements": []
        }

    assert requests == [
        post(PROPERTY, empty_property),
        post(PROPERTY, nonempty_property),
        post(COMPONENTS, {"elements": []}),
    ]


async def test_unverified_component_types_never_reach_target() -> None:
    requests: list[dict[str, Any]] = []
    valid_rows = [type_row(WALL, "Wall"), type_row(RAILING, "Railing")]
    valid = {"succeeded": True, "result": {"typesOfElements": valid_rows}}
    responses = [
        success({"typesOfElements": [type_row(OTHER, "Wall"), valid_rows[1]]}),
        success({"typesOfElements": [valid_rows[0], valid_rows[0]]}),
        success({"typesOfElements": [valid_rows[0]]}),
        success({"typesOfElements": [valid_rows[0], type_row(RAILING, "RailingNode")]}),
        web.json_response(valid, status=500),
        web.json_response(
            {"succeeded": False, "error": {"code": 4001, "message": "Unknown command"}}
        ),
        web.Response(text='{"succeeded":false,' + json.dumps(valid)[1:]),
        web.Response(text='{"unexpected":NaN,' + json.dumps(valid)[1:]),
        web.HTTPTemporaryRedirect("/redirect"),
    ]

    async def respond(_: dict[str, Any]) -> web.Response:
        return responses.pop(0)

    parameters = {"elements": [element(WALL), element(RAILING)]}
    count = len(responses)
    async with loopback(respond, requests) as port, aiohttp.ClientSession() as session:
        connection = ArchicadConnection(port, session, {"version": "25.0.0"})
        for index in range(count):
            with pytest.raises(CommandError, match="was not sent") as exc_info:
                await connection.execute(COMPONENTS, parameters)
            assert "GetComponentsOfElements" in str(exc_info.value)
            assert "Tapir" in str(exc_info.value)
            if index == 3:
                assert "ineligible or unknown component type" in str(exc_info.value)
            assert requests == [post(TYPES, parameters)] * (index + 1)


async def test_component_proof_is_bound_to_snapshot_and_not_cached() -> None:
    requests: list[dict[str, Any]] = []
    lookup_started, release_lookup = asyncio.Event(), asyncio.Event()
    component_result = {
        "componentsOfElements": [
            {"elementComponents": []},
            {"error": {"code": 12, "message": "No components"}},
            {"elementComponents": []},
        ]
    }

    async def respond(_: dict[str, Any]) -> web.Response:
        match len(requests):
            case 1:
                lookup_started.set()
                await release_lookup.wait()
                return success(
                    {
                        "typesOfElements": [
                            type_row(RAILING, "Railing"),
                            type_row(WALL.lower(), "Wall"),
                        ]
                    }
                )
            case 2:
                return success(component_result)
            case 3:
                return success(
                    {"typesOfElements": [type_row(WALL, "Wall"), type_row(RAILING, "RailingNode")]}
                )
            case 4:
                return success(
                    {"typesOfElements": [type_row(WALL, "Wall"), type_row(RAILING, "Railing")]}
                )
            case 5:
                return web.HTTPTemporaryRedirect("/redirect")
        return web.Response(status=500)

    original = {"elements": [element(WALL), element(RAILING), element(WALL.lower())]}
    mutable = {"elements": [element(WALL), element(RAILING), element(WALL.lower())]}
    lookup = {"elements": [element(WALL), element(RAILING)]}

    async with loopback(respond, requests) as port, aiohttp.ClientSession() as session:
        connection = ArchicadConnection(port, session, {})
        task = asyncio.create_task(connection.execute(COMPONENTS, mutable))
        try:
            await asyncio.wait_for(lookup_started.wait(), timeout=5)
            mutable["elements"][0]["elementId"]["guid"] = OTHER
            mutable["elements"].append(element(OTHER))
        finally:
            release_lookup.set()
        assert await task == component_result

        with pytest.raises(CommandError, match="was not sent"):
            await connection.execute(COMPONENTS, original)
        with pytest.raises(CommandError, match="redirect after being sent") as exc_info:
            await connection.execute(COMPONENTS, original)
        assert "was not sent" not in str(exc_info.value)

    assert requests == [
        post(TYPES, lookup),
        post(COMPONENTS, original),
        post(TYPES, lookup),
        post(TYPES, lookup),
        post(COMPONENTS, original),
    ]


async def test_native_and_lookup_transport_failure() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
            connection = ArchicadConnection(port, session, {})
            with pytest.raises(ArchicadConnectionError, match=str(port)) as exc_info:
                await connection.execute("API.GetAllElements")
            assert exc_info.value.suggestion
            with pytest.raises(CommandError, match="could not verify element types"):
                await connection.execute(COMPONENTS, {"elements": [element(WALL)]})


async def test_native_and_tapir_errors_remain_distinct() -> None:
    requests: list[dict[str, Any]] = []
    responses = [
        web.json_response(
            {"succeeded": False, "error": {"code": 400, "message": "Invalid parameters"}}
        ),
        web.json_response(
            {"succeeded": False, "error": {"code": 4010, "message": "not registered"}}
        ),
        success(
            {
                "addOnCommandResponse": {
                    "success": False,
                    "error": {"code": 3, "message": "Invalid element type"},
                }
            }
        ),
        success({"addOnCommandResponse": {"error": {"code": 4, "message": "Invalid elementType"}}}),
        web.json_response(
            {"succeeded": False, "error": {"code": 8000, "message": "AddOn is not registered"}}
        ),
    ]

    async def respond(_: dict[str, Any]) -> web.Response:
        return responses.pop(0)

    async with loopback(respond, requests) as port, aiohttp.ClientSession() as session:
        connection = ArchicadConnection(port, session, {})
        with pytest.raises(CommandError, match="Invalid parameters") as exc_info:
            await connection.execute("API.GetAllElements")
        assert exc_info.value.details["code"] == 400
        assert exc_info.value.suggestion == "Check command parameters"

        with pytest.raises(CommandError, match="Unknown Tapir command"):
            await connection.execute("Unknown")
        for code, message in [(3, "Invalid element type"), (4, "Invalid elementType")]:
            with pytest.raises(CommandError, match=message) as exc_info:
                await connection.execute("GetElementsByType", {"elementType": "invalid"})
            assert exc_info.value.details["code"] == code

        for _ in range(2):
            with pytest.raises(TapirNotAvailableError, match="not installed") as missing:
                await connection.execute("GetProjectInfo")
            assert "github.com" in missing.value.suggestion

    assert requests == [
        post("API.GetAllElements", {}),
        *[
            post(
                "API.ExecuteAddOnCommand",
                {
                    "addOnCommandId": {"commandNamespace": "TapirCommand", "commandName": name},
                    "addOnCommandParameters": parameters,
                },
            )
            for name, parameters in [
                ("Unknown", {}),
                ("GetElementsByType", {"elementType": "invalid"}),
                ("GetElementsByType", {"elementType": "invalid"}),
                ("GetProjectInfo", {}),
            ]
        ],
    ]
