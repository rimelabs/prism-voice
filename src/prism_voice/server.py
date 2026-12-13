"""The voice page's server, on 127.0.0.1 behind the window key.

    GET /<key>/            the page; a waiting page asks it (HEAD) whether a bridge is here
    GET /<key>/<file>      its script, style and mic worklet
    GET /<key>/ws          the call: mic PCM16 frames up (binary), JSON both ways

Every bridge of this user serves the same key (handover.py), so one page outlives the bridges:
when a bridge lets go of the voice, its page waits and joins the next one on the port. A bridge
that is letting go answers 503, and the page tries again. One page at a time: a second one is
told another window has the call, and closed.

Only requests to a loopback name are served (Host localhost, 127.0.0.1 or [::1], any port, so a
port forwarded by VS Code or ssh -L works): a site that rebinds its DNS name to 127.0.0.1 still
sends its own name and is refused. A request with an Origin must come from the page itself, and
the socket requires one, so another site's tab can't drive Claude Code through it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import time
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
ANOTHER_WINDOW = "Another voice window has the call. You can close this one."
LETTING_GO = "The voice is moving between sessions. Try again in a moment."
NO_STORE = {"Cache-Control": "no-store"}
# A waiting window looks for a bridge every half second; hidden, a browser may slow its timers to
# once a minute. Not heard from for this long, it was closed, or can't reach the port any more.
WINDOW_GONE_S = 90.0
# How a page's socket ends when its window closes or reloads. A connection that broke (a port
# forward that went, a laptop asleep) ends with neither: its window may still be open.
WINDOW_CLOSING = {1000, 1001}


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


def letting_go() -> web.HTTPServiceUnavailable:
    """The answer while no bridge here holds the voice: the page asks again. It closes the
    connection: a browser would otherwise keep asking this process after the next one has the
    port."""
    answer = web.HTTPServiceUnavailable(text=LETTING_GO, headers=NO_STORE)
    answer.force_close()
    return answer


def check_key(request: web.Request, key: str) -> None:
    if not hmac.compare_digest(request.match_info["key"].encode(), key.encode()):
        raise web.HTTPNotFound()


def page_file() -> web.FileResponse:
    return web.FileResponse(WEB / "index.html", headers=NO_STORE)


def web_file(request: web.Request) -> web.FileResponse:
    name = request.match_info["name"]
    if name not in FILES:
        raise web.HTTPNotFound()
    return web.FileResponse(WEB / name, headers={"Content-Type": FILES[name], **NO_STORE})


class WindowSeen:
    """Whether the voice window is open, as far as this process can tell. The one answer to
    whether a bridge letting go of the voice keeps the window's key and port for it.

    Open while a page is attached, and for WINDOW_GONE_S after the window was last heard from
    (it attached, left, or looked for a bridge), unless it said it was closing."""

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._attached = False
        self._heard_at: float | None = None

    def heard(self) -> None:
        self._heard_at = self._clock()

    def attached(self) -> None:
        self._attached = True
        self.heard()

    def left(self, closing: bool) -> None:
        """The attached page's socket ended; closing, if its window closed or reloaded."""
        self._attached = False
        self._heard_at = None if closing else self._clock()

    @property
    def open(self) -> bool:
        return self._attached or (self._heard_at is not None
                                  and self._clock() - self._heard_at < WINDOW_GONE_S)


class WebPage:
    """The page as VoiceCall sees it: show() queues JSON for it, read() takes mic and controls."""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws = ws
        self._out: asyncio.Queue[dict[str, Any]] = asyncio.Queue(SEND_QUEUE)
        self.window_closing = False  # The page ended its socket as its window closed.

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
            # The page's own close. When the bridge closes first, aiohttp hands a reader
            # CLOSING instead, and takes the page's answer itself.
            if received.type is WSMsgType.CLOSE:
                self.window_closing = received.data in WINDOW_CLOSING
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

    async def until_closed(self) -> None:
        """Between calls: drops what the page sends until it leaves."""
        while await self.read() is not None:
            pass


class Bridge:
    """Serves the page and runs its calls. The page attached stays until it leaves or the voice
    goes: a call runs on it, and after Prism refused or failed, the page shows why until /prism
    in this session asks for another."""

    def __init__(self, settings: CallSettings, desk: Desk, *, rime_key: str,
                 log: Callable[..., None], window_key: str,
                 serves_pages: Callable[[], bool] = lambda: True):
        self.settings = settings
        self.desk = desk
        self.rime_key = rime_key
        self.log = log
        self.window_key = window_key  # Set again each time this bridge takes the voice.
        self._serves_pages = serves_pages  # Whether this bridge holds the voice.
        self._page: WebPage | None = None
        self._page_attached = asyncio.Event()  # Set while a page is attached.
        self._call: asyncio.Task[None] | None = None  # The attached page's call, if one runs.
        self._call_again = asyncio.Event()  # /prism asked for a new call on the page.
        self._rime: Rime | None = None
        self.window = WindowSeen()

    def app(self) -> web.Application:
        app = web.Application(middlewares=[loopback_only])
        app.router.add_get("/{key}/", self._page_file)
        app.router.add_get("/{key}/ws", self._socket)
        app.router.add_get("/{key}/{name}", self._file)
        return app

    @property
    def has_page(self) -> bool:
        return self._page is not None

    async def page_attached_within(self, timeout_s: float) -> bool:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                await self._page_attached.wait()
        return self.has_page

    async def _page_file(self, request: web.Request) -> web.StreamResponse:
        check_key(request, self.window_key)
        if not self._serves_pages():
            raise letting_go()
        return page_file()

    async def _file(self, request: web.Request) -> web.StreamResponse:
        check_key(request, self.window_key)
        return web_file(request)

    async def _socket(self, request: web.Request) -> web.StreamResponse:
        check_key(request, self.window_key)
        if "Origin" not in request.headers:
            raise web.HTTPForbidden(text="This socket serves only its own page.")
        if not self._serves_pages():
            raise letting_go()
        ws = web.WebSocketResponse(max_msg_size=1 << 20)
        await ws.prepare(request)
        page = WebPage(ws)
        pump = asyncio.create_task(page.pump())
        try:
            if self._page is not None:
                page.show({"type": "status", "state": "busy", "detail": ANOTHER_WINDOW})
                return ws
            self._page = page
            self._page_attached.set()
            self.window.attached()
            self.log("bridge", "page.attached")
            await self._calls_on(page)
        finally:
            if self._page is page:
                self._page = None
                self._page_attached.clear()
                self.window.left(closing=page.window_closing)
                self.log("bridge", "page.left", window_closing=page.window_closing)
            if not ws.closed:
                await page.flush(1.0)
            pump.cancel()
            with contextlib.suppress(BaseException):
                await pump
            await page.ws.close()
        return ws

    async def _calls_on(self, page: WebPage) -> None:
        """Runs the page's call, and another each time /prism asks after one Prism refused or
        failed, until the page leaves."""
        while True:
            self._call_again.clear()
            # The call runs in its own task, so aiohttp cancelling this handler when the page
            # goes can't cut its cleanup short.
            self._call = asyncio.create_task(self._run_call(page))
            await asyncio.shield(self._call)
            if page.ws.closed or not await self._asked_again(page):
                return

    async def _asked_again(self, page: WebPage) -> bool:
        """True once /prism asks for a new call; False once the page leaves."""
        again = asyncio.create_task(self._call_again.wait())
        left = asyncio.create_task(page.until_closed())
        try:
            done, _ = await asyncio.wait({again, left}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (again, left):
                task.cancel()
            await asyncio.gather(again, left, return_exceptions=True)
        return again in done and not page.ws.closed

    async def _run_call(self, page: WebPage) -> None:
        if self._rime is None:
            self._rime = Rime(api_key=self.rime_key)
        self.log("bridge", "call.start")
        try:
            await VoiceCall(self.settings, self.desk, page, self._rime, self.log).run()
        finally:
            self.log("bridge", "call.end")

    def call_again(self) -> bool:
        """/prism in this session after Prism refused or failed the call: a new one runs on the
        attached page. False when no page is attached, or its call still runs."""
        if self._page is None or (self._call is not None and not self._call.done()):
            return False
        self._call_again.set()
        return True

    async def end_call(self, notice: str) -> None:
        """The voice goes to another session: the attached page's call ends as when the page
        leaves (Prism's conversation closes, the call's memory is written), and the page is told
        why and closed. It waits for the next bridge."""
        page, call = self._page, self._call
        if page is None:
            return
        page.show({"type": "status", "state": "moved", "detail": notice})
        await page.flush(1.0)
        await page.ws.close()
        if call is None or call.done():
            return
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
        if self._page is not None:
            await self._page.ws.close()
        if self._rime is not None:
            await self._rime.close()
