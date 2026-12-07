#!/usr/bin/env python3
"""Classify the exact CI source comparison and independently verify changed Tapir inputs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

SNAPSHOT = "src/archicad_mcp/schemas/tapir.json"
GENERATION_INPUTS = {
    "scripts/generate_tapir_snapshot.py",
    "src/archicad_mcp/__init__.py",
    "src/archicad_mcp/schemas/__init__.py",
    "src/archicad_mcp/schemas/atomic_file.py",
    "src/archicad_mcp/schemas/github_release.py",
    "src/archicad_mcp/schemas/json_numbers.py",
    "src/archicad_mcp/schemas/registry.py",
    "src/archicad_mcp/schemas/semver.py",
    "src/archicad_mcp/schemas/tapir_source.py",
    "LICENSE.tapir",
    ".gitattributes",
    "pyproject.toml",
    "uv.lock",
}
REBUILD_INPUTS = GENERATION_INPUTS | {
    SNAPSHOT,
    "src/archicad_mcp/schemas/builtin.json",
    "requirements/build.txt",
    "README.md",
    "LICENSE",
    ".gitignore",
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    "scripts/check_ci_changes.py",
}


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def commit(value: str) -> str:
    if re.fullmatch(r"[0-9a-f]{40}", value) is None:
        raise ValueError("invalid event commit")
    return git("rev-parse", "--verify", f"{value}^{{commit}}").decode().strip()


def changed_paths(base: str, head: str) -> set[str]:
    return {
        path.decode("utf-8", errors="surrogateescape")
        for path in git("diff", "--name-only", "-z", "--no-renames", base, head, "--").split(b"\0")
        if path
    }


def check_snapshot(base: str, *, latest: bool) -> None:
    env = {**os.environ, "PYTHONPATH": str(Path("src").resolve())}
    subprocess.run(["uv", "sync", "--frozen", "--no-dev", "--no-install-project"], check=True)
    command = ["uv", "run", "--no-sync", "python", "scripts/generate_tapir_snapshot.py", "check"]
    with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as directory:
        if latest:
            base_file = Path(directory) / "base.json"
            base_file.write_bytes(git("cat-file", "blob", f"{base}:{SNAPSHOT}"))
            command.extend(["--latest", "--base", str(base_file)])
        subprocess.run(command, env=env, check=True)


def main() -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_bytes())
    head = git("rev-parse", "HEAD").decode().strip()
    if os.environ["GITHUB_EVENT_NAME"] == "pull_request":
        pr = event["pull_request"]
        base, pr_head = commit(pr["base"]["sha"]), commit(pr["head"]["sha"])
        parents = git("show", "-s", "--format=%P", head).decode().split()
        if parents != [base, pr_head]:
            raise ValueError("CI checkout is not the exact event merge commit")
        changes = changed_paths(base, head)
        bot = pr["user"]["login"] == "archicad-mcp-tapir-updater[bot]"
        namespace = pr["head"]["ref"].startswith("automation/tapir-")
        if (bot or namespace) and (
            not (bot and namespace)
            or pr["head"]["repo"]["full_name"] != pr["base"]["repo"]["full_name"]
            or pr["base"]["ref"] != "master"
            or git("merge-base", base, pr_head).decode().strip() != base
            or changes != {SNAPSHOT}
        ):
            raise ValueError("Tapir automation PR must change only the snapshot from master")
        if SNAPSHOT in changes:
            check_snapshot(base, latest=True)
        elif changes & GENERATION_INPUTS:
            check_snapshot(base, latest=False)
        rebuild = bool(changes & REBUILD_INPUTS)
    elif os.environ["GITHUB_EVENT_NAME"] == "push":
        try:
            if commit(event["after"]) != head:
                raise ValueError("CI checkout differs from push")
            rebuild = bool(changed_paths(commit(event["before"]), head) & REBUILD_INPUTS)
        except (ValueError, KeyError, subprocess.CalledProcessError):
            rebuild = True
    else:
        raise ValueError("unexpected CI event")

    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"rebuild={str(rebuild).lower()}\n")


if __name__ == "__main__":
    main()
