"""Everything the bridge puts into Prism's conversation on its own.

Two kinds: a note (a `system` item; Prism knows it but says nothing), and an announcement (a
note, then `response.create` with an instruction, so Prism says it). Announcements wait until
Prism is quiet, so they never talk over the user or over a reply; they wait across a lost
connection too, and go out on the next one. This class is the only one that starts a reply
the user didn't ask for.

It also keeps two clocks the long-task reports read: how long nobody has spoken (a progress
line is due after minutes of it), and how long Prism has seen nothing but mic audio (Prism
closes a conversation after 300 s of that).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from rimelabs_sdk import RimeError
from rimelabs_sdk import realtime as r

POLL_S = 0.05
RETRY_S = 1.0
ATTEMPTS = 3


def _always() -> bool:
    return True


def _nothing() -> None:
    pass


@dataclass(frozen=True)
class Announcement:
    note: str
    instruction: str
    # Asked just before Prism says it: whether it is still true. A permission prompt answered
    # in the terminal, or a task stopped, while Prism was busy is no longer news.
    still_due: Callable[[], bool] = _always
    # Called once the note is in Prism's conversation, just before Prism is asked to say it.
    on_noted: Callable[[], None] = _nothing
    # Asked once it is still due: whether it may go out yet. Until then it waits, and the
    # announcements behind it wait too; still_due must turn false in time.
    ready: Callable[[], bool] = _always


class Announcer:
    def __init__(self, quiet_s: float, log: Callable[..., None],
                 clock: Callable[[], float] = time.monotonic,
                 on_queued: Callable[[], None] = _nothing) -> None:
        self._quiet_s = quiet_s
        self._log = log
        self._clock = clock
        # Called when an announcement is queued: it needs a connection to go out on.
        self._on_queued = on_queued
        self._session: r.RealtimeSession | None = None
        self._pending: deque[Announcement] = deque()
        # What keeps Prism from being quiet: a user turn without a transcript, a reply in flight.
        self._user_turns: set[str] = set()
        self._replies: set[str] = set()
        self._last_activity = clock()  # The last time the user or Prism spoke.
        self._last_announced = clock()  # The last announcement: Prism speaks right after it.
        self._last_note = clock()  # The last note or announcement put into the conversation.
        self._send_lock = asyncio.Lock()  # Keeps notes in the order they were made.
        self._work: set[asyncio.Task[None]] = set()
        self._runner: asyncio.Task[None] | None = None

    # --- The connection ------------------------------------------------------------------
    def attach(self, session: r.RealtimeSession) -> None:
        self._session = session
        self._user_turns.clear()
        self._replies.clear()
        self._last_activity = self._last_announced = self._last_note = self._clock()
        if self._runner is None:
            self._runner = asyncio.create_task(self._run())

    def detach(self) -> None:
        self._session = None

    # --- What Prism is doing ------------------------------------------------------------
    def user_started(self, item_id: str) -> None:
        self._user_turns.add(item_id)
        self._last_activity = self._clock()

    def user_finished(self, item_id: str) -> None:
        self._user_turns.discard(item_id)
        self._last_activity = self._clock()

    def reply_started(self, response_id: str) -> None:
        self._replies.add(response_id)
        self._last_activity = self._clock()

    def reply_ended(self, response_id: str) -> None:
        self._replies.discard(response_id)
        self._last_activity = self._clock()

    def is_quiet(self) -> bool:
        return (not self._user_turns and not self._replies
                and self._clock() - self._last_activity >= self._quiet_s)

    def silent_for(self) -> float:
        """Seconds since the user or Prism last spoke, or since an announcement made Prism
        speak; 0 while someone speaks."""
        if self._user_turns or self._replies:
            return 0.0
        return self._clock() - max(self._last_activity, self._last_announced)

    def unseen_for(self) -> float:
        """Seconds Prism has seen nothing from this conversation but mic audio: no speech, no
        reply, no note. Prism closes the conversation when this reaches its idle timeout."""
        return min(self.silent_for(), self._clock() - self._last_note)

    def has_pending(self) -> bool:
        return bool(self._pending)

    # --- What goes in --------------------------------------------------------------------
    def note(self, text: str) -> None:
        """A system item now, if Prism is connected; a note made while it isn't is dropped."""
        session = self._session
        if session is None:
            self._log("announcer", "note.dropped", text=text)
            return
        self._last_note = self._clock()
        work = asyncio.create_task(self._send_note(session, text))
        self._work.add(work)
        work.add_done_callback(self._work.discard)

    def announce(self, note: str, instruction: str,
                 still_due: Callable[[], bool] = _always,
                 on_noted: Callable[[], None] = _nothing,
                 ready: Callable[[], bool] = _always) -> None:
        self._pending.append(Announcement(note, instruction, still_due, on_noted, ready))
        self._log("announcer", "queued", note=note)
        self._on_queued()

    async def _send_note(self, session: r.RealtimeSession, text: str) -> None:
        async with self._send_lock:
            try:
                await session.create_item(r.HistoryMessage(role="system", text=text))
                self._log("announcer", "note", text=text)
            except (RimeError, r.RealtimeAdmissionTimeout) as error:
                self._log("announcer", "note.failed", text=text, error=repr(error))

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(POLL_S)
            session = self._session
            if not self._pending or session is None or not self.is_quiet():
                continue
            announcement = self._pending[0]
            if not announcement.still_due():
                self._pending.popleft()
                self._log("announcer", "dropped", note=announcement.note)
                continue
            if not announcement.ready():
                continue
            self._last_announced = self._last_note = self._clock()
            for attempt in range(1, ATTEMPTS + 1):
                try:
                    async with self._send_lock:
                        await session.create_item(
                            r.HistoryMessage(role="system", text=announcement.note))
                        announcement.on_noted()
                        reply = await session.request_reply(instruction=announcement.instruction)
                    self._log("announcer", "announced", note=announcement.note,
                              response=reply.response_id)
                    break
                except (RimeError, r.RealtimeAdmissionTimeout) as error:
                    self._log("announcer", "announce.failed", attempt=attempt, error=repr(error))
                    if self._session is not session:
                        break  # The connection went; the next one tries again.
                    await asyncio.sleep(RETRY_S)
            else:
                self._pending.popleft()  # Prism keeps refusing it; don't block the rest.
                continue
            if self._session is session:
                self._pending.popleft()

    async def close(self) -> None:
        tasks = [*self._work, *([self._runner] if self._runner else [])]
        for task in tasks:
            task.cancel()
        with contextlib.suppress(BaseException):
            await asyncio.gather(*tasks, return_exceptions=True)
