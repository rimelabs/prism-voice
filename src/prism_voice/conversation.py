"""What was said and done in the voice call, in order: what a voice request carries to Claude
Code, and what a new Prism conversation is reminded of (the Recap reads it).

A request carries what the user and Prism said since the last hand-off. The user's words alone
are not enough when they answer Prism: "Yes." to Prism's own "Want me to commit them now?"
reached Claude Code as "Yes." and it did nothing. So Prism's lines go too, labelled as the
voice assistant's own words. Prism's sentences about where Claude Code is ("Claude Code is on
it.", "…waiting for your OK in the terminal…") are left out: they tell Claude Code nothing. A
request where only the user spoke stays as it was: their words, one a line. Both delegation
modes send this; in tool mode, Prism's own wording of the request goes after it, unless it is
just the user's words.

Lines keep the order in which they started, not the order their text came in: a user's
transcript often arrives after Prism has begun to answer it. A user line opens when their
turn starts and gets its words from the transcript; a Prism line opens when its reply starts
and gets its words when the text is done, cut to what was played if the user interrupted it.

The newest request owns what the user says next. Prism can hand off the first half of a
request the user paused in ("…to the calculator," [1 s] "from Celsius…"), then answer the
second half with no new delegation: follow_on gives that half to the request. A stop's words
stay in: Claude Code's abort leaves no mark, so "stop, never mind that" in the next request is
how it learns the stopped work is not wanted.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum

from .instructions import HANDOFF_LINE, LATER, STILL_WORKING, WAITING_FOR_OK

# The most a request carries, newest lines first. Prism's read-out of a result runs to about
# 400 characters, so this holds the last four or five exchanges, a read-out and a two- or
# three-turn discussion included, and stays short next to Claude Code's own context.
PROMPT_CHARS = 2000
FOLLOW_ON_POLL_S = 0.05
# How long a request waits for Prism to settle what the user said after it, at most.
FOLLOW_ON_CAP_S = 15.0
# Prism's sentences about where Claude Code is, said whatever the request: on a hand-off, on a
# check, and from a Partial answer. A sentence is one of them if it starts with one, after at
# most FILLER_CHARS of lead-in ("Sure, Claude Code is on it.").
STATUS_SENTENCES = (HANDOFF_LINE, "Let me check on that.", WAITING_FOR_OK, STILL_WORKING, LATER)
FILLER_CHARS = 12  # "Ah." "Got it." "Sure thing." Left alone beside a status sentence: dropped.
VOICE_HEADER = ("By voice. What the user and the voice assistant said since the last request, "
                "oldest first. The voice assistant's lines are its own words, not the user's:")
HANDED_OVER_AS = "The voice assistant handed this over as:"


class Speaker(Enum):
    USER = "User"
    ASSISTANT = "Voice assistant"
    # Not said in the call, but part of it for the Recap:
    TYPED = "typed"  # A prompt the user typed to Claude Code in the terminal.
    RESULT = "result"  # Claude Code's result, as Prism was told it.


@dataclass(eq=False)
class Line:
    speaker: Speaker
    text: str | None  # None until transcribed, or until Prism's text is done.
    key: str | None = None  # The user's item id, Prism's response id, or a result's task id.
    item_id: str | None = None  # Prism's output item, which a playback cut names.


@dataclass(frozen=True)
class Said:
    """What a request carries: lines since the last hand-off, oldest first."""

    lines: tuple[Line, ...]

    @property
    def user_words(self) -> str:
        """The user's lines, one a line: how the request is named to the user and to Prism."""
        return "\n".join(line.text or "" for line in self.lines if line.speaker is Speaker.USER)

    def prompt(self, offered: str | None, handed_over: str | None = None) -> str:
        """What Claude Code receives. `offered`: its suggested next prompt, if Prism offered it.
        `handed_over`: the request as Prism worded it, in tool mode; it goes too unless it is
        just the user's words, and alone if the user's words weren't heard."""
        handed = ""
        if handed_over and _bare_words(handed_over) != _bare_words(self.user_words):
            handed = f'{HANDED_OVER_AS} "{handed_over}"'
        if not self.lines:
            return handed_over or ""
        if not any(line.speaker is Speaker.ASSISTANT for line in self.lines):
            said = self.user_words if offered is None else (
                f'The user was offered your suggested next prompt, "{offered}", and '
                f'said:\n{self.user_words}')
            return "\n".join(part for part in (said, handed) if part)
        lines = "\n".join(f"{line.speaker.value}: {line.text}" for line in self.lines)
        offer = (f'The user was offered your suggested next prompt, "{offered}".\n'
                 if offered is not None else "")
        return "\n".join(part for part in (f"{offer}{VOICE_HEADER}\n{lines}", handed) if part)


NOTHING_SAID = Said(())


def _bare_words(words: str) -> str:
    """Words without case, punctuation or spacing, to tell whether two say the same."""
    return re.sub(r"[\W_]+", " ", words).strip().lower()


class Conversation:
    def __init__(self) -> None:
        self._lines: list[Line] = []
        self._taken = 0  # Lines before this index went with a request.
        self._heard = 0
        self._changed = asyncio.Event()
        # The request that owns what the user says next, by number; earlier ones get none of it.
        self._newest_request = 0

    @property
    def heard(self) -> int:
        """How many lines the user has said so far."""
        return self._heard

    def cut(self) -> int:
        """Prism handed off a request, or stopped one: what the user says from now on is not
        for any earlier request. Returns the new request's number, for follow_on."""
        self._newest_request += 1
        return self._newest_request

    # --- What goes in ------------------------------------------------------------------------
    def user_started(self, item_id: str) -> None:
        self._lines.append(Line(Speaker.USER, None, item_id))

    def user_transcribed(self, item_id: str, text: str | None) -> None:
        """A turn's transcript, or None when it could not be transcribed."""
        words = (text or "").strip()
        line = self._open_line(Speaker.USER, item_id)
        if line is not None and self._lines.index(line) < self._taken:
            line.text = ""  # Its request went without it; the words go with the next one.
            line = None
        if line is None:
            line = Line(Speaker.USER, None, item_id)
            self._lines.append(line)
        line.text = words
        if words:
            self._heard += 1
        self._changed.set()

    def prism_started(self, response_id: str) -> None:
        self._lines.append(Line(Speaker.ASSISTANT, None, response_id))

    def prism_said(self, response_id: str, item_id: str, text: str) -> None:
        line = self._open_line(Speaker.ASSISTANT, response_id)
        if line is None:
            line = Line(Speaker.ASSISTANT, None, response_id)
            self._lines.append(line)
        line.text = text.strip()
        line.item_id = item_id

    def prism_cut(self, item_id: str, kept_text: str | None) -> None:
        """The user interrupted Prism: of its line, only `kept_text` was played (None: not
        known, and the line stays as generated)."""
        if kept_text is None:
            return
        for line in self._lines:
            if line.speaker is Speaker.ASSISTANT and line.item_id == item_id:
                line.text = kept_text.strip()

    def typed(self, text: str) -> None:
        self._lines.append(Line(Speaker.TYPED, text.strip()))

    def result(self, text: str, task_id: str | None = None) -> None:
        self._lines.append(Line(Speaker.RESULT, text.strip(), task_id))

    # --- What comes out ----------------------------------------------------------------------
    def recent(self, count: int) -> list[Line]:
        """The last `count` lines with words, of every kind, oldest first."""
        return [line for line in self._lines if line.text][-count:]

    def said_after_result(self, task_id: str) -> str | None:
        """What Prism said first after this task's result came in: how it told the user."""
        result = next((index for index, line in enumerate(self._lines)
                       if line.speaker is Speaker.RESULT and line.key == task_id), None)
        if result is None:
            return None
        return next((line.text for line in self._lines[result + 1:]
                     if line.speaker is Speaker.ASSISTANT and line.text), None)

    async def take(self, transcript_wait_s: float) -> Said:
        """What was said since the last take, for a request.

        A delegation can come before the transcript of the turn that caused it, so this first
        waits, up to transcript_wait_s, until every turn the user started is transcribed and
        one of their lines is new since the last take."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(transcript_wait_s):
                while self._user_pending() or not self._user_spoke():
                    self._changed.clear()
                    await self._changed.wait()
        # A turn never transcribed is left behind here, so it holds up no later take.
        return Said(_newest_that_fit(self._take_lines()))

    async def follow_on(self, request_number: int, window_s: float,
                        prism_quiet: Callable[[], bool], cap_s: float = FOLLOW_ON_CAP_S) -> Said:
        """What the user goes on to say right after a request was taken, for it to add; their
        lines only, as Prism's lines then are acknowledgments.

        Nothing, unless the user starts a turn within window_s. Then it waits for Prism to
        decide what that turn was: a newer request (Prism heard a request of its own) keeps
        the words for that one; Prism going quiet without one means they belong here."""
        loop = asyncio.get_running_loop()
        window_ends = loop.time() + window_s
        gives_up = loop.time() + cap_s
        user_went_on = False
        while loop.time() < gives_up:
            if self._newest_request != request_number:
                return NOTHING_SAID
            if not user_went_on:
                user_went_on = any(line.speaker is Speaker.USER
                                   for line in self._lines[self._taken:])
                if not user_went_on and loop.time() >= window_ends:
                    return NOTHING_SAID
            elif not self._user_pending() and prism_quiet():
                return Said(tuple(line for line in self._take_lines()
                                  if line.speaker is Speaker.USER))
            await asyncio.sleep(FOLLOW_ON_POLL_S)
        return NOTHING_SAID  # Prism never settled: the words wait for the next request.

    def _take_lines(self) -> list[Line]:
        """The user's and Prism's lines with words since the last take, Prism's without its
        status sentences; everything up to now counts as taken."""
        window = self._lines[self._taken:]
        self._taken = len(self._lines)
        taken = []
        for line in window:
            if line.speaker is Speaker.ASSISTANT and line.text:
                line = replace(line, text=_without_status(line.text))
            if line.speaker in (Speaker.USER, Speaker.ASSISTANT) and line.text:
                taken.append(line)
        return taken

    def _open_line(self, speaker: Speaker, key: str) -> Line | None:
        """The line opened for this turn or reply and still waiting for its words."""
        return next((line for line in reversed(self._lines)
                     if line.speaker is speaker and line.key == key and line.text is None), None)

    def _user_pending(self) -> bool:
        return any(line.speaker is Speaker.USER and line.text is None
                   for line in self._lines[self._taken:])

    def _user_spoke(self) -> bool:
        return any(line.speaker is Speaker.USER and line.text
                   for line in self._lines[self._taken:])


def _without_status(text: str) -> str:
    """Prism's line without its status sentences: "" if no more than a filler word is left."""
    sentences = re.split(r"(?<=[.!?])\s+", " ".join(text.split()))
    kept = [sentence for sentence in sentences if not _is_status(sentence)]
    if len(kept) == len(sentences):
        return text
    rest = " ".join(kept)
    return rest if len(rest) > FILLER_CHARS else ""


def _is_status(sentence: str) -> bool:
    sentence = _plain(sentence)
    return any(0 <= sentence.find(_plain(status)) <= FILLER_CHARS for status in STATUS_SENTENCES)


def _plain(text: str) -> str:
    return text.lower().replace("okay", "ok")


def _newest_that_fit(lines: list[Line]) -> tuple[Line, ...]:
    """The newest lines that fit in PROMPT_CHARS; the newest one always, its end if too long."""
    kept: list[Line] = []
    size = 0
    for line in reversed(lines):
        text = line.text or ""
        cost = len(line.speaker.value) + 2 + len(text) + 1
        if kept and size + cost > PROMPT_CHARS:
            break
        if not kept and len(text) > PROMPT_CHARS:
            line = Line(line.speaker, "…" + text[-(PROMPT_CHARS - 1):], line.key, line.item_id)
        kept.insert(0, line)
        size += cost
    return tuple(kept)
