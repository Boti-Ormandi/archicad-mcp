"""Controlled Tapir source, snapshot and GitHub transport fixtures."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from archicad_mcp.schemas.github_release import (
    COMMAND_DEFINITIONS_PATH,
    COMMON_SCHEMA_DEFINITIONS_PATH,
    LICENSE_PATH,
    FetchOutcome,
    git_ref_url,
    raw_source_url,
    releases_page_one_url,
)
from archicad_mcp.schemas.tapir_source import (
    CACHE_DISTRIBUTION,
    serialize_tapir_snapshot,
    sha256_hex,
    snapshot_metadata,
    transform_inputs,
)

UPSTREAM_COMMIT = "a" * 40
NEW_COMMIT = "f" * 40
UPSTREAM_REPOSITORY = "https://github.com/ENZYME-APD/tapir-archicad-automation"

VERSION_COMMAND: dict[str, object] = {
    "name": "GetAddOnVersion",
    "version": "0.1.0",
    "description": "Reports the version.",
    "inputScheme": None,
    "outputScheme": {
        "type": "object",
        "properties": {"version": {"type": "string"}},
        "required": ["version"],
    },
}


def full_command(name: str, version: str) -> dict[str, object]:
    return {
        "name": name,
        "version": version,
        "description": f"{name} description.",
        "inputScheme": None,
        "outputScheme": None,
    }


def source_js(version_command_name: str = "GetAddOnVersion") -> bytes:
    command = dict(VERSION_COMMAND)
    if version_command_name != "GetAddOnVersion":
        command = full_command(version_command_name, "0.1.0")
    shell = full_command("ModifyShells", "1.5.0")
    shell["inputScheme"] = {
        "properties": {
            "shellsWithDetails": {
                "items": {
                    "properties": {
                        "revolutionAngle": {"maximum": 6.283185307179587, "$ref": "#/Angle"}
                    }
                }
            }
        }
    }
    return (
        b"var gCommands = "
        + json.dumps(
            [
                {
                    "name": "C",
                    "commands": [command, shell, full_command("GetComponentsOfElements", "1.5.0")],
                }
            ]
        ).encode("utf-8")
        + b";\n"
    )


COMMON_JS = (
    b'var gSchemaDefinitions = {"ElementType":{"enum":["Wall"]},'
    b'"Angle":{"type":"number","multipleOf":0.5,"default":0.1}};\n'
)
LICENSE_BYTES = (Path(__file__).parents[1] / "LICENSE.tapir").read_bytes()


def cache_document_bytes(
    *,
    version: str,
    commit: str = UPSTREAM_COMMIT,
) -> tuple[bytes, bytes]:
    """Return canonical cached document bytes plus their input JS pair."""

    commands_js = (
        b"var gCommands = "
        + json.dumps(
            [
                {
                    "name": "C",
                    "commands": [
                        dict(VERSION_COMMAND),
                        full_command("Zed", version),
                    ],
                }
            ]
        ).encode("utf-8")
        + b";\n"
    )
    metadata = snapshot_metadata(
        provider_version=version,
        distribution=CACHE_DISTRIBUTION,
        package_path="schema-cache/tapir.json",
        upstream_repository=UPSTREAM_REPOSITORY,
        upstream_tag=version,
        upstream_commit=commit,
        license_name="MIT",
        input_hashes={
            "command_definitions.js": sha256_hex(commands_js),
            "common_schema_definitions.js": sha256_hex(COMMON_JS),
        },
    )
    document = transform_inputs(commands_js, COMMON_JS, metadata=metadata)
    return serialize_tapir_snapshot(document), commands_js


class FakeGitHub:
    """Route-bound fake transport recording every requested URL."""

    def __init__(self, routes: Mapping[str, FetchOutcome]) -> None:
        self.routes = dict(routes)
        self.calls: list[str] = []

    async def __call__(self, url: str, maximum: int) -> FetchOutcome:
        del maximum
        self.calls.append(url)
        outcome = self.routes.get(url, FetchOutcome(status=404, headers={}, body=b""))
        return outcome


def routes_for(
    version: str,
    *,
    commit: str = NEW_COMMIT,
    etag: str | None = '"etag-new"',
    commands_js: bytes | None = None,
) -> dict[str, FetchOutcome]:
    js = commands_js if commands_js is not None else source_js()
    return {
        releases_page_one_url(): FetchOutcome(
            status=200,
            headers={"ETag": etag} if etag else {},
            body=json.dumps(
                [{"tag_name": version, "draft": False, "prerelease": False, "assets": []}]
            ).encode("utf-8"),
        ),
        git_ref_url(version): FetchOutcome(
            status=200,
            headers={},
            body=json.dumps({"object": {"sha": commit, "type": "commit"}}).encode("utf-8"),
        ),
        raw_source_url(commit, COMMAND_DEFINITIONS_PATH): FetchOutcome(
            status=200, headers={}, body=js
        ),
        raw_source_url(commit, COMMON_SCHEMA_DEFINITIONS_PATH): FetchOutcome(
            status=200, headers={}, body=COMMON_JS
        ),
        raw_source_url(commit, LICENSE_PATH): FetchOutcome(
            status=200, headers={}, body=LICENSE_BYTES
        ),
    }
