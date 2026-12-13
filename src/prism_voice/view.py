"""What Claude Code's band shows about the call and the work.

The Panel is the one owner of that state, mute and tips included: the call, the board and the
band's buttons change it through the Panel, and every change goes to the plugin as a whole View.

Now and then, in a live call with Claude Code idle, the band shows one short tip for something
the user can say, one at a time and in turn. A tip the user has acted on shows no more.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from enum import Enum
from typing import Protocol

from . import wire
from .tasks import TaskBoard

TASK_CHARS = 80
LIVE = (wire.Voice.LISTENING, wire.Voice.SPEAKING)
TIP_FIRST_S = 60.0  # Into a live call before the first tip: the user is still getting going.
TIP_SHOWN_S = 15.0  # How long a tip shows.
TIP_EVERY_S = 180.0  # From one tip going to the next coming.


class Tip(Enum):
    """Something the user can say, as the band words it after "Tip: "."""

    VOICE = 'say "another voice"'
    SPEED = 'say "talk slower" or "talk faster"'


class PluginLink(Protocol):
    def send(self, command: wire.Command) -> None: ...


class Panel:
    def __init__(self, plugin: PluginLink, clock: Callable[[], float] = time.monotonic) -> None:
        self._plugin = plugin
        self._clock = clock
        self._voice = wire.Voice.WAITING_FOR_PAGE
        self._notice = ""
        self._muted = False
        self._work = wire.Work.IDLE
        self._task = ""
        self._page = ""
        self._reach = wire.Reach.LINK
        self._tips_left = list(Tip)  # Not yet acted on, in the order they show next.
        self._tip: Tip | None = None  # The tip showing.
        # When the tip showing ends or, with none showing, when the next is due; None until
        # the call is first live.
        self._tip_switch_at: float | None = None
        self._sent: wire.View | None = None

    @property
    def muted(self) -> bool:
        return self._muted

    def page_served(self, url: str, reach: wire.Reach) -> None:
        self._page, self._reach = url, reach
        self._publish()

    def call(self, voice: wire.Voice, notice: str = "") -> None:
        self._voice, self._notice = voice, notice
        if voice in LIVE and self._tip_switch_at is None:
            self._tip_switch_at = self._clock() + TIP_FIRST_S
        self._publish()

    def page_left(self) -> None:
        """The page closed. A call Prism closed keeps saying why until the next page."""
        if self._voice is not wire.Voice.CLOSED:
            self.call(wire.Voice.WAITING_FOR_PAGE)

    def playing(self, playing: bool) -> None:
        """The page started or finished playing Prism's voice."""
        if self._voice in LIVE:
            self.call(wire.Voice.SPEAKING if playing else wire.Voice.LISTENING)

    def mute(self, muted: bool) -> None:
        self._muted = muted
        self._publish()

    def tip_acted_on(self, tip: Tip) -> None:
        """The user did what the tip says: it shows no more."""
        if tip in self._tips_left:
            self._tips_left.remove(tip)
        if self._tip is tip:
            self._tip = None
            self._tip_switch_at = self._clock() + TIP_EVERY_S
        self._publish()

    def tick(self) -> None:
        """Called every second or so during a call: ends a tip whose time is up, or shows the
        next one when it is due and the call has room for it."""
        now = self._clock()
        if self._tip_switch_at is None or now < self._tip_switch_at:
            return
        if self._tip is not None:
            self._tip = None
            self._tip_switch_at = now + TIP_EVERY_S
        elif self._tips_left and self._tip_fits():
            self._tip = self._tips_left.pop(0)
            self._tips_left.append(self._tip)
            self._tip_switch_at = now + TIP_SHOWN_S
        else:
            return
        self._publish()

    def _tip_fits(self) -> bool:
        return self._voice in LIVE and self._work is wire.Work.IDLE

    def work_from(self, board: TaskBoard) -> None:
        running = board.running()
        if board.permission is not None:
            self._work = wire.Work.CONFIRM
        else:
            self._work = wire.Work.WORKING if running is not None else wire.Work.IDLE
        self._task = _short(running.request) if running is not None else ""
        self._publish()

    def _publish(self) -> None:
        tip = self._tip.value if self._tip is not None and self._tip_fits() else ""
        view = wire.View(voice=self._voice, muted=self._muted, work=self._work, task=self._task,
                         page=self._page, reach=self._reach, notice=self._notice, tip=tip)
        if view != self._sent:
            self._sent = view
            self._plugin.send(view)


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TASK_CHARS else text[:TASK_CHARS - 1].rstrip() + "…"
