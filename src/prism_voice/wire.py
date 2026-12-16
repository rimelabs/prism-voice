"""The JSON lines between the plugin and the bridge.

The plugin (hooks/register.tsx, inside Claude Code) writes one event per line to the bridge's
stdin; the bridge writes one command per line to its stdout. The protocol names turns and
prompts, not Claude Code internals, so another coding agent could speak it.

Anything unreadable is refused with WireError: a reader that skipped it would go quiet the day
a field is renamed.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any

TURN_END_REASONS = ("answer", "aborted", "refusal", "error")
SESSION_STATUSES = ("busy", "waiting", "idle")
PAST_ROLES = ("user", "assistant")


class WireError(ValueError):
    pass


# --- Plugin → bridge: what happened in the coding agent's session ---------------------------


@dataclass(frozen=True)
class Typed:
    """The user typed a prompt in the terminal."""

    text: str


@dataclass(frozen=True)
class TurnStarted:
    """A main-loop turn began. `task` names the voice task whose prompt it runs, else None."""

    turn: str
    task: str | None
    text: str


@dataclass(frozen=True)
class ToolUse:
    name: str
    target: str


@dataclass(frozen=True)
class TurnFromEarlierCall:
    """A turn that runs a voice request an earlier call in this session handed to Claude Code,
    and that call ended first (a goodbye by voice, or /prism off). Sent as the bridge starts,
    ahead of the turn's turn.ended if it ended meanwhile: the user is still owed its result."""

    turn: str
    request: str  # The user's words, as that call's submit named the request.


@dataclass(frozen=True)
class TurnStep:
    """One model response inside a turn: its visible text and the tools it called."""

    turn: str
    text: str
    tools: tuple[ToolUse, ...]


@dataclass(frozen=True)
class TurnEnded:
    turn: str
    answer: str
    reason: str  # One of TURN_END_REASONS.


@dataclass(frozen=True)
class Suggested:
    """Claude Code's guess at the user's next prompt, made after a turn (the dim suggestion in
    its prompt box)."""

    text: str


@dataclass(frozen=True)
class PastMessage:
    role: str  # One of PAST_ROLES.
    text: str


@dataclass(frozen=True)
class SessionHistory:
    """The session's messages from before voice started, oldest first: their text only, without
    tool calls or tool output. Sent once, right after the bridge starts."""

    messages: tuple[PastMessage, ...]


@dataclass(frozen=True)
class Permission:
    """A tool call that will ask the person, as no hook decided it."""

    tool: str
    target: str


@dataclass(frozen=True)
class SessionState:
    status: str  # One of SESSION_STATUSES.
    waiting_for: str | None


@dataclass(frozen=True)
class OpenWindow:
    """The user ran /prism again: show the voice window."""


@dataclass(frozen=True)
class Mute:
    """The band's Mute or Unmute button."""

    muted: bool


@dataclass(frozen=True)
class Stop:
    """The band's Stop button: stop what Claude Code is doing."""


PluginEvent = (Typed | TurnStarted | TurnFromEarlierCall | TurnStep | TurnEnded | Suggested
               | SessionHistory | Permission | SessionState | OpenWindow | Mute | Stop)


def _past_messages(event: dict[str, Any]) -> tuple[PastMessage, ...]:
    messages = event.get("messages")
    if not isinstance(messages, list):
        raise WireError("history: messages must be a list")
    past = []
    for message in messages:
        if not isinstance(message, dict):
            raise WireError("history: each message must be an object")
        past.append(PastMessage(_one_of(message, "role", PAST_ROLES), _text(message, "text")))
    return tuple(past)


def _text(event: dict[str, Any], key: str) -> str:
    value = event.get(key)
    if not isinstance(value, str):
        raise WireError(f"{event.get('type')}: {key} must be a string")
    return value


def _optional_text(event: dict[str, Any], key: str) -> str | None:
    value = event.get(key)
    if value is not None and not isinstance(value, str):
        raise WireError(f"{event.get('type')}: {key} must be a string or null")
    return value


def _one_of(event: dict[str, Any], key: str, allowed: tuple[str, ...]) -> str:
    value = _text(event, key)
    if value not in allowed:
        raise WireError(f"{event.get('type')}: {key} {value!r} is not one of {allowed}")
    return value


def _flag(event: dict[str, Any], key: str) -> bool:
    value = event.get(key)
    if not isinstance(value, bool):
        raise WireError(f"{event.get('type')}: {key} must be true or false")
    return value


def _tools(event: dict[str, Any]) -> tuple[ToolUse, ...]:
    tools = event.get("tools")
    if not isinstance(tools, list):
        raise WireError("turn.step: tools must be a list")
    uses = []
    for tool in tools:
        if not isinstance(tool, dict):
            raise WireError("turn.step: each tool must be an object")
        uses.append(ToolUse(_text(tool, "name"), _text(tool, "target")))
    return tuple(uses)


def parse_event(line: str) -> PluginEvent:
    try:
        event = json.loads(line)
    except json.JSONDecodeError as error:
        raise WireError(f"not JSON: {error}") from None
    if not isinstance(event, dict):
        raise WireError("an event must be a JSON object")
    kind = event.get("type")
    if kind == "typed":
        return Typed(_text(event, "text"))
    if kind == "turn.started":
        return TurnStarted(_text(event, "turn"), _optional_text(event, "task"), _text(event, "text"))
    if kind == "turn.from_earlier_call":
        return TurnFromEarlierCall(_text(event, "turn"), _text(event, "request"))
    if kind == "turn.step":
        return TurnStep(_text(event, "turn"), _text(event, "text"), _tools(event))
    if kind == "turn.ended":
        return TurnEnded(_text(event, "turn"), _text(event, "answer"),
                         _one_of(event, "reason", TURN_END_REASONS))
    if kind == "suggested":
        return Suggested(_text(event, "text"))
    if kind == "history":
        return SessionHistory(_past_messages(event))
    if kind == "permission":
        return Permission(_text(event, "tool"), _text(event, "target"))
    if kind == "state":
        return SessionState(_one_of(event, "status", SESSION_STATUSES),
                            _optional_text(event, "waiting_for"))
    if kind == "open":
        return OpenWindow()
    if kind == "mute":
        return Mute(_flag(event, "muted"))
    if kind == "stop":
        return Stop()
    raise WireError(f"unknown event type {kind!r}")


# --- Bridge → plugin: what the bridge asks of the session -----------------------------------


class Voice(StrEnum):
    """The call, as the band shows it."""

    WAITING_FOR_PAGE = "waiting for page"  # Served; the voice page is not open.
    CONNECTING = "connecting"  # The page is open; Prism is connecting or reconnecting.
    LISTENING = "listening"
    SPEAKING = "speaking"  # The page is playing Prism's reply.
    PAUSED = "paused"  # Prism closed the idle call and nothing runs; speech or work resumes it.
    MOVED = "moved"  # /prism in another session took the voice; /prism here takes it back.
    CLOSED = "closed"  # Prism refused or failed, or the bridge can't run; `notice` says why.


class Work(StrEnum):
    """Claude Code, as the band shows it."""

    IDLE = "idle"
    WORKING = "working"
    CONFIRM = "confirm"  # A permission prompt waits in the terminal.


class Reach(StrEnum):
    """How the user gets to the voice page."""

    WINDOW = "window"  # The bridge opened it as an app window on this computer.
    LINK = "link"  # This computer, but no browser window was opened: the user opens the link.
    REMOTE = "remote"  # Claude Code runs on another machine: the link, through a forwarded port.


@dataclass(frozen=True)
class View:
    """What Claude Code's band shows: the whole state, sent again whenever it changes."""

    voice: Voice
    muted: bool
    work: Work
    task: str  # The running request, short; "" when none.
    page: str  # The voice page's URL; "" before it is served.
    reach: Reach
    notice: str  # A problem to show; "" when none.
    tip: str  # Something the user can say, shown after "Tip: "; "" when none.


@dataclass(frozen=True)
class Submit:
    """Submit text as the user's own prompt, for voice task `task`. `request` is the user's
    words, which name the task: the plugin keeps them for the next bridge if this one's call
    ends before the turn does."""

    task: str
    text: str
    request: str


@dataclass(frozen=True)
class Abort:
    """Stop the running main-loop turn `turn`. Claude Code's abort leaves no mark in its
    conversation, and a prompt stopped before its first reply is read with the next one; so a
    note_for_next_prompt other than "" goes with the next prompt, once, to say what stopped."""

    turn: str
    note_for_next_prompt: str = ""


Command = View | Submit | Abort

_COMMAND_TYPES = {View: "view", Submit: "submit", Abort: "abort"}


def encode(command: Command) -> str:
    """One line of JSON; newlines inside strings are escaped by json.dumps."""
    return json.dumps({"type": _COMMAND_TYPES[type(command)], **asdict(command)},
                      ensure_ascii=False, separators=(",", ":"))
