from __future__ import annotations

import base64
import hashlib
import io
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import pytest

_VERSION = "1.2.3"
_ROOT = f"archicad_mcp-{_VERSION}"
_DIST_INFO = f"{_ROOT}.dist-info"
_WHEEL = f"{_ROOT}-py3-none-any.whl"
_SDIST = f"{_ROOT}.tar.gz"
_SCHEMAS = {
    "archicad_mcp/schemas/builtin.json": b'{"version":"native"}',
    "archicad_mcp/schemas/tapir.json": b'{"version":"tapir"}',
}
_LICENSES = {"LICENSE": b"project notice", "LICENSE.tapir": b"upstream notice"}


def write_pair(dist: Path, fault: str = "") -> None:
    dist.mkdir()
    metadata = (
        b"Metadata-Version: 2.4\nName: archicad-mcp\nVersion: 1.2.3\n"
        b"License-Expression: MIT\nLicense-File: LICENSE\nLicense-File: LICENSE.tapir\n\n"
    )
    wheel = {
        **_SCHEMAS,
        **{f"{_DIST_INFO}/licenses/{name}": data for name, data in _LICENSES.items()},
        f"{_DIST_INFO}/METADATA": metadata,
        f"{_DIST_INFO}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    if fault == "wrong-identity":
        wheel[f"{_DIST_INFO}/METADATA"] = metadata.replace(b"archicad-mcp", b"other-project")
    elif fault == "missing-schema":
        wheel.pop("archicad_mcp/schemas/tapir.json")
    elif fault == "traversal":
        wheel["archicad_mcp/../escape"] = b"unsafe"
    elif fault == "non-pure-wheel":
        wheel[f"{_DIST_INFO}/WHEEL"] = wheel[f"{_DIST_INFO}/WHEEL"].replace(b"true", b"false")
    record = f"{_DIST_INFO}/RECORD"
    wheel[record] = (
        "".join(
            f"{name},sha256={base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip('=')},{len(data)}\n"
            for name, data in wheel.items()
        )
        + f"{record},,\n"
    ).encode()
    if fault == "wrong-record":
        wheel["archicad_mcp/schemas/tapir.json"] = b"changed after RECORD"
    with zipfile.ZipFile(dist / _WHEEL, "w") as archive:
        for name, data in wheel.items():
            archive.writestr(name, data)
        if fault == "symlink":
            member = zipfile.ZipInfo("archicad_mcp/link")
            member.create_system = 3
            member.external_attr = 0o120777 << 16
            archive.writestr(member, b"target")
    sdist = {
        **{f"src/{name}": data for name, data in _SCHEMAS.items()},
        **_LICENSES,
        "PKG-INFO": metadata,
        "pyproject.toml": b"[build-system]\n",
    }
    if fault == "license-drift":
        sdist["LICENSE.tapir"] = b"changed license"
    if fault == "wrong-sdist":
        sdist["PKG-INFO"] = metadata.replace(b"1.2.3", b"1.2.4")
    with tarfile.open(dist / _SDIST, "w:gz") as archive:
        for name, data in sdist.items():
            member = tarfile.TarInfo(f"{_ROOT}/{name}")
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
        if fault == "tar-link":
            member = tarfile.TarInfo(f"{_ROOT}/link")
            member.type = tarfile.SYMTYPE
            member.linkname = "../escape"
            archive.addfile(member)
    if fault == "bad-zip":
        (dist / _WHEEL).write_bytes(b"not a zip")


def verify(dist: Path, output: Path, tag: str = "v1.2.3") -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "scripts.verify_release_artifacts",
            "--dist-dir",
            str(dist),
            "--tag",
            tag,
            "--github-output",
            str(output),
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_initial_artifact_identity(tmp_path: Path) -> None:
    dist = tmp_path / "dist"
    output = tmp_path / "output"
    write_pair(dist)
    result = verify(dist, output)
    assert result.returncode == 0, result.stderr
    fields = dict(line.split("=", 1) for line in output.read_text().splitlines())
    digest = hashlib.sha256(
        b"".join(
            name.encode()
            + b"\0"
            + hashlib.sha256((dist / name).read_bytes()).hexdigest().encode()
            + b"\n"
            for name in sorted((_WHEEL, _SDIST))
        )
    ).hexdigest()
    assert fields["version"] == _VERSION
    assert fields["artifact_set_sha256"] == digest


@pytest.mark.parametrize(
    "fault",
    [
        "wrong-identity",
        "wrong-sdist",
        "missing-schema",
        "license-drift",
        "wrong-record",
        "non-pure-wheel",
        "traversal",
        "symlink",
        "tar-link",
        "bad-zip",
        "wrong-tag",
        "extra-file",
    ],
)
def test_initial_verification_rejects_unsafe_or_wrong_pair(tmp_path: Path, fault: str) -> None:
    dist = tmp_path / "dist"
    output = tmp_path / "output"
    write_pair(dist, fault)
    if fault == "extra-file":
        (dist / "unexpected.txt").write_text("extra")
    result = verify(dist, output, tag="v1.2.4" if fault == "wrong-tag" else "v1.2.3")
    assert result.returncode != 0
    assert not output.exists()
