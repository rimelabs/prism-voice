"""The call's last few exchanges, kept across Prism conversations.

Prism keeps nothing once it closes a conversation, and the call opens a new one after every
idle close. Without this, "what did you just do?" on the new one gets "I don't have a record of
that". The Desk keeps the last RECAP_ENTRIES lines (what the user said or typed, what Prism said,
Claude Code's results) and every new conversation starts with them as one system note.

One note, not the items one by one: it is one acknowledgment before the mic audio goes out, it
says these lines are from before, so Prism doesn't answer an old question again, and Prism
can't mistake a replayed line for something it has just said.
"""

from __future__ import annotations

from collections import deque

RECAP_ENTRIES = 10
ENTRY_CHARS = 300


class Recap:
    def __init__(self, size: int = RECAP_ENTRIES) -> None:
        self._entries: deque[str] = deque(maxlen=size)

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
        if not self._entries:
            return ""
        lines = "\n".join(f"- {entry}" for entry in self._entries)
        return ("The connection was renewed. Earlier in this call, oldest first:\n"
                f"{lines}\n"
                "Use this to answer questions about it. Don't repeat it unless asked.")

    def _add(self, entry: str) -> None:
        if entry.strip():
            self._entries.append(entry)


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= ENTRY_CHARS else text[:ENTRY_CHARS - 1].rstrip() + "…"
