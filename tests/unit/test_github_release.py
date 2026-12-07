"""Bounded upstream acquisition at the fetch and HTTP boundaries."""

from __future__ import annotations

import json

import aiohttp
import pytest
from aiohttp import web

from archicad_mcp.schemas import github_release as gh

API = "https://api.github.com/repos/ENZYME-APD/tapir-archicad-automation"
RAW = "https://raw.githubusercontent.com/ENZYME-APD/tapir-archicad-automation"
COMMIT = "a" * 40
ANNOTATION = "b" * 40
NESTED = "c" * 40
PAGE_ONE = f"{API}/releases?per_page=100&page=1"
PAGE_TWO = f"{API}/releases?page=2&per_page=100"


def release(tag: str, **fields: object) -> dict[str, object]:
    return {"tag_name": tag, "draft": False, "prerelease": False, "assets": [], **fields}


def response(body: object, **headers: str) -> gh.FetchOutcome:
    return gh.FetchOutcome(
        200, headers, body if isinstance(body, bytes) else json.dumps(body).encode()
    )


class Routes:
    def __init__(self, routes: dict[str, gh.FetchOutcome]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def __call__(self, url: str, maximum: int) -> gh.FetchOutcome:
        self.calls.append(url)
        return self.routes[url]


def object_ref(sha: str, kind: str) -> gh.FetchOutcome:
    return response({"object": {"sha": sha, "type": kind}})


def candidate_routes() -> dict[str, gh.FetchOutcome]:
    return {
        PAGE_ONE: response(
            [
                release("2.9.0", assets=[{"name": "TapirAddOn_AC99_Mac.zip"}]),
                release("1.99.0"),
                release("2024-addon"),
                release("99.0.0", draft=True),
            ],
            Link=f'<{PAGE_TWO}>; rel="next"',
            ETag='"release-list"',
        ),
        PAGE_TWO: response(
            [
                release(
                    "2.10.0",
                    assets=[
                        {"name": "TapirAddOn_AC30_Win.apx"},
                        {"name": "TapirAddOn_AC29_Mac.zip"},
                        {"name": "source.zip"},
                    ],
                ),
                release("3.0.0", prerelease=True),
                release("4.0.0-rc.1"),
            ]
        ),
        f"{API}/git/ref/tags/2.10.0": object_ref(ANNOTATION, "tag"),
        f"{API}/git/tags/{ANNOTATION}": object_ref(NESTED, "tag"),
        f"{API}/git/tags/{NESTED}": object_ref(COMMIT, "commit"),
        f"{RAW}/{COMMIT}/docs/archicad-addon/command_definitions.js": response(b"commands"),
        f"{RAW}/{COMMIT}/docs/archicad-addon/common_schema_definitions.js": response(b"common"),
        f"{RAW}/{COMMIT}/LICENSE": response(b"license"),
    }


async def test_highest_stable_across_pages_uses_only_selected_commit_and_assets() -> None:
    routes = candidate_routes()
    fetch = Routes(routes)
    result = await gh.acquire_latest_stable_release(fetch, stored_etag=None)
    assert result is not None
    assert (result.version, result.tag, result.commit) == ("2.10.0", "2.10.0", COMMIT)
    assert (result.command_definitions, result.common_schema_definitions, result.license_bytes) == (
        b"commands",
        b"common",
        b"license",
    )
    assert result.observed_assets.majors == (29, 30)
    assert result.observed_assets.platforms == ("macos", "windows")
    assert result.release_etag == '"release-list"'
    assert fetch.calls == list(routes)


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("https://evil.example/releases?per_page=100&page=2", "pagination-host-drift"),
        (f"{API}/other?per_page=100&page=2", "pagination-drift"),
        (f"{API}/releases?per_page=100&page=2&extra=1", "pagination-drift"),
        (f"{API}/releases?per_page=100&page=4", "pagination-drift"),
    ],
)
async def test_unsafe_pagination_stops_before_following_link(target: str, reason: str) -> None:
    fetch = Routes({PAGE_ONE: response([release("2.0.0")], Link=f'<{target}>; rel="next"')})
    with pytest.raises(gh.GitHubReleaseError, match=f"^{reason}$"):
        await gh.acquire_latest_stable_release(fetch, stored_etag=None)
    assert fetch.calls == [PAGE_ONE]


async def test_page_and_annotation_chains_are_bounded() -> None:
    routes = {
        f"{API}/releases?per_page=100&page={page}": response(
            [release("2.0.0")],
            Link=f'<{API}/releases?per_page=100&page={page + 1}>; rel="next"',
        )
        for page in range(1, 6)
    }
    fetch = Routes(routes)
    with pytest.raises(gh.GitHubReleaseError, match=r"^pagination-limit-exceeded$"):
        await gh.acquire_latest_stable_release(fetch, stored_etag=None)
    assert len(fetch.calls) == 5

    routes = candidate_routes()
    routes[f"{API}/git/tags/{NESTED}"] = object_ref(ANNOTATION, "tag")
    with pytest.raises(gh.GitHubReleaseError, match=r"^peel-depth-exceeded$"):
        await gh.acquire_latest_stable_release(Routes(routes), stored_etag=None)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (b'[{"tag_name":"2.0.0","tag_name":"1.0.0"}]', "malformed-json:releases-page-1"),
        ([release("2.0.0", draft="false")], "layout-drift:release-entry"),
        ([release("2.0.0", assets=[{"name": 42}])], "layout-drift:release-asset"),
        ([release("2.0.0")] * 101, "layout-drift:releases-page-1"),
        ([release("2.0.0-rc.1", prerelease=True)], "no-stable-release"),
    ],
)
async def test_invalid_listing_is_not_silently_truncated(body: object, reason: str) -> None:
    fetch = Routes({PAGE_ONE: response(body)})
    with pytest.raises(gh.GitHubReleaseError, match=f"^{reason}$"):
        await gh.acquire_latest_stable_release(fetch, stored_etag=None)
    assert fetch.calls == [PAGE_ONE]


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (gh.FetchOutcome(429, {}, b""), "rate-limit"),
        (gh.FetchOutcome(404, {}, b""), "missing:LICENSE"),
        (response(b""), "empty-response:LICENSE"),
        (response(b"x" * (64 * 1024 + 1)), "response-size"),
    ],
)
async def test_failed_highest_release_input_never_falls_back(
    failure: gh.FetchOutcome, reason: str
) -> None:
    routes = candidate_routes()
    routes[f"{RAW}/{COMMIT}/LICENSE"] = failure
    fetch = Routes(routes)
    with pytest.raises(gh.GitHubReleaseError, match=f"^{reason}$"):
        await gh.acquire_latest_stable_release(fetch, stored_etag=None)
    assert fetch.calls == list(routes)


async def test_http_transport_is_conditional_only_for_first_page_and_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[tuple[str, str | None]] = []

    async def handle(request: web.Request) -> web.StreamResponse:
        requests.append((request.path, request.headers.get("If-None-Match")))
        if request.path == "/first":
            return web.Response(status=304)
        if request.path == "/redirect":
            return web.Response(status=302, headers={"Location": "/unexpected"})
        if request.path == "/stream":
            streamed = web.StreamResponse()
            await streamed.prepare(request)
            await streamed.write(b"12345")
            await streamed.write(b"67890")
            await streamed.write_eof()
            return streamed
        return web.Response(body=b"0123456789")

    app = web.Application()
    app.router.add_get("/{path}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        base = f"http://127.0.0.1:{runner.addresses[0][1]}"
        monkeypatch.setattr(gh, "releases_page_one_url", lambda: f"{base}/first")
        async with aiohttp.ClientSession() as session:
            fetch = gh.aiohttp_fetch(session, stored_etag='"stored"')
            assert (await fetch(f"{base}/first", 10)).status == 304
            assert (await fetch(f"{base}/redirect", 10)).status == 302
            for path in ("length", "stream"):
                with pytest.raises(gh.GitHubReleaseError, match=r"^response-size$"):
                    await fetch(f"{base}/{path}", 8)
            unconditional = gh.aiohttp_fetch(session, stored_etag=None)
            await unconditional(f"{base}/first", 10)
        assert requests == [
            ("/first", '"stored"'),
            ("/redirect", None),
            ("/length", None),
            ("/stream", None),
            ("/first", None),
        ]
    finally:
        await runner.cleanup()
