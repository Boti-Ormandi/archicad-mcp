"""Cache persistence and real native lock transactions."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import subprocess
import sys
import time
import uuid
from importlib.resources import files
from pathlib import Path

import pytest

from archicad_mcp.schemas import cache_store as cs
from tests.tapir_fixtures import cache_document_bytes


@pytest.fixture()
def cache_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    return tmp_path


def test_atomic_replacement_and_failed_write_cleanup(cache_env: Path) -> None:
    target = cs.snapshot_path()
    first, _ = cache_document_bytes(version="1.0.0")
    second, _ = cache_document_bytes(version="2.0.0")
    cs.atomically_replace(target, first)
    cs.atomically_replace(target, second)
    assert target.read_bytes() == second
    assert list(target.parent.iterdir()) == [target]
    if os.name != "nt":
        assert stat.S_IMODE(target.stat().st_mode) == 0o600

    directory = target.parent / "occupied"
    directory.mkdir()
    occupant = directory / "keep"
    occupant.write_bytes(first)
    with pytest.raises(cs.CacheStoreError, match="cache-write"):
        cs.atomically_replace(directory, second)
    assert occupant.read_bytes() == first
    assert target.read_bytes() == second
    assert set(target.parent.iterdir()) == {target, directory}


def test_persisted_check_state_recovers_from_corruption(cache_env: Path) -> None:
    lease = cs.CacheLease(id=str(uuid.uuid4()), wall=100.0, monotonic=5.0)
    state = cs.CheckState(
        last_check_wall=1234.5, last_outcome="updated", release_etag='"e"', lease=lease
    )
    cs.store_check_state(state)
    path = cs.check_state_path()
    valid = path.read_bytes()
    assert cs.load_check_state() == state
    assert path.parent == cache_env / "archicad-mcp" / "schema-cache"

    root = json.loads(valid)
    hostiles = [
        b"{truncated",
        b"x" * (cs.CHECK_STATE_MAX_BYTES + 1),
        json.dumps({**root, "extra": 1}).encode(),
        valid[:-1] + b',"last_outcome":"failed"}',
        json.dumps({**root, "last_check_wall": float("nan")}).encode(),
        valid.replace(b"1234.5", b"1e999"),
        json.dumps({**root, "last_check_wall": -1.0}).encode(),
        json.dumps({**root, "lease": {**root["lease"], "id": "foreign"}}).encode(),
        json.dumps({**root, "lease": {**root["lease"], "monotonic": -1.0}}).encode(),
        json.dumps({**root, "last_error": "secret\ntraceback"}).encode(),
    ]
    for data in hostiles:
        path.write_bytes(data)
        assert cs.load_check_state() == cs.CheckState(), data
    cs.store_check_state(state)
    assert cs.load_check_state() == state


def test_lease_recovers_after_expiry_reboot_and_clock_change() -> None:
    lease = cs.CacheLease(id=str(uuid.uuid4()), wall=1000.0, monotonic=100.0)
    stale_after = cs.LEASE_STALE_SECONDS
    assert not cs.lease_is_stale(
        lease, now_wall=1000.0 + stale_after, now_monotonic=100.0 + stale_after
    )
    assert cs.lease_is_stale(lease, now_wall=900.0, now_monotonic=100.0 + stale_after + 1.0)
    assert cs.lease_is_stale(lease, now_wall=900.0, now_monotonic=1.0)


def test_cache_reader_validates_snapshot_and_distribution(cache_env: Path) -> None:
    payload, _ = cache_document_bytes(version="2.0.0")
    cs.atomically_replace(cs.snapshot_path(), payload)
    result = cs.read_cached_snapshot()
    assert result.error_code is None and result.cached is not None
    assert result.cached.version == "2.0.0"
    assert result.cached.source_sha256 == hashlib.sha256(payload).hexdigest()
    packaged = files("archicad_mcp.schemas").joinpath("tapir.json").read_bytes()
    for data, error in (
        (b"{corrupt", "malformed_tapir_json"),
        (packaged, "unexpected_tapir_distribution"),
        (json.dumps(json.loads(payload)).encode(), "noncanonical_snapshot_bytes"),
    ):
        cs.atomically_replace(cs.snapshot_path(), data)
        result = cs.read_cached_snapshot()
        assert result.cached is None
        assert result.error_code == error


def test_native_lock_is_cross_process_exclusive_and_permanent(cache_env: Path) -> None:
    payload, _ = cache_document_bytes(version="2.0.0")
    cs.atomically_replace(cs.snapshot_path(), payload)
    cs.store_check_state(cs.CheckState(last_outcome="current"))
    ready = cache_env / "child-ready"
    child_code = """
import sys
from pathlib import Path
from archicad_mcp.schemas import cache_store as cs
lock = cs.acquire_cache_lock(timeout=30)
try:
    Path(sys.argv[1]).touch()
    sys.stdin.readline()
finally:
    cs.release_cache_lock(lock)
"""
    with subprocess.Popen(
        [sys.executable, "-c", child_code, str(ready)],
        stdin=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            deadline = time.monotonic() + 30
            while not ready.exists():
                assert child.poll() is None, "lock holder exited before acquiring the lock"
                assert time.monotonic() < deadline, "lock holder did not acquire the lock"
                time.sleep(0.01)
            assert child.poll() is None
            assert cs.try_acquire_cache_lock() is None
            assert cs.cache_lock_path().exists()
        finally:
            if child.stdin is not None:
                child.stdin.close()
            try:
                assert child.wait(timeout=30) == 0
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=5)
                pytest.fail("lock holder did not exit after EOF")

    lock = cs.acquire_cache_lock(timeout=5.0)
    try:
        assert cs.reset_cache() == ["check-state.json", "tapir.json"]
        assert not cs.snapshot_path().exists()
        assert not cs.check_state_path().exists()
        assert cs.cache_lock_path().exists()
        assert cs.try_acquire_cache_lock() is None
    finally:
        cs.release_cache_lock(lock)
    reacquired = cs.try_acquire_cache_lock()
    assert reacquired is not None
    cs.release_cache_lock(reacquired)
    assert cs.cache_lock_path().exists()
