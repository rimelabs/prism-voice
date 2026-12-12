"""The voice page's server: one page at a time, behind a random token, loopback names only."""

import asyncio
import json
from contextlib import asynccontextmanager

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from conftest import call_settings
from fakes import WAIT_S, FakePlugin, FakePrism
from rimelabs_sdk.realtime import _client as realtime_client

from prism_voice.call import Desk
from prism_voice.eventlog import EventLog
from prism_voice.server import Bridge

TOKEN = "t0ken"


@asynccontextmanager
async def running_bridge(monkeypatch, tmp_path):
    prisms: list[FakePrism] = []

    async def connect(endpoint, **kwargs):
        prisms.append(FakePrism())
        return prisms[-1]

    monkeypatch.setattr(realtime_client, "connect", connect)
    settings = call_settings(tmp_path)
    plugin = FakePlugin()
    log = EventLog(settings.log_dir, "test")
    desk = Desk(settings, plugin, log)
    bridge = Bridge(settings, desk, rime_key="local", log=log, token=TOKEN)
    try:
        async with TestClient(TestServer(bridge.app())) as client:
            yield client, plugin, desk, prisms
    finally:
        await bridge.close()
        await desk.close()
        log.close()


async def messages_until(ws, predicate, timeout: float = WAIT_S) -> list[dict]:
    seen = []
    async with asyncio.timeout(timeout):
        while True:
            received = await ws.receive()
            if received.type is not WSMsgType.TEXT:
                raise AssertionError(f"closed first; saw {seen[-3:]}")
            seen.append(json.loads(received.data))
            if predicate(seen[-1]):
                return seen


def origin(client: TestClient) -> dict:
    return {"Origin": f"http://{client.server.host}:{client.server.port}"}


async def test_the_page_is_served_only_behind_the_token(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        assert (await client.get("/")).status == 404
        assert (await client.get("/wrong/")).status == 404
        page = await client.get(f"/{TOKEN}/")
        assert page.status == 200
        html = await page.text()
        # The page is the mic and the speaker; the controls are in Claude Code.
        assert 'id="start"' in html and 'id="stop"' not in html
        assert (await client.get(f"/{TOKEN}/mic-worklet.js")).status == 200
        assert (await client.get(f"/{TOKEN}/../pyproject.toml")).status == 404


async def test_a_socket_from_another_origin_is_refused(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        response = await client.get(f"/{TOKEN}/ws", headers={"Origin": "http://evil.example"})
        assert response.status == 403
        no_origin = await client.get(f"/{TOKEN}/ws")
        assert no_origin.status == 403


async def test_only_loopback_host_names_are_served(monkeypatch, tmp_path):
    """A page on a rebound DNS name reaches 127.0.0.1 with its own Host: refused."""
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        for host in ("evil.example:8790", "127.0.0.1.nip.io:8790", "localhost.evil.example"):
            response = await client.get(f"/{TOKEN}/", headers={"Host": host})
            assert response.status == 403, host
        # A forwarded port (VS Code, ssh -L) may differ from the bridge's own.
        for host in ("localhost:18790", "127.0.0.1:8790", "[::1]:8790", "localhost"):
            response = await client.get(f"/{TOKEN}/", headers={"Host": host})
            assert response.status == 200, host


async def test_a_forwarded_page_opens_its_socket(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        headers = {"Host": "localhost:18790", "Origin": "http://localhost:18790"}
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=headers)
        await messages_until(ws, lambda m: m.get("state") == "listening")
        await ws.close()
        mismatch = {"Host": "localhost:18790", "Origin": "http://localhost:8790"}
        assert (await client.get(f"/{TOKEN}/ws", headers=mismatch)).status == 403


async def test_a_second_window_is_told_one_is_open_and_closed(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        first = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(first, lambda m: m.get("state") == "listening")
        second = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        seen = await messages_until(second, lambda m: m.get("type") == "status")
        assert seen[-1]["state"] == "busy"
        assert (await second.receive()).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
        await first.close()


async def test_mic_frames_reach_prism(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, _, desk, prisms):
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "listening")
        for _ in range(5):
            await ws.send_bytes(bytes(640))  # 20 ms of 16 kHz PCM16 silence each.
        async with asyncio.timeout(WAIT_S):
            while prisms[0].audio_bytes == 0:
                await asyncio.sleep(0.02)
        await ws.close()
