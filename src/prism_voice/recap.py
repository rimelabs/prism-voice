"""What Prism should know when a conversation opens: the session before the call, and the
call's last few exchanges.

Prism keeps nothing once it closes a conversation, and the call opens a new one after every
idle close. Without this, "what did you just do?" on the new one gets "I don't have a record of
that". Nor does Prism know what the user did in the terminal before /prism. So the Desk keeps:

- the session's history from before the call (the plugin sends it once, at the start): the last
  prompts and Claude Code's replies, prose only, capped at HISTORY_CHARS;
- the call's last RECAP_ENTRIES lines: what the user said or typed, what Prism said, Claude
  Code's results.

Every new conversation starts with them as one system note, before the greeting. One note, not
the items one by one: it is one acknowledgment before the mic audio goes out, it says these
lines are from before, so Prism doesn't answer an old question again, and Prism can't mistake a
replayed line for something it has just said.
"""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Iterable

from .spoken import spoken
from .wire import PastMessage

RECAP_ENTRIES = 10
ENTRY_CHARS = 300
HISTORY_CHARS = 6000  # About 1.5k tokens.
HISTORY_ENTRY_CHARS = 600

# Claude Code's own wrappers in a transcript: slash commands, their output, reminders.
_TAGGED = re.compile(r"<([a-z][a-z-]*)>.*?</\1>", re.DOTALL)
_CODE = re.compile(r"```.*?(?:```|$)", re.DOTALL)


class Recap:
    def __init__(self, size: int = RECAP_ENTRIES) -> None:
        self._entries: deque[str] = deque(maxlen=size)
        self._before_call: list[str] = []

    # --- The session before the call ------------------------------------------------------
    def seed(self, messages: Iterable[PastMessage]) -> None:
        """The session's messages before the call, oldest first. Keeps the newest that fit in
        HISTORY_CHARS, each cut to HISTORY_ENTRY_CHARS, with code and wrappers taken out."""
        lines = []
        for message in messages:
            text = _prose(message.text)
            if text:
                who = "The user typed" if message.role == "user" else "Claude Code answered"
                lines.append(f'{who}: "{_short(text, HISTORY_ENTRY_CHARS)}"')
        kept: list[str] = []
        size = 0
        for line in reversed(lines):
            if size + len(line) > HISTORY_CHARS:
                break
            kept.insert(0, line)
            size += len(line)
        self._before_call = kept

    @property
    def has_history(self) -> bool:
        return bool(self._before_call)

    # --- The call --------------------------------------------------------------------------
    def user_said(self, text: str) -> None:
        self._add(f'The user said: "{_short(text)}"')

    def user_typed(self, text: str) -> None:
        self._add(f'The user typed to Claude Code: "{_short(text)}"')

    def prism_said(self, text: str) -> None:
        self._add(f'You said: "{_short(text)}"')

    def result(self, text: str) -> None:
        self._add(_short(text))

    def note(self) -> str:
        """The system note that opens a new conversation; "" when there is nothing to recall."""
        parts = []
        if self._before_call:
            parts.append("Before this call, the user worked with Claude Code in the terminal. "
                         "The latest of it, oldest first:\n" + _bullets(self._before_call))
        if self._entries:
            parts.append("The connection was renewed. Earlier in this call, oldest first:\n"
                         + _bullets(self._entries))
        if not parts:
            return ""
        parts.append("Use this to answer questions about it. Don't repeat it unless asked.")
        return "\n".join(parts)

    def _add(self, entry: str) -> None:
        if entry.strip():
            self._entries.append(entry)


def _bullets(lines: Iterable[str]) -> str:
    return "\n".join(f"- {line}" for line in lines)


def _prose(text: str) -> str:
    """A message's prose: no code blocks, no Claude Code wrappers, no markdown."""
    text = _CODE.sub(" ", _TAGGED.sub(" ", text))
    return spoken(text, HISTORY_ENTRY_CHARS * 2)


def _short(text: str, limit: int = ENTRY_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"
