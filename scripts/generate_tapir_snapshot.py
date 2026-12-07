#!/usr/bin/env python3
"""Update or independently verify the tracked Tapir schema snapshot."""

from __future__ import annotations

import argparse
import asyncio
import stat
import sys
import time
from pathlib import Path

import aiohttp

from archicad_mcp.schemas.atomic_file import replace_bytes
from archicad_mcp.schemas.github_release import (
    ATTEMPT_TIMEOUT_SECONDS,
    FetchFn,
    GitHubReleaseError,
    acquire_latest_stable_release,
    aiohttp_fetch,
    fetch_release_inputs,
)
from archicad_mcp.schemas.registry import SchemaRegistryError
from archicad_mcp.schemas.semver import compare_semver
from archicad_mcp.schemas.tapir_source import (
    TapirSnapshotIdentity,
    TapirSnapshotMetadataError,
    TapirSourceError,
    ValidatedSnapshot,
    build_snapshot,
    load_packaged_snapshot,
)

SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "src/archicad_mcp/schemas/tapir.json"


async def _generate(
    fetch: FetchFn, pinned: TapirSnapshotIdentity, *, latest: bool
) -> ValidatedSnapshot:
    if latest:
        acquisition = await acquire_latest_stable_release(fetch, stored_etag=None)
        if acquisition is None:
            raise GitHubReleaseError("missing-latest-release")
        return build_snapshot(
            acquisition.command_definitions,
            acquisition.common_schema_definitions,
            acquisition.license_bytes,
            version=acquisition.version,
            commit=acquisition.commit,
            observed_assets=None,
        )

    inputs = await fetch_release_inputs(fetch, pinned.upstream_commit)
    return build_snapshot(
        *inputs,
        version=pinned.version,
        commit=pinned.upstream_commit,
        observed_assets=None,
        expected_input_hashes=pinned.input_hashes,
    )


def _changed(base: ValidatedSnapshot, candidate: ValidatedSnapshot) -> bool:
    comparison = compare_semver(candidate.identity.version, base.identity.version)
    if comparison < 0:
        raise TapirSourceError("upstream-rollback")
    if comparison == 0:
        if candidate.payload != base.payload:
            raise TapirSourceError("upstream-equivocation")
        return False
    return True


def _check_budget(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise TimeoutError


async def _maintain(*, update: bool, latest: bool, base_path: Path | None) -> str:
    deadline = time.monotonic() + ATTEMPT_TIMEOUT_SECONDS
    current = load_packaged_snapshot(SNAPSHOT_PATH.read_bytes())
    base = load_packaged_snapshot(base_path.read_bytes()) if base_path is not None else None
    _check_budget(deadline)
    async with asyncio.timeout(deadline - time.monotonic()):
        async with aiohttp.ClientSession() as session:
            candidate = await _generate(
                aiohttp_fetch(session, stored_etag=None), current.identity, latest=latest
            )
    _check_budget(deadline)

    if update:
        if _changed(current, candidate):
            mode = stat.S_IMODE(SNAPSHOT_PATH.stat().st_mode)
            if SNAPSHOT_PATH.read_bytes() != current.payload:
                raise TapirSourceError("snapshot-concurrent-change")
            _check_budget(deadline)
            replace_bytes(SNAPSHOT_PATH, candidate.payload, mode=mode)
            outcome = "updated"
        else:
            outcome = "current"
    elif latest:
        if _changed(current, candidate):
            raise TapirSourceError("snapshot-stale")
        if base is not None:
            _changed(base, current)
        outcome = "current"
    else:
        if current.payload != candidate.payload:
            raise TapirSourceError("snapshot-reproduction-mismatch")
        outcome = "reproduced"

    identity = candidate.identity
    return f"{outcome}: Tapir {identity.version} at {identity.upstream_commit}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("update", help="Atomically install the highest stable release if newer")
    check = commands.add_parser("check", help="Reproduce the tracked snapshot without writing")
    check.add_argument("--latest", action="store_true", help="Require the highest stable release")
    check.add_argument("--base", type=Path, help="Require monotonic change from this snapshot")
    args = parser.parse_args(argv)
    update = args.command == "update"
    latest = update or args.latest
    base = None if update else args.base
    if base is not None and not latest:
        parser.error("--base requires --latest")
    try:
        message = asyncio.run(_maintain(update=update, latest=latest, base_path=base))
    except (
        GitHubReleaseError,
        TapirSourceError,
        TapirSnapshotMetadataError,
        SchemaRegistryError,
    ) as exc:
        sys.stderr.write(f"generation refused: {exc.code}\n")
        return 2
    except TimeoutError:
        sys.stderr.write("generation refused: attempt-timeout\n")
        return 2
    except OSError:
        sys.stderr.write("generation refused: snapshot-io\n")
        return 2
    sys.stdout.write(message + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
