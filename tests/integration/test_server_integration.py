"""Opt-in discovery against a running real Archicad instance."""

import aiohttp
import pytest

from archicad_mcp.core import ConnectionManager


@pytest.mark.integration
async def test_discovers_running_archicad() -> None:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=2)) as session:
        live_ports = set()
        for port in range(19723, 19744):
            try:
                async with session.post(
                    f"http://127.0.0.1:{port}",
                    json={"command": "API.IsAlive", "parameters": {}},
                ) as response:
                    if response.status == 200 and (await response.json(content_type=None)).get(
                        "succeeded"
                    ):
                        live_ports.add(port)
            except (aiohttp.ClientError, TimeoutError, ValueError):
                continue
        if not live_ports:
            pytest.skip("No Archicad instance running")

        manager = ConnectionManager(session)
        await manager.scan_and_connect()
        instances = {instance.port: instance for instance in manager.get_instances()}
        assert live_ports <= instances.keys()
        for port in live_ports:
            assert instances[port].archicad_version not in {"", "Unknown"}
            assert instances[port].project_name
