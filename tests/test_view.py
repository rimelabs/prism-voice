"""The band's view: one owner (Panel), sent to the plugin whenever it changes."""

from fakes import FakePlugin

from prism_voice import wire
from prism_voice.tasks import TaskBoard
from prism_voice.view import TIP_EVERY_S, TIP_FIRST_S, TIP_SHOWN_S, Panel, Tip

URL = "http://localhost:8790/t0ken/"


def views(plugin: FakePlugin) -> list[dict]:
    return plugin.of("view")


def test_the_first_view_says_where_the_page_is():
    plugin = FakePlugin()
    Panel(plugin).page_served(URL, wire.Reach.REMOTE)
    assert views(plugin) == [{"type": "view", "voice": "waiting for page", "muted": False,
                              "work": "idle", "task": "", "page": URL, "reach": "remote",
                              "notice": "", "tip": ""}]


def test_an_unchanged_view_is_not_sent_again():
    plugin = FakePlugin()
    panel = Panel(plugin)
    panel.page_served(URL, wire.Reach.WINDOW)
    panel.call(wire.Voice.LISTENING)
    panel.call(wire.Voice.LISTENING)
    panel.mute(False)
    assert [view["voice"] for view in views(plugin)] == ["waiting for page", "listening"]


def test_work_follows_the_board():
    plugin = FakePlugin()
    panel = Panel(plugin)
    board = TaskBoard()
    board.typed("run the tests")
    board.turn_started(wire.TurnStarted(turn="u1", task=None, text="run the tests"))
    panel.work_from(board)
    board.permission_asked(wire.Permission(tool="Bash", target="npm test"))
    board.session_state(wire.SessionState("waiting", "permission prompt"))
    panel.work_from(board)
    board.session_state(wire.SessionState("busy", None))
    board.turn_ended(wire.TurnEnded(turn="u1", answer="All green.", reason="answer"))
    panel.work_from(board)
    assert [(view["work"], view["task"]) for view in views(plugin)] == [
        ("working", "run the tests"), ("confirm", "run the tests"), ("idle", "")]


def test_a_long_request_is_cut_for_the_band():
    plugin = FakePlugin()
    panel = Panel(plugin)
    board = TaskBoard()
    board.typed("refactor " * 40)
    board.turn_started(wire.TurnStarted(turn="u1", task=None, text="refactor " * 40))
    panel.work_from(board)
    task = views(plugin)[-1]["task"]
    assert len(task) <= 80 and task.endswith("…")


def test_speaking_shows_only_on_a_live_call():
    plugin = FakePlugin()
    panel = Panel(plugin)
    panel.call(wire.Voice.CONNECTING)
    panel.playing(True)  # Audio left over from a call that is reconnecting: still connecting.
    panel.call(wire.Voice.LISTENING)
    panel.playing(True)
    panel.playing(False)
    assert [view["voice"] for view in views(plugin)] == [
        "connecting", "listening", "speaking", "listening"]


def test_a_closed_call_says_why_and_a_new_one_clears_it():
    plugin = FakePlugin()
    panel = Panel(plugin)
    panel.call(wire.Voice.CLOSED, notice="Prism refused the Rime API key.")
    panel.call(wire.Voice.CONNECTING)
    assert [(view["voice"], view["notice"]) for view in views(plugin)] == [
        ("closed", "Prism refused the Rime API key."), ("connecting", "")]


def test_a_closed_call_keeps_saying_why_after_its_page_leaves():
    plugin = FakePlugin()
    panel = Panel(plugin)
    panel.call(wire.Voice.LISTENING)
    panel.page_left()
    panel.call(wire.Voice.CLOSED, notice="Prism refused the Rime API key.")
    panel.page_left()
    assert [(view["voice"], view["notice"]) for view in views(plugin)] == [
        ("listening", ""), ("waiting for page", ""),
        ("closed", "Prism refused the Rime API key.")]


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def tips_shown(plugin: FakePlugin) -> list[str]:
    """Each tip as the band got it, in order; "" where a view had none."""
    shown = [view["tip"] for view in views(plugin)]
    return [tip for index, tip in enumerate(shown) if index == 0 or tip != shown[index - 1]]


def live_panel() -> tuple[FakePlugin, Panel, Clock]:
    plugin, clock = FakePlugin(), Clock()
    panel = Panel(plugin, clock)
    panel.call(wire.Voice.LISTENING)
    return plugin, panel, clock


def run_for(panel: Panel, clock: Clock, seconds: float) -> None:
    for _ in range(int(seconds)):
        clock.now += 1
        panel.tick()


def test_a_live_call_shows_one_tip_at_a_time_in_turn():
    plugin, panel, clock = live_panel()
    run_for(panel, clock, TIP_FIRST_S - 1)
    assert tips_shown(plugin) == [""]  # Not at the start of the call.
    run_for(panel, clock, 1 + TIP_SHOWN_S + TIP_EVERY_S + TIP_SHOWN_S + TIP_EVERY_S)
    assert tips_shown(plugin) == ["", Tip.VOICE.value, "", Tip.SPEED.value, "", Tip.VOICE.value]


def test_no_tip_while_claude_code_works():
    plugin, panel, clock = live_panel()
    board = TaskBoard()
    board.typed("run the tests")
    board.turn_started(wire.TurnStarted(turn="u1", task=None, text="run the tests"))
    panel.work_from(board)
    run_for(panel, clock, TIP_FIRST_S + TIP_EVERY_S)
    assert tips_shown(plugin) == [""]


def test_a_tip_the_user_acted_on_shows_no_more():
    plugin, panel, clock = live_panel()
    run_for(panel, clock, TIP_FIRST_S)
    assert views(plugin)[-1]["tip"] == Tip.VOICE.value
    panel.tip_acted_on(Tip.VOICE)  # Gone at once.
    assert views(plugin)[-1]["tip"] == ""
    run_for(panel, clock, 3 * (TIP_EVERY_S + TIP_SHOWN_S))
    assert set(tips_shown(plugin)) == {"", Tip.VOICE.value, Tip.SPEED.value}
    assert tips_shown(plugin).count(Tip.VOICE.value) == 1
