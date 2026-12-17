"""Fake peers for the bridge tests.

Each fake reads only its own wire: FakePrism sees the JSON events the bridge sends through the
Rime SDK, FakePage sees the messages the bridge sends to the browser, and FakePlugin sees the
commands the bridge writes for the plugin.
"""

from __future__ import annotations

import asyncio
import base64
import itertools
import json
from typing import Any

from prism_voice import wire

WAIT_S = 3.0
VOICES = ("astra", "aurora", "lyra", "orion")  # The fake's voices; any other is invalid_voice.


class FakePrism:
    """Prism's side of one WebSocket. Answers acknowledgments the way Prism does."""

    def __init__(self) -> None:
        self.incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self._cursor: dict[str, int] = {}
        self._changed = asyncio.Event()
        self.settings: dict[str, Any] | None = None
        self.audio_bytes = 0
        self.audio = bytearray()  # The mic audio Prism heard, decoded.
        self.order: list[str] = []  # Every event type the bridge sent, audio included, in order.
        self.closed = False
        self._ids = itertools.count(1)
        self.delegations: set[str] = set()
        self.started_replies: set[str] = set()  # Replies reply_started began.
        self.timed_out: set[str] = set()
        self.voice = "astra"
        self.speed = 1.0
        self.emit("session.created", session={"id": "sess_fake", "voice": "astra"})

    # Server side
    def emit(self, kind: str, **body: Any) -> None:
        event = {"type": kind, "event_id": f"evt_srv_{next(self._ids)}", **body}
        self.incoming.put_nowait(json.dumps(event))

    def tool_call(self, response_id: str, call_id: str, name: str, arguments: dict) -> None:
        """A reply that makes one tool call. The reply stays open until end_response."""
        self.emit("response.created", response={"id": response_id, "metadata": {}})
        self.emit(
            "response.function_call_arguments.done",
            response_id=response_id,
            item_id=f"item_{call_id}",
            output_index=1,
            call_id=call_id,
            name=name,
            arguments=json.dumps(arguments),
        )

    def user_started(self, item_id: str) -> None:
        self.emit("input_audio_buffer.speech_started", item_id=item_id, audio_start_ms=0)

    def user_said(self, item_id: str, text: str) -> None:
        self.emit("conversation.item.input_audio_transcription.completed", item_id=item_id,
                  content_index=0, transcript=text)

    def reply_started(self, response_id: str) -> None:
        """A reply begins; delegate tells what it does."""
        self.started_replies.add(response_id)
        self.emit("response.created", response={"id": response_id, "metadata": {}})

    def agent_said(self, response_id: str, text: str) -> None:
        """A reply that only speaks, then ends; it may have started already."""
        if response_id not in self.started_replies:
            self.emit("response.created", response={"id": response_id, "metadata": {}})
        self.emit("response.text.done", response_id=response_id, item_id=f"item_{response_id}",
                  output_index=0, content_index=0, text=text)
        self.end_response(response_id)

    def agent_spoke(self, response_id: str, audio_ms: int = 200) -> None:
        """A reply with audio: the page is sent audio to play, then the reply ends."""
        self.emit("response.created", response={"id": response_id, "metadata": {}})
        pcm = bytes(24 * 2 * audio_ms)  # 24 kHz PCM16 silence.
        self.emit("response.audio.delta", response_id=response_id, item_id=f"item_{response_id}",
                  output_index=0, content_index=0, delta=base64.b64encode(pcm).decode())
        self.emit("response.audio.done", response_id=response_id, item_id=f"item_{response_id}",
                  output_index=0, content_index=0)
        self.end_response(response_id)

    def delegate(self, response_id: str, delegation_id: str) -> None:
        """A reply that calls call_expert: Prism announces the delegation, then ends the reply."""
        self.delegations.add(delegation_id)
        if response_id not in self.started_replies:
            self.emit("response.created", response={"id": response_id, "metadata": {}})
        self.emit("session.delegation.created", response_id=response_id, expert="expert-1",
                  delegation={"id": delegation_id, "type": "delegation"})
        self.end_response(response_id)

    def delegation_failed(self, delegation_id: str) -> None:
        """Prism gave up waiting for the answer: later advice is refused with conflict."""
        self.delegations.discard(delegation_id)
        self.timed_out.add(delegation_id)
        self.emit("session.delegation.done", delegation_id=delegation_id, status="failed")

    def delegation_timed_out_unseen(self, delegation_id: str) -> None:
        """Prism gave up waiting just now: it refuses advice with conflict, and its done event
        has not reached the bridge yet."""
        self.delegations.discard(delegation_id)
        self.timed_out.add(delegation_id)

    def delegation_cancelled(self, delegation_id: str) -> None:
        """The delegation's call was deleted: Prism refuses later advice with conflict."""
        self.delegations.discard(delegation_id)
        self.timed_out.add(delegation_id)
        self.emit("session.delegation.done", delegation_id=delegation_id, status="cancelled")

    def idle_close(self, idle_timeout_s: float = 300) -> None:
        """Prism closes the conversation: nothing but mic audio came for idle_timeout_s."""
        self.emit("session.idle_timeout", reason="idle_timeout", idle_timeout_s=idle_timeout_s)
        self.incoming.put_nowait(None)

    def end_response(self, response_id: str, status: str = "completed") -> None:
        self.emit(
            "response.done",
            response={"id": response_id, "status": status, "metadata": {}, "output": []},
        )
        self.emit("prism.typed_input.ready")

    # Client side, as the SDK's websocket
    async def send(self, raw: str) -> None:
        event = json.loads(raw)
        kind = event["type"]
        self.order.append(kind)
        if kind == "input_audio_buffer.append":
            self.audio_bytes += len(event["audio"])
            self.audio.extend(base64.b64decode(event["audio"]))
            self._changed.set()
            return
        self.sent.append(event)
        self._changed.set()
        if kind == "session.update":
            if self.settings is None:
                self.settings = event["session"]
            update = event["session"]
            if update.get("voice") not in (None, *VOICES):
                # As London's Prism answered an unknown voice on 2026-12-12.
                self.emit("error", error={
                    "code": "invalid_voice",
                    "message": f'"{update["voice"]}" isn\'t one of this deployment\'s voices',
                    "owner": {"event_id": event["event_id"]}})
                return
            self.voice = update.get("voice") or self.voice
            self.speed = update.get("speed", self.speed)
            self.emit(
                "session.updated",
                prism_request_event_id=event["event_id"],
                session={"id": "sess_fake", "voice": self.voice, "speed": self.speed},
            )
            self.emit("prism.typed_input.ready")
        elif kind == "conversation.item.create":
            item = event["item"]
            if item.get("call_id") in self.timed_out:
                self.emit("error", error={"code": "conflict", "message": "the delegation timed out",
                                          "owner": {"event_id": event["event_id"]}})
                return
            ack = {"type": item["type"], "id": f"item_ack_{next(self._ids)}"}
            if item["type"] == "function_call_output":
                ack["call_id"] = item["call_id"]
            self.emit(
                "conversation.item.created", prism_request_event_id=event["event_id"], item=ack
            )
            if item.get("call_id") in self.delegations:
                self.delegations.discard(item["call_id"])
                # As Prism does, the delegation ends. (Prism then reports it in a reply of its
                # own when idle; that reply is left out here.)
                advice = json.loads(item["output"])
                done = {"status": "failed"} if advice.get("status") == "failed" else {
                    "status": "completed", "answer": advice["answer"]}
                self.emit("session.delegation.done", delegation_id=item["call_id"], **done)
        elif kind == "response.create":
            # Prism starts the requested reply, says nothing, and becomes idle again.
            response_id = f"resp_auto_{next(self._ids)}"
            self.emit(
                "response.created",
                prism_request_event_id=event["event_id"],
                response={"id": response_id, "metadata": event["response"]["metadata"]},
            )
            self.end_response(response_id)

    async def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(None)

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        value = await self.incoming.get()
        if value is None:
            raise StopAsyncIteration
        return value

    # Test helpers
    async def next_sent(self, kind: str, timeout: float = WAIT_S) -> dict[str, Any]:
        """The next event of this type that the bridge sent, in send order."""
        async with asyncio.timeout(timeout):
            while True:
                start = self._cursor.get(kind, 0)
                for index in range(start, len(self.sent)):
                    if self.sent[index]["type"] == kind:
                        self._cursor[kind] = index + 1
                        return self.sent[index]
                self._changed.clear()
                await self._changed.wait()

    async def tool_output_for(self, call_id: str, timeout: float = WAIT_S) -> dict[str, Any]:
        """The tool result the bridge sent for one call, whatever else came first."""
        async with asyncio.timeout(timeout):
            while True:
                for event in self.sent:
                    item = event.get("item", {})
                    if event["type"] == "conversation.item.create" and item.get("call_id") == call_id:
                        return event
                self._changed.clear()
                await self._changed.wait()

    def sent_of(self, kind: str) -> list[dict[str, Any]]:
        return [event for event in self.sent if event["type"] == kind]

    def answers(self, call_id: str) -> list[Any]:
        """Every function_call_output the bridge sent for one call, parsed when it is JSON."""
        outputs = [event["item"]["output"] for event in self.sent_of("conversation.item.create")
                   if event["item"].get("call_id") == call_id]
        return [_maybe_json(output) for output in outputs]

    def system_notes(self) -> list[str]:
        """The text of every system message the bridge added to the conversation."""
        notes = []
        for event in self.sent_of("conversation.item.create"):
            item = event["item"]
            if item["type"] == "message" and item.get("role") == "system":
                notes.append(item["text"])
        return notes

    def proactive_replies(self) -> list[dict[str, Any]]:
        """Every response.create that makes Prism speak on its own (not a tool continuation)."""
        return [event for event in self.sent_of("response.create")
                if event["response"]["metadata"].get("prism_cause") == "proactive"]

    async def until(self, predicate, timeout: float = WAIT_S) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self._changed.clear()
                await self._changed.wait()


def _maybe_json(text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


class FakeClock:
    """The bridge's clock, moved by the test."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakePage:
    """The browser page. Records what the bridge shows; feeds mic audio and controls."""

    def __init__(self) -> None:
        self.shown: list[dict[str, Any]] = []
        self._changed = asyncio.Event()
        self._input: asyncio.Queue[bytes | dict | None] = asyncio.Queue()

    def show(self, message: dict[str, Any]) -> None:
        json.dumps(message)  # The page receives JSON; fail on anything that isn't.
        self.shown.append(message)
        self._changed.set()

    async def read(self) -> bytes | dict | None:
        return await self._input.get()

    def push(self, message: bytes | dict) -> None:
        self._input.put_nowait(message)

    def close(self) -> None:
        self._input.put_nowait(None)

    async def wait_for(self, predicate, timeout: float = WAIT_S) -> dict[str, Any]:
        async with asyncio.timeout(timeout):
            while True:
                for message in self.shown:
                    if predicate(message):
                        return message
                self._changed.clear()
                await self._changed.wait()

    def task_states(self, task_id: int) -> list[str]:
        states = [m["state"] for m in self.shown if m["type"] == "task" and m["id"] == task_id]
        return [s for i, s in enumerate(states) if i == 0 or states[i - 1] != s]


class FakePlugin:
    """The plugin inside Claude Code: it reads the bridge's commands as the lines it would get."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self._changed = asyncio.Event()

    def send(self, command: wire.Command) -> None:
        line = wire.encode(command)
        assert "\n" not in line
        self.lines.append(line)
        self._changed.set()

    @property
    def commands(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.lines]

    def of(self, kind: str) -> list[dict[str, Any]]:
        return [command for command in self.commands if command["type"] == kind]

    async def next(self, kind: str, count: int = 1, timeout: float = WAIT_S) -> dict[str, Any]:
        """The count-th command of this type, once it has been sent."""
        async with asyncio.timeout(timeout):
            while len(self.of(kind)) < count:
                self._changed.clear()
                await self._changed.wait()
        return self.of(kind)[count - 1]
