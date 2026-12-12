"""Prism's client delegation under the Rime Python SDK, and the user's words a request is cut from.

The SDK (0.1.0a33) has no delegation yet. DelegatingSocket wraps the SDK's WebSocket: it puts
`delegation` in the first session.update, hands session.delegation.* events to a listener, and
sends a delegation's answer as a function_call_output, waiting for Prism's ack. Everything else
(audio, barge-in, tools, history) goes through the SDK. Delete this shim once the SDK has
delegation. Copied from claude-voice (prism_delegation.py), unchanged in behaviour.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import itertools
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

from rimelabs_sdk import Rime
from rimelabs_sdk import realtime as r
from rimelabs_sdk.realtime import _client as sdk_client

ACK_WAIT_S = 10.0
# A request is cut from at most this many of the user's lines: more before it is small talk.
REQUEST_LINES = 8

# Called with the socket that carried the event, which is the one to answer on.
DelegationListener = Callable[["DelegatingSocket", dict[str, Any]], None]


class DelegatingSocket:
    """Wraps the SDK's WebSocket to carry client delegation, which the SDK doesn't know yet."""

    def __init__(self, socket: Any, delegation: dict[str, Any], on_delegation: DelegationListener):
        self._socket = socket
        self._delegation = delegation
        self._on_delegation = on_delegation
        self._configured = False
        self._acks: dict[str, asyncio.Future[None]] = {}
        self._ids = itertools.count(1)

    async def send(self, message: Any) -> None:
        if not self._configured and isinstance(message, str):
            event = json.loads(message)
            if event.get("type") == "session.update":
                # Only the first update can turn delegation on.
                event["session"]["delegation"] = self._delegation
                message = json.dumps(event)
                self._configured = True
        await self._socket.send(message)

    async def __aiter__(self) -> AsyncIterator[Any]:
        async for message in self._socket:
            if isinstance(message, str) and ("delegation" in message or self._acks):
                self._inspect(json.loads(message))
            yield message

    def _inspect(self, event: dict[str, Any]) -> None:
        kind = event.get("type", "")
        if kind.startswith("session.delegation."):
            self._on_delegation(self, event)
            return
        echo = event.get("prism_request_event_id")
        if kind == "error":
            echo = (event.get("error", {}).get("owner") or {}).get("event_id")
        ack = self._acks.get(echo or "")
        if ack is None or ack.done():
            return
        if kind == "conversation.item.created":
            ack.set_result(None)
        elif kind == "error":
            error = event["error"]
            ack.set_exception(RuntimeError(f"{error.get('code')}: {error.get('message')}"))

    async def send_answer(self, delegation_id: str, output: str) -> None:
        """Send one delegated call's answer and wait for Prism to take it."""
        event_id = f"evt_answer_{next(self._ids)}"
        self._acks[event_id] = asyncio.get_running_loop().create_future()
        try:
            await self._socket.send(json.dumps({
                "type": "conversation.item.create",
                "event_id": event_id,
                "item": {"type": "function_call_output", "call_id": delegation_id, "output": output},
            }))
            async with asyncio.timeout(ACK_WAIT_S):
                await self._acks[event_id]
        finally:
            del self._acks[event_id]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._socket, name)


# The delegation settings and listener for the session being opened in this context. The SDK
# opens its socket in a task it creates, which copies this context.
_opening: contextvars.ContextVar[tuple[dict[str, Any], DelegationListener] | None] = (
    contextvars.ContextVar("prism_voice_delegation", default=None)
)


def _install_socket_wrapper() -> None:
    """Wrap the SDK's websocket connect, once per value of it: sockets opened while _opening is
    set carry delegation; any other socket is left alone."""
    plain_connect = sdk_client.connect
    if getattr(plain_connect, "carries_delegation", False):
        return

    async def connect(endpoint: str, **kwargs: Any) -> Any:
        socket = await plain_connect(endpoint, **kwargs)
        opening = _opening.get()
        return socket if opening is None else DelegatingSocket(socket, *opening)

    connect.carries_delegation = True  # type: ignore[attr-defined]
    sdk_client.connect = connect


@contextlib.asynccontextmanager
async def connect_with_delegation(
    rime: Rime, *, delegation: dict[str, Any] | None, on_delegation: DelegationListener,
    **settings: Any,
) -> AsyncIterator[r.RealtimeSession]:
    """rime.realtime.connect, with this session's socket carrying client delegation. With
    delegation None (tool mode) it is a plain connect."""
    if delegation is None:
        async with rime.realtime.connect(**settings) as session:
            yield session
        return
    _install_socket_wrapper()
    token = _opening.set((delegation, on_delegation))
    try:
        async with rime.realtime.connect(**settings) as session:
            _opening.reset(token)
            token = None
            yield session
    finally:
        if token is not None:
            _opening.reset(token)


# --- The user's words a voice request is cut from ---------------------------------------------


class UserLines:
    """What the user said, transcribed, in order. A request takes the lines said since the last
    request; a stop or a progress check sets its own words aside, as they are no part of the
    next request. Prism's own lines are left out: Claude Code gets the user's words.

    A delegation or a tool call can come before the transcript of the turn that caused it, so
    both wait for transcripts first, up to transcript_wait_s."""

    def __init__(self) -> None:
        self._lines: list[str] = []
        self._taken = 0
        # User turns that have started but have no transcript yet.
        self._untranscribed: set[str] = set()
        self._changed = asyncio.Event()

    def user_started(self, item_id: str) -> None:
        self._untranscribed.add(item_id)

    def user_transcribed(self, item_id: str, text: str | None) -> None:
        """A turn's transcript, or None when it could not be transcribed."""
        self._untranscribed.discard(item_id)
        if text and text.strip():
            self._lines.append(text.strip())
        self._changed.set()

    async def take(self, transcript_wait_s: float) -> str:
        """The user's lines since the last take, at most the last REQUEST_LINES, one a line.
        Waits until every turn is transcribed and one line is new: the request's own words."""
        await self._wait_until(
            lambda: not self._untranscribed and len(self._lines) > self._taken, transcript_wait_s)
        new = self._lines[self._taken:]
        self._taken = len(self._lines)
        # A turn that never gets a transcript must not hold up every later take.
        self._untranscribed.clear()
        return "\n".join(new[-REQUEST_LINES:])

    async def set_aside(self, transcript_wait_s: float) -> None:
        """Drop the lines said so far from the next take. Waits only for the turns already
        started, which hold the words that asked; it must not swallow the next request."""
        started = set(self._untranscribed)
        await self._wait_until(lambda: not started & self._untranscribed, transcript_wait_s)
        self._taken = len(self._lines)
        self._untranscribed -= started

    async def _wait_until(self, done: Callable[[], bool], timeout_s: float) -> None:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                while not done():
                    self._changed.clear()
                    await self._changed.wait()
