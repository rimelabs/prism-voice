"""The keeper: the voice window's port while no bridge has the voice. It keeps the port listening
for the window that waits, steps aside for the next bridge, and goes once the window is closed.
"""

import asyncio
import socket

import aiohttp
import pytest
from fakes import WAIT_S
from forwarding import VSCodeLikeForward
from test_main import fake_prism_server
from test_takeover import A_HISTORY, Session, connected, desktop, page_rejoins, windows_opened

import prism_voice.server as server
from prism_voice.handover import WINDOW_KEY_NAME, VoiceHandover
from prism_voice.keeper import keep


def no_log(*_args, **_kwargs) -> None:
    pass


def port_is_free(port: int) -> bool:
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
        return True


@pytest.fixture
async def keeper(own_handover_folder):
    """A keeper on a listening socket a bridge passed on: its task, the port and the page URL."""
    listening = socket.socket()
    # As the bridge's own listening socket, which asyncio binds: else the connections the keeper
    # accepted would keep the next bridge from binding the port while they close.
    listening.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listening.bind(("127.0.0.1", 0))
    listening.listen()
    port = listening.getsockname()[1]
    key = VoiceHandover(own_handover_folder, port, no_log).window_key().value
    task = asyncio.create_task(keep(listening, port, own_handover_folder, no_log))
    async with asyncio.timeout(WAIT_S):
        while not (own_handover_folder / "voice.sock").exists():
            await asyncio.sleep(0.02)
    yield task, port, f"http://localhost:{port}/{key}/"
    if not task.done():
        task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_the_waiting_window_is_told_to_ask_again_and_can_reload(keeper):
    _, port, url = keeper
    async with aiohttp.ClientSession() as http:
        async with http.head(url) as look:
            assert look.status == 503  # The window waits on.
        async with http.get(url) as reload:
            assert reload.status == 200 and "app.js" in await reload.text()
        async with http.get(url + "app.js") as script:
            assert script.status == 200
        async with http.get(f"http://localhost:{port}/wrong/") as wrong:
            assert wrong.status == 404
    assert not port_is_free(port)


async def test_the_next_bridge_gets_the_port_and_the_window_key(keeper, own_handover_folder):
    task, port, url = keeper
    asker = VoiceHandover(own_handover_folder, port, no_log)
    assert await asker.ask_holder()
    assert port_is_free(port)
    key = asker.window_key()
    assert key.page_may_wait and url.endswith(f"/{key.value}/")  # The waiting window's key.
    async with asyncio.timeout(WAIT_S):
        assert await task == 0


async def test_once_the_window_stops_looking_the_key_and_the_port_go(
        keeper, own_handover_folder, monkeypatch):
    monkeypatch.setattr(server, "WINDOW_GONE_S", 0.5)
    task, port, _ = keeper
    async with asyncio.timeout(WAIT_S):
        assert await task == 0
    assert not (own_handover_folder / WINDOW_KEY_NAME).exists()
    assert port_is_free(port)
    assert not (own_handover_folder / "voice.sock").exists()


async def test_a_window_that_looks_long_after_the_goodbye_takes_the_next_call(
        keeper, own_handover_folder, tmp_path, monkeypatch):
    """The user says goodbye, leaves the window open and types /prism minutes later. Through a
    forward like VS Code's: the window looked all along, so it has the port and its key, and the
    next bridge's call joins it."""
    monkeypatch.setattr(server, "WINDOW_GONE_S", 0.5)
    task, port, served = keeper
    prisms = []
    runner, prism_url = await fake_prism_server(prisms)
    on_path, record = desktop(tmp_path)
    forward = VSCodeLikeForward(port)
    await forward.start()
    again = None
    try:
        async with aiohttp.ClientSession() as http:
            looking = asyncio.create_task(page_rejoins(http, forward.url(served)))
            await asyncio.sleep(5 * server.WINDOW_GONE_S)
            assert not task.done() and not looking.done()  # The keeper and the window wait,
            assert (own_handover_folder / WINDOW_KEY_NAME).exists()  # with the window's key.
            again = await Session.start(tmp_path, "again", prism_url, port, "/work/calc",
                                        A_HISTORY, on_path)
            page = await looking
            await connected(prisms, 1)
            await again.view_until("listening")
            assert windows_opened(record) == []  # No new window,
            assert {c["page"] for c in again.commands
                    if c["type"] == "view" and c["page"]} <= {served}  # nor a new link.
            assert forward.drops == 0  # The port listened all along.
            await page.close()
    finally:
        if again is not None:
            await again.stop()
        await forward.stop()
        await runner.cleanup()


async def test_an_ask_that_reaches_a_bridge_on_its_way_out_is_asked_again(own_handover_folder):
    """The exiting bridge says it isn't holding, then its keeper, or nobody, has the socket."""
    path = own_handover_folder / "voice.sock"

    async def on_its_way_out(reader, writer):
        await reader.readline()
        writer.write(b'{"type": "not holding"}\n')
        await writer.drain()
        writer.close()
        exiting.close()  # Gone, socket and all, a moment later.

    exiting = await asyncio.start_unix_server(on_its_way_out, path=str(path))
    asker = VoiceHandover(own_handover_folder, 0, no_log)
    assert await asker.ask_holder()  # Its port is free now: bind with retries, as after a handover.
