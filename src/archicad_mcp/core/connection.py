"""Connection to a single Archicad instance."""

import json
import re

import aiohttp

from archicad_mcp.core.errors import (
    ArchicadConnectionError,
    CommandError,
    TapirNotAvailableError,
)

_PROPERTY_COMMAND = "API.GetPropertyValuesOfElements"
_COMPONENT_COMMAND = "API.GetComponentsOfElements"
_GUARDED_COMMANDS = {_PROPERTY_COMMAND, _COMPONENT_COMMAND}
# Native wire types with positive component-header eligibility in Tapir 2.0.0.
_COMPONENT_TYPES = {
    "Wall",
    "Column",
    "Beam",
    "Window",
    "Door",
    "Object",
    "Lamp",
    "Slab",
    "Roof",
    "Mesh",
    "Zone",
    "CurtainWall",
    "Shell",
    "Morph",
    "Stair",
    "Railing",
}
_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value: str) -> object:
    raise ValueError("nonstandard JSON constant")


def _strict_json(value: str) -> object:
    return json.loads(value, object_pairs_hook=_unique_object, parse_constant=_reject_constant)


def _snapshot(parameters: dict[str, object]) -> dict[str, object]:
    try:
        snapshot = _strict_json(json.dumps(parameters, allow_nan=False))
    except (TypeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError("parameters must be unambiguous JSON") from exc
    if not isinstance(snapshot, dict):
        raise ValueError("parameters must be an object")
    return snapshot


def _identity(value: object, key: str) -> str:
    if isinstance(value, dict) and value.keys() == {key}:
        identity = value[key]
        if isinstance(identity, dict) and identity.keys() == {"guid"}:
            guid = identity["guid"]
            if isinstance(guid, str) and _GUID.fullmatch(guid):
                return guid
    raise ValueError(f"invalid {key} identity; expected a single GUID wrapper")


def _identities(value: object, field: str, key: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"{field} must be an explicit array")
    return [_identity(item, key) for item in value]


def _refusal(command: str, reason: str) -> CommandError:
    if command == _PROPERTY_COMMAND:
        recovery = "Supply property IDs from GetPropertyIds or GetAllPropertyIdsOfElements."
    else:
        recovery = (
            "Use only elements with verified component-capable types, or explicitly use "
            "archicad.tapir with a guarded Tapir version (e.g. 2.0.1) if installed."
        )
    return CommandError(
        f"{command} was not sent: {reason}. {recovery}", details={"command": command}
    )


class ArchicadConnection:
    """Connection to a single Archicad instance.

    Handles both built-in Archicad API (API.*) and Tapir add-on commands.
    """

    def __init__(
        self,
        port: int,
        session: aiohttp.ClientSession,
        info: dict[str, object],
    ) -> None:
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.session = session
        self.project_name = str(info.get("projectName", "Unknown"))
        self.project_path = info.get("projectPath")
        self.version = str(info.get("version", "Unknown"))
        self.is_teamwork = bool(info.get("isTeamwork", False))
        # Use tapirAvailable from probing if provided, otherwise None (unknown)
        tapir_val = info.get("tapirAvailable")
        self._tapir_available: bool | None = tapir_val if isinstance(tapir_val, bool) else None
        raw_tapir_version = info.get("tapirVersion")
        self.tapir_version: str | None = (
            raw_tapir_version if isinstance(raw_tapir_version, str) and raw_tapir_version else None
        )

    async def execute(
        self,
        command: str,
        parameters: dict[str, object] | None = None,
    ) -> dict[str, object]:
        """Execute a command, auto-routing to built-in or Tapir API.

        Args:
            command: Command name. "API.*" for built-in, otherwise Tapir.
            parameters: Command parameters.

        Returns:
            Command result as dict.
        """
        parameters = parameters or {}
        if command.startswith("API."):
            return await self._execute_builtin(command, parameters)
        return await self._execute_tapir(command, parameters)

    async def _execute_builtin(
        self,
        command: str,
        parameters: dict[str, object],
    ) -> dict[str, object]:
        """Execute built-in Archicad API command."""
        if command in _GUARDED_COMMANDS:
            try:
                parameters = _snapshot(parameters)
                elements = _identities(parameters.get("elements"), "elements", "elementId")
                if command == _PROPERTY_COMMAND:
                    properties = _identities(
                        parameters.get("properties"), "properties", "propertyId"
                    )
                    if elements and not properties:
                        raise ValueError("properties must not be empty for nonempty elements")
                elif parameters.keys() != {"elements"}:
                    raise ValueError("expected only the elements selector")
            except ValueError as exc:
                raise _refusal(command, str(exc)) from exc

            if command == _COMPONENT_COMMAND and elements:
                await self._verify_component_types(elements)

        data = await self._post_builtin(command, parameters)
        if not data.get("succeeded"):
            error = data.get("error", {})
            if isinstance(error, dict):
                raise CommandError(
                    str(error.get("message", "Command failed")),
                    details={"command": command, "code": error.get("code")},
                    suggestion="Check command parameters",
                )
            raise CommandError(
                "Command failed",
                details={"command": command},
            )

        result = data.get("result", {})
        return result if isinstance(result, dict) else {}

    async def _post_builtin(
        self,
        command: str,
        parameters: dict[str, object],
        *,
        proof: bool = False,
    ) -> dict[str, object]:
        payload = {"command": command, "parameters": parameters}
        allow_redirects = not (proof or command in _GUARDED_COMMANDS)
        try:
            async with self.session.post(
                self.url, json=payload, allow_redirects=allow_redirects
            ) as resp:
                if proof:
                    if not 200 <= resp.status < 300:
                        raise ValueError("type lookup did not return HTTP 2xx")
                    decoded = await resp.json(content_type=None, loads=_strict_json)
                    if not isinstance(decoded, dict):
                        raise ValueError("type lookup response is not an object")
                    return decoded
                if not allow_redirects and 300 <= resp.status < 400:
                    raise CommandError(
                        f"{command} returned an HTTP redirect after being sent",
                        details={"command": command, "status": resp.status},
                    )
                data: dict[str, object] = await resp.json(content_type=None)
                return data
        except aiohttp.ClientError as e:
            raise ArchicadConnectionError(
                f"Cannot connect to Archicad on port {self.port}",
                details={"port": self.port, "error": str(e)},
                suggestion="Ensure Archicad is running with JSON API enabled",
            ) from e

    async def _verify_component_types(self, elements: list[str]) -> None:
        unique: dict[str, str] = {}
        for guid in elements:
            unique.setdefault(guid.lower(), guid)
        try:
            data = await self._post_builtin(
                "API.GetTypesOfElements",
                {"elements": [{"elementId": {"guid": guid}} for guid in unique.values()]},
                proof=True,
            )
        except (
            ArchicadConnectionError,
            CommandError,
            ValueError,
            TimeoutError,
            RecursionError,
        ) as exc:
            raise _refusal(
                _COMPONENT_COMMAND, "could not verify element types with GetTypesOfElements"
            ) from exc

        try:
            result = data.get("result")
            if (
                data.get("succeeded") is not True
                or "error" in data
                or not isinstance(result, dict)
                or result.keys() != {"typesOfElements"}
                or not isinstance(result["typesOfElements"], list)
            ):
                raise ValueError("GetTypesOfElements did not return a successful type list")
            seen: set[str] = set()
            for row in result["typesOfElements"]:
                if not isinstance(row, dict) or row.keys() != {"typeOfElement"}:
                    raise ValueError(
                        "GetTypesOfElements did not return an exact type for each element"
                    )
                item = row["typeOfElement"]
                if not isinstance(item, dict) or item.keys() != {"elementId", "elementType"}:
                    raise ValueError("GetTypesOfElements returned an invalid type item")
                guid = _identity({"elementId": item["elementId"]}, "elementId").lower()
                if guid not in unique or guid in seen:
                    raise ValueError(
                        "GetTypesOfElements returned mismatched or duplicate element IDs"
                    )
                element_type = item["elementType"]
                if not isinstance(element_type, str) or element_type not in _COMPONENT_TYPES:
                    raise ValueError(f"element {guid} has an ineligible or unknown component type")
                seen.add(guid)
            if seen != unique.keys():
                raise ValueError("GetTypesOfElements did not return every requested element ID")
        except ValueError as exc:
            raise _refusal(
                _COMPONENT_COMMAND, f"could not verify component eligibility: {exc}"
            ) from exc

    async def _execute_tapir(
        self,
        command: str,
        parameters: dict[str, object],
    ) -> dict[str, object]:
        """Execute Tapir add-on command."""
        # Check Tapir availability on first use
        if self._tapir_available is False:
            raise TapirNotAvailableError(
                "Tapir add-on is not installed",
                details={"port": self.port, "command": command},
                suggestion=(
                    "Install Tapir from "
                    "https://github.com/ENZYME-APD/tapir-archicad-automation/releases"
                ),
            )

        payload = {
            "command": "API.ExecuteAddOnCommand",
            "parameters": {
                "addOnCommandId": {
                    "commandNamespace": "TapirCommand",
                    "commandName": command,
                },
                "addOnCommandParameters": parameters,
            },
        }

        try:
            async with self.session.post(self.url, json=payload) as resp:
                data: dict[str, object] = await resp.json(content_type=None)
        except aiohttp.ClientError as e:
            raise ArchicadConnectionError(
                f"Cannot connect to Archicad on port {self.port}",
                details={"port": self.port, "error": str(e)},
                suggestion="Ensure Archicad is running",
            ) from e

        if not data.get("succeeded"):
            error = data.get("error", {})
            error_msg = ""
            error_code = None
            if isinstance(error, dict):
                error_msg = str(error.get("message", ""))
                error_code = error.get("code")

            # Detect Tapir not installed: Archicad returns "not registered" errors
            # when the add-on namespace or add-on itself is missing.
            # Code 4010 = command not found (Tapir IS installed, just wrong command name)
            is_addon_missing = error_code != 4010 and "not registered" in error_msg.lower()
            if is_addon_missing:
                self._tapir_available = False
                raise TapirNotAvailableError(
                    "Tapir add-on is not installed",
                    details={"port": self.port, "command": command},
                    suggestion=(
                        "Install Tapir from "
                        "https://github.com/ENZYME-APD/tapir-archicad-automation/releases"
                    ),
                )

            # Command not found in Tapir (code 4010) - Tapir IS available
            if error_code == 4010:
                self._tapir_available = True
                raise CommandError(
                    f"Unknown Tapir command: {command}",
                    details={"command": command, "code": error_code},
                    suggestion="Check command name with get_docs(search='...')",
                )

            if isinstance(error, dict):
                raise CommandError(
                    str(error.get("message", "Command failed")),
                    details={"command": command, "code": error_code},
                )
            raise CommandError(
                "Command failed",
                details={"command": command},
            )

        # Unwrap Tapir response
        result = data.get("result", {})
        if not isinstance(result, dict):
            result = {}
        raw_addon = result.get("addOnCommandResponse", {})
        addon_response: dict[str, object] = raw_addon if isinstance(raw_addon, dict) else {}

        # Tapir signals errors via an "error" field in the response
        # (ErrorItem shape: just "error", or FailedExecutionResult: "error" + "success")
        addon_error = addon_response.get("error")
        if isinstance(addon_error, dict) and addon_error:
            raise CommandError(
                str(addon_error.get("message", "Tapir command failed")),
                details={"command": command, "code": addon_error.get("code")},
            )

        self._tapir_available = True
        return addon_response

    async def is_alive(self) -> bool:
        """Check if Archicad is responding."""
        try:
            await self._execute_builtin("API.IsAlive", {})
            return True
        except Exception:
            return False

    async def check_tapir(self) -> bool:
        """Check if Tapir add-on is available.

        Probes with GetAddOnVersion command which always exists in Tapir.
        Caches the result for future calls.
        """
        if self._tapir_available is not None:
            return self._tapir_available

        try:
            await self._execute_tapir("GetAddOnVersion", {})
            return True
        except TapirNotAvailableError:
            return False
        except CommandError:
            # Command error means Tapir is available but something else failed
            self._tapir_available = True
            return True
