"""The JSON lines between the plugin and the bridge.

The plugin (hooks/register.ts, inside Claude Code) writes one event per line to the bridge's
stdin; the bridge writes one command per line to its stdout. The protocol names turns and
prompts, not Claude Code internals, so another coding agent could speak it.

Anything unreadable is refused with WireError: a reader that skipped it would go quiet the day
a field is renamed.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from typing import Any

TURN_END_REASONS = ("answer", "aborted", "refusal", "error")
SESSION_STATUSES = ("busy", "waiting", "idle")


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


PluginEvent = Typed | TurnStarted | TurnStep | TurnEnded | Permission | SessionState | OpenWindow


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
    if kind == "turn.step":
        return TurnStep(_text(event, "turn"), _text(event, "text"), _tools(event))
    if kind == "turn.ended":
        return TurnEnded(_text(event, "turn"), _text(event, "answer"),
                         _one_of(event, "reason", TURN_END_REASONS))
    if kind == "permission":
        return Permission(_text(event, "tool"), _text(event, "target"))
    if kind == "state":
        return SessionState(_one_of(event, "status", SESSION_STATUSES),
                            _optional_text(event, "waiting_for"))
    if kind == "open":
        return OpenWindow()
    raise WireError(f"unknown event type {kind!r}")


# --- Bridge → plugin: what the bridge asks of the session -----------------------------------


@dataclass(frozen=True)
class Ready:
    """The bridge serves the voice window at url."""

    url: str


@dataclass(frozen=True)
class Submit:
    """Submit text as the user's own prompt, for voice task `task`."""

    task: str
    text: str


@dataclass(frozen=True)
class Abort:
    """Stop the running main-loop turn `turn`."""

    turn: str


@dataclass(frozen=True)
class Status:
    """A short line for Claude Code's status line."""

    text: str


Command = Ready | Submit | Abort | Status

_COMMAND_TYPES = {Ready: "ready", Submit: "submit", Abort: "abort", Status: "status"}


def encode(command: Command) -> str:
    """One line of JSON; newlines inside strings are escaped by json.dumps."""
    return json.dumps({"type": _COMMAND_TYPES[type(command)], **asdict(command)},
                      ensure_ascii=False, separators=(",", ":"))
