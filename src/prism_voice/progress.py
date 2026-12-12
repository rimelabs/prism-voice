"""What the bridge tells Prism on its own while Claude Code works for minutes.

Prism closes a conversation after 300 s in which it saw nothing but mic audio, and a delegation
waiting for its answer doesn't count. So while work runs (a task running, voice requests queued,
or a notice waiting to be said), a note every keepalive_s keeps the conversation open. The note
is the work's status, which also keeps Prism current for "how's it going?".

A voice request whose result is owed as an announcement (its delegation got the Partial answer,
or tool mode) also gets a spoken progress line once nobody has spoken for
progress_line_every_s: "Still running the tests, 12 minutes so far."
"""

from __future__ import annotations

from collections.abc import Callable

from .announcer import Announcer
from .tasks import Task, TaskBoard, TaskState

PROGRESS_INSTRUCTION = ("Tell the user in one short sentence that Claude Code is still working "
                        "on it and for how long, such as: Still running the tests, 12 minutes "
                        "so far. Don't read commands, file paths or symbols aloud.")


class ProgressReports:
    def __init__(self, board: TaskBoard, announcer: Announcer, *, keepalive_s: float,
                 progress_line_every_s: float | None,
                 work_needs_call: Callable[[], bool],
                 result_announced_later: Callable[[Task], bool]) -> None:
        self._board = board
        self._announcer = announcer
        self._keepalive_s = keepalive_s
        self._line_every_s = progress_line_every_s  # None: no spoken progress lines.
        self._work_needs_call = work_needs_call
        self._result_announced_later = result_announced_later

    def check(self) -> None:
        """Called every few seconds while a Prism conversation is open."""
        if not self._work_needs_call():
            return
        running = self._board.running()
        if running is not None and self._progress_line_due(running):
            self._announcer.announce(self._board.status_text(), PROGRESS_INSTRUCTION,
                                     still_due=lambda: running.state is TaskState.RUNNING)
        elif self._announcer.unseen_for() >= self._keepalive_s:
            self._announcer.note(self._board.status_text())

    def _progress_line_due(self, running: Task) -> bool:
        return (self._line_every_s is not None
                and self._result_announced_later(running)
                and not self._announcer.has_pending()
                and self._announcer.silent_for() >= self._line_every_s)
