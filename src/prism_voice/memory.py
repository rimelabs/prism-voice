"""What Prism remembers of this project from before /prism: earlier voice calls, earlier Claude
Code sessions, and Claude Code's own memory notes. The one owner of the plugin's memory file.

Prism keeps nothing between calls. Asked "what did we do last time?" in a new session, it could
only hand the question to Claude Code, which reads git history but not what was said. So:

- When a call ends (hang-up, pause, the bridge exiting), the bridge writes a few lines about it,
  built from the call's own task board and conversation, with no model call: what the user
  asked Claude Code by voice and the line Prism said about each result, what was left
  unfinished, Claude Code's suggested next step if Prism offered it and it wasn't taken, and the
  voice and speed the user chose. The file is per project, in the plugin's data folder, mode
  600, and keeps the last KEPT_CALLS calls.
- At /prism, it reads the last few earlier sessions' transcripts in this project (user prompts
  and Claude Code's final replies, prose only) and Claude Code's memory index, if there is one.

All of it goes into Prism's instructions as one block, newest first, cut at whole lines. The
block and the session's own history (the Recap's note) share PAST_CHARS: the block gets at
least half, and all of what the history doesn't use.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from .conversation import VOICE_HEADER, Conversation
from .spoken import clipped, prose
from .tasks import Origin, TaskBoard, TaskState

PAST_CHARS = 6000  # About 1.5k tokens: the memory block and the session's history together.
KEPT_CALLS = 5
EARLIER_SESSIONS = 3
SESSION_EXCHANGES = 4  # The newest prompts of an earlier session, each with its final reply.
SESSIONS_LOOKED_AT = 10  # Sessions read at most to find EARLIER_SESSIONS with prose in them.
REQUEST_CHARS = 160
REPLY_CHARS = 240
INDEX_LINE_CHARS = 200
INDEX_BYTES = 25_000  # As much of MEMORY.md as Claude Code itself loads.
# A transcript's end holds its newest exchanges. Lines longer than LONG_LINE are tool output or
# request records, never a prompt worth keeping, so they are skipped unparsed.
TAIL_BYTES = 4 << 20
LONG_LINE = 200_000

HEADER = ("Memory of earlier work in this project, newest first. It is the gist, not the whole "
          "story:")
CALLS_HEADER = "Earlier voice calls:"
SESSIONS_HEADER = "Earlier Claude Code sessions:"
INDEX_HEADER = "Claude Code's own notes about this project:"

_SESSION_FILE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.jsonl")
_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_UNSAFE = re.compile(r"[^A-Za-z0-9]")
_UNFINISHED = {TaskState.QUEUED.value: "it was still waiting to start when the call ended",
               TaskState.RUNNING.value: "it was still running when the call ended",
               TaskState.STOPPED.value: "it was stopped before it finished",
               TaskState.FAILED.value: "Claude Code could not finish it"}
# Claude Code's own lines in the user's place: not prompts.
_NOT_PROMPTS = ("[Request interrupted", "This session is being continued from a previous")


@dataclass(frozen=True)
class MemoryPlaces:
    """Where memory is read and written. None of it (CallSettings.memory None): memory off."""

    store: Path  # The plugin's data folder; the call memory goes in store/memory/.
    project: str  # The session's project root: whose memory this is.
    transcript: Path | None = None  # This session's transcript; its folder holds the others.
    claude_memory: Path | None = None  # Claude Code's MEMORY.md for this project.


@dataclass(frozen=True)
class Preference:
    """The voice and speed the user chose by voice; None keeps the default."""

    voice: str | None = None
    speed: float | None = None


@dataclass(frozen=True)
class Request:
    """A request the user made by voice, and how it went."""

    asked: str
    state: str  # A TaskState value.
    outcome: str = ""  # What Prism said about the result; "" when it said nothing.


@dataclass(frozen=True)
class CallRecord:
    """One call, as the memory file keeps it."""

    started: str  # ISO time the bridge started, to the millisecond: the call's key.
    ended: str
    requests: tuple[Request, ...] = ()
    offered: str = ""  # Claude Code's suggested next step, offered and not taken.
    voice: str | None = None
    speed: float | None = None

    @classmethod
    def of_call(cls, started: datetime, ended: datetime, board: TaskBoard,
                conversation: Conversation, offered: str | None,
                chosen: Preference | None) -> CallRecord | None:
        """The call's record, or None if nothing in it is worth remembering."""
        requests = tuple(
            Request(clipped(task.request, REQUEST_CHARS), task.state.value,
                    clipped(conversation.said_after_result(task.id) or "", REPLY_CHARS))
            for task in board.tasks() if task.origin is Origin.VOICE
            and task.state is not TaskState.DROPPED)
        chosen = chosen or Preference()
        if not requests and not offered and chosen == Preference():
            return None
        return cls(_key(started), ended.isoformat(timespec="seconds"),
                   requests, clipped(offered or "", REQUEST_CHARS), chosen.voice, chosen.speed)

    @classmethod
    def from_json(cls, data: dict) -> CallRecord:
        requests = tuple(Request(**request) for request in data.get("requests", ()))
        return cls(**{**data, "requests": requests})

    def lines(self, now: datetime) -> list[str]:
        when = f"{_when(self.ended, now)}, by voice"
        lines = []
        for request in reversed(self.requests):
            if request.state == TaskState.DONE.value:
                said = f'; you told them: "{request.outcome}"' if request.outcome else ""
                lines.append(f'{when}: the user asked Claude Code: "{request.asked}"{said}')
            else:
                how = _UNFINISHED.get(request.state, "it didn't finish")
                lines.append(f'{when}: left unfinished: "{request.asked}"; {how}.')
        if self.offered:
            lines.append(f'{when}: you offered Claude Code\'s suggested next step, '
                         f'"{self.offered}"; it wasn\'t taken up.')
        return lines


@dataclass(frozen=True)
class Exchange:
    """A prompt in an earlier session, with Claude Code's final reply to it."""

    prompt: str
    reply: str = ""


class EarlierSession(NamedTuple):
    last_written: datetime
    exchanges: list[Exchange]  # Newest first.


class Section(NamedTuple):
    header: str
    lines: list[str]  # Newest first.
    share: float  # Of the block's room, what the section gets first.


def _local_now() -> datetime:
    return datetime.now().astimezone()


class ProjectMemory:
    """Read once when the bridge starts; written whenever the call ends. With places None
    (memory off), it reads nothing, tells nothing and writes nothing."""

    def __init__(self, places: MemoryPlaces | None,
                 clock: Callable[[], datetime] = _local_now) -> None:
        self.places = places
        self.clock = clock
        self.started = clock()
        # What was there when the bridge started, or last took the voice back. This call's own
        # record is written to the file but never told to Prism: the recap already tells a
        # renewed conversation about it.
        self._calls: list[CallRecord] = []
        self._sessions: list[EarlierSession] = []
        self._notes: list[str] = []
        self.reload()

    def reload(self) -> None:
        """Reads what is remembered again: after another session had the voice, its call is
        an earlier call too."""
        if self.places is None:
            return
        self._calls = [call for call in _read_calls(self._path(), self.places.project)
                       if call.started != _key(self.started)]
        self._sessions = _earlier_sessions(self.places.transcript)
        self._notes = _index_lines(self.places.claude_memory)

    @property
    def preference(self) -> Preference | None:
        """The voice and speed the newest call ended with, if the user had chosen them. A call
        that starts with a carried-over choice ends with it unless the user picks another, so
        the newest call's is the one to start with."""
        if not self._calls or (self._calls[0].voice is None and self._calls[0].speed is None):
            return None
        return Preference(self._calls[0].voice, self._calls[0].speed)

    # --- What Prism is told --------------------------------------------------------------------
    def block(self, history_chars: int) -> str:
        """The memory block for Prism's instructions; "" when there is nothing to tell. It gets
        at least half of PAST_CHARS, and all of what the session's history doesn't use."""
        room = PAST_CHARS - min(history_chars, PAST_CHARS // 2)
        now = self.started
        calls = [line for call in self._calls for line in call.lines(now)]
        if self.preference is not None:
            calls.append(_preference_line(self.preference))
        # A voice request is a prompt in its session too: the call's line says it already.
        asked = {_bare(request.asked) for call in self._calls for request in call.requests}
        sessions = [_exchange_line(exchange, session.last_written, now)
                    for session in self._sessions for exchange in session.exchanges
                    if _bare(clipped(exchange.prompt, REQUEST_CHARS)) not in asked]
        # Calls first: they are short and what was said by voice. Claude Code's notes last: they
        # are about the project, not about what happened.
        return _fit([Section(CALLS_HEADER, calls, 0.4), Section(SESSIONS_HEADER, sessions, 0.4),
                     Section(INDEX_HEADER, self._notes, 0.2)], room)

    # --- What the call leaves behind -----------------------------------------------------------
    def remember(self, board: TaskBoard, conversation: Conversation, offered: str | None,
                 chosen: Preference | None) -> None:
        """Keeps this call's record, replacing what an earlier end of the same call wrote.
        `offered`: Claude Code's suggestion, if Prism offered it and no request took it up."""
        if self.places is None:
            return
        record = CallRecord.of_call(self.started, self.clock(), board, conversation, offered,
                                    chosen)
        if record is None:
            return
        # The file as it is now, not as it was read: another session's call may have been
        # written since.
        others = [call for call in _read_calls(self._path(), self.places.project)
                  if call.started != record.started]
        calls = [record, *others][:KEPT_CALLS]
        _write_private(self._path(), json.dumps(
            {"project": self.places.project, "calls": [asdict(call) for call in calls]},
            indent=1))

    def _path(self) -> Path:
        assert self.places is not None
        return self.places.store / "memory" / f"{_UNSAFE.sub('-', self.places.project)}.json"


# --- The memory file -----------------------------------------------------------------------------

def _read_calls(path: Path, project: str) -> list[CallRecord]:
    """The calls kept for this project, newest first; none if the file is missing, unreadable,
    or another project's (two paths can make the same file name)."""
    try:
        data = json.loads(path.read_text())
        if data.get("project") != project:
            return []
        return [CallRecord.from_json(call) for call in data.get("calls", [])][:KEPT_CALLS]
    except (OSError, ValueError, TypeError, AttributeError):
        return []


def _write_private(path: Path, text: str) -> None:
    """Writes the file whole, readable by its owner only (mode 600)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as file:
        file.write(text)
    os.chmod(temporary, 0o600)  # In case the file was there with a wider mode.
    os.replace(temporary, path)


# --- Earlier Claude Code sessions ----------------------------------------------------------------

def _earlier_sessions(transcript: Path | None) -> list[EarlierSession]:
    """The newest EARLIER_SESSIONS sessions in this session's transcript folder, other than this
    one, that have prose: when each was last written, and its newest exchanges, newest first."""
    if transcript is None:
        return []
    with contextlib.suppress(OSError):
        files = [path for path in transcript.parent.iterdir()
                 if _SESSION_FILE.fullmatch(path.name) and path.name != transcript.name]
        files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
        sessions = []
        for path in files[:SESSIONS_LOOKED_AT]:
            exchanges = _exchanges(path)
            if exchanges:
                written = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
                sessions.append(EarlierSession(written, exchanges[-SESSION_EXCHANGES:][::-1]))
            if len(sessions) == EARLIER_SESSIONS:
                break
        return sessions
    return []


def _exchanges(path: Path) -> list[Exchange]:
    """A transcript's prompts, oldest first, each with the last prose Claude Code wrote before
    the next prompt: its final reply. Tool calls, tool output and code are left out."""
    with path.open("rb") as file:
        size = file.seek(0, os.SEEK_END)
        file.seek(max(0, size - TAIL_BYTES))
        lines = file.read().split(b"\n")
    if size > TAIL_BYTES:
        lines = lines[1:]  # Cut mid-line.
    exchanges: list[Exchange] = []
    for raw in lines:
        if len(raw) > LONG_LINE or not (b'"user"' in raw or b'"assistant"' in raw):
            continue
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if (entry.get("type") not in ("user", "assistant") or entry.get("isMeta")
                or entry.get("isSidechain") or entry.get("isCompactSummary")):
            continue
        text = _text_of((entry.get("message") or {}).get("content"))
        if entry["type"] == "user":
            prompt = _prompt_words(text) if text is not None else ""
            if prompt:
                exchanges.append(Exchange(prompt))
        elif text and exchanges:
            reply = prose(text, REPLY_CHARS * 2)
            if reply:
                exchanges[-1] = Exchange(exchanges[-1].prompt, reply)
    return exchanges


def _text_of(content: object) -> str | None:
    """A message's text; None for a user message that carries tool results."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
        return None
    return "\n".join(block.get("text", "") for block in content
                     if isinstance(block, dict) and block.get("type") == "text")


def _prompt_words(text: str) -> str:
    """A prompt's prose. A voice request is the user's own lines, without the voice header."""
    if text.startswith(_NOT_PROMPTS):
        return ""
    if text.startswith(VOICE_HEADER):
        text = " ".join(line.removeprefix("User:").strip() for line in text.splitlines()
                        if line.startswith("User:"))
    return prose(text, REQUEST_CHARS * 2)


def _exchange_line(exchange: Exchange, when: datetime, now: datetime) -> str:
    asked = clipped(exchange.prompt, REQUEST_CHARS)
    line = f'{_when(when, now)}, in Claude Code: the user asked: "{asked}"'
    if exchange.reply:
        line += f'; Claude Code answered: "{clipped(exchange.reply, REPLY_CHARS)}"'
    return line


# --- Claude Code's memory index ------------------------------------------------------------------

def _index_lines(path: Path | None) -> list[str]:
    """MEMORY.md's entries as plain lines, in its own order; no headings, no link targets."""
    if path is None:
        return []
    try:
        text = path.read_bytes()[:INDEX_BYTES].decode("utf-8", errors="ignore")
    except OSError:
        return []
    lines = []
    for line in text.splitlines():
        line = _MARKDOWN_LINK.sub(r"\1", line).strip().lstrip("-*+ ").strip()
        if line and not line.startswith("#"):
            lines.append(clipped(line, INDEX_LINE_CHARS))
    return lines


# --- The block -----------------------------------------------------------------------------------

def _fit(sections: list[Section], room: int) -> str:
    """The sections' lines, each kept whole, within room characters in all. Each section first
    takes up to its share; the room left then goes to the sections in order, a line at a time."""
    lines_room = room - len(HEADER) - sum(len(s.header) + 1 for s in sections if s.lines)
    kept: list[list[str]] = [[] for _ in sections]
    used = 0
    for section, taken in zip(sections, kept):
        share = int(lines_room * section.share)
        size = 0
        for line in section.lines:
            if size + len(line) + 3 > share:  # "- " before it, a newline after.
                break
            taken.append(line)
            size += len(line) + 3
        used += size
    for section, taken in zip(sections, kept):
        for line in section.lines[len(taken):]:
            if used + len(line) + 3 > lines_room:
                break
            taken.append(line)
            used += len(line) + 3
    parts = [f"{section.header}\n" + "\n".join(f"- {line}" for line in taken)
             for section, taken in zip(sections, kept) if taken]
    return "\n".join([HEADER, *parts]) if parts else ""


def _preference_line(preference: Preference) -> str:
    chosen = [f"the voice {preference.voice}" if preference.voice else "",
              f"speed {preference.speed:g}" if preference.speed is not None else ""]
    return f"The user chose {' at '.join(part for part in chosen if part)}; you speak so now."


def _key(started: datetime) -> str:
    return started.isoformat(timespec="milliseconds")


def _bare(words: str) -> str:
    """Words without case, punctuation or spacing, to tell whether two say the same."""
    return " ".join(re.findall(r"[a-z0-9]+", words.lower()))


def _when(moment: datetime | str, now: datetime) -> str:
    if isinstance(moment, str):
        moment = datetime.fromisoformat(moment)
    days = (now.date() - moment.astimezone(now.tzinfo).date()).days
    if days <= 0:
        return "Today"
    return "Yesterday" if days == 1 else f"{days} days ago"
