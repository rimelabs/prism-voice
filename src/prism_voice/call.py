"""The bridge's two halves: the Desk (the session's life) and the VoiceCall (one page's call).

    plugin ──events──► Desk ──Submit / Abort / View──► plugin   (Claude Code, through the plugin)
                        │  TaskBoard: what Claude Code does
                        │  Conversation: what was said, both sides; a voice request's words
                        │  VoiceRequests: how each voice request's result reaches the user
                        │  Announcer: notes and announcements into Prism's conversation
                        │  Panel: what Claude Code's band shows, mute included
                        │  ProjectMemory: earlier calls and sessions; this call, once it ends
                        ▼
    page ◄──mic, speaker──► VoiceCall ◄──► Prism               (one page connection)

The Desk outlives calls: a task can run while the page is closed, and its result is announced
on the next call. A VoiceCall carries the page's audio, routes Prism's events to the
Conversation, the Announcer and the tool rounds, and owns the call's link to Prism
(Link): it keeps the conversation open while work runs, pauses it when nothing runs, and
resumes it on speech, a typed prompt or a notice to say. It answers the call's own tools,
end_call and set_voice; the Desk answers those about Claude Code. An ended call ends voice for
the session: the bridge exits.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

from rimelabs_sdk import Rime, RimeAuthenticationError, RimeError
from rimelabs_sdk import realtime as r

from . import wire
from .announcer import Announcer
from .conversation import Conversation, Said
from .instructions import (
    BARGE_IN_OPENER,
    GREETING_AFTER_HISTORY_INSTRUCTION,
    GREETING_INSTRUCTION,
    LATER,
    RESULT_INSTRUCTION,
    SPEEDS,
    STILL_WORKING,
    WAITING_FOR_OK,
    DelegationMode,
    delegation_settings,
    prism_instructions,
    prism_tools,
)
from .memory import PAST_CHARS, MemoryPlaces, Preference, ProjectMemory
from .page_audio import BrowserPlayback, MicSource, SpeechGate
from .prism_socket import DelegatingSocket, connect_with_delegation
from .progress import ProgressReports
from .recap import Recap
from .spoken import spoken
from .tasks import (Origin, PermissionChange, PermissionWaiting, PromptPending, Task, TaskBoard,
                    TaskState)
from .view import Panel, Tip

PRODUCTION_URL = "wss://prism.api.rime.ai/v1/realtime"
MAX_CONNECT_FAILURES = 5
STOPPED_ANSWER = "Stopped before it finished, as the user asked."
OFFER_INSTRUCTION = ("Offer it to the user in one short question, such as \"Want me to …?\" "
                     "Hand it to Claude Code only if they say yes.")
SUGGESTION_FRESH_S = 30.0  # A suggestion this soon after a voice result is about that result.
END_CONFIRM_S = 30.0  # How long a yes to "end the call anyway?" counts.
GOODBYE_CAP_S = 10.0  # The call closes this long after end_call at the latest.
ENDED_NOTICE = "You ended the call."
ENDED_PAGE_NOTICE = "You ended the call. Run /prism in Claude Code to talk again."
PAUSED_NOTICE = "Paused while nothing runs. Speak to resume."


@dataclass(frozen=True)
class CallSettings:
    prism_url: str = PRODUCTION_URL
    delegation: DelegationMode = DelegationMode.CLIENT
    voice: str | None = None
    delegation_timeout_s: float = 300.0  # Prism's maximum for client delegation.
    answer_by_s: float = 270.0  # A Partial answer goes out before Prism gives up.
    transcript_wait_s: float = 3.0
    # A turn the user starts this soon after a request is taken may be the rest of it. Prism
    # takes about a second to hand off, so this covers pauses of up to about 2.5 s. Every
    # delegated request reaches Claude Code this much later.
    follow_on_s: float = 1.5
    quiet_s: float = 1.0  # How long Prism must be quiet before an announcement.
    # Prism closes a conversation after 300 s of nothing but mic audio; a note before that keeps
    # it open while work runs.
    keepalive_s: float = 240.0
    # A spoken progress line after this long with nobody speaking, while a voice request runs
    # past its Partial answer. None: no progress lines.
    progress_line_every_s: float | None = 300.0
    progress_check_s: float = 1.0  # How often a keepalive note or a progress line is checked.
    # How long a permission prompt's first signal waits for its second before the prompt is
    # announced anyway. Logged gaps were at most 6 ms.
    permission_pair_s: float = 1.0
    log_dir: Path = Path("logs")
    memory: MemoryPlaces | None = None  # None: Prism remembers nothing between calls.

    def __post_init__(self) -> None:
        object.__setattr__(self, "delegation", DelegationMode(self.delegation))


class PluginLink(Protocol):
    def send(self, command: wire.Command) -> None: ...


class Delivery(Enum):
    """How a voice request's result reaches the user."""

    ANSWER = "its delegation waits for the result"
    ANNOUNCE = "the result is announced when it comes"
    SETTLED = "nothing more is owed"


class StoppedBy(Enum):
    """Who stopped Claude Code's work. That decides what tells the user (once, either way) and
    what tells Claude Code, whose abort leaves no mark in its conversation."""

    PRISM = ("Prism's stop tool: its reply tells the user; the user's words to Prism open the "
             "next voice request")
    BAND = ("the band's Stop: the stopped request's delegation answer tells the user; a note "
            "on the next prompt tells Claude Code")

    def note_for_next_prompt(self, task: Task) -> str:
        if self is StoppedBy.PRISM:
            return ""  # "Stop, never mind that" already goes with the next voice request.
        return (f"The user pressed Stop on this request before it finished: {task.label()}. "
                "Don't pick it up again unless they ask.")


class Ending(Enum):
    """The user's request, by voice, to end the call (end_call). It ends voice for the session,
    as /prism off does: the bridge exits, and the band says /prism starts it again. Claude
    Code's work goes on in the terminal."""

    ON = "the call goes on"
    CONFIRMING = "end_call came while Claude Code works: Prism asks the user first"
    GOODBYE = "Prism says goodbye; the call closes once it has played"
    ENDED = "the call is over; the bridge exits"


@dataclass(frozen=True)
class Speech:
    """The voice and speed the user chose by voice (set_voice); None keeps Prism's default.
    Kept by the Desk, so a renewed conversation or a reopened page sounds the same."""

    voice: str | None = None
    speed: float | None = None


@dataclass(eq=False)
class VoiceRequest:
    task: Task
    delivery: Delivery
    delegation_id: str | None = None
    socket: DelegatingSocket | None = None
    deadline: asyncio.TimerHandle | None = field(default=None, repr=False)


def _nobody(reason: str) -> None:
    return None


class Desk:
    """Decides what Prism and the plugin hear about Claude Code's work. One per bridge."""

    def __init__(self, settings: CallSettings, plugin: PluginLink, log: Callable[..., None],
                 clock: Callable[[], float] = time.monotonic):
        self.settings = settings
        self.plugin = plugin
        self.log = log
        self._clock = clock
        self.board = TaskBoard(clock)
        self.conversation = Conversation()
        self.announcer = Announcer(settings.quiet_s, log, clock,
                                   on_queued=lambda: self._call_wanted("a notice to say"))
        self.recap = Recap(self.conversation)
        self.progress = ProgressReports(
            self.board, self.announcer, keepalive_s=settings.keepalive_s,
            progress_line_every_s=settings.progress_line_every_s,
            work_needs_call=self.work_needs_call,
            result_announced_later=self._result_announced_later)
        self.panel = Panel(plugin, clock)
        self._requests: dict[str, VoiceRequest] = {}  # By task id.
        self._work: set[asyncio.Task[Any]] = set()
        # Claude Code's suggested next prompt, once Prism offered it; the next voice request
        # says it was offered, as "yes" alone means nothing to Claude Code.
        self._offered: str | None = None
        # When Prism last said something, and last asked the user something. Its first line
        # after a result reads the result out; a question there is most often the result's own
        # offer of the next step, which Claude Code's suggestion repeats.
        self._prism_spoke_at: float | None = None
        self._prism_asked_at: float | None = None
        self.memory = ProjectMemory(settings.memory)
        # A voice and speed the user chose by voice in an earlier call carry over.
        chosen = self.memory.preference or Preference()
        self.speech = Speech(voice=chosen.voice or settings.voice, speed=chosen.speed)
        self.ending = Ending.ON
        self._confirm_until = 0.0
        self.ended = asyncio.Event()  # Set with Ending.ENDED: the bridge exits.
        # The open call's way to resume when it is paused; set while a call runs.
        self._call_wanted: Callable[[str], None] = _nobody

    def on_call_wanted(self, listener: Callable[[str], None] | None) -> None:
        """Who to tell when something needs Prism: a typed prompt or a notice to say."""
        self._call_wanted = listener or _nobody

    def work_needs_call(self) -> bool:
        """Whether a Prism conversation must stay open: a task runs, voice requests wait, or a
        notice waits to be said."""
        return (self.board.running() is not None or bool(self.board.queued_voice())
                or self.announcer.has_pending())

    def _result_announced_later(self, task: Task) -> bool:
        request = self._requests.get(task.id)
        return request is not None and request.delivery is Delivery.ANNOUNCE

    # --- What Prism is offered -----------------------------------------------------------
    @property
    def tools(self) -> list[r.ToolDefinition]:
        return prism_tools(self.settings.delegation)

    @property
    def instructions(self) -> str:
        return prism_instructions(self.settings.delegation, self.memory_block)

    @property
    def memory_block(self) -> str:
        """What Prism remembers of earlier work, in the room the session's history leaves."""
        return self.memory.block(self.recap.history_chars)

    def recap_note(self) -> str:
        """The note a new conversation opens with. Its share of the session's history is what
        the memory block leaves of PAST_CHARS: the two together stay within it."""
        return self.recap.note(PAST_CHARS - len(self.memory_block))

    @property
    def delegation(self) -> dict | None:
        return delegation_settings(self.settings.delegation, self.settings.delegation_timeout_s)

    # --- The plugin's events --------------------------------------------------------------
    def on_plugin_event(self, event: wire.PluginEvent) -> None:
        self.log("plugin", type(event).__name__, **_fields(event))
        if isinstance(event, wire.Typed):
            self._offered = None  # The user went to the terminal.
            self.board.typed(event.text)
            self.conversation.typed(event.text)
            self.announcer.note(f'The user typed to Claude Code in the terminal: "{event.text}"')
            self._call_wanted("a typed prompt")
        elif isinstance(event, wire.TurnStarted):
            task = self.board.turn_started(event)
            if task is not None and task.state is TaskState.DROPPED:
                self.plugin.send(wire.Abort(turn=event.turn))
        elif isinstance(event, wire.TurnFromEarlierCall):
            self._owe_earlier_result(event)
        elif isinstance(event, wire.TurnStep):
            self.board.turn_step(event)
        elif isinstance(event, wire.TurnEnded):
            task = self.board.turn_ended(event)
            if task is not None:
                self._finished(task)
        elif isinstance(event, wire.Suggested):
            self._suggested(event.text)
        elif isinstance(event, wire.SessionHistory):
            self.recap.seed(event.messages)
        elif isinstance(event, wire.Permission):
            self._prompt_changed(self.board.permission_asked(event))
        elif isinstance(event, wire.SessionState):
            self._prompt_changed(self.board.session_state(event))
        elif isinstance(event, wire.Mute):
            self.panel.mute(event.muted)
        elif isinstance(event, wire.Stop):
            self.stop(StoppedBy.BAND)
        self.panel.work_from(self.board)

    def _owe_earlier_result(self, event: wire.TurnFromEarlierCall) -> None:
        """A voice request an earlier call in this session handed to Claude Code, and that call
        ended before the result came. The result is this call's to say: announced when it comes,
        or at once if it came while voice was off, like a result Prism gave up waiting for."""
        request = self._queue(event.request, Delivery.ANNOUNCE)
        self.board.turn_started(wire.TurnStarted(event.turn, request.task.id, event.request))

    def _finished(self, task: Task) -> None:
        if task.origin is Origin.TYPED:
            self.conversation.result(_typed_result(task))
            self.announcer.note(_typed_result(task))
            return
        if task.origin is Origin.VOICE:
            self.conversation.result(_voice_result(task), task.id)
        request = self._requests.get(task.id)
        if request is None:
            return
        if request.delivery is Delivery.ANSWER:
            self._answer(request, _answer_output(task))
        elif request.delivery is Delivery.ANNOUNCE:
            request.delivery = Delivery.SETTLED
            self.announcer.announce(_voice_result(task), RESULT_INSTRUCTION)

    def _suggested(self, text: str) -> None:
        """Claude Code's guess at the user's next prompt. Prism offers it right after it reads
        out a voice request's result, unless it asked something there, and only while nothing
        else has happened: no new task, no word from the user. A typed request's suggestion is
        in the terminal already."""
        last = self.board.latest()
        if last is None or last.origin is not Origin.VOICE or last.state is not TaskState.DONE:
            return
        result_at = last.ended_at or 0.0
        heard = self.conversation.heard

        def fresh() -> bool:
            return self._clock() - result_at <= SUGGESTION_FRESH_S

        if not fresh():
            return

        def still_due() -> bool:
            if self.board.latest() is not last or self.conversation.heard != heard or not fresh():
                return False
            if self._prism_asked_since(result_at):
                # Prism read the result out with a question; offering this too asks twice.
                self.log("desk", "offer.skipped", text=text)
                return False
            return True

        def offered() -> None:
            self._offered = text

        # The suggestion often comes before Prism has started reading the result out.
        self.announcer.announce(
            f'Claude Code suggests the user\'s next request could be: "{text}"', OFFER_INSTRUCTION,
            still_due=still_due, ready=lambda: self._prism_spoke_since(result_at),
            on_noted=offered)

    def prism_said(self, response_id: str, item_id: str, text: str) -> None:
        """A line Prism said, as its text; empty when its reply only called a tool."""
        self.conversation.prism_said(response_id, item_id, text)
        if not text.strip():
            return
        self._prism_spoke_at = self._clock()
        if "?" in text:
            self._prism_asked_at = self._prism_spoke_at

    def _prism_spoke_since(self, moment: float) -> bool:
        return self._prism_spoke_at is not None and self._prism_spoke_at >= moment

    def _prism_asked_since(self, moment: float) -> bool:
        return self._prism_asked_at is not None and self._prism_asked_at >= moment

    def _prompt_changed(self, change: PermissionChange | None) -> None:
        """Announces a permission prompt once the board has both its signals, and caps the
        wait for the second one."""
        if isinstance(change, PermissionWaiting):
            self._permission_waiting(change)
        pending = self.board.prompt_pending
        if pending is not None:
            asyncio.get_running_loop().call_later(
                self.settings.permission_pair_s, self._prompt_timed_out, pending)

    def _prompt_timed_out(self, pending: PromptPending) -> None:
        if self.board.prompt_pending is not pending:
            return  # Paired, or ended, in time.
        self.log("bridge", "permission.unpaired", first=type(pending).__name__)
        change = self.board.prompt_timed_out(pending)
        if change is not None:
            self._permission_waiting(change)
            self.panel.work_from(self.board)

    def _permission_waiting(self, change: PermissionWaiting) -> None:
        request = self._requests.get(change.task.id) if change.task else None
        if request is not None and request.delivery is Delivery.ANSWER:
            self._answer_early(request, f"Partial: {WAITING_FOR_OK} {change.words}. {LATER}")
            return
        self.announcer.announce(
            f"Claude Code is waiting for the user's OK in the terminal to {change.words}.",
            f"Tell the user in one short sentence that Claude Code is waiting for their OK in "
            f"the terminal to {change.words}. You can't approve it for them.",
            still_due=lambda: self.board.permission is change)

    # --- Requests in -----------------------------------------------------------------------
    def on_delegation_created(self, delegation_id: str, socket: DelegatingSocket) -> None:
        # Here, not in the task: words said after this event are never an earlier request's.
        request_number = self.conversation.cut()
        self._spawn(self._take_delegation(delegation_id, socket, request_number))

    async def _take_delegation(self, delegation_id: str, socket: DelegatingSocket,
                               request_number: int) -> None:
        said = await self.conversation.take(self.settings.transcript_wait_s)
        offered, self._offered = self._offered, None
        if not said.user_words:
            await self._send(socket, delegation_id, json.dumps({"answer": (
                "Partial: Nothing went to Claude Code: no request was heard. Ask the user what "
                "they want done.")}))
            return
        # Queued, not yet sent: a stop meanwhile drops it like any queued request.
        request = self._queue(said.user_words, Delivery.ANSWER, prompt=said.prompt(offered))
        request.delegation_id = delegation_id
        request.socket = socket
        request.deadline = asyncio.get_running_loop().call_later(
            self.settings.answer_by_s, self._deadline_passed, request)
        await self._send_with_follow_on(request, said, offered, request_number)

    async def _take_tool_request(self, request: VoiceRequest, request_number: int) -> None:
        """Tool mode's hand-off: what was said goes to Claude Code as in client mode, with
        Prism's own wording of the request, which also names the task."""
        said = await self.conversation.take(self.settings.transcript_wait_s)
        offered, self._offered = self._offered, None
        handed_over = request.task.request
        self.board.set_prompt(request.task, said.prompt(offered, handed_over))
        await self._send_with_follow_on(request, said, offered, request_number, handed_over)

    async def _send_with_follow_on(self, request: VoiceRequest, said: Said, offered: str | None,
                                   request_number: int, handed_over: str | None = None) -> None:
        """Sends a voice request to Claude Code once the user is done with it: words they say
        right after the hand-off join it."""
        more = await self.conversation.follow_on(request_number, self.settings.follow_on_s,
                                                 self.announcer.is_quiet)
        if request.task.state is TaskState.DROPPED:
            return  # Stopped while it waited; the stop settled its delegation, if any.
        if more.user_words:
            said = Said(said.lines + more.lines)
            self.board.add_to_request(request.task, more.user_words,
                                      said.prompt(offered, handed_over))
            self.log("desk", "follow_on", task=request.task.id, text=more.user_words)
        self.plugin.send(wire.Submit(task=request.task.id, text=request.task.prompt_text(),
                                     request=request.task.request))

    def on_delegation_done(self, delegation_id: str, status: str) -> None:
        if status not in ("failed", "cancelled"):
            return
        request = next((q for q in self._requests.values()
                        if q.delegation_id == delegation_id), None)
        if request is None or request.delivery is not Delivery.ANSWER:
            return
        self._cancel_deadline(request)
        if status == "failed":
            # Prism gave up waiting; it refuses a late answer, so the result is announced.
            request.delivery = Delivery.ANNOUNCE
            return
        # The delegation's call was deleted: Prism refuses any answer and nobody waits for the
        # result, so Claude Code's work on it stops.
        request.delivery = Delivery.SETTLED
        task = self.board.drop(request.task.id) or request.task
        if task.state is TaskState.RUNNING and task.turn is not None:
            self.plugin.send(wire.Abort(turn=task.turn))
        self.log("desk", "delegation.cancelled", task=task.id)

    def _queue(self, text: str, delivery: Delivery, prompt: str | None = None) -> VoiceRequest:
        task = self.board.add_voice(text, prompt)
        request = VoiceRequest(task, delivery)
        self._requests[task.id] = request
        return request

    def _deadline_passed(self, request: VoiceRequest) -> None:
        if request.delivery is not Delivery.ANSWER or request.task.state.finished:
            return
        so_far = (f" So far it has {'; '.join(request.task.steps)}."
                  if request.task.steps else "")
        self._answer_early(request, f"Partial: {STILL_WORKING}{so_far} {LATER}")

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
            return self.stop(StoppedBy.PRISM)
        if name == "call_claude_code" and self.settings.delegation is DelegationMode.TOOL:
            text = str(arguments.get("request") or "").strip()
            if not text:
                return "Nothing went to Claude Code: the request was empty. Ask the user."
            # Queued now, so a check or a stop sees it; sent once what was said is in.
            request = self._queue(text, Delivery.ANNOUNCE)
            self._spawn(self._take_tool_request(request, self.conversation.cut()))
            return json.dumps({"status": "pending", "message": (
                "Claude Code is working on it. Its result will be told to you when it is done.")})
        return f"There is no tool named {name}."

    # --- Ending the call ---------------------------------------------------------------------
    def end_call(self) -> str:
        """end_call's answer. While Claude Code works, "let's stop here" could mean the work, so
        the first end_call only has Prism ask; a second one soon after ends the call."""
        working = self.board.running() or next(iter(self.board.queued_voice()), None)
        now = self._clock()
        confirmed = self.ending is Ending.CONFIRMING and now <= self._confirm_until
        if working is not None and not confirmed:
            self.ending = Ending.CONFIRMING
            self._confirm_until = now + END_CONFIRM_S
            return (f"Not ended: Claude Code is still working on {working.label()}. Ask the user "
                    "if they want to end the call anyway; the work goes on in the terminal. If "
                    "they say yes, call end_call again.")
        self.ending = Ending.GOODBYE
        self.log("desk", "end_call", working=working and working.id)
        return 'The call ends after this reply. Say a short goodbye, such as "Okay, bye for now."'

    def remember_call(self) -> None:
        """Writes what this call leaves for the next one: on hang-up, pause, and exit. Only a
        voice or speed the user chose is kept, not the configured one."""
        chosen = (Preference(self.speech.voice, self.speech.speed)
                  if self.speech != Speech(voice=self.settings.voice) else None)
        try:
            self.memory.remember(self.board, self.conversation, self._offered, chosen)
        except OSError as error:
            self.log("desk", "memory.failed", error=repr(error))

    def call_ended(self) -> None:
        self.ending = Ending.ENDED
        self.panel.call(wire.Voice.CLOSED, ENDED_NOTICE)
        self.ended.set()

    def stop(self, by: StoppedBy) -> str:
        """Stop the running turn (voice or typed) and drop the voice requests queued behind it."""
        running = self.board.running()
        dropped = self.board.queued_voice()
        self.conversation.cut()  # The stop's words go with the next request, not a dropped one.
        for task in dropped:
            self.board.drop(task.id)
            self._settle_stopped(task, by)
        if running is not None and running.turn is not None:
            self.plugin.send(wire.Abort(turn=running.turn,
                                        note_for_next_prompt=by.note_for_next_prompt(running)))
            self._settle_stopped(running, by)
        self.log("desk", "stop", running=running and running.id, dropped=[t.id for t in dropped])
        tail = (f" Dropped {len(dropped)} waiting request{'s' if len(dropped) != 1 else ''}."
                if dropped else "")
        if running is None:
            return "Claude Code wasn't working on anything." + tail
        return f"Stopped Claude Code's work on {running.label()}." + tail

    def _settle_stopped(self, task: Task, by: StoppedBy) -> None:
        request = self._requests.get(task.id)
        if request is None:
            return
        if request.delivery is Delivery.ANSWER and by is StoppedBy.BAND:
            self._answer(request, json.dumps({"answer": STOPPED_ANSWER}))
            return
        # Prism reports an answered delegation in a reply of its own, even after its reply to
        # the stop tool said the same. Unanswered, the delegation times out, which Prism never
        # reports.
        self._cancel_deadline(request)
        request.delivery = Delivery.SETTLED

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._work.add(task)
        task.add_done_callback(self._work.discard)

    async def close(self) -> None:
        self.remember_call()
        for request in self._requests.values():
            self._cancel_deadline(request)
        for task in self._work:
            task.cancel()
        await asyncio.gather(*self._work, return_exceptions=True)
        await self.announcer.close()


def _fields(event: wire.PluginEvent) -> dict[str, Any]:
    if isinstance(event, wire.SessionHistory):
        return {"messages": len(event.messages)}  # The session's text is in its transcript.
    return {key: value for key, value in vars(event).items()} if hasattr(event, "__dict__") else {}


def _answer_output(task: Task) -> str:
    """A finished voice task as its delegation's function_call_output."""
    if task.state is TaskState.FAILED:
        return json.dumps({"status": "failed"})
    if task.state is TaskState.STOPPED:
        return json.dumps({"answer": "Stopped in the terminal before it finished."})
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


class PageLink(Protocol):
    def show(self, message: dict[str, Any]) -> None: ...

    async def read(self) -> bytes | dict[str, Any] | None:
        """The next mic chunk (bytes) or control message (dict); None once the page left."""
        ...


class Greeting(Enum):
    """Prism speaks first, once per call, once the page can play audio (its first click)."""

    UNHEARD = "the page can't play audio yet"
    DUE = "due as soon as Prism is connected"
    SENT = "sent; a renewed conversation goes on without one"


class Link(Enum):
    """The call's link to Prism. VoiceCall._prism_loop moves it, except PAUSED → CONNECTING,
    which VoiceCall._resume makes when speech, a typed prompt or a notice needs Prism.

        CONNECTING ──connected──► LIVE
        LIVE ──Prism closes it idle, work running or a notice due──► CONNECTING
        LIVE ──Prism closes it idle, nothing running, nothing to say──► PAUSED
        PAUSED ──speech, a typed prompt, a notice to say──► CONNECTING
        CONNECTING, LIVE ──key refused, or 5 failed connects──► CLOSED

    The page leaving, or the user ending the call (end_call), ends the loop from any state: an
    idle close then neither reconnects nor pauses, and nothing resumes it.
    """

    CONNECTING = "opening a Prism conversation"
    LIVE = "a Prism conversation is open"
    PAUSED = "no conversation, so no Prism slot held; the mic is watched for speech"
    CLOSED = "Prism refused or kept failing; the call is over"


_SHOWN_AS = {Link.CONNECTING: wire.Voice.CONNECTING, Link.LIVE: wire.Voice.LISTENING,
             Link.PAUSED: wire.Voice.PAUSED, Link.CLOSED: wire.Voice.CLOSED}


# Tools whose reply Prism isn't asked to go on with: their filler, the hand-off line, said all
# there is until the result. Asked to go on, Prism added "I'll let you know as soon as I have
# the answer." to every hand-off, or guessed how long the work would take.
SAID_BY_FILLER = {"call_claude_code"}


@dataclass(eq=False)
class ToolRound:
    """One reply's tool calls."""

    calls: list[asyncio.Task[None]] = field(default_factory=list)
    goes_on: bool = False  # Whether Prism goes on with the reply once the outputs are in.


class ToolRounds:
    """Answers each client tool call as it arrives; continues the reply once its round ends,
    unless the round only handed work to Claude Code."""

    def __init__(self, session: r.RealtimeSession,
                 answer: Callable[[str, dict[str, Any]], Awaitable[str]],
                 log: Callable[..., None]):
        self.session = session
        self.answer = answer
        self.log = log
        self._open: dict[str, ToolRound] = {}  # By response id.
        self._rounds: set[asyncio.Task[None]] = set()

    def on_call(self, call: r.ToolCall) -> None:
        tool_round = self._open.setdefault(call.call.response_id, ToolRound())
        tool_round.calls.append(asyncio.create_task(self._answer(call)))
        tool_round.goes_on = tool_round.goes_on or call.name not in SAID_BY_FILLER

    def on_response_ended(self, ended: r.ResponseEnded) -> None:
        tool_round = self._open.pop(ended.response.response_id, None)
        if tool_round is not None:
            closing = asyncio.create_task(self._close_round(ended, tool_round))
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

    async def _close_round(self, ended: r.ResponseEnded, tool_round: ToolRound) -> None:
        await asyncio.gather(*tool_round.calls, return_exceptions=True)
        if ended.status != "completed" or not tool_round.goes_on:
            return
        try:
            await self.session.continue_reply(ended.response)
        except (RimeError, r.RealtimeAdmissionTimeout) as error:
            self.log("prism", "continuation.refused", response=ended.response.response_id,
                     error=str(error))


class Goodbye:
    """After an accepted end_call, the goodbye Prism says: the first reply to start. It is said
    once that reply has ended and the page has played it."""

    def __init__(self) -> None:
        self.reply: str | None = None
        self._reply_ended = False
        self.said = asyncio.Event()

    def reply_started(self, response_id: str) -> None:
        if self.reply is None:
            self.reply = response_id

    def reply_ended(self, response_id: str, playing: bool) -> None:
        if response_id == self.reply:
            self._reply_ended = True
            self.playback_changed(playing)

    def playback_changed(self, playing: bool) -> None:
        if self._reply_ended and not playing:
            self.said.set()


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
        self.playback = BrowserPlayback(page, on_playing=self._playing)
        self._session: r.RealtimeSession | None = None
        self._rounds: ToolRounds | None = None
        self._greeting = Greeting.UNHEARD
        self._link = Link.CONNECTING
        self._speech = SpeechGate()  # Fed only while PAUSED.
        self._resumed = asyncio.Event()
        self._ending = False
        self._side: set[asyncio.Task[Any]] = set()
        self._goodbye: Goodbye | None = None  # Set by an accepted end_call.

    async def run(self) -> None:
        self._enter(Link.CONNECTING)
        self.desk.on_call_wanted(self._resume)
        prism = asyncio.create_task(self._prism_loop())
        reading = asyncio.create_task(self._read_page())
        try:
            await asyncio.wait({prism, reading}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            self._ending = True
            self.desk.on_call_wanted(None)
            self._resumed.set()  # A paused loop ends.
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
            if self.desk.ending is Ending.GOODBYE:
                self.desk.call_ended()
            self.desk.panel.page_left()
            self.desk.remember_call()

    async def _read_page(self) -> None:
        while True:
            message = await self.page.read()
            if message is None:
                return
            if isinstance(message, bytes):
                # Muted, Prism still hears time pass: silence keeps its turn detection going.
                chunk = bytes(len(message)) if self.desk.panel.muted else message
                if self._link is not Link.PAUSED:
                    self.mic.push(chunk)
                elif self._speech.hears_speech(chunk):
                    self._resume("speech")
                continue
            kind = message.get("type")
            if kind == "can_play":
                if self._greeting is Greeting.UNHEARD:
                    self._greeting = Greeting.DUE
                self._greet_if_due()
            elif kind == "played":
                self.playback.receipt(str(message.get("output")), message.get("played_ms"))
            else:
                self.log("page", "unknown", kind=kind)

    def _greet_if_due(self) -> None:
        if self._greeting is not Greeting.DUE or self._session is None or self._ending:
            return
        self._greeting = Greeting.SENT
        self._spawn(self._greet(self._session))

    async def _greet(self, session: r.RealtimeSession) -> None:
        try:
            await session.request_reply(instruction=(
                GREETING_AFTER_HISTORY_INSTRUCTION if self.desk.recap.has_history
                else GREETING_INSTRUCTION))
        except (RimeError, r.RealtimeAdmissionTimeout) as error:
            self.log("prism", "greeting.failed", error=repr(error))

    async def _prism_loop(self) -> None:
        failures = 0
        while True:
            if self._link is Link.PAUSED:
                await self._resumed.wait()
                if self._ending:
                    return
            try:
                async with connect_with_delegation(
                    self.rime,
                    delegation=self.desk.delegation,
                    barge_in_opener=BARGE_IN_OPENER,
                    on_delegation=self._on_delegation,
                    endpoint=self.settings.prism_url,
                    voice=self.desk.speech.voice,
                    speed=self.desk.speech.speed,
                    instructions=self.desk.instructions,
                    tools=self.desk.tools,
                ) as session:
                    if self._ending:
                        return
                    failures = 0
                    self._session = session
                    self._rounds = ToolRounds(session, self._answer_tool, self.log)
                    self.log("prism", "connected", session=session.info.session_id,
                             voice=session.info.voice, speed=session.info.speed)
                    if memory := self.desk.memory_block:
                        self.log("prism", "memory.told", chars=len(memory), text=memory)
                    self._enter(Link.LIVE)
                    # The recap goes first: before any announcement, the greeting, or the
                    # words that resumed the call.
                    await self._replay_recap(session)
                    self.desk.announcer.attach(session)
                    self._greet_if_due()
                    self._spawn(self._check_progress(session))
                    await r.run_conversation(session, source=self.mic, playback=self.playback,
                                             on_event=self._on_event)
                    return
            except r.RealtimeIdleTimeout as idle:
                self.log("prism", "closed", reason="idle", idle_timeout_s=idle.idle_timeout_s)
                if self._closing():
                    return
                if self.desk.work_needs_call():
                    self._enter(Link.CONNECTING)
                else:
                    self._pause()
            except RimeAuthenticationError as error:
                self.log("prism", "auth.refused", error=str(error))
                self._enter(Link.CLOSED, "Prism refused the Rime API key.")
                return
            except (RimeError, OSError) as error:
                failures += 1
                self.log("prism", "connection.failed", attempt=failures, error=repr(error))
                if failures >= MAX_CONNECT_FAILURES:
                    self._enter(Link.CLOSED, f"Prism connection failed: {error}")
                    return
                self._enter(Link.CONNECTING)
                await asyncio.sleep(min(2.0**failures, 15.0))
            finally:
                self.desk.announcer.detach()
                self._session = None

    # --- The call's own tools: end_call and set_voice ------------------------------------------
    async def _answer_tool(self, name: str, arguments: dict[str, Any]) -> str:
        """The call's own tools are answered here; the rest, about Claude Code, by the Desk."""
        if name == "end_call":
            output = self.desk.end_call()
            if self.desk.ending is Ending.GOODBYE and self._goodbye is None:
                self._goodbye = Goodbye()
                self._spawn(self._close_after_goodbye(self._goodbye))
            return output
        if name == "set_voice":
            return await self._set_voice(arguments)
        return await self.desk.on_tool_call(name, arguments)

    async def _close_after_goodbye(self, goodbye: Goodbye) -> None:
        """Ends the call once the goodbye has played: the reply after end_call's round, then the
        page's playback of it. Capped, so a goodbye that never comes still ends the call."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(GOODBYE_CAP_S):
                await goodbye.said.wait()
        self.log("prism", "call.ending", goodbye=goodbye.reply)
        self.page.show({"type": "status", "state": "ended", "detail": ENDED_PAGE_NOTICE})
        self._ending = True
        self.mic.close()  # Lets run_conversation close Prism; run() then ends the call.

    def _playing(self, playing: bool) -> None:
        self.desk.panel.playing(playing)
        if self._goodbye is not None:
            self._goodbye.playback_changed(self.playback.playing)

    async def _set_voice(self, arguments: dict[str, Any]) -> str:
        voice = str(arguments.get("voice") or "").strip().lower() or None
        speed = arguments.get("speed")
        if isinstance(speed, (int, float)) and not isinstance(speed, bool):
            speed = round(min(max(float(speed), SPEEDS[0]), SPEEDS[1]), 2)
        else:
            speed = None
        session = self._session
        if voice is None and speed is None:
            return "Nothing changed: no voice or speed was given."
        if session is None:
            return "Nothing changed: Prism is reconnecting."
        now = session.info
        if voice in (None, now.voice) and speed in (None, now.speed):
            # Asked for "a different voice", Prism picks from a few favourites; with one of them
            # carried over from an earlier call, it may pick the voice it already speaks in.
            return (f"Nothing changed: you already speak as {now.voice} at speed {now.speed}. "
                    "For a different voice, call set_voice again with another one from its list.")
        try:
            info = await session.update(voice=voice, speed=speed)
        except r.RimeRealtimeError as error:
            if error.fault.code == "invalid_voice":
                return (f"Nothing changed: there is no voice named {voice}. Offer the user a "
                        "few from set_voice's list.")
            return f"Nothing changed: Prism refused it ({error.fault.code})."
        self.desk.speech = Speech(voice=info.voice, speed=info.speed)
        if voice is not None:
            self.desk.panel.tip_acted_on(Tip.VOICE)
        if speed is not None:
            self.desk.panel.tip_acted_on(Tip.SPEED)
        self.log("prism", "voice.changed", voice=info.voice, speed=info.speed)
        return (f"Done: from now on you speak as {info.voice} at speed {info.speed}. Say one "
                "short line in the new voice.")

    def _pause(self) -> None:
        """LIVE → PAUSED: no conversation until _resume. Mic audio is watched, not sent."""
        self.mic.clear()
        self._speech = SpeechGate()
        self._resumed.clear()
        self.log("call", "paused")
        self._enter(Link.PAUSED, PAUSED_NOTICE)
        self.desk.remember_call()

    def _resume(self, reason: str) -> None:
        """PAUSED → CONNECTING. The second of audio before it goes to Prism first, so the words
        that resumed the call reach it whole."""
        if self._link is not Link.PAUSED or self._closing():
            return
        for chunk in self._speech.take_preroll():
            self.mic.push(chunk)
        self.log("call", "resumed", reason=reason)
        self._enter(Link.CONNECTING)
        self._resumed.set()

    def _closing(self) -> bool:
        """The page left, or the user ended the call (end_call): no new conversation."""
        return self._ending or self.desk.ending in (Ending.GOODBYE, Ending.ENDED)

    def _enter(self, link: Link, notice: str = "") -> None:
        """The call's link, on the page and in Claude Code's band."""
        self._link = link
        voice = _SHOWN_AS[link]
        self.page.show({"type": "status", "state": voice.value, "detail": notice})
        self.desk.panel.call(voice, notice)

    async def _replay_recap(self, session: r.RealtimeSession) -> None:
        note = self.desk.recap_note()
        if not note:
            return
        try:
            await session.create_item(r.HistoryMessage(role="system", text=note))
            self.log("prism", "recap.replayed", note=note)
        except (RimeError, r.RealtimeAdmissionTimeout) as error:
            self.log("prism", "recap.failed", error=repr(error))

    async def _check_progress(self, session: r.RealtimeSession) -> None:
        """Keepalive notes and progress lines, for as long as this conversation is open."""
        while self._session is session:
            self.desk.progress.check()
            self.desk.panel.tick()
            await asyncio.sleep(self.settings.progress_check_s)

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
        if isinstance(p, r.SpeechStarted):
            announcer.user_started(p.item_id)
            conversation.user_started(p.item_id)
        elif isinstance(p, r.TranscriptFinal):
            announcer.user_finished(p.item_id)
            conversation.user_transcribed(p.item_id, p.text)
            self.log("prism", "user.transcript", item=p.item_id, text=p.text)
        elif isinstance(p, r.TranscriptFailed):
            announcer.user_finished(p.item_id)
            conversation.user_transcribed(p.item_id, None)
        elif isinstance(p, r.TextDone):
            self.desk.prism_said(p.output.response.response_id, p.output.item_id, p.text)
            self.log("prism", "assistant.text", text=p.text)
        elif isinstance(p, r.ItemTruncated):
            conversation.prism_cut(p.item_id, p.kept_text)
            self.log("prism", "assistant.cut", item=p.item_id, kept=p.kept_text)
        elif isinstance(p, r.ResponseStarted):
            announcer.reply_started(p.response.response_id)
            conversation.prism_started(p.response.response_id)
            if self._goodbye is not None:
                self._goodbye.reply_started(p.response.response_id)
            self.log("prism", "response.started", response=p.response.response_id, cause=p.cause)
        elif isinstance(p, r.ResponseEnded):
            announcer.reply_ended(p.response.response_id)
            self.log("prism", "response.ended", response=p.response.response_id, status=p.status)
            if self._rounds is not None:
                self._rounds.on_response_ended(p)
            if self._goodbye is not None:
                self._goodbye.reply_ended(p.response.response_id, self.playback.playing)
        elif isinstance(p, r.ToolCall):
            self.log("prism", "tool.call", name=p.name, arguments=p.arguments)
            if self._rounds is not None:
                self._rounds.on_call(p)
        elif isinstance(p, r.FaultEvent):
            self.log("prism", "error", code=p.error.code, message=p.error.message)

    def _spawn(self, work: Awaitable[Any]) -> None:
        task = asyncio.ensure_future(work)
        self._side.add(task)
        task.add_done_callback(self._side.discard)
