#!/usr/bin/env python3
"""Verify the initial archicad-mcp wheel/sdist pair before retaining its exact bytes."""

from __future__ import annotations

import argparse
import base64
import csv
import gzip
import hashlib
import io
import re
import stat
import sys
import tarfile
import zipfile
from email.parser import BytesParser
from pathlib import Path

from packaging.metadata import Metadata
from packaging.utils import canonicalize_name
from packaging.version import Version
from scripts.release_operations import ReleaseOperationError, identify_artifacts

_MAX_MEMBER_BYTES = 64 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
_MAX_MEMBERS = 2000
_SCHEMAS = ("archicad_mcp/schemas/builtin.json", "archicad_mcp/schemas/tapir.json")
_LICENSES = ("LICENSE", "LICENSE.tapir")
_STABLE_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def check_path(name: str, seen: dict[str, bool], directory: bool, roots: set[str]) -> None:
    name = name.removesuffix("/")
    parts = name.split("/")
    require(
        parts[0] in roots
        and re.fullmatch(r"[A-Za-z0-9._+!/-]+", name) is not None
        and all(part not in {"", ".", ".."} and part.rstrip(" .") == part for part in parts),
        f"unsafe archive member: {name!r}",
    )
    key = name.casefold()
    require(key not in seen, f"duplicate archive member: {name!r}")
    seen[key] = directory


def check_parents(seen: dict[str, bool]) -> None:
    for name in seen:
        parent = name.rpartition("/")[0]
        while parent:
            require(seen.get(parent, True), f"archive file used as a directory: {parent}")
            parent = parent.rpartition("/")[0]


def check_metadata(payload: bytes, version: str) -> None:
    metadata = Metadata.from_email(payload)
    require(
        canonicalize_name(metadata.name) == "archicad-mcp" and str(metadata.version) == version,
        "embedded project/version differs from artifact identity",
    )
    require(
        metadata.license_expression == "MIT"
        and sorted(metadata.license_files or []) == sorted(_LICENSES),
        "embedded license declarations differ from the project",
    )


def wheel_contents(path: Path, version: str) -> dict[str, str]:
    prefix = f"archicad_mcp-{version}.dist-info"
    metadata_name, wheel_name, record_name = (
        f"{prefix}/{name}" for name in ("METADATA", "WHEEL", "RECORD")
    )
    resources = {name: name for name in _SCHEMAS} | {
        f"{prefix}/licenses/{name}": name for name in _LICENSES
    }
    seen: dict[str, bool] = {}
    payloads: dict[str, bytes] = {}
    records: set[tuple[str, ...]] = set()
    hashes: dict[str, str] = {}
    with zipfile.ZipFile(path) as archive:
        members = archive.infolist()
        require(
            len(members) <= _MAX_MEMBERS
            and sum(member.file_size for member in members) <= _MAX_ARCHIVE_BYTES,
            "wheel exceeds archive limits",
        )
        for member in members:
            name = member.filename
            directory = member.is_dir()
            check_path(name, seen, directory, {"archicad_mcp", prefix})
            require(
                member.orig_filename == name
                and stat.S_IFMT(member.external_attr >> 16)
                in {0, stat.S_IFDIR if directory else stat.S_IFREG}
                and not member.flag_bits & 1
                and 0 <= member.file_size <= _MAX_MEMBER_BYTES,
                f"unsafe or oversized wheel member: {name}",
            )
            if directory:
                require(member.file_size == 0, f"nonempty directory: {name}")
                continue
            with archive.open(member) as stream:
                data = stream.read(member.file_size + 1)
            require(len(data) == member.file_size, f"invalid wheel member size: {name}")
            if name in {metadata_name, wheel_name, record_name}:
                payloads[name] = data
            digest = hashlib.sha256(data)
            if name in resources:
                require(bool(data), f"empty required wheel member: {name}")
                hashes[resources[name]] = digest.hexdigest()
            if name == record_name:
                records.add((name, "", ""))
            else:
                encoded = base64.urlsafe_b64encode(digest.digest()).decode("ascii").rstrip("=")
                records.add((name, f"sha256={encoded}", str(len(data))))
    check_parents(seen)
    require(
        set(payloads) == {metadata_name, wheel_name, record_name} and len(hashes) == len(resources),
        "wheel lacks required metadata, schema or license files",
    )
    check_metadata(payloads[metadata_name], version)
    header = BytesParser().parsebytes(payloads[wheel_name])
    require(
        not header.defects
        and header.get_all("Wheel-Version") == ["1.0"]
        and header.get_all("Root-Is-Purelib") == ["true"]
        and header.get_all("Tag") == ["py3-none-any"],
        "wheel is not the expected pure-Python wheel",
    )
    rows = [
        tuple(row)
        for row in csv.reader(io.StringIO(payloads[record_name].decode("utf-8")), strict=True)
    ]
    require(
        len(rows) == len(records) and set(rows) == records, "wheel RECORD differs from its files"
    )
    return hashes


def sdist_contents(path: Path, version: str) -> dict[str, str]:
    root = f"archicad_mcp-{version}"
    metadata_name = f"{root}/PKG-INFO"
    pyproject_name = f"{root}/pyproject.toml"
    resources = {f"{root}/src/{name}": name for name in _SCHEMAS} | {
        f"{root}/{name}": name for name in _LICENSES
    }
    seen: dict[str, bool] = {}
    hashes: dict[str, str] = {}
    metadata: bytes | None = None
    pyproject = False
    # Bound the entire decompressed tar, including archive extension headers and padding.
    with gzip.open(path, "rb") as compressed:
        raw = compressed.read(_MAX_ARCHIVE_BYTES + 1)
    require(len(raw) <= _MAX_ARCHIVE_BYTES, "sdist exceeds archive limits")
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
        for index, member in enumerate(archive, 1):
            require(index <= _MAX_MEMBERS, "sdist exceeds member-count limit")
            name = member.name
            check_path(name, seen, member.isdir(), {root})
            require(
                member.type in {tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE}
                and not member.issparse()
                and 0 <= member.size <= _MAX_MEMBER_BYTES,
                f"unsafe or oversized sdist member: {name}",
            )
            if member.isdir():
                require(member.size == 0, f"nonempty directory: {name}")
                continue
            require(name != root, "sdist root must be a directory")
            if name not in {metadata_name, pyproject_name, *resources}:
                continue
            stream = archive.extractfile(member)
            if stream is None:
                raise ValueError(f"unreadable sdist member: {name}")
            with stream:
                data = stream.read(member.size + 1)
            require(len(data) == member.size and bool(data), f"invalid sdist member: {name}")
            if name == metadata_name:
                metadata = data
            elif name == pyproject_name:
                pyproject = True
            else:
                hashes[resources[name]] = hashlib.sha256(data).hexdigest()
    check_parents(seen)
    require(
        pyproject and len(hashes) == len(resources),
        "sdist lacks required schema, license or build files",
    )
    if metadata is None:
        raise ValueError("sdist lacks PKG-INFO")
    check_metadata(metadata, version)
    return hashes


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist-dir", type=Path, required=True)
    parser.add_argument("--tag")
    parser.add_argument("--expected-version")
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    try:
        version, (wheel, sdist), digest = identify_artifacts(args.dist_dir)
        require(str(Version(version)) == version, "artifact version is not normalized")
        if args.tag is not None:
            require(
                _STABLE_TAG.fullmatch(args.tag) is not None and args.tag == f"v{version}",
                "production tag does not match the stable artifact version",
            )
        if args.expected_version is not None:
            require(
                version == args.expected_version,
                "artifact version differs from the preflight version",
            )
        require(
            wheel_contents(wheel.path, version) == sdist_contents(sdist.path, version),
            "wheel and sdist schema/license bytes differ",
        )
        if args.github_output is not None:
            with args.github_output.open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(
                    f"project_name=archicad-mcp\nversion={version}\nwheel={wheel.name}\n"
                    f"sdist={sdist.name}\nartifact_set_sha256={digest}\n"
                )
        sys.stdout.write(
            f"verified archicad-mcp {version}: {wheel.name}, {sdist.name} (artifact set sha256 {digest})\n"
        )
    except (
        OSError,
        EOFError,
        ValueError,
        ExceptionGroup,
        ReleaseOperationError,
        tarfile.TarError,
        zipfile.BadZipFile,
        csv.Error,
    ) as exc:
        sys.stderr.write(f"release artifact verification failed: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
