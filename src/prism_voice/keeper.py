"""The voice window's port while no bridge has the voice: python -m prism_voice.keeper FD PORT
FOLDER LOG_DIR, started by a bridge that exits while its window is open (handover.py says why).

The keeper serves on the bridge's listening socket, so the port never stops listening. It answers
the window's looks with 503, so the window waits, and serves the page's files if it reloads. It
answers asks as a holder does: the moment a bridge asks for the voice, it frees the port and
exits, leaving the window key to that bridge. When the window hasn't looked for WINDOW_GONE_S, it
was closed: the keeper deletes the key, so the next bridge opens a window at once, and exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
from pathlib import Path

from aiohttp import web

from .eventlog import EventLog
from .handover import HANDOVER_WAIT_S, Holding, VoiceHandover
from .server import WindowSeen, check_key, letting_go, loopback_only, page_file, web_file

CHECK_EVERY_S = 1.0


def keeper_app(key: str, window: WindowSeen) -> web.Application:
    async def page(request: web.Request) -> web.StreamResponse:
        check_key(request, key)
        window.heard()
        if request.method == "HEAD":
            raise letting_go()  # The window looking for a bridge: none has the voice yet.
        return page_file()  # A reload: the page comes back, and looks.

    async def call(request: web.Request) -> web.StreamResponse:
        check_key(request, key)
        window.heard()
        raise letting_go()

    async def file(request: web.Request) -> web.StreamResponse:
        check_key(request, key)
        return web_file(request)

    app = web.Application(middlewares=[loopback_only])
    app.router.add_get("/{key}/", page)
    app.router.add_get("/{key}/ws", call)
    app.router.add_get("/{key}/{name}", file)
    return app


async def keep(listening: socket.socket, port: int, folder: Path, log: EventLog) -> int:
    handover = VoiceHandover(folder, port, log)
    key = handover.saved_window_key()
    if key is None:
        log("keeper", "no_key")
        return 1
    window = WindowSeen()
    window.heard()  # Open: the bridge saw it just now.
    asked = asyncio.Event()

    async def step_aside() -> None:
        asked.set()  # The window keeps its key: the bridge that asked serves it next.

    runner = web.AppRunner(keeper_app(key, window), access_log=None)
    await runner.setup()
    await handover.hold(runner, step_aside, after_handover=False, listening=listening)
    log("keeper", "keeping", port=port)
    print("keeping", flush=True)
    while not asked.is_set() and window.open and handover.asks_reach_here:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asked.wait(), CHECK_EVERY_S)
    if asked.is_set():
        # The handover answer frees the port, then replies; the reply goes before the exit.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(HANDOVER_WAIT_S):
                while handover.holding is not Holding.HANDED_OVER:
                    await asyncio.sleep(0.02)
        await asyncio.sleep(0.2)
        log("keeper", "handed_over")
    else:
        window_open = window.open  # Else the folder went, or another holder took its socket.
        if not window_open:
            handover.let_go_of_window_key(window_open=False)
        handover.stop()
        await handover.release()
        log("keeper", "gone", window_open=window_open)
    await runner.cleanup()
    return 0


def main(argv: list[str]) -> int:
    fd, port, folder, log_dir = int(argv[1]), int(argv[2]), Path(argv[3]), Path(argv[4])
    listening = socket.socket(fileno=fd)
    log = EventLog(log_dir, "keeper")
    try:
        return asyncio.run(keep(listening, port, folder, log))
    finally:
        log.close()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
