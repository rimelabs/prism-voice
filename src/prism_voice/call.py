"""The bridge's two halves: the Desk (the session's life) and the VoiceCall (one page's call).

    plugin ──events──► Desk ──Submit / Abort──► plugin          (Claude Code, through the plugin)
                        │  TaskBoard: what Claude Code does
                        │  VoiceRequests: how each voice request's result reaches the user
                        │  Announcer: notes and announcements into Prism's conversation
                        ▼
    page ◄──audio, transcript──► VoiceCall ◄──► Prism          (one page connection)

The Desk outlives calls: a task can run while the window is closed, and its result is announced
on the next call. A VoiceCall routes Prism's events to the page, the conversation, the Announcer
and the tool rounds, and reconnects when Prism closes an idle conversation.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from rimelabs_sdk import Rime, RimeAuthenticationError, RimeError
from rimelabs_sdk import realtime as r

from . import wire
from .announcer import Announcer
from .instructions import (
    GREETING_INSTRUCTION,
    DelegationMode,
    delegation_settings,
    prism_instructions,
    prism_tools,
)
from .page_audio import BrowserPlayback, MicSource
from .prism_socket import Conversation, DelegatingSocket, connect_with_delegation
from .spoken import spoken
from .tasks import Origin, PermissionWaiting, Task, TaskBoard, TaskState

PRODUCTION_URL = "wss://prism.api.rime.ai/v1/realtime"
MAX_CONNECT_FAILURES = 5
STOPPED_ANSWER = "Partial: Stopped before it finished, as the user asked."
LATER = "I'll tell you the result when it's done."
RESULT_INSTRUCTION = ("Tell the user in one or two short sentences what Claude Code's result "
                      "says. Don't read code, file paths or symbols aloud.")


@dataclass(frozen=True)
class CallSettings:
    prism_url: str = PRODUCTION_URL
    delegation: DelegationMode = DelegationMode.CLIENT
    voice: str | None = None
    delegation_timeout_s: float = 300.0  # Prism's maximum for client delegation.
    answer_by_s: float = 270.0  # A Partial answer goes out before Prism gives up.
    transcript_wait_s: float = 3.0
    quiet_s: float = 1.0  # How long Prism must be quiet before an announcement.
    log_dir: Path = Path("logs")

    def __post_init__(self) -> None:
        object.__setattr__(self, "delegation", DelegationMode(self.delegation))


class PluginLink(Protocol):
    def send(self, command: wire.Command) -> None: ...


class Display(Protocol):
    def show(self, message: dict[str, Any]) -> None: ...


class Delivery(Enum):
    """How a voice request's result reaches the user."""

    ANSWER = "its delegation waits for the result"
    ANNOUNCE = "the result is announced when it comes"
    SETTLED = "nothing more is owed"


@dataclass(eq=False)
class VoiceRequest:
    task: Task
    delivery: Delivery
    delegation_id: str | None = None
    socket: DelegatingSocket | None = None
    deadline: asyncio.TimerHandle | None = field(default=None, repr=False)


class Desk:
    """Decides what Prism and the plugin hear about Claude Code's work. One per bridge."""

    def __init__(self, settings: CallSettings, plugin: PluginLink, log: Callable[..., None]):
        self.settings = settings
        self.plugin = plugin
        self.log = log
        self.board = TaskBoard()
        self.conversation = Conversation()
        self.announcer = Announcer(settings.quiet_s, log)
        self.page: Display | None = None
        self._requests: dict[str, VoiceRequest] = {}  # By task id.
        self._work: set[asyncio.Task[Any]] = set()

    # --- What Prism is offered -----------------------------------------------------------
    @property
    def tools(self) -> list[r.ToolDefinition]:
        return prism_tools(self.settings.delegation)

    @property
    def instructions(self) -> str:
        return prism_instructions(self.settings.delegation)

    @property
    def delegation(self) -> dict | None:
        return delegation_settings(self.settings.delegation, self.settings.delegation_timeout_s)

    # --- The plugin's events --------------------------------------------------------------
    def on_plugin_event(self, event: wire.PluginEvent) -> None:
        self.log("plugin", type(event).__name__, **_fields(event))
        if isinstance(event, wire.Typed):
            task = self.board.typed(event.text)
            self.announcer.note(f'The user typed to Claude Code in the terminal: "{event.text}"')
            self._show(task)
        elif isinstance(event, wire.TurnStarted):
            task = self.board.turn_started(event)
            if task is not None and task.state is TaskState.DROPPED:
                self.plugin.send(wire.Abort(turn=event.turn))
            elif task is not None:
                self._show(task)
        elif isinstance(event, wire.TurnStep):
            task = self.board.turn_step(event)
            if task is not None:
                self._show(task)
        elif isinstance(event, wire.TurnEnded):
            task = self.board.turn_ended(event)
            if task is not None:
                self._show(task)
                self._finished(task)
        elif isinstance(event, wire.Permission):
            self.board.permission_asked(event)
        elif isinstance(event, wire.SessionState):
            change = self.board.session_state(event)
            if isinstance(change, PermissionWaiting):
                self._permission_waiting(change)
            if change is not None and self.page is not None:
                self.page.show({"type": "permission", "waiting": isinstance(change,
                                                                           PermissionWaiting)})

    def _finished(self, task: Task) -> None:
        if task.origin is Origin.TYPED:
            self.announcer.note(_typed_result(task))
            return
        request = self._requests.get(task.id)
        if request is None:
            return
        if request.delivery is Delivery.ANSWER:
            self._answer(request, _answer_output(task))
        elif request.delivery is Delivery.ANNOUNCE:
            request.delivery = Delivery.SETTLED
            self.announcer.announce(_voice_result(task), RESULT_INSTRUCTION)

    def _permission_waiting(self, change: PermissionWaiting) -> None:
        request = self._requests.get(change.task.id) if change.task else None
        if request is not None and request.delivery is Delivery.ANSWER:
            self._answer_early(request, f"Partial: Claude Code is waiting for your OK in the "
                                        f"terminal to {change.words}. {LATER}")
            return
        self.announcer.announce(
            f"Claude Code is waiting for the user's OK in the terminal to {change.words}.",
            f"Tell the user in one short sentence that Claude Code is waiting for their OK in "
            f"the terminal to {change.words}. You can't approve it for them.")

    # --- Requests in -----------------------------------------------------------------------
    def on_delegation_created(self, delegation_id: str, socket: DelegatingSocket) -> None:
        self._spawn(self._take_delegation(delegation_id, socket))

    async def _take_delegation(self, delegation_id: str, socket: DelegatingSocket) -> None:
        await self.conversation.wait_for_transcripts(self.settings.transcript_wait_s)
        text = self.conversation.take_request()
        if not text:
            await self._send(socket, delegation_id, json.dumps({"answer": (
                "Partial: Nothing went to Claude Code: no request was heard. Ask the user what "
                "they want done.")}))
            return
        request = self._submit(text, Delivery.ANSWER)
        request.delegation_id = delegation_id
        request.socket = socket
        request.deadline = asyncio.get_running_loop().call_later(
            self.settings.answer_by_s, self._deadline_passed, request)

    def on_delegation_done(self, delegation_id: str, status: str) -> None:
        if status != "failed":
            return
        request = next((q for q in self._requests.values()
                        if q.delegation_id == delegation_id), None)
        if request is not None and request.delivery is Delivery.ANSWER:
            # Prism gave up waiting; it refuses a late answer, so the result is announced.
            self._cancel_deadline(request)
            request.delivery = Delivery.ANNOUNCE

    def _submit(self, text: str, delivery: Delivery) -> VoiceRequest:
        task = self.board.add_voice(text)
        request = VoiceRequest(task, delivery)
        self._requests[task.id] = request
        self.plugin.send(wire.Submit(task=task.id, text=text))
        self._show(task)
        return request

    def _deadline_passed(self, request: VoiceRequest) -> None:
        if request.delivery is not Delivery.ANSWER or request.task.state.finished:
            return
        so_far = (f" So far it has {'; '.join(request.task.steps)}."
                  if request.task.steps else "")
        self._answer_early(request, f"Partial: Claude Code is still working on it.{so_far} {LATER}")

    # --- Answers out -----------------------------------------------------------------------
    def _answer(self, request: VoiceRequest, output: str) -> None:
        """The delegation's one answer; the request owes nothing more."""
        self._cancel_deadline(request)
        request.delivery = Delivery.SETTLED
        self._spawn(self._answer_or_announce(request, output))

    def _answer_early(self, request: VoiceRequest, text: str) -> None:
        """A Partial answer now; the result is announced when it comes."""
        self._cancel_deadline(request)
        request.delivery = Delivery.ANNOUNCE
        self._spawn(self._send(request.socket, request.delegation_id, json.dumps({"answer": text})))

    async def _answer_or_announce(self, request: VoiceRequest, output: str) -> None:
        if not await self._send(request.socket, request.delegation_id, output):
            # The connection it came on is gone: say the result on the next one.
            self.announcer.announce(_voice_result(request.task), RESULT_INSTRUCTION)

    async def _send(self, socket: DelegatingSocket | None, delegation_id: str | None,
                    output: str) -> bool:
        if socket is None or delegation_id is None:
            return False
        try:
            await socket.send_answer(delegation_id, output)
            self.log("desk", "answer.sent", delegation=delegation_id, output=output)
            return True
        except Exception as error:  # A closed connection, or Prism refusing it.
            self.log("desk", "answer.failed", delegation=delegation_id, error=repr(error))
            return False

    def _cancel_deadline(self, request: VoiceRequest) -> None:
        if request.deadline is not None:
            request.deadline.cancel()
            request.deadline = None

    # --- Prism's client tools ----------------------------------------------------------------
    async def on_tool_call(self, name: str, arguments: dict[str, Any]) -> str:
        if name == "check_claude_code":
            return self.board.status_text()
        if name == "stop_claude_code":
            return self.stop()
        if name == "call_claude_code" and self.settings.delegation is DelegationMode.TOOL:
            text = str(arguments.get("request") or "").strip()
            if not text:
                return "Nothing went to Claude Code: the request was empty. Ask the user."
            self._submit(text, Delivery.ANNOUNCE)
            return json.dumps({"status": "pending", "message": (
                "Claude Code is working on it. Its result will be told to you when it is done.")})
        return f"There is no tool named {name}."

    def stop(self) -> str:
        """Stop the running turn (voice or typed) and drop the voice requests queued behind it."""
        running = self.board.running()
        dropped = self.board.queued_voice()
        for task in dropped:
            self.board.drop(task.id)
            self._settle_stopped(task)
        if running is not None and running.turn is not None:
            self.plugin.send(wire.Abort(turn=running.turn))
            self._settle_stopped(running)
        self.log("desk", "stop", running=running and running.id, dropped=[t.id for t in dropped])
        tail = (f" Dropped {len(dropped)} waiting request{'s' if len(dropped) != 1 else ''}."
                if dropped else "")
        if running is None:
            return "Claude Code wasn't working on anything." + tail
        return f"Stopped Claude Code's work on {running.label()}." + tail

    def _settle_stopped(self, task: Task) -> None:
        request = self._requests.get(task.id)
        if request is None:
            return
        if request.delivery is Delivery.ANSWER:
            self._answer(request, json.dumps({"answer": STOPPED_ANSWER}))
        else:
            request.delivery = Delivery.SETTLED

    # --- The page --------------------------------------------------------------------------
    def _show(self, task: Task) -> None:
        if self.page is not None:
            self.page.show({"type": "task", "id": task.id, "origin": task.origin.value,
                            "request": task.request, "state": task.state.value,
                            "step": task.steps[-1] if task.steps else ""})

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    async def close(self) -> None:
        for request in self._requests.values():
            self._cancel_deadline(request)
        for task in self._work:
            task.cancel()
        await asyncio.gather(*self._work, return_exceptions=True)
        await self.announcer.close()


def _fields(event: wire.PluginEvent) -> dict[str, Any]:
    return {key: value for key, value in vars(event).items()} if hasattr(event, "__dict__") else {}


def _answer_output(task: Task) -> str:
    """A finished voice task as its delegation's function_call_output."""
    if task.state is TaskState.FAILED:
        return json.dumps({"status": "failed"})
    if task.state is TaskState.STOPPED:
        return json.dumps({"answer": "Partial: Stopped in the terminal before it finished."})
    return json.dumps({"answer": spoken(task.answer or "") or "Done."})


def _voice_result(task: Task) -> str:
    if task.state is TaskState.FAILED:
        return f"Claude Code could not finish {task.label()}."
    if task.state is TaskState.STOPPED:
        return f"Claude Code's work on {task.label()} was stopped before it finished."
    return f"Claude Code finished {task.label()}: {spoken(task.answer or '') or 'Done.'}"


def _typed_result(task: Task) -> str:
    if task.state is TaskState.FAILED:
        return f"Claude Code could not finish the typed request {task.label()}."
    if task.state is TaskState.STOPPED:
        return f"The typed request {task.label()} was stopped before it finished."
    return (f"Claude Code answered the typed request {task.label()}: "
            f"{spoken(task.answer or '') or 'Done.'}")


# --- One page's call ---------------------------------------------------------------------------


class PageLink(Display, Protocol):
    async def read(self) -> bytes | dict[str, Any] | None:
        """The next mic chunk (bytes) or control message (dict); None once the page left."""
        ...


class Greeting(Enum):
    """Prism speaks first, once per call, once the page can play audio (its first click)."""

    UNHEARD = "the page can't play audio yet"
    DUE = "due as soon as Prism is connected"
    SENT = "sent; a renewed conversation goes on without one"


class ToolRounds:
    """Answers each client tool call as it arrives; continues the reply once its round ends."""

    def __init__(self, session: r.RealtimeSession,
                 answer: Callable[[str, dict[str, Any]], Awaitable[str]],
                 log: Callable[..., None]):
        self.session = session
        self.answer = answer
        self.log = log
        self._calls: dict[str, list[asyncio.Task[None]]] = {}
        self._rounds: set[asyncio.Task[None]] = set()

    def on_call(self, call: r.ToolCall) -> None:
        work = asyncio.create_task(self._answer(call))
        self._calls.setdefault(call.call.response_id, []).append(work)

    def on_response_ended(self, ended: r.ResponseEnded) -> None:
        calls = self._calls.pop(ended.response.response_id, None)
        if calls:
            closing = asyncio.create_task(self._close_round(ended, calls))
            self._rounds.add(closing)
            closing.add_done_callback(self._rounds.discard)

    async def _answer(self, call: r.ToolCall) -> None:
        try:
            output = await self.answer(call.name, dict(call.arguments or {}))
        except Exception as error:
            self.log("bridge", "tool.error", name=call.name, error=repr(error))
            output = f"The bridge failed to run {call.name}: {error}"
        self.log("prism", "tool.output", call_id=call.call.call_id, name=call.name, output=output)
        try:
            await self.session.submit_tool_result(call.call, output)
        except RimeError as error:
            self.log("prism", "tool.output.failed", call_id=call.call.call_id, error=str(error))

    async def _close_round(self, ended: r.ResponseEnded, calls: list[asyncio.Task[None]]) -> None:
        await asyncio.gather(*calls, return_exceptions=True)
        if ended.status != "completed":
            return
        try:
            await self.session.continue_reply(ended.response)
        except (RimeError, r.RealtimeAdmissionTimeout) as error:
            self.log("prism", "continuation.refused", response=ended.response.response_id,
                     error=str(error))


class VoiceCall:
    """One page's call: the mic and speaker, and Prism conversations until the page leaves."""

    def __init__(self, settings: CallSettings, desk: Desk, page: PageLink, rime: Rime,
                 log: Callable[..., None]):
        self.settings = settings
        self.desk = desk
        self.page = page
        self.rime = rime
        self.log = log
        self.mic = MicSource()
        self.playback = BrowserPlayback(page)
        self._session: r.RealtimeSession | None = None
        self._rounds: ToolRounds | None = None
        self._greeting = Greeting.UNHEARD
        self._ending = False
        self._side: set[asyncio.Task[Any]] = set()

    async def run(self) -> None:
        self.desk.page = self.page
        self.page.show({"type": "status", "state": "starting"})
        prism = asyncio.create_task(self._prism_loop())
        reading = asyncio.create_task(self._read_page())
        try:
            await asyncio.wait({prism, reading}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._ending = True
            self.mic.close()  # Lets run_conversation close Prism cleanly.
            try:
                async with asyncio.timeout(5):
                    await prism
            except BaseException:
                prism.cancel()
            reading.cancel()
            for task in self._side:
                task.cancel()
            await asyncio.gather(reading, *self._side, return_exceptions=True)
            if self.desk.page is self.page:
                self.desk.page = None
            self.desk.plugin.send(wire.Status(text="prism: call ended, /prism to talk again"))

    async def _read_page(self) -> None:
        while True:
            message = await self.page.read()
            if message is None:
                return
            if isinstance(message, bytes):
                self.mic.push(message)
                continue
            kind = message.get("type")
            if kind == "can_play":
                if self._greeting is Greeting.UNHEARD:
                    self._greeting = Greeting.DUE
                self._greet_if_due()
            elif kind == "end":
                self.log("page", "end")
                self.page.show({"type": "status", "state": "ended"})
                return
            elif kind == "played":
                self.playback.receipt(str(message.get("output")), message.get("played_ms"))
            elif kind == "stop":
                self.log("page", "stop")
                self.page.show({"type": "note", "text": self.desk.stop()})
            else:
                self.log("page", "unknown", kind=kind)

    def _greet_if_due(self) -> None:
        if self._greeting is not Greeting.DUE or self._session is None or self._ending:
            return
        self._greeting = Greeting.SENT
        self._spawn(self._greet(self._session))

    async def _greet(self, session: r.RealtimeSession) -> None:
        try:
            await session.request_reply(instruction=GREETING_INSTRUCTION)
        except (RimeError, r.RealtimeAdmissionTimeout) as error:
            self.log("prism", "greeting.failed", error=repr(error))

    async def _prism_loop(self) -> None:
        failures = 0
        while True:
            try:
                async with connect_with_delegation(
                    self.rime,
                    delegation=self.desk.delegation,
                    on_delegation=self._on_delegation,
                    endpoint=self.settings.prism_url,
                    voice=self.settings.voice,
                    instructions=self.desk.instructions,
                    tools=self.desk.tools,
                ) as session:
                    if self._ending:
                        return
                    failures = 0
                    self._session = session
                    self._rounds = ToolRounds(session, self.desk.on_tool_call, self.log)
                    self.desk.announcer.attach(session)
                    self.log("prism", "connected", session=session.info.session_id)
                    self.page.show({"type": "status", "state": "ready"})
                    self.desk.plugin.send(wire.Status(text="prism: listening"))
                    self._greet_if_due()
                    await r.run_conversation(session, source=self.mic, playback=self.playback,
                                             on_event=self._on_event)
                    return
            except r.RealtimeIdleTimeout:
                self.log("prism", "closed", reason="idle")
                self.page.show({"type": "status", "state": "reconnecting"})
            except RimeAuthenticationError as error:
                self.log("prism", "auth.refused", error=str(error))
                self.page.show({"type": "status", "state": "closed",
                                "detail": "Prism refused the Rime API key."})
                return
            except (RimeError, OSError) as error:
                failures += 1
                self.log("prism", "connection.failed", attempt=failures, error=repr(error))
                if failures >= MAX_CONNECT_FAILURES:
                    self.page.show({"type": "status", "state": "closed",
                                    "detail": f"Prism connection failed: {error}"})
                    return
                self.page.show({"type": "status", "state": "reconnecting"})
                await asyncio.sleep(min(2.0**failures, 15.0))
            finally:
                self.desk.announcer.detach()
                self._session = None

    def _on_delegation(self, socket: DelegatingSocket, event: dict[str, Any]) -> None:
        kind = event.get("type")
        self.log("prism", kind or "delegation.unknown", **{k: v for k, v in event.items()
                                                          if k != "type"})
        if kind == "session.delegation.created":
            self.desk.on_delegation_created(event["delegation"]["id"], socket)
        elif kind == "session.delegation.done":
            self.desk.on_delegation_done(str(event.get("delegation_id")), str(event.get("status")))

    def _on_event(self, event: r.SessionEvent) -> None:
        p = event.payload
        announcer = self.desk.announcer
        conversation = self.desk.conversation
        if isinstance(p, r.AudioDelta):
            return
        if isinstance(p, r.TranscriptDelta):
            self.page.show({"type": "transcript", "role": "user", "item": p.item_id,
                            "delta": p.delta, "final": False})
        elif isinstance(p, r.TextDelta):
            self.page.show({"type": "transcript", "role": "assistant",
                            "item": p.output.item_id, "delta": p.delta, "final": False})
        elif isinstance(p, r.SpeechStarted):
            announcer.user_started(p.item_id)
            conversation.user_started(p.item_id)
            self.page.show({"type": "speech.started"})
        elif isinstance(p, r.TranscriptFinal):
            announcer.user_finished(p.item_id)
            conversation.user_transcribed(p.item_id, p.text)
            self.log("prism", "user.transcript", item=p.item_id, text=p.text)
            self.page.show({"type": "transcript", "role": "user", "item": p.item_id,
                            "text": p.text, "final": True})
        elif isinstance(p, r.TranscriptFailed):
            announcer.user_finished(p.item_id)
            conversation.user_transcribed(p.item_id, None)
            self.page.show({"type": "transcript", "role": "user", "item": p.item_id,
                            "text": "(not understood)", "final": True})
        elif isinstance(p, r.TextDone):
            conversation.add("agent", p.text)
            self.log("prism", "assistant.text", text=p.text)
            self.page.show({"type": "transcript", "role": "assistant",
                            "item": p.output.item_id, "text": p.text, "final": True})
        elif isinstance(p, r.ResponseStarted):
            announcer.reply_started(p.response.response_id)
            self.log("prism", "response.started", response=p.response.response_id, cause=p.cause)
        elif isinstance(p, r.ResponseEnded):
            announcer.reply_ended(p.response.response_id)
            self.log("prism", "response.ended", response=p.response.response_id, status=p.status)
            if self._rounds is not None:
                self._rounds.on_response_ended(p)
        elif isinstance(p, r.ToolCall):
            self.log("prism", "tool.call", name=p.name, arguments=p.arguments)
            if self._rounds is not None:
                self._rounds.on_call(p)
        elif isinstance(p, r.FaultEvent):
            self.log("prism", "error", code=p.error.code, message=p.error.message)
            self.page.show({"type": "note", "text": f"Prism: {p.error.code}: {p.error.message}"})

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._side.add(task)
        task.add_done_callback(self._side.discard)
