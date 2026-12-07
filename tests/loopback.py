"""Small real HTTP host for connection and worker tests."""

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from aiohttp import web


@asynccontextmanager
async def loopback(
    respond: Callable[[dict[str, Any]], Awaitable[web.Response]],
    requests: list[dict[str, Any]],
) -> AsyncIterator[int]:
    async def handle(request: web.Request) -> web.Response:
        payload = await request.json()
        requests.append(payload)
        return await respond(payload)

    app = web.Application()
    app.router.add_post("/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        yield runner.addresses[0][1]
    finally:
        await runner.cleanup()
