"""The voice window's server: one page at a time, behind a random token, same origin only."""

import asyncio
import contextlib
import json
from contextlib import asynccontextmanager

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from conftest import call_settings
from fakes import WAIT_S, FakePlugin, FakePrism
from rimelabs_sdk.realtime import _client as realtime_client

from prism_voice import wire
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
        assert 'id="mic"' in html and 'id="stop"' in html and 'id="end-call"' in html
        assert (await client.get(f"/{TOKEN}/mic-worklet.js")).status == 200
        assert (await client.get(f"/{TOKEN}/../pyproject.toml")).status == 404


async def test_a_socket_from_another_origin_is_refused(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        response = await client.get(f"/{TOKEN}/ws", headers={"Origin": "http://evil.example"})
        assert response.status == 403


async def test_a_second_window_is_told_one_is_open_and_closed(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, *_):
        first = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(first, lambda m: m.get("state") == "ready")
        second = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        seen = await messages_until(second, lambda m: m.get("type") == "status")
        assert seen[-1]["state"] == "busy"
        assert (await second.receive()).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
        await first.close()


async def test_the_windows_stop_button_aborts_the_running_turn(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, plugin, desk, _):
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "ready")
        desk.on_plugin_event(wire.Typed("run the tests"))
        desk.on_plugin_event(wire.TurnStarted(turn="u7", task=None, text="run the tests"))
        await ws.send_json({"type": "stop"})
        assert await plugin.next("abort") == {"type": "abort", "turn": "u7"}
        await ws.close()


async def test_end_call_closes_the_prism_conversation(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, _, desk, prisms):
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "ready")
        await ws.send_json({"type": "end"})
        await messages_until(ws, lambda m: m.get("state") == "ended")
        async with asyncio.timeout(WAIT_S):
            while not prisms[0].closed:
                await asyncio.sleep(0.02)
        with contextlib.suppress(Exception):
            await ws.close()


async def test_mic_frames_reach_prism(monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path) as (client, _, desk, prisms):
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "ready")
        for _ in range(5):
            await ws.send_bytes(bytes(640))  # 20 ms of 16 kHz PCM16 silence each.
        async with asyncio.timeout(WAIT_S):
            while prisms[0].audio_bytes == 0:
                await asyncio.sleep(0.02)
        await ws.close()
