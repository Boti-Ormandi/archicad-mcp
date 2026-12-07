# Schema snapshots and updates

`archicad-mcp` packages command documentation so `get_docs` works before Archicad starts and without network access. This document defines the runtime update and maintainer contracts for those snapshots.

## Active registry

Each package contains two immutable baselines:

- `src/archicad_mcp/schemas/builtin.json` for Archicad's built-in JSON API;
- `src/archicad_mcp/schemas/tapir.json` for the validated Tapir release recorded in its `_metadata` object.

The server validates the packaged documents at startup. For Tapir commands, it selects the newer valid strict-SemVer version between the packaged snapshot and the user-cache snapshot. Equal versions always select the packaged snapshot.

`get_docs` reads this process-wide registry; it does not generate or ingest documentation from a live Archicad instance. A Tapir command's `version` field means introduced or last changed. It does not claim that an older installed add-on implements a later command or has the exact current schema.

## Runtime update channel

When automatic updates are enabled, startup schedules at most one nonblocking check after the shared 24-hour interval has elapsed. Startup never waits for this check, and there is no recurring timer or separate daemon.

The updater:

1. Lists stable, non-draft, non-prerelease releases from [ENZYME-APD/tapir-archicad-automation](https://github.com/ENZYME-APD/tapir-archicad-automation) and selects the highest bare strict-SemVer tag.
2. Resolves and peels the tag to an exact commit instead of trusting `target_commitish`.
3. Downloads `docs/archicad-addon/command_definitions.js`, `docs/archicad-addon/common_schema_definitions.js`, and `LICENSE` at that commit.
4. Transforms the documentation through the same non-executing parser used by the release generator and validates the complete registry.
5. Accepts only a strictly newer version. An equal identity is current; a moved tag, changed accepted hash, or older version is refused.
6. Publishes an accepted snapshot atomically to the user cache and updates the active registry without restarting the server.

Requests use fixed GitHub API and raw-content hosts, strict HTTPS without redirects, and bounded response sizes and timeouts. The updater reads no token or other credential. Future releases are accepted only while the upstream `LICENSE` bytes match the MIT identity pinned by the package; a license change requires a reviewed package release.

This channel trusts the upstream repository, GitHub TLS, and the stable release metadata they provide. The project operates no separate feed or signing service.

## Cache behavior

The cache, check state, and persistent lock live under the operating system's user cache directory. Nothing is written into the installed package. Cache corruption is treated as an absent cache, reported by `doctor` and `schemas status`, and may be replaced by a later valid update.

`ARCHICAD_MCP_AUTO_UPDATE=0` disables automatic checks without disabling a valid cache. `ARCHICAD_MCP_OFFLINE=1` forbids all update network access while retaining a valid cache and takes precedence over automatic mode. `schemas reset` is the only command that deliberately returns selection to the packaged baseline by removing the cached snapshot and check state.

## Updating the packaged Tapir snapshot

The tracked snapshot is the sole version, commit, and input-hash pin. The maintainer tool uses the same bounded GitHub acquisition, license verification, transform, and registry validation as the runtime updater, without touching the runtime cache.

The **Update packaged Tapir** workflow checks the highest stable release daily (04:17 UTC). It generates from current `master`, proposes only the changed Tapir snapshot using a repository-scoped GitHub App, and waits for all four required CI jobs on the exact PR head and base. CI independently reproduces the highest release and validates monotonicity against the base. The updater acquires the highest stable release again immediately before requesting a squash merge guarded by the exact head SHA. Routine successful updates need no human approval. Repository-wide auto-merge is not enabled; an unsuccessful check or changed head, base, or upstream release leaves the PR unmerged.

A superseded verified bot PR is retired; an unchanged bot candidate with failed CI is closed and reopened once on the next run to request fresh checks. If generation fails, the last good packaged baseline remains in place. If the workflow is delayed, disabled after inactivity, or fails, inspect the Actions run, re-enable the schedule if needed, and dispatch from `master` with `gh workflow run tapir-update.yml --ref master`. Do not bypass required checks or manually merge an outdated candidate. A branch left after an interrupted push/PR operation or failed guarded cleanup needs inspection before deletion.

From the repository root:

```bash
uv run --frozen python scripts/generate_tapir_snapshot.py update
uv run --frozen python scripts/generate_tapir_snapshot.py check
uv run --frozen python scripts/generate_tapir_snapshot.py check --latest
```

- `update` acquires the highest stable release unconditionally and atomically replaces the tracked snapshot only for a strictly newer, fully validated candidate. Identical current bytes are a no-op; rollback, moved tags, changed input hashes for the same version, and other validation failures leave the existing snapshot unchanged.
- `check` fetches the two documentation inputs and license at the immutable recorded commit, verifies the recorded hashes, and requires byte-identical reproduction. It does not assert freshness.
- `check --latest` regenerates from the highest stable release and requires exact equality with the tracked snapshot. For a generated update, `check --latest --base PATH` also verifies that the candidate is identical to or strictly newer than the validated base snapshot.

Both checks are read-only. These maintainer commands perform independent upstream verification regardless of the runtime offline or automatic-update settings. The fixed upstream MIT notice is shipped as `LICENSE.tapir`; a change to the upstream license requires separate review.

Routine development and end-user setup must not rewrite these files or require an upstream checkout, Git submodule, or manual schema generation.
