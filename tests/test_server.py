"""The voice page's server: one page at a time, behind the window key, loopback names only."""

import asyncio
import json
from contextlib import asynccontextmanager

from aiohttp import WSMsgType
from aiohttp.test_utils import TestClient, TestServer
from conftest import call_settings
from fakes import WAIT_S, FakePlugin, FakePrism
from rimelabs_sdk import RimeAuthenticationError
from rimelabs_sdk.realtime import _client as realtime_client

from prism_voice.call import Desk
from prism_voice.eventlog import EventLog
from prism_voice.server import WINDOW_GONE_S, Bridge, WindowSeen

TOKEN = "t0ken"


@asynccontextmanager
async def running_bridge(monkeypatch, tmp_path, serves_pages=lambda: True, refusals: int = 0):
    """A Bridge on a test server. refusals: how many connects Prism refuses the key first."""
    prisms: list[FakePrism] = []
    refused: list[str] = []

    async def connect(endpoint, **kwargs):
        if len(refused) < refusals:
            refused.append(endpoint)
            raise RimeAuthenticationError("refused", status_code=401)
        prisms.append(FakePrism())
        return prisms[-1]

    monkeypatch.setattr(realtime_client, "connect", connect)
    settings = call_settings(tmp_path)
    plugin = FakePlugin()
    log = EventLog(settings.log_dir, "test")
    desk = Desk(settings, plugin, log)
    bridge = Bridge(settings, desk, rime_key="local", log=log, window_key=TOKEN,
                    serves_pages=serves_pages)
    try:
        async with TestClient(TestServer(bridge.app())) as client:
            client.bridge = bridge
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


async def test_the_page_is_served_only_behind_the_key(monkeypatch, tmp_path):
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
        assert (await client.get("/wrong/app.js")).status == 404
        # A waiting page asks before it joins: here, and not some other window's key.
        assert (await client.head(f"/{TOKEN}/")).status == 200
        assert (await client.head("/wrong/")).status == 404
        assert (await client.get("/wrong/ws", headers=origin(client))).status == 404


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
        assert "Another voice window has the call" in seen[-1]["detail"]
        assert (await second.receive()).type in (WSMsgType.CLOSE, WSMsgType.CLOSED)
        await first.close()


async def test_a_bridge_letting_go_of_the_voice_tells_a_waiting_page_to_ask_again(
        monkeypatch, tmp_path):
    """Handing the voice over or exiting, a bridge still holds the port for a moment: a page
    that joined it then would get a call that is about to end."""
    async with running_bridge(monkeypatch, tmp_path, serves_pages=lambda: False) as (
            client, _, _, prisms):
        answer = await client.head(f"/{TOKEN}/")
        assert answer.status == 503
        # Not kept alive: the browser's next ask must reach whichever bridge has the port then.
        assert answer.headers["Connection"] == "close"
        assert (await client.get(f"/{TOKEN}/ws", headers=origin(client))).status == 503
        assert not prisms


async def test_after_prism_refuses_the_page_stays_and_prism_again_calls_on_it(
        monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path, refusals=1) as (client, _, _, prisms):
        page = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        seen = await messages_until(page, lambda m: m.get("state") == "closed")
        assert "refused" in seen[-1]["detail"]
        assert client.bridge.has_page  # The window stays this bridge's, saying why.
        async with asyncio.timeout(WAIT_S):
            while not client.bridge.call_again():  # /prism in the session, once the call is over.
                await asyncio.sleep(0.02)
        await messages_until(page, lambda m: m.get("state") == "listening")
        assert len(prisms) == 1
        await page.close()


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


def test_a_window_is_open_while_attached_and_for_a_while_after_unless_it_closed():
    now = [0.0]
    window = WindowSeen(clock=lambda: now[0])
    assert not window.open  # Never heard from.
    window.attached()
    now[0] = 1000.0
    assert window.open  # Attached: open however long the call.
    window.left(closing=False)  # Its connection broke, or the bridge ended the socket.
    now[0] += WINDOW_GONE_S - 1
    assert window.open
    now[0] += 2
    assert not window.open  # Not heard from since.
    window.heard()  # A look for a bridge.
    assert window.open
    window.attached()
    window.left(closing=True)  # Its window closed.
    assert not window.open


async def test_the_window_is_open_after_prism_fails_and_after_the_socket_breaks_not_once_it_closes(
        monkeypatch, tmp_path):
    async with running_bridge(monkeypatch, tmp_path, refusals=99) as (client, *_):
        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "closed")  # Prism refused.
        assert client.bridge.window.open and client.bridge.has_page  # It shows why, and waits.

        ws._response.connection.transport.abort()  # The connection breaks: no close frame.
        async with asyncio.timeout(WAIT_S):
            while client.bridge.has_page:
                await asyncio.sleep(0.02)
        assert client.bridge.window.open  # It may come back.

        ws = await client.ws_connect(f"/{TOKEN}/ws", headers=origin(client))
        await messages_until(ws, lambda m: m.get("state") == "closed")
        await ws.close(code=1001)  # Its window closed, as a browser says it.
        async with asyncio.timeout(WAIT_S):
            while client.bridge.has_page:
                await asyncio.sleep(0.02)
        assert not client.bridge.window.open
