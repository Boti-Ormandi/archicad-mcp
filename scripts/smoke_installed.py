#!/usr/bin/env python3
"""Exercise a previously identity-verified wheel/sdist pair against the exact source checkout."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import zipfile
from importlib.metadata import distribution
from importlib.resources import files
from pathlib import Path
from typing import Any

SOURCE = Path(__file__).resolve().parents[1]
PACKAGE = Path("archicad_mcp/schemas")
SCHEMAS = ("builtin.json", "tapir.json")
LICENSES = ("LICENSE", "LICENSE.tapir")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def verify_contents(wheel: Path, sdist: Path, version: str) -> None:
    """Compare the required archive members, without extracting anything."""
    prefix = f"archicad_mcp-{version}"
    with zipfile.ZipFile(wheel) as zipped, tarfile.open(sdist, "r:gz") as tarred:
        members = [(PACKAGE / name, Path("src") / PACKAGE / name) for name in SCHEMAS] + [
            (Path(f"{prefix}.dist-info/licenses") / name, Path(name)) for name in LICENSES
        ]
        for wheel_path, source_path in members:
            expected = (SOURCE / source_path).read_bytes()
            wheel_name = wheel_path.as_posix()
            sdist_name = f"{prefix}/{source_path.as_posix()}"
            zip_members = [member for member in zipped.infolist() if member.filename == wheel_name]
            tar_members = [member for member in tarred.getmembers() if member.name == sdist_name]
            require(
                len(zip_members) == 1
                and not zip_members[0].is_dir()
                and zip_members[0].file_size == len(expected),
                f"missing, ambiguous or wrong-size wheel member: {wheel_name}",
            )
            require(
                len(tar_members) == 1
                and tar_members[0].isfile()
                and tar_members[0].size == len(expected),
                f"missing, ambiguous or wrong-size sdist member: {sdist_name}",
            )
            require(zipped.read(zip_members[0]) == expected, f"wrong wheel bytes: {wheel_name}")
            stream = tarred.extractfile(tar_members[0])
            if stream is None:
                raise ValueError(f"unreadable sdist member: {sdist_name}")
            with stream:
                require(stream.read() == expected, f"wrong sdist bytes: {sdist_name}")


def run(*args: str, **kwargs: Any) -> None:
    subprocess.run(args, check=True, timeout=300, **kwargs)


def smoke_environment(root: Path) -> dict[str, str]:
    env = {
        name: os.environ[name]
        for name in ("PATH", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "LANG", "LC_ALL")
        if name in os.environ
    }
    for name in (
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "XDG_CACHE_HOME",
        "TMP",
        "TEMP",
        "TMPDIR",
    ):
        env[name] = str(root)
    env.update(
        ARCHICAD_MCP_OFFLINE="1",
        ARCHICAD_MCP_AUTO_UPDATE="0",
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        PYTHONSAFEPATH="1",
        PYTHONUTF8="1",
    )
    return env


def install_and_smoke(dist_dir: Path, version: str) -> None:
    prefix = f"archicad_mcp-{version}"
    wheel = dist_dir / f"{prefix}-py3-none-any.whl"
    sdist = dist_dir / f"{prefix}.tar.gz"
    require(set(dist_dir.iterdir()) == {wheel, sdist}, "expected one exact wheel/sdist pair")
    verify_contents(wheel, sdist, version)

    with tempfile.TemporaryDirectory(prefix="archicad-mcp-smoke-") as directory:
        root = Path(directory).resolve()
        require(not root.is_relative_to(SOURCE), "smoke environment must be outside source")
        requirements = root / "runtime.txt"
        wheelhouse = root / "wheels"
        wheelhouse.mkdir()
        venv = root / "venv"
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        uv_env = {**os.environ, "UV_LINK_MODE": "copy"}
        run(
            "uv",
            "export",
            "--frozen",
            "--offline",
            "--no-dev",
            "--no-emit-project",
            "--format",
            "requirements.txt",
            "--output-file",
            str(requirements),
            cwd=SOURCE,
            env=uv_env,
            stdout=subprocess.DEVNULL,
        )
        run(
            sys.executable,
            "-m",
            "pip",
            "download",
            "--disable-pip-version-check",
            "--require-hashes",
            "--only-binary=:all:",
            "--dest",
            str(wheelhouse),
            "--requirement",
            str(requirements),
            cwd=root,
        )
        run("uv", "venv", str(venv), "--python", sys.executable, "--offline", cwd=root, env=uv_env)
        run(
            "uv",
            "pip",
            "sync",
            "--python",
            str(python),
            "--offline",
            "--no-index",
            "--find-links",
            str(wheelhouse),
            "--require-hashes",
            str(requirements),
            cwd=root,
            env=uv_env,
        )
        run(
            "uv",
            "pip",
            "install",
            "--python",
            str(python),
            "--offline",
            "--no-index",
            "--no-deps",
            str(wheel),
            cwd=root,
            env=uv_env,
        )
        home = root / "home"
        home.mkdir()
        run(
            str(python),
            "-I",
            str(Path(__file__).resolve()),
            "--dist-dir",
            str(dist_dir),
            "--version",
            version,
            "--installed",
            cwd=root,
            env=smoke_environment(home),
        )


async def smoke_mcp(console: Path, native: dict[str, Any], tapir: dict[str, Any]) -> None:
    from mcp.client import Client
    from mcp.client.stdio import StdioServerParameters, stdio_client

    parameters = StdioServerParameters(command=str(console), cwd=Path.cwd(), env=dict(os.environ))
    async with Client(stdio_client(parameters), read_timeout_seconds=30) as client:
        require(bool(client.protocol_version), "MCP initialization did not negotiate a protocol")
        tools = await client.list_tools()
        require(
            {tool.name for tool in tools.tools}
            == {"list_instances", "get_docs", "get_properties", "execute_script"},
            "unexpected public MCP tools",
        )

        async def docs(**arguments: Any) -> dict[str, Any]:
            response = await client.call_tool("get_docs", arguments)
            if response.is_error or response.structured_content is None:
                raise ValueError(f"MCP get_docs failed for {arguments}")
            return dict(response.structured_content)

        overview = await docs()
        require(
            overview["status"] == "compatibility_unknown",
            "installed smoke requires no running Archicad instance",
        )
        require(
            overview["provider_counts"]
            == {"native": len(native["commands"]), "tapir": len(tapir["commands"])},
            "MCP overview differs from source catalogs",
        )
        native_doc = await docs(command="native:API.GetAllElements")
        require(
            native_doc["provider_version"] == native["version"]
            and native_doc["command"] == native["commands"]["API.GetAllElements"]
            and native_doc["$defs"]["Elements"] == native["$defs"]["Elements"],
            "MCP native document differs from source",
        )
        metadata = tapir["_metadata"]
        tapir_doc = await docs(command="tapir:GetAddOnVersion")
        require(
            tapir_doc["provider_version"] == metadata["provider_version"]
            and tapir_doc["command"] == tapir["commands"]["GetAddOnVersion"]
            and tapir_doc["provider_distribution"] == "packaged archicad_mcp/schemas/tapir.json",
            "MCP Tapir document differs from source",
        )
        provenance = {
            f"commit:{metadata['upstream_commit']}",
            f"tag:{metadata['upstream_tag']}",
            *(f"input-sha256:{name}={digest}" for name, digest in metadata["inputs"].items()),
        }
        require(
            provenance <= set(tapir_doc["provenance"]), "MCP Tapir provenance differs from source"
        )


def smoke_installed(version: str) -> None:
    import archicad_mcp
    from archicad_mcp.schemas.tapir_source import PINNED_LICENSE_SHA256

    prefix = Path(sys.prefix).resolve()
    module = Path(str(archicad_mcp.__file__)).resolve()
    require(
        sys.prefix != sys.base_prefix and module.is_relative_to(prefix),
        "not an external installed package",
    )
    require(
        not prefix.is_relative_to(SOURCE), "installed environment is inside the source checkout"
    )
    dist = distribution("archicad-mcp")
    require(dist.version == version, "installed version differs from verified artifact")
    require(
        hashlib.sha256((SOURCE / "LICENSE.tapir").read_bytes()).hexdigest()
        == PINNED_LICENSE_SHA256,
        "Tapir notice differs from the independently pinned license hash",
    )
    schemas = {}
    for name in SCHEMAS:
        expected = (SOURCE / "src" / PACKAGE / name).read_bytes()
        require(
            files("archicad_mcp.schemas").joinpath(name).read_bytes() == expected,
            f"wrong installed schema: {name}",
        )
        schemas[name] = json.loads(expected)
    for name in LICENSES:
        path = Path(str(dist.locate_file(f"archicad_mcp-{version}.dist-info/licenses/{name}")))
        require(
            path.read_bytes() == (SOURCE / name).read_bytes(), f"wrong installed notice: {name}"
        )

    console = Path(sysconfig.get_path("scripts")) / (
        "archicad-mcp.exe" if os.name == "nt" else "archicad-mcp"
    )

    def cli(*arguments: str) -> str:
        return subprocess.check_output([str(console), *arguments], text=True, timeout=30)

    require(cli("--version").strip() == f"archicad-mcp {version}", "wrong console version")
    doctor = json.loads(cli("doctor", "--json"))
    codes = {check["code"] for check in doctor["checks"]}
    require(
        {"PACKAGE_IMPORT_OK", "SCHEMA_READ_OK", "SCHEMA_CACHE_OK", "ARCHICAD_NOT_FOUND"} <= codes,
        f"unexpected installed doctor checks: {sorted(codes)}",
    )
    status = json.loads(cli("schemas", "status", "--json"))
    tapir_version = schemas["tapir.json"]["_metadata"]["provider_version"]
    require(
        status["packaged_version"] == tapir_version
        and status["active"] == {"origin": "packaged", "version": tapir_version}
        and status["cache"]["present"] is False
        and status["cache"]["error"] is None,
        "installed offline status differs from packaged snapshot",
    )
    asyncio.run(smoke_mcp(console, schemas["builtin.json"], schemas["tapir.json"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument(
        "--version", required=True, help="Version from initial artifact identity verification"
    )
    parser.add_argument("--installed", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if re.fullmatch(r"[0-9][0-9A-Za-z.+!]*", args.version) is None:
        parser.error("expected a safe, normalized artifact version")
    if args.installed:
        smoke_installed(args.version)
        sys.stdout.write(f"Installed offline smoke passed: archicad-mcp {args.version}\n")
    else:
        install_and_smoke(args.dist_dir.resolve(), args.version)


if __name__ == "__main__":
    main()
