"""The voice page's server, on 127.0.0.1 behind a random token.

    GET /<token>/            the page
    GET /<token>/<file>      its script, style and mic worklet
    GET /<token>/ws          the call: mic PCM16 frames up (binary), JSON both ways

One page at a time: a second one is told a call is open and closed. When another session takes
the voice (handover.py), the page is told so and closed; its token is not the new bridge's.

Only requests to a loopback name are served (Host localhost, 127.0.0.1 or [::1], any port, so a
port forwarded by VS Code or ssh -L works): a site that rebinds its DNS name to 127.0.0.1 still
sends its own name and is refused. A request with an Origin must come from the page itself, and
the socket requires one, so another site's tab can't drive Claude Code through it.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web
from rimelabs_sdk import Rime

from .call import CallSettings, Desk, VoiceCall

WEB = Path(__file__).parent / "web"
FILES = {"app.js": "text/javascript", "app.css": "text/css", "mic-worklet.js": "text/javascript"}
SEND_QUEUE = 2000  # Messages for the page; past it the page is too slow and is dropped.
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "[::1]"}


def _host_name(host: str) -> str:
    """The name in a Host header, without the port."""
    if host.startswith("["):
        return host[: host.find("]") + 1]
    return host.split(":", 1)[0]


@web.middleware
async def loopback_only(request: web.Request, handler):
    if _host_name(request.host) not in LOOPBACK_NAMES:
        raise web.HTTPForbidden(text="This server answers only to localhost.")
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"http://{request.host}":
        raise web.HTTPForbidden(text="This server serves only its own page.")
    return await handler(request)


class WebPage:
    """The page as VoiceCall sees it: show() queues JSON for it, read() takes mic and controls."""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self._out: asyncio.Queue[dict[str, Any]] = asyncio.Queue(SEND_QUEUE)

    def show(self, message: dict[str, Any]) -> None:
        with contextlib.suppress(asyncio.QueueFull):
            self._out.put_nowait(message)

    async def read(self) -> bytes | dict[str, Any] | None:
        while True:
            received = await self.ws.receive()
            if received.type is WSMsgType.BINARY:
                return received.data
            if received.type is WSMsgType.TEXT:
                with contextlib.suppress(json.JSONDecodeError):
                    message = json.loads(received.data)
                    if isinstance(message, dict):
                        return message
                continue
            return None

    async def pump(self) -> None:
        while True:
            message = await self._out.get()
            await self.ws.send_str(json.dumps(message))
            self._out.task_done()

    async def flush(self, timeout_s: float) -> None:
        """Wait until what was shown has gone out, such as the call's last status."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                await self._out.join()


class Bridge:
    def __init__(self, settings: CallSettings, desk: Desk, *, rime_key: str,
                 log: Callable[..., None], token: str):
        self.settings = settings
        self.desk = desk
        self.rime_key = rime_key
        self.log = log
        self.token = token
        self._call: asyncio.Task[None] | None = None
        self._call_page: WebPage | None = None  # The page of the call that runs, if one does.
        self._rime: Rime | None = None

    def app(self) -> web.Application:
        app = web.Application(middlewares=[loopback_only])
        app.router.add_get(f"/{self.token}/", self._page)
        app.router.add_get(f"/{self.token}/ws", self._socket)
        app.router.add_get(f"/{self.token}/{{name}}", self._file)
        return app

    async def _page(self, request: web.Request) -> web.StreamResponse:
        return web.FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})

    async def _file(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        if name not in FILES:
            raise web.HTTPNotFound()
        return web.FileResponse(WEB / name, headers={"Content-Type": FILES[name],
                                                     "Cache-Control": "no-store"})

    async def _socket(self, request: web.Request) -> web.StreamResponse:
        if "Origin" not in request.headers:
            raise web.HTTPForbidden(text="This socket serves only its own page.")
        ws = web.WebSocketResponse(max_msg_size=1 << 20)
        await ws.prepare(request)
        page = WebPage(ws)
        pump = asyncio.create_task(page.pump())
        try:
            if self._call is not None and not self._call.done():
                page.show({"type": "status", "state": "busy",
                           "detail": "A voice window is already open for this session."})
                return ws
            # The call runs in its own task, so aiohttp cancelling this handler when the page
            # goes can't cut its cleanup short.
            self._call_page = page
            self._call = asyncio.create_task(self._run_call(page))
            await asyncio.shield(self._call)
        finally:
            if not ws.closed:
                await page.flush(1.0)
            pump.cancel()
            with contextlib.suppress(BaseException):
                await pump
            await ws.close()
        return ws

    async def _run_call(self, page: WebPage) -> None:
        if self._rime is None:
            self._rime = Rime(api_key=self.rime_key)
        self.log("bridge", "call.start")
        try:
            await VoiceCall(self.settings, self.desk, page, self._rime, self.log).run()
        finally:
            self.log("bridge", "call.end")

    async def end_call(self, notice: str) -> None:
        """Ends the page's call, if one runs, as when the page leaves: Prism's conversation
        closes and the call's memory is written. The page is told why first, and closed."""
        call, page = self._call, self._call_page
        if call is None or call.done() or page is None:
            return
        page.show({"type": "status", "state": "moved", "detail": notice})
        await page.flush(1.0)
        await page.ws.close()
        try:
            async with asyncio.timeout(10):
                await asyncio.shield(call)
        except TimeoutError:
            call.cancel()
            self.log("bridge", "call.end.timeout")

    async def close(self) -> None:
        if self._call is not None:
            self._call.cancel()
            with contextlib.suppress(BaseException):
                await self._call
        if self._rime is not None:
            await self._rime.close()
