#!/usr/bin/env python3
"""Manage only the trusted Tapir updater's snapshot-only pull request."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

REPO = "Boti-Ormandi/archicad-mcp"
APP = "archicad-mcp-tapir-updater"
BOT = f"{APP}[bot]"
PREFIX = "automation/tapir-"
SNAPSHOT = "src/archicad_mcp/schemas/tapir.json"
MODIFIED = b"M\0" + SNAPSHOT.encode() + b"\0"
WORKTREE_MODIFIED = b" M " + SNAPSHOT.encode() + b"\0"
CHECKS = {
    "quality",
    "Native state transactions (ubuntu-latest)",
    "Native state transactions (macos-latest)",
    "artifact-smoke",
}
BRANCH = re.compile(rf"{PREFIX}([0-9a-f]{{40}})-([0-9a-f]{{40}})-[0-9]+-[0-9]+")
SHA = re.compile(r"[0-9a-f]{40}")


def require(condition: bool, reason: str) -> None:
    if not condition:
        raise RuntimeError(reason)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], timeout=60)


def revision(ref: str) -> str:
    return git("rev-parse", "--verify", ref).decode().strip()


def api(path: str, *args: str) -> Any:
    return json.loads(
        subprocess.check_output(["gh", "api", f"repos/{REPO}/{path}", *args], timeout=60)
    )


def output(**values: str) -> None:
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as file:
        for name, value in values.items():
            file.write(f"{name}={value}\n")


def master_is(base: str) -> None:
    remote = git("ls-remote", "--exit-code", "origin", "refs/heads/master")
    require(remote.decode().split() == [base, "refs/heads/master"], "master advanced; retry")


def snapshot_blob(commit: str) -> str:
    mode, kind, blob = git("ls-tree", commit, "--", SNAPSHOT).decode().split("\t")[0].split()
    require(mode == "100644" and kind == "blob", "snapshot is not a regular tracked file")
    return blob


def local_candidate(base: str, blob: str, head: str | None = None) -> bool:
    require(bool(SHA.fullmatch(base) and SHA.fullmatch(blob)), "invalid candidate identity")
    local_head = revision("HEAD")
    require(local_head in (base, head), "unexpected local HEAD")
    changed = snapshot_blob(base) != blob
    require(
        git("hash-object", "--no-filters", SNAPSHOT).decode().strip() == blob,
        "local snapshot changed",
    )
    status = WORKTREE_MODIFIED if changed and local_head == base else b""
    require(
        git("status", "--porcelain=v1", "-z", "--untracked-files=all") == status
        and git("diff", "--name-status", "-z", "--no-renames", base, "--")
        == (MODIFIED if changed else b"")
        and not git("diff", "--summary", base, "--"),
        "unexpected local changes",
    )
    return changed


def prepare() -> None:
    base = revision("HEAD")
    blob = git("hash-object", "--no-filters", SNAPSHOT).decode().strip()
    local_candidate(base, blob)
    output(base=base, blob=blob)


def branch_identity(pr: dict[str, Any], *, state: str = "open") -> tuple[str, str, str]:
    branch = pr["head"]["ref"]
    match = BRANCH.fullmatch(branch)
    require(
        match is not None
        and pr["user"]["login"] == BOT
        and (pr["head"]["repo"] or {}).get("full_name") == REPO
        and pr["base"]["repo"]["full_name"] == REPO
        and pr["base"]["ref"] == "master"
        and pr["state"] == state
        and not pr["draft"]
        and pr["auto_merge"] is None
        and bool(SHA.fullmatch(pr["head"]["sha"])),
        "unexpected Tapir PR identity or state",
    )
    assert match is not None
    return branch, match[1], match[2]


def verify_commit(base: str, head: str, blob: str) -> None:
    require(
        git("rev-list", "--parents", "-n", "1", head).decode().split() == [head, base]
        and git("diff", "--name-status", "-z", "--no-renames", base, head, "--") == MODIFIED
        and snapshot_blob(base) != blob
        and snapshot_blob(head) == blob,
        "Tapir branch is not the exact single snapshot-only commit",
    )


def inspect(pr: dict[str, Any]) -> tuple[str, str]:
    branch, base, blob = branch_identity(pr)
    git("fetch", "--no-tags", "origin", f"refs/heads/{branch}")
    head = pr["head"]["sha"]
    require(revision("FETCH_HEAD") == head, "Tapir branch changed")
    verify_commit(base, head, blob)
    return base, blob


def owned_pr() -> dict[str, Any] | None:
    pages = api("pulls?state=open&per_page=100", "--paginate", "--slurp")
    prs = [
        pr
        for page in pages
        for pr in page
        if pr["user"]["login"] == BOT or pr["head"]["ref"].startswith(PREFIX)
    ]
    require(len(prs) <= 1, "more than one open Tapir PR")
    if not prs:
        return None
    return cast(dict[str, Any], api(f"pulls/{prs[0]['number']}"))


def current_pr(number: int, base: str, blob: str, head: str) -> dict[str, Any]:
    pr = cast(dict[str, Any], api(f"pulls/{number}"))
    require(
        pr["head"]["sha"] == head and pr["base"]["sha"] == base and inspect(pr) == (base, blob),
        "Tapir PR head or base changed",
    )
    master_is(base)
    require(local_candidate(base, blob, head), "candidate is unchanged")
    return pr


def required_checks(head: str) -> dict[str, dict[str, Any]]:
    pages = api(f"commits/{head}/check-suites?app_id=15368&per_page=100", "--paginate", "--slurp")
    suites = [suite for page in pages for suite in page["check_suites"]]
    if not suites:
        return {}
    require(
        all(suite["app"]["id"] == 15368 and suite["head_sha"] == head for suite in suites),
        "unexpected CI suite",
    )
    # Reopening a PR creates a new suite on the same head; older suites remain visible.
    latest = max(suites, key=lambda suite: (suite["created_at"], suite["id"]))
    suite_id = latest["id"]
    pages = api(
        f"check-suites/{suite_id}/check-runs?filter=latest&per_page=100", "--paginate", "--slurp"
    )
    checks: dict[str, dict[str, Any]] = {}
    for page in pages:
        for check in page["check_runs"]:
            name = check["name"]
            if name not in CHECKS:
                continue
            require(
                name not in checks
                and check["head_sha"] == head
                and check["app"]["id"] == 15368
                and check["check_suite"]["id"] == suite_id,
                "ambiguous CI checks",
            )
            checks[name] = check
    return checks


def run_id(check: dict[str, Any]) -> str:
    match = re.fullmatch(
        rf"https://github\.com/{REPO}/actions/runs/([0-9]+)/job/{check['id']}",
        check["details_url"],
    )
    require(match is not None, "required check is not a GitHub Actions job")
    assert match is not None
    return match[1]


def push(*args: str) -> None:
    # The app token is resolved from GH_TOKEN only for this Git invocation.
    git(
        "-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential", "push", *args
    )


def delete_branch(pr: dict[str, Any], branch: str, head: str) -> None:
    require(
        branch_identity(pr, state="closed")[0] == branch and pr["head"]["sha"] == head,
        "closed PR changed; refusing branch deletion",
    )
    ref = f"refs/heads/{branch}"
    remote = git("ls-remote", "origin", ref)
    if remote:
        require(remote.decode().split() == [head, ref], "branch changed; refusing deletion")
        # A deletion-only lease prevents removing a ref changed after verification.
        push(f"--force-with-lease={ref}:{head}", "origin", f":{ref}")


def retire(pr: dict[str, Any], base: str) -> None:
    branch, _, _ = branch_identity(pr)
    head = pr["head"]["sha"]
    number = pr["number"]
    latest = api(f"pulls/{number}")
    require(
        branch_identity(latest) == branch_identity(pr) and latest["head"]["sha"] == head,
        "PR changed before closing",
    )
    master_is(base)
    closed = api(f"pulls/{number}", "--method", "PATCH", "-f", "state=closed")
    delete_branch(closed, branch, head)


def propose(base: str, blob: str) -> None:
    changed = local_candidate(base, blob)
    master_is(base)
    pr = owned_pr()
    if pr is not None:
        previous = inspect(pr)
        if changed and previous == (base, blob):
            head = pr["head"]["sha"]
            number = pr["number"]
            current_pr(number, base, blob, head)
            checks = required_checks(head)
            previous_runs: set[str] = set()
            if any(
                check["status"] == "completed" and check["conclusion"] != "success"
                for check in checks.values()
            ):
                previous_runs = {run_id(check) for check in checks.values()}
                current_pr(number, base, blob, head)
                closed = api(f"pulls/{number}", "--method", "PATCH", "-f", "state=closed")
                require(
                    branch_identity(closed, state="closed") == branch_identity(pr)
                    and closed["head"]["sha"] == head,
                    "PR changed during retry",
                )
                master_is(base)
                api(f"pulls/{number}", "--method", "PATCH", "-f", "state=open")
                current_pr(number, base, blob, head)
            output(pr=str(number), head=head, previous_runs=",".join(sorted(previous_runs)))
            return
        retire(pr, base)

    if not changed:
        master_is(base)
        sys.stdout.write("Packaged Tapir is current; no update PR needed.\n")
        return

    branch = (
        f"{PREFIX}{base}-{blob}-{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}"
    )
    require(BRANCH.fullmatch(branch) is not None, "invalid automation branch")
    require(
        not git("ls-remote", "origin", f"refs/heads/{branch}"), "automation branch already exists"
    )
    git("add", "--", SNAPSHOT)
    git(
        "-c",
        f"user.name={BOT}",
        "-c",
        f"user.email=366094623+{BOT}@users.noreply.github.com",
        "commit",
        "-m",
        "Update packaged Tapir snapshot",
    )
    head = revision("HEAD")
    verify_commit(base, head, blob)
    local_candidate(base, blob, head)
    master_is(base)
    ref = f"refs/heads/{branch}"
    # An empty expected value permits only creation, never a fast-forward of a racing ref.
    push(f"--force-with-lease={ref}:", "origin", f"{head}:{ref}")
    master_is(base)
    require(owned_pr() is None, "another Tapir PR appeared")
    pr = api(
        "pulls",
        "--method",
        "POST",
        "-f",
        "title=Update packaged Tapir snapshot",
        "-f",
        f"head={branch}",
        "-f",
        "base=master",
        "-f",
        "body=Automatically generated from the highest stable upstream Tapir release.",
    )
    current_pr(pr["number"], base, blob, head)
    output(pr=str(pr["number"]), head=head, previous_runs="")


def registered_run(checks: dict[str, dict[str, Any]], previous: set[str]) -> str | None:
    if checks.keys() != CHECKS:
        return None
    runs = {run_id(check) for check in checks.values()}
    if len(runs) != 1 or runs & previous:
        return None
    return runs.pop()


def successful_jobs(checks: dict[str, dict[str, Any]]) -> str:
    require(
        checks.keys() == CHECKS
        and all(
            check["status"] == "completed" and check["conclusion"] == "success"
            for check in checks.values()
        ),
        "all four required checks must succeed",
    )
    return ",".join(sorted(str(check["id"]) for check in checks.values()))


def wait(number: int, base: str, blob: str, head: str) -> None:
    pr = current_pr(number, base, blob, head)
    previous = set(os.environ["PREVIOUS_RUNS"].split(",")) - {""}
    deadline = time.monotonic() + 120
    while (run := registered_run(required_checks(head), previous)) is None:
        require(time.monotonic() < deadline, "required CI did not register a current run")
        time.sleep(5)

    subprocess.run(
        ["gh", "pr", "checks", str(number), "--repo", REPO, "--required", "--watch", "--fail-fast"],
        check=True,
        timeout=1000,
    )
    checks = required_checks(head)
    require(registered_run(checks, previous) == run, "CI run changed during observation")
    jobs = successful_jobs(checks)
    # The check rollup alone can include skipped jobs or jobs from different attempts.
    deadline = time.monotonic() + 30
    while (ci := api(f"actions/runs/{run}"))["status"] != "completed":
        require(time.monotonic() < deadline, "CI run did not complete")
        time.sleep(3)
    require(
        ci["path"] == ".github/workflows/ci.yml"
        and ci["event"] == "pull_request"
        and ci["head_sha"] == head
        and ci["head_branch"] == pr["head"]["ref"]
        and ci["repository"]["full_name"] == REPO
        and ci["head_repository"]["full_name"] == REPO
        and ci["conclusion"] == "success"
        and any(
            item["number"] == number
            and item["base"]["ref"] == "master"
            and item["base"]["sha"] == base
            and item["base"]["repo"]["id"] == pr["base"]["repo"]["id"]
            and item["head"]["ref"] == pr["head"]["ref"]
            and item["head"]["sha"] == head
            and item["head"]["repo"]["id"] == pr["head"]["repo"]["id"]
            for item in ci["pull_requests"]
        ),
        "CI is not a successful run for the exact PR head and base",
    )
    pages = api(
        f"actions/runs/{run}/attempts/{ci['run_attempt']}/jobs?per_page=100",
        "--paginate",
        "--slurp",
    )
    attempt_jobs = [job for page in pages for job in page["jobs"] if job["name"] in CHECKS]
    require(
        len(attempt_jobs) == len(CHECKS)
        and {job["name"] for job in attempt_jobs} == CHECKS
        and all(
            job["id"] == checks[job["name"]]["id"]
            and job["head_sha"] == head
            and job["status"] == "completed"
            and job["conclusion"] == "success"
            for job in attempt_jobs
        ),
        "CI jobs do not belong to one successful attempt",
    )
    current_pr(number, base, blob, head)
    output(jobs=jobs)


def merge(number: int, base: str, blob: str, head: str) -> None:
    pr = current_pr(number, base, blob, head)
    require(
        successful_jobs(required_checks(head)) == os.environ["VERIFIED_JOBS"],
        "required CI changed after freshness verification",
    )
    master_is(base)
    # The direct merge endpoint has a head-SHA guard and cannot arm auto-merge or a merge queue.
    result = api(
        f"pulls/{number}/merge", "--method", "PUT", "-f", f"sha={head}", "-f", "merge_method=squash"
    )
    require(result["merged"], "GitHub refused the exact-head merge")
    merged = api(f"pulls/{number}")
    require(merged["merged"], "PR did not merge")
    delete_branch(merged, pr["head"]["ref"], head)


def main() -> None:
    operation = sys.argv[1]
    if operation == "prepare":
        prepare()
        return
    base, blob = os.environ["BASE"], os.environ["BLOB"]
    if operation in {"propose", "merge"}:
        require(os.environ["APP_SLUG"] == APP, "unexpected GitHub App")
    if operation == "propose":
        propose(base, blob)
    elif operation == "wait":
        wait(int(os.environ["PR"]), base, blob, os.environ["HEAD_SHA"])
    elif operation == "merge":
        merge(int(os.environ["PR"]), base, blob, os.environ["HEAD_SHA"])
    else:
        raise ValueError("unexpected operation")


if __name__ == "__main__":
    main()
