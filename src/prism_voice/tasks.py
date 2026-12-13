"""The task board: the one owner of what Claude Code is doing, as the plugin reports it.

A task is one main-loop turn of the user's Claude Code session and the request behind it: a
voice request the bridge submitted, a prompt the user typed, or another turn (a background
task's notification, a scheduled prompt). The board reads only plugin events, and answers
what Prism may ask: what is running, what is queued, and whether a permission prompt waits.

    VOICE:  QUEUED ──turn.started──► RUNNING ──turn.ended──► DONE | FAILED | STOPPED
            QUEUED ──drop──► DROPPED   (its turn, if Claude Code already queued it, is aborted)
    TYPED / OTHER: created at their prompt or turn; RUNNING → DONE | FAILED | STOPPED
"""

from __future__ import annotations

import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from . import wire
from .instructions import NOTHING_RUN_YET
from .spoken import permission_words, spoken, step_words

KEPT_STEPS = 3
STATUS_ANSWER_CHARS = 400


class TaskState(Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STOPPED = "stopped"
    DROPPED = "dropped"

    @property
    def finished(self) -> bool:
        return self not in (TaskState.QUEUED, TaskState.RUNNING)


class Origin(Enum):
    VOICE = "voice"
    TYPED = "typed"
    OTHER = "other"


_ENDED_AS = {"answer": TaskState.DONE, "aborted": TaskState.STOPPED,
             "refusal": TaskState.FAILED, "error": TaskState.FAILED}


@dataclass(eq=False)
class Task:
    id: str
    origin: Origin
    request: str  # The user's words: how the task is named to the user and to Prism.
    # What Claude Code receives, when it is more than the request: the voice conversation.
    prompt: str | None = None
    state: TaskState = TaskState.QUEUED
    turn: str | None = None
    steps: list[str] = field(default_factory=list)
    answer: str | None = None
    started_at: float | None = None
    ended_at: float | None = None

    def prompt_text(self) -> str:
        return self.prompt if self.prompt is not None else self.request

    def set_words(self, request: str, prompt: str | None) -> None:
        self.request = request
        self.prompt = prompt if prompt != request else None

    def label(self) -> str:
        return f'"{self.request}"' if self.request else "a request"


@dataclass(frozen=True)
class PermissionWaiting:
    """A permission prompt now waits on the person, during `task` (None: no task known)."""

    task: Task | None
    words: str


@dataclass(frozen=True)
class PermissionAnswered:
    task: Task | None


PermissionChange = PermissionWaiting | PermissionAnswered


class TaskBoard:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._tasks: list[Task] = []
        self._ids = itertools.count(1)
        self._by_turn: dict[str, Task] = {}
        # The last undecided permission request's words, until the session waits on it.
        self._asked: str | None = None
        self.permission: PermissionWaiting | None = None

    def _new(self, origin: Origin, request: str) -> Task:
        task = Task(id=f"t{next(self._ids)}", origin=origin, request=request.strip())
        self._tasks.append(task)
        return task

    def add_voice(self, request: str, prompt: str | None = None) -> Task:
        task = self._new(Origin.VOICE, request)
        task.set_words(request, prompt)
        return task

    def add_to_request(self, task: Task, more: str, prompt: str) -> None:
        """More words for a voice request not yet sent to Claude Code, and its prompt with
        them."""
        if task.state is TaskState.QUEUED:
            task.set_words(f"{task.request}\n{more.strip()}", prompt)

    def typed(self, text: str) -> Task:
        return self._new(Origin.TYPED, text)

    def get(self, task_id: str) -> Task | None:
        return next((task for task in self._tasks if task.id == task_id), None)

    def turn_started(self, event: wire.TurnStarted) -> Task | None:
        """The task the turn runs. A dropped task is returned as it is: the caller aborts it."""
        task = self.get(event.task) if event.task else self._typed_waiting_for(event.text)
        if task is None:
            task = self._new(Origin.OTHER, event.text)
        if task.state is TaskState.DROPPED:
            return task
        task.state = TaskState.RUNNING
        task.turn = event.turn
        task.started_at = self._clock()
        self._by_turn[event.turn] = task
        return task

    def _typed_waiting_for(self, text: str) -> Task | None:
        return next((task for task in self._tasks if task.origin is Origin.TYPED
                     and task.state is TaskState.QUEUED and task.request == text.strip()), None)

    def turn_step(self, event: wire.TurnStep) -> Task | None:
        task = self._by_turn.get(event.turn)
        words = step_words(event.tools)
        if task is not None and words:
            task.steps = [*task.steps, words][-KEPT_STEPS:]
        return task

    def turn_ended(self, event: wire.TurnEnded) -> Task | None:
        task = self._by_turn.pop(event.turn, None)
        if task is None:
            return None
        task.state = _ENDED_AS[event.reason]
        task.answer = event.answer
        task.ended_at = self._clock()
        if self.permission is not None and self.permission.task is task:
            self.permission = None
        return task

    def drop(self, task_id: str) -> Task | None:
        task = self.get(task_id)
        if task is not None and task.state is TaskState.QUEUED:
            task.state = TaskState.DROPPED
        return task

    def latest(self) -> Task | None:
        """The task added last, in any state."""
        return self._tasks[-1] if self._tasks else None

    def running(self) -> Task | None:
        return next((task for task in self._tasks if task.state is TaskState.RUNNING), None)

    def queued_voice(self) -> list[Task]:
        return [task for task in self._tasks
                if task.origin is Origin.VOICE and task.state is TaskState.QUEUED]

    def permission_asked(self, event: wire.Permission) -> None:
        self._asked = permission_words(event.tool, event.target)

    def session_state(self, event: wire.SessionState) -> PermissionChange | None:
        """Turns a session waiting on a permission prompt into PermissionWaiting, once, and
        its end into PermissionAnswered."""
        if event.status == "waiting" and event.waiting_for == "permission prompt":
            if self.permission is not None:
                return None
            self.permission = PermissionWaiting(self.running(), self._asked or "use a tool")
            self._asked = None
            return self.permission
        if self.permission is not None and event.status != "waiting":
            answered = PermissionAnswered(self.permission.task)
            self.permission = None
            return answered
        return None

    def status_text(self) -> str:
        """What check_claude_code answers."""
        running = self.running()
        queued = len(self.queued_voice())
        tail = (f" {queued} more voice request{'s' if queued != 1 else ''} queued."
                if queued else "")
        if self.permission is not None:
            tail += (" Claude Code is waiting for the user's OK in the terminal to "
                     f"{self.permission.words}.")
        if running is None:
            last = next((task for task in reversed(self._tasks) if task.state.finished
                         and task.state is not TaskState.DROPPED), None)
            if last is None:
                return NOTHING_RUN_YET + tail
            result = spoken(last.answer or "", STATUS_ANSWER_CHARS) or "no answer"
            return (f"Claude Code is idle. Its last task, {last.label()}, ended "
                    f"{last.state.value}: {result}" + tail)
        steps = f" Latest: {'; '.join(running.steps)}." if running.steps else ""
        return (f"Claude Code is working on {running.label()}, for {self._running_for(running)} "
                f"so far.{steps}" + tail)

    def _running_for(self, task: Task) -> str:
        """How long a running task has run, as Prism would say it."""
        now = self._clock()
        seconds = int(now - (task.started_at if task.started_at is not None else now))
        if seconds < 120:
            return f"{seconds} seconds"
        return f"{round(seconds / 60)} minutes"
