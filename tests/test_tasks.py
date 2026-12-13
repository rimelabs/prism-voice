"""The task board (the one owner of task state) and the words Prism is given."""

import pytest

from prism_voice import wire
from prism_voice.spoken import permission_words, spoken, step_words
from prism_voice.tasks import Origin, PermissionAnswered, PermissionWaiting, TaskBoard, TaskState


class Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def started(turn: str, task: str | None, text: str) -> wire.TurnStarted:
    return wire.TurnStarted(turn=turn, task=task, text=text)


def ended(turn: str, answer: str = "Done.", reason: str = "answer") -> wire.TurnEnded:
    return wire.TurnEnded(turn=turn, answer=answer, reason=reason)


def test_a_voice_task_runs_on_its_own_turn_and_ends_done():
    board = TaskBoard()
    task = board.add_voice("add a test for the parser")
    assert task.state is TaskState.QUEUED and task.origin is Origin.VOICE
    assert board.turn_started(started("u1", task.id, "add a test for the parser")) is task
    assert task.state is TaskState.RUNNING and board.running() is task
    assert board.turn_ended(ended("u1", "Added test_parser.py.")) is task
    assert task.state is TaskState.DONE and task.answer == "Added test_parser.py."
    assert board.running() is None


def test_a_typed_turn_before_the_voice_turn_does_not_take_the_voice_task():
    board = TaskBoard()
    voice = board.add_voice("fix the build")
    typed = board.typed("ls")
    board.turn_started(started("u1", None, "ls"))
    assert typed.state is TaskState.RUNNING and voice.state is TaskState.QUEUED
    board.turn_ended(ended("u1"))
    board.turn_started(started("u2", voice.id, "fix the build"))
    assert voice.state is TaskState.RUNNING and voice.turn == "u2"


def test_a_turn_nobody_typed_or_said_is_tracked_as_other():
    board = TaskBoard()
    other = board.turn_started(started("u1", None, ""))
    assert other is not None and other.origin is Origin.OTHER
    assert board.running() is other


def test_a_dropped_voice_task_is_returned_at_its_start_so_the_caller_aborts_it():
    board = TaskBoard()
    task = board.add_voice("refactor everything")
    board.drop(task.id)
    assert task.state is TaskState.DROPPED
    assert board.turn_started(started("u1", task.id, "refactor everything")) is task
    assert task.state is TaskState.DROPPED  # It never counts as running.
    assert board.running() is None


def test_how_a_turn_ends_sets_the_state():
    board = TaskBoard()
    states = {}
    for reason in ("answer", "aborted", "refusal", "error"):
        task = board.add_voice(reason)
        board.turn_started(started(f"u-{reason}", task.id, reason))
        board.turn_ended(ended(f"u-{reason}", reason=reason))
        states[reason] = task.state
    assert states == {"answer": TaskState.DONE, "aborted": TaskState.STOPPED,
                      "refusal": TaskState.FAILED, "error": TaskState.FAILED}


def test_status_names_the_request_the_time_the_last_steps_and_the_queue():
    clock = Clock()
    board = TaskBoard(clock=clock)
    task = board.add_voice("add a test for the parser")
    board.add_voice("then update the README")
    board.turn_started(started("u1", task.id, "add a test for the parser"))
    board.turn_step(wire.TurnStep("u1", "", (wire.ToolUse("Read", "/repo/src/parser.ts"),)))
    board.turn_step(wire.TurnStep("u1", "", (wire.ToolUse("Bash", "npm test"),)))
    clock.now += 42
    status = board.status_text()
    assert '"add a test for the parser"' in status
    assert "42 seconds" in status
    assert "read parser.ts" in status and "ran npm test" in status
    assert "1 more voice request queued" in status


def test_status_when_idle_gives_the_last_result():
    board = TaskBoard()
    task = board.add_voice("what does main do")
    board.turn_started(started("u1", task.id, "what does main do"))
    board.turn_ended(ended("u1", "It starts the **server** on port 8080."))
    status = board.status_text()
    assert status.startswith("Claude Code is idle.")
    assert "It starts the server on port 8080." in status


def test_permission_waits_only_once_the_session_waits_on_the_person():
    board = TaskBoard()
    task = board.add_voice("clean the build folder")
    board.turn_started(started("u1", task.id, "clean the build folder"))
    assert board.permission_asked(wire.Permission("Bash", "rm -rf build")) is None
    change = board.session_state(wire.SessionState("waiting", "permission prompt"))
    assert change == PermissionWaiting(task=task, words="run rm -rf build")
    assert "waiting for the user's OK in the terminal to run rm -rf build" in board.status_text()
    assert board.session_state(wire.SessionState("busy", None)) == PermissionAnswered(task=task)
    assert "waiting for the user's OK" not in board.status_text()


WAITING = wire.SessionState("waiting", "permission prompt")


@pytest.mark.parametrize("waiting_first", [True, False], ids=["waiting-first", "request-first"])
def test_a_prompt_is_announced_once_both_its_signals_are_in(waiting_first):
    board = TaskBoard()
    task = board.add_voice("look up Python 3.14")
    board.turn_started(started("u1", task.id, "look up Python 3.14"))
    asked = wire.Permission("WebSearch", "what's new in Python 3.14")
    first, second = ((board.session_state, WAITING), (board.permission_asked, asked))
    if not waiting_first:
        first, second = second, first
    assert first[0](first[1]) is None
    assert board.permission is None
    assert second[0](second[1]) == PermissionWaiting(
        task=task, words="search the web for what's new in Python 3.14")


def test_each_prompt_names_its_own_tool_when_the_session_waits_first():
    # Claude Code's own order, in 98% of 297 logged prompts.
    board = TaskBoard()
    task = board.add_voice("add multiply")
    board.turn_started(started("u1", task.id, "add multiply"))
    for tool, target, words in (("Bash", "git log", "run git log"),
                                ("WebSearch", "", "search the web"),
                                ("Bash", "pytest -q", "run pytest -q")):
        assert board.session_state(WAITING) is None
        assert board.permission_asked(wire.Permission(tool, target)) == PermissionWaiting(
            task=task, words=words)
        assert board.session_state(wire.SessionState("busy", None)) == PermissionAnswered(task)


def test_a_prompt_whose_tool_never_comes_is_announced_without_it():
    board = TaskBoard()
    assert board.session_state(WAITING) is None
    pending = board.prompt_pending
    assert board.prompt_timed_out(pending) == PermissionWaiting(task=None, words="use a tool")
    # Its request, late, is this prompt's: the next prompt doesn't get it.
    assert board.permission_asked(wire.Permission("Bash", "git log")) is None
    board.session_state(wire.SessionState("busy", None))
    assert board.session_state(WAITING) is None
    assert board.permission_asked(wire.Permission("Bash", "make")) == PermissionWaiting(
        task=None, words="run make")


def test_a_request_the_session_never_waits_on_is_dropped():
    board = TaskBoard()
    assert board.permission_asked(wire.Permission("Bash", "git log")) is None
    assert board.prompt_timed_out(board.prompt_pending) is None
    assert board.session_state(WAITING) is None
    assert board.permission_asked(wire.Permission("Bash", "make")) == PermissionWaiting(
        task=None, words="run make")


def test_other_waits_are_not_permission_prompts():
    board = TaskBoard()
    assert board.session_state(wire.SessionState("waiting", "dialog open")) is None
    assert board.session_state(wire.SessionState("idle", None)) is None


def test_spoken_keeps_prose_and_points_to_the_screen_for_code():
    answer = (
        "## Summary\n\nI added **two tests** to `tests/test_parser.py`:\n\n"
        "```python\ndef test_empty():\n    assert parse('') == []\n```\n\n"
        "- one for empty input\n- one for a trailing comma\n"
    )
    assert spoken(answer) == (
        "Summary. I added two tests to tests/test_parser.py: (code on screen) "
        "one for empty input. one for a trailing comma."
    )


def test_spoken_cuts_long_answers_at_a_word():
    text = spoken("word " * 400, limit=1200)
    assert len(text) <= 1201 and text.endswith("…")
    assert not text[:-1].endswith(" ")


def test_a_shell_command_is_named_only_when_it_is_short_and_plain():
    assert permission_words("Bash", "npm test") == "run npm test"
    assert permission_words("Bash", "cd /tmp/work && ls -la && git ls-files") == (
        "run a shell command")
    assert permission_words("Bash", "cat /etc/hosts") == "run a shell command"
    assert step_words((wire.ToolUse("Bash", "git add -A && git commit -m 'Add multiply'"),)) == (
        "ran a shell command")


def test_step_and_permission_words():
    assert step_words((wire.ToolUse("Edit", "/repo/src/app.ts"),
                       wire.ToolUse("Grep", "TODO"))) == "edited app.ts, searched for TODO"
    assert step_words((wire.ToolUse("mcp__github__create_pr", ""),)) == "used mcp__github__create_pr"
    assert permission_words("Write", "/repo/notes.md") == "write notes.md"
    assert permission_words("WebFetch", "https://example.com/a?b=c") == (
        "fetch a page from example.com")


def test_web_tools_are_named_as_a_person_would():
    assert permission_words("WebSearch", "") == "search the web"
    assert permission_words("WebSearch", "pytest fixtures") == "search the web for pytest fixtures"
    assert permission_words("WebFetch", "") == "fetch a web page"
    assert step_words((wire.ToolUse("WebSearch", ""),)) == "searched the web"
    assert step_words((wire.ToolUse("WebFetch", "https://docs.python.org/3/"),)) == (
        "fetched a page from docs.python.org")
