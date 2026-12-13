"""What Prism should know when a conversation opens: the session before the call, and the
call's last few exchanges.

Prism keeps nothing once it closes a conversation, and the call opens a new one after every
idle close. Without this, "what did you just do?" on the new one gets "I don't have a record of
that". Nor does Prism know what the user did in the terminal before /prism. So the Desk keeps:

- the session's history from before the call (the plugin sends it once, at the start): the last
  prompts and Claude Code's replies, prose only, capped at HISTORY_CHARS;
- the call's last RECAP_ENTRIES lines, read from the call's Conversation: what the user said
  or typed, what Prism said, Claude Code's results.

Every new conversation starts with them as one system note, before the greeting. One note, not
the items one by one: it is one acknowledgment before the mic audio goes out, it says these
lines are from before, so Prism doesn't answer an old question again, and Prism can't mistake a
replayed line for something it has just said.
"""

from __future__ import annotations

from collections.abc import Iterable

from .conversation import Conversation, Line, Speaker
from .spoken import clipped, prose
from .wire import PastMessage

RECAP_ENTRIES = 10
ENTRY_CHARS = 300
HISTORY_CHARS = 6000  # About 1.5k tokens.
HISTORY_ENTRY_CHARS = 600


class Recap:
    def __init__(self, conversation: Conversation) -> None:
        self._conversation = conversation
        self._before_call: list[str] = []

    # --- The session before the call ------------------------------------------------------
    def seed(self, messages: Iterable[PastMessage]) -> None:
        """The session's messages before the call, oldest first. Keeps the newest that fit in
        HISTORY_CHARS, each cut to HISTORY_ENTRY_CHARS, with code and wrappers taken out."""
        lines = []
        for message in messages:
            text = prose(message.text, HISTORY_ENTRY_CHARS * 2)
            if text:
                who = "The user typed" if message.role == "user" else "Claude Code answered"
                lines.append(f'{who}: "{clipped(text, HISTORY_ENTRY_CHARS)}"')
        self._before_call = _newest_within(lines, HISTORY_CHARS)

    @property
    def has_history(self) -> bool:
        return bool(self._before_call)

    @property
    def history_chars(self) -> int:
        """How much of the budget the session's history would take, all of it kept."""
        return sum(len(line) for line in self._before_call)

    def note(self, history_room: int = HISTORY_CHARS) -> str:
        """The system note that opens a new conversation; "" when there is nothing to recall.
        Of the session's history, the newest lines that fit in history_room go."""
        parts = []
        before_call = _newest_within(self._before_call, history_room)
        if before_call:
            parts.append("Before this call, the user worked with Claude Code in the terminal. "
                         "The latest of it, oldest first:\n" + _bullets(before_call))
        call = [_entry(line) for line in self._conversation.recent(RECAP_ENTRIES)]
        if call:
            parts.append("The connection was renewed. Earlier in this call, oldest first:\n"
                         + _bullets(call))
        if not parts:
            return ""
        parts.append("Use this to answer questions about it. Don't repeat it unless asked.")
        return "\n".join(parts)


def _newest_within(lines: list[str], room: int) -> list[str]:
    """The newest lines, oldest first, whose characters add up to no more than room."""
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        if size + len(line) > room:
            break
        kept.insert(0, line)
        size += len(line)
    return kept


def _entry(line: Line) -> str:
    text = clipped(line.text or "", ENTRY_CHARS)
    if line.speaker is Speaker.USER:
        return f'The user said: "{text}"'
    if line.speaker is Speaker.ASSISTANT:
        return f'You said: "{text}"'
    if line.speaker is Speaker.TYPED:
        return f'The user typed to Claude Code: "{text}"'
    return text


def _bullets(lines: Iterable[str]) -> str:
    return "\n".join(f"- {line}" for line in lines)

