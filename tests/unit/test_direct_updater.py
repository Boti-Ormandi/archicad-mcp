"""Focused direct-updater tests: monotonicity, leases, CAS, and lifecycle."""

from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from scripts import generate_tapir_snapshot as generator

from archicad_mcp.schemas import cache_store as cs
from archicad_mcp.schemas import tapir_source as ts
from archicad_mcp.schemas import updater as upd
from archicad_mcp.schemas.github_release import (
    COMMAND_DEFINITIONS_PATH,
    COMMON_SCHEMA_DEFINITIONS_PATH,
    LICENSE_PATH,
    FetchOutcome,
    git_ref_url,
    raw_source_url,
    releases_page_one_url,
)
from archicad_mcp.schemas.registry import ProviderSnapshot
from archicad_mcp.schemas.tapir_source import (
    CACHE_DISTRIBUTION,
    identity_from_metadata,
    serialize_tapir_snapshot,
    serialize_validated_tapir_snapshot,
    sha256_hex,
    snapshot_metadata,
    tapir_provenance,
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
LICENSE_BYTES = (Path(__file__).parents[2] / "LICENSE.tapir").read_bytes()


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


async def wait_for_claimed_lease(task: asyncio.Future[Any]) -> None:
    """Bound lease polling and surface an attempt that exits before claiming."""

    async with asyncio.timeout(5.0):
        while cs.load_check_state().lease is None:
            if task.done():
                raise AssertionError(f"update exited before claiming lease: {task.result()!r}")
            await asyncio.sleep(0.01)


@pytest.fixture()
def cache_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "cache-root"
    root.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(root))
    monkeypatch.setenv("XDG_CACHE_HOME", str(root))
    monkeypatch.delenv("USERPROFILE", raising=False)
    monkeypatch.delenv("ARCHICAD_MCP_OFFLINE", raising=False)
    monkeypatch.delenv("ARCHICAD_MCP_AUTO_UPDATE", raising=False)
    return root


def make_packaged_floor() -> upd.PackagedTapir:
    payload, _ = cache_document_bytes(version="1.5.9")
    document = json.loads(payload)
    metadata = document["_metadata"]
    del metadata["distribution"], metadata["observed_assets"]
    metadata["package_path"] = ts.PACKAGED_PACKAGE_PATH
    metadata["generator"] = ts.GENERATOR_SCRIPT_IDENTITY
    payload, snapshot = serialize_validated_tapir_snapshot(document)
    identity = identity_from_metadata(metadata, payload)
    return upd.PackagedTapir(
        payload, identity.version, tapir_provenance(metadata), identity, snapshot
    )


@pytest.fixture()
def packaged() -> upd.PackagedTapir:
    return make_packaged_floor()


async def test_304_records_current_without_touching_cache(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    payload, _ = cache_document_bytes(version="1.6.0")
    cs.atomically_replace(cs.snapshot_path(), payload)
    cs.store_check_state(cs.CheckState(release_etag='"stored"'))
    fake = FakeGitHub({releases_page_one_url(): FetchOutcome(status=304, headers={}, body=None)})
    outcome = await upd.run_update_check(packaged, fetch=fake, manual=True)
    assert outcome.status == "current"
    assert fake.calls == [releases_page_one_url()]
    assert cs.snapshot_path().read_bytes() == payload
    state = cs.load_check_state()
    assert state.last_outcome == "current"
    assert state.release_etag == '"stored"'
    assert state.last_check_wall is not None


async def test_corrupted_cache_self_heals_on_next_acceptance(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    cs.atomically_replace(cs.snapshot_path(), b"{corrupt garbage")
    outcome = await upd.run_update_check(
        packaged, fetch=FakeGitHub(routes_for("1.6.0")), manual=True
    )
    assert outcome.status == "updated"
    healed = cs.read_cached_snapshot()
    assert healed.cached is not None and healed.error_code is None


async def test_offline_forbids_both_auto_and_manual_before_any_network(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    silent = FakeGitHub({})
    auto = await upd.run_update_check(packaged, fetch=silent, manual=False, mode="offline")
    manual = await upd.run_update_check(packaged, fetch=silent, manual=True, mode="offline")
    assert auto == upd.UpdateOutcome("offline-network-forbidden", None)
    assert manual == upd.UpdateOutcome("offline-network-forbidden", None)
    assert silent.calls == []
    assert not cs.snapshot_path().exists()


async def test_auto_disabled_short_circuits_without_network(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    fake = FakeGitHub({})
    outcome = await upd.run_update_check(
        packaged, fetch=fake, manual=False, mode="automatic", auto_enabled=False
    )
    assert outcome.status == "auto-disabled"
    assert fake.calls == []


async def test_fresh_foreign_lease_blocks_and_stale_lease_is_taken_over(
    cache_env: Path,
    packaged: upd.PackagedTapir,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale_delta = cs.LEASE_STALE_SECONDS + 10
    now_wall = stale_delta + 1_000.0
    now_monotonic = cs.LEASE_STALE_SECONDS / 2
    monkeypatch.setattr(
        upd,
        "time",
        SimpleNamespace(time=lambda: now_wall, monotonic=lambda: now_monotonic),
    )

    fresh = cs.CacheLease(id=str(uuid.uuid4()), wall=now_wall, monotonic=now_monotonic)
    cs.store_check_state(cs.CheckState(lease=fresh))
    fake = FakeGitHub(routes_for("1.6.0"))
    blocked = await upd.run_update_check(packaged, fetch=fake, manual=True)
    assert blocked.status == "in-flight"

    stale = cs.CacheLease(
        id=str(uuid.uuid4()),
        wall=now_wall - stale_delta,
        monotonic=now_monotonic,
    )
    assert cs.lease_is_stale(stale, now_wall=now_wall, now_monotonic=now_monotonic)
    cs.store_check_state(cs.CheckState(lease=stale))
    outcome = await upd.run_update_check(packaged, fetch=fake, manual=True)
    assert outcome.status == "updated"


async def test_cancellation_clears_the_lease_and_permits_no_late_write(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    release_gate = asyncio.Event()

    async def hanging_fetch(url: str, maximum: int) -> FetchOutcome:
        del url, maximum
        await release_gate.wait()
        return FetchOutcome(status=500, headers={}, body=b"")

    task = asyncio.ensure_future(upd.run_update_check(packaged, fetch=hanging_fetch, manual=True))
    await wait_for_claimed_lease(task)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    state = cs.load_check_state()
    assert state.lease is None, "cancellation must clear our lease"
    assert not cs.snapshot_path().exists(), "no cache write may follow cancellation"
    # Any late fetch completion must not mutate durable state either.
    release_gate.set()
    await asyncio.sleep(0.05)
    assert not cs.snapshot_path().exists()
    assert cs.load_check_state().lease is None


async def test_attempt_timeout_records_failure_and_clears_the_lease(
    cache_env: Path,
    packaged: upd.PackagedTapir,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: a 50 ms total budget expired during the real lease claim's
    # directory/lock/state I/O on loaded filesystems before the fetch ran.
    # 2.0 s covers that claim I/O with wide margin (the updater's own bounded
    # cleanup budget for the same class of work), and the entry witness proves
    # the deadline fired from the intended post-claim fetch window.
    entered = asyncio.Event()

    async def slow_fetch(url: str, maximum: int) -> FetchOutcome:
        del url, maximum
        entered.set()
        await asyncio.sleep(30.0)
        raise AssertionError("must be cancelled by the attempt timeout")

    monkeypatch.setattr(upd, "ATTEMPT_TIMEOUT_SECONDS", 2.0)
    task = asyncio.ensure_future(upd.run_update_check(packaged, fetch=slow_fetch, manual=True))
    while not entered.is_set() and not task.done():
        await asyncio.sleep(0.01)
    assert entered.is_set(), "attempt deadline expired before the fetch was entered"
    outcome = await task
    assert outcome == upd.UpdateOutcome("failed", "attempt-timeout")
    state = cs.load_check_state()
    assert state.lease is None
    assert state.last_outcome == "failed"


async def test_busy_cache_lock_blocks_update_and_reset_then_allows_recovery(
    cache_env: Path, packaged: upd.PackagedTapir, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upd, "STATE_LOCK_TIMEOUT_SECONDS", 0.3)
    monkeypatch.setattr(upd, "RESET_LOCK_TIMEOUT_SECONDS", 0.3)
    held = cs.acquire_cache_lock(timeout=5.0)
    fetch = FakeGitHub(routes_for("1.6.0"))
    try:
        # A separate lock object contends with the real held OS lock.
        async with asyncio.timeout(5):
            outcome = await upd.run_update_check(packaged, fetch=fetch, manual=True)
        assert outcome == upd.UpdateOutcome("failed", "lock-busy")
        assert not fetch.calls
        with pytest.raises(cs.CacheStoreError, match="lock-busy"):
            upd.reset_schema_cache()
    finally:
        cs.release_cache_lock(held)
    assert (await upd.run_update_check(packaged, fetch=fetch, manual=True)).status == "updated"
    assert sorted(upd.reset_schema_cache()) == ["check-state.json", "tapir.json"]


async def test_packaged_replay_does_not_cache_distribution_specific_bytes(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    _, original_js = cache_document_bytes(version="1.5.9")
    fetch = FakeGitHub(routes_for("1.5.9", commit=UPSTREAM_COMMIT, commands_js=original_js))
    outcome = await upd.run_update_check(packaged, fetch=fetch, manual=True)
    assert outcome.status == "current"
    assert not cs.snapshot_path().exists()


async def test_terminal_listing_outcomes_preserve_active_bytes_and_consume_etag(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    active, active_js = cache_document_bytes(version="1.6.0")
    cs.atomically_replace(cs.snapshot_path(), active)
    cs.store_check_state(cs.CheckState(release_etag='"old"'))

    asset_drift = routes_for(
        "1.6.0", commit=UPSTREAM_COMMIT, commands_js=active_js, etag='"assets"'
    )
    asset_drift[releases_page_one_url()] = FetchOutcome(
        200,
        {"ETag": '"assets"'},
        json.dumps(
            [
                {
                    "tag_name": "1.6.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [{"name": "TapirAddOn_AC29_Mac.zip"}],
                }
            ]
        ).encode(),
    )
    for routes, status, etag in [
        (
            routes_for("1.6.0", commands_js=active_js, etag='"moved"'),
            "upstream-equivocation",
            '"moved"',
        ),
        (
            routes_for("1.6.0", commit=UPSTREAM_COMMIT, etag='"changed-input"'),
            "upstream-equivocation",
            '"changed-input"',
        ),
        (asset_drift, "upstream-equivocation", '"assets"'),
        (routes_for("1.5.7", etag='"older"'), "upstream-rollback", '"older"'),
        (
            routes_for("1.6.0", commit=UPSTREAM_COMMIT, commands_js=active_js, etag='"replay"'),
            "current",
            '"replay"',
        ),
        (
            routes_for("1.6.0", commit=UPSTREAM_COMMIT, commands_js=active_js, etag=None),
            "current",
            None,
        ),
    ]:
        outcome = await upd.run_update_check(packaged, fetch=FakeGitHub(routes), manual=True)
        assert outcome.status == status
        assert cs.snapshot_path().read_bytes() == active
        assert cs.load_check_state().release_etag == etag


async def test_failed_fetches_never_erase_the_stored_etag(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    cs.store_check_state(cs.CheckState(release_etag='"keep"'))
    routes = routes_for("1.6.0", etag='"transient"')
    del routes[raw_source_url(NEW_COMMIT, LICENSE_PATH)]
    outcome = await upd.run_update_check(packaged, fetch=FakeGitHub(routes), manual=True)
    assert outcome.status == "failed"
    assert cs.load_check_state().release_etag == '"keep"'


def _tampering_fetch(
    routes: Mapping[str, FetchOutcome], tamper: Callable[[], None]
) -> Callable[[str, int], Awaitable[FetchOutcome]]:
    state = {"done": False}

    async def fetch(url: str, maximum: int) -> FetchOutcome:
        del maximum
        if not state["done"]:
            state["done"] = True
            tamper()
        return routes.get(url, FetchOutcome(status=404, headers={}, body=b""))

    return fetch


async def test_replaced_lease_refuses_completion(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    thief = str(uuid.uuid4())

    def replace_lease() -> None:
        cs.store_check_state(
            cs.CheckState(
                lease=cs.CacheLease(id=thief, wall=time.time(), monotonic=time.monotonic())
            )
        )

    fetch = _tampering_fetch(routes_for("1.6.0"), replace_lease)
    outcome = await upd.run_update_check(packaged, fetch=fetch, manual=True)
    assert outcome == upd.UpdateOutcome("failed", "lease-takeover")
    assert not cs.snapshot_path().exists()
    active_lease_after_replace = cs.load_check_state().lease
    assert active_lease_after_replace is not None
    assert active_lease_after_replace.id == thief


async def test_reset_racing_an_update_is_never_overwritten_later(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    payload, _ = cache_document_bytes(version="1.6.0")
    cs.atomically_replace(cs.snapshot_path(), payload)

    def reset_midflight() -> None:
        assert sorted(upd.reset_schema_cache()) == ["check-state.json", "tapir.json"]

    fetch = _tampering_fetch(routes_for("2.0.0"), reset_midflight)
    outcome = await upd.run_update_check(packaged, fetch=fetch, manual=True)
    assert outcome.error == "lease-takeover"
    assert not cs.snapshot_path().exists(), "reset racing an update must win"
    state = cs.load_check_state()
    assert state.lease is None and state.last_outcome is None
    await asyncio.sleep(0.05)
    assert not cs.snapshot_path().exists(), "no late publication may follow"


async def test_slow_claim_cannot_write_a_lease_after_attempt_deadline(
    cache_env: Path,
    packaged: upd.PackagedTapir,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upd, "ATTEMPT_TIMEOUT_SECONDS", 0.1)
    real_load = cs.load_check_state

    def slow_load() -> cs.CheckState:
        time.sleep(0.2)
        return real_load()

    monkeypatch.setattr(upd, "load_check_state", slow_load)
    fake = FakeGitHub({})
    outcome = await upd.run_update_check(packaged, fetch=fake, manual=True)
    assert outcome == upd.UpdateOutcome("failed", "attempt-timeout")
    assert fake.calls == []
    assert cs.load_check_state().lease is None
    assert not cs.snapshot_path().exists()


async def test_sync_transform_delay_hits_attempt_deadline(
    cache_env: Path,
    packaged: upd.PackagedTapir,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Regression: a synchronous transform must not publish after the absolute
    # attempt deadline; the budget is re-checked before any mutation.
    monkeypatch.setattr(upd, "ATTEMPT_TIMEOUT_SECONDS", 0.3)
    real_transform = transform_inputs

    def slow_transform(*args: Any, **kwargs: Any) -> dict[str, Any]:
        time.sleep(0.6)
        return real_transform(*args, **kwargs)

    monkeypatch.setattr(ts, "transform_inputs", slow_transform)
    accepted: list[str] = []
    outcome = await upd.run_update_check(
        packaged,
        fetch=FakeGitHub(routes_for("1.6.0")),
        manual=True,
        on_accepted=lambda snapshot: accepted.append(snapshot.provider_version),
    )
    assert outcome == upd.UpdateOutcome("failed", "attempt-timeout")
    assert not cs.snapshot_path().exists(), "late publication after expiry"
    assert accepted == [], "no callback may run after expiry"
    state = cs.load_check_state()
    assert state.last_outcome == "failed"
    assert state.lease is None or cs.lease_is_stale(
        state.lease, now_wall=time.time(), now_monotonic=time.monotonic()
    )
    await asyncio.sleep(0.1)
    assert not cs.snapshot_path().exists(), "no late write after drain"


async def test_cancellation_during_synchronous_transform_window(
    cache_env: Path,
    packaged: upd.PackagedTapir,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A helper thread requests cancellation while the event loop is inside the
    # synchronous transform. The explicit post-transform checkpoint must then
    # deliver it before publication.
    monkeypatch.setattr(upd, "ATTEMPT_TIMEOUT_SECONDS", 30.0)
    transform_started = threading.Event()
    release_transform = threading.Event()
    helper_finished = threading.Event()
    real_transform = transform_inputs

    def blocking_transform(*args: Any, **kwargs: Any) -> dict[str, Any]:
        transform_started.set()
        if not release_transform.wait(5.0):
            raise RuntimeError("cancellation helper did not release transform")
        return real_transform(*args, **kwargs)

    monkeypatch.setattr(ts, "transform_inputs", blocking_transform)
    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(
        upd.run_update_check(packaged, fetch=FakeGitHub(routes_for("1.6.0")), manual=True)
    )

    def request_cancellation() -> None:
        if transform_started.wait(5.0):
            loop.call_soon_threadsafe(task.cancel)
        release_transform.set()
        helper_finished.set()

    helper = threading.Thread(target=request_cancellation)
    helper.start()
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        release_transform.set()
        helper.join(timeout=5.0)
    assert helper_finished.is_set()
    assert not helper.is_alive()
    assert not cs.snapshot_path().exists()
    assert cs.load_check_state().lease is None
    await asyncio.sleep(0)
    assert not cs.snapshot_path().exists(), "no late write after cancel"


async def test_concurrent_cache_replacement_is_preserved_and_update_can_retry(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    active, _ = cache_document_bytes(version="1.6.0")
    concurrent, _ = cache_document_bytes(version="1.7.0")
    cs.atomically_replace(cs.snapshot_path(), active)
    cs.store_check_state(cs.CheckState(release_etag='"old"'))
    real_read = upd.read_cached_snapshot

    def racing_read() -> cs.CacheSnapshotResult:
        result = real_read()
        cs.atomically_replace(cs.snapshot_path(), concurrent)
        return result

    with pytest.MonkeyPatch.context() as scoped:
        scoped.setattr(upd, "read_cached_snapshot", racing_read)
        outcome = await upd.run_update_check(
            packaged, fetch=FakeGitHub(routes_for("2.0.0")), manual=True
        )
    assert outcome == upd.UpdateOutcome("failed", "cache-concurrent-change")
    assert cs.snapshot_path().read_bytes() == concurrent
    assert cs.load_check_state().release_etag == '"old"'

    retry = await upd.run_update_check(
        packaged, fetch=FakeGitHub(routes_for("2.0.0", etag='"next"')), manual=True
    )
    assert retry.status == "updated"
    assert upd.schemas_status(packaged, mode="automatic", auto_enabled=True)["active"] == {
        "origin": "cache",
        "version": "2.0.0",
    }
    assert cs.load_check_state().release_etag == '"next"'


async def test_status_exposes_observed_assets_of_the_cached_release(
    cache_env: Path,
    packaged: upd.PackagedTapir,
) -> None:
    routes = routes_for("1.7.0")
    routes[releases_page_one_url()] = FetchOutcome(
        status=200,
        headers={"ETag": '"assets-etag"'},
        body=json.dumps(
            [
                {
                    "tag_name": "1.7.0",
                    "draft": False,
                    "prerelease": False,
                    "assets": [
                        {"name": "TapirAddOn_AC29_Mac.zip"},
                        {"name": "TapirAddOn_AC30_Win.apx"},
                        {"name": "source.zip"},
                    ],
                }
            ]
        ).encode("utf-8"),
    )
    outcome = await upd.run_update_check(packaged, fetch=FakeGitHub(routes), manual=True)
    assert outcome.status == "updated"
    cached = cs.read_cached_snapshot().cached
    assert cached is not None
    assert cached.observed_majors == (29, 30)
    assert cached.observed_platforms == ("macos", "windows")
    report = upd.schemas_status(packaged, mode="automatic", auto_enabled=True)
    assert report["cache"]["observed_assets"] == {
        "majors": [29, 30],
        "platforms": ["macos", "windows"],
    }


async def test_fractional_failure_preserves_cache_etag_and_retry(
    cache_env: Path, packaged: upd.PackagedTapir
) -> None:
    package_file = Path(upd.__file__).with_name("tapir.json")
    package_before = package_file.read_bytes()
    accepted: list[ProviderSnapshot] = []
    first = await upd.run_update_check(
        packaged, fetch=FakeGitHub(routes_for("2.0.0")), manual=True, on_accepted=accepted.append
    )
    assert first.status == "updated"
    cached = cs.read_cached_snapshot().cached
    assert cached is not None
    assert accepted == [cached.snapshot]
    old = cs.snapshot_path().read_bytes()
    malformed = source_js().replace(b"6.283185307179587", b"1.00000000000000001")
    failure = await upd.run_update_check(
        packaged,
        fetch=FakeGitHub(routes_for("2.2.0", commands_js=malformed, etag='"bad"')),
        manual=True,
        on_accepted=accepted.append,
    )
    assert failure == upd.UpdateOutcome("failed", "fractional-precision-loss")
    assert cs.snapshot_path().read_bytes() == old
    assert len(accepted) == 1
    state = cs.load_check_state()
    assert state.release_etag == '"etag-new"'
    assert state.last_error == "fractional-precision-loss"
    assert state.lease is None
    good = FakeGitHub(routes_for("2.2.0", etag='"good"'))
    skipped = await upd.run_update_check(packaged, fetch=good)
    assert skipped.status == "current"
    assert not good.calls
    corrected = await upd.run_update_check(
        packaged, fetch=good, manual=True, auto_enabled=False, on_accepted=accepted.append
    )
    assert corrected.status == "updated"
    assert [item.provider_version for item in accepted] == ["2.0.0", "2.2.0"]
    assert cs.load_check_state().release_etag == '"good"'
    assert cs.load_check_state().last_error is None
    cached = cs.read_cached_snapshot().cached
    assert cached is not None and accepted[-1] == cached.snapshot
    assert package_file.read_bytes() == package_before


async def test_committed_snapshot_is_published_even_if_check_state_write_fails(
    cache_env: Path, packaged: upd.PackagedTapir, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = upd.store_check_state

    def fail_after_commit(state: cs.CheckState) -> None:
        if state.last_outcome == "updated":
            raise cs.CacheStoreError("cache-write")
        original(state)

    monkeypatch.setattr(upd, "store_check_state", fail_after_commit)
    accepted: list[ProviderSnapshot] = []
    outcome = await upd.run_update_check(
        packaged, fetch=FakeGitHub(routes_for("2.2.0")), manual=True, on_accepted=accepted.append
    )
    assert outcome == upd.UpdateOutcome("failed", "cache-write")
    cached = cs.read_cached_snapshot().cached
    assert cached is not None
    assert accepted == [cached.snapshot]
    assert cached.version == "2.2.0"
    assert cs.load_check_state().lease is None


def test_maintainer_update_and_reproduction(
    packaged: upd.PackagedTapir,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "tapir.json"
    target.write_bytes(packaged.payload)
    base = tmp_path / "base.json"
    base.write_bytes(packaged.payload)
    monkeypatch.setattr(generator, "SNAPSHOT_PATH", target)
    monkeypatch.setenv("ARCHICAD_MCP_OFFLINE", "1")
    monkeypatch.setenv("ARCHICAD_MCP_AUTO_UPDATE", "0")

    _, original_js = cache_document_bytes(version="1.5.9")
    fake = FakeGitHub(routes_for("1.5.9", commit=UPSTREAM_COMMIT, commands_js=original_js))

    def transport(session: object, *, stored_etag: str | None) -> FakeGitHub:
        assert stored_etag is None
        return fake

    monkeypatch.setattr(generator, "aiohttp_fetch", transport)
    assert generator.main(["check"]) == 0
    assert fake.calls == [
        raw_source_url(UPSTREAM_COMMIT, path)
        for path in (COMMAND_DEFINITIONS_PATH, COMMON_SCHEMA_DEFINITIONS_PATH, LICENSE_PATH)
    ]

    fake = FakeGitHub(routes_for("1.6.0"))
    assert generator.main(["check", "--latest"]) == 2
    assert "snapshot-stale" in capsys.readouterr().err
    assert target.read_bytes() == packaged.payload

    assert generator.main(["update"]) == 0
    updated = target.read_bytes()
    metadata = json.loads(updated)["_metadata"]
    assert metadata["provider_version"] == "1.6.0"
    assert metadata["upstream_commit"] == NEW_COMMIT
    assert metadata["generator"] == "scripts/generate_tapir_snapshot.py"
    assert metadata["inputs"] == {
        "command_definitions.js": sha256_hex(source_js()),
        "common_schema_definitions.js": sha256_hex(COMMON_JS),
    }
    assert "distribution" not in metadata and "observed_assets" not in metadata
    assert "updated: Tapir 1.6.0" in capsys.readouterr().out

    before = target.stat().st_mtime_ns
    assert generator.main(["check", "--latest", "--base", str(base)]) == 0
    assert generator.main(["check"]) == 0
    assert generator.main(["update"]) == 0
    assert "current: Tapir 1.6.0" in capsys.readouterr().out
    assert target.read_bytes() == updated
    assert target.stat().st_mtime_ns == before
    assert sorted(p.name for p in tmp_path.iterdir()) == ["base.json", "tapir.json"]

    # A same-version base with different valid provenance cannot be accepted.
    changed_base = json.loads(updated)
    changed_base["_metadata"]["upstream_commit"] = UPSTREAM_COMMIT
    base.write_bytes(serialize_tapir_snapshot(changed_base))
    assert generator.main(["check", "--latest", "--base", str(base)]) == 2
    assert "upstream-equivocation" in capsys.readouterr().err
    assert target.read_bytes() == updated


def test_maintainer_refuses_untrusted_candidates_without_writing(
    packaged: upd.PackagedTapir,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "tapir.json"
    target.write_bytes(packaged.payload)
    monkeypatch.setattr(generator, "SNAPSHOT_PATH", target)
    _, original_js = cache_document_bytes(version="1.5.9")

    bad_license = routes_for("1.6.0")
    bad_license[raw_source_url(NEW_COMMIT, LICENSE_PATH)] = FetchOutcome(200, {}, b"changed")
    bad_input = routes_for("1.6.0", commands_js=b"not documentation")
    moved_tag = routes_for("1.5.9", commands_js=original_js)
    changed_input = routes_for("1.5.9", commit=UPSTREAM_COMMIT)
    no_listing = {releases_page_one_url(): FetchOutcome(304, {}, None)}
    fake = FakeGitHub(bad_license)

    def transport(session: object, *, stored_etag: str | None) -> FakeGitHub:
        assert stored_etag is None
        return fake

    monkeypatch.setattr(generator, "aiohttp_fetch", transport)
    for routes, reason in [
        (bad_license, "license-identity-drift"),
        (bad_input, "envelope"),
        (routes_for("1.5.7"), "upstream-rollback"),
        (moved_tag, "upstream-equivocation"),
        (changed_input, "upstream-equivocation"),
        (no_listing, "redirect-refused"),
    ]:
        fake = FakeGitHub(routes)
        assert generator.main(["update"]) == 2
        assert reason in capsys.readouterr().err
        assert target.read_bytes() == packaged.payload

    # Immutable reproduction checks the declared old hashes, not the new inputs.
    fake = FakeGitHub(changed_input)
    assert generator.main(["check"]) == 2
    assert "input-sha256-mismatch:command_definitions.js" in capsys.readouterr().err
    assert target.read_bytes() == packaged.payload
    assert list(tmp_path.iterdir()) == [target]
