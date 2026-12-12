"""What Claude Code's band shows about the call and the work.

The Panel is the one owner of that state, mute included: the call, the board and the band's
buttons change it through the Panel, and every change goes to the plugin as a whole View.
"""

from __future__ import annotations

from typing import Protocol

from . import wire
from .tasks import TaskBoard

TASK_CHARS = 80
LIVE = (wire.Voice.LISTENING, wire.Voice.SPEAKING)


class PluginLink(Protocol):
    def send(self, command: wire.Command) -> None: ...


class Panel:
    def __init__(self, plugin: PluginLink) -> None:
        self._plugin = plugin
        self._voice = wire.Voice.WAITING_FOR_PAGE
        self._notice = ""
        self._muted = False
        self._work = wire.Work.IDLE
        self._task = ""
        self._page = ""
        self._reach = wire.Reach.LINK
        self._sent: wire.View | None = None

    @property
    def muted(self) -> bool:
        return self._muted

    def page_served(self, url: str, reach: wire.Reach) -> None:
        self._page, self._reach = url, reach
        self._publish()

    def call(self, voice: wire.Voice, notice: str = "") -> None:
        self._voice, self._notice = voice, notice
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

    def work_from(self, board: TaskBoard) -> None:
        running = board.running()
        if board.permission is not None:
            self._work = wire.Work.CONFIRM
        else:
            self._work = wire.Work.WORKING if running is not None else wire.Work.IDLE
        self._task = _short(running.request) if running is not None else ""
        self._publish()

    def _publish(self) -> None:
        view = wire.View(voice=self._voice, muted=self._muted, work=self._work, task=self._task,
                         page=self._page, reach=self._reach, notice=self._notice)
        if view != self._sent:
            self._sent = view
            self._plugin.send(view)


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= TASK_CHARS else text[:TASK_CHARS - 1].rstrip() + "…"
