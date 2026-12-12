"""The JSON lines between the plugin (TypeScript, inside Claude Code) and the bridge.

The lines here are spelled exactly as hooks/register.ts writes them; if either side changes a
field name, these tests and register.test.ts disagree.
"""

import json

import pytest

from prism_voice import wire


def test_typed_line():
    assert wire.parse_event('{"type":"typed","text":"run the tests"}') == wire.Typed("run the tests")


def test_turn_started_with_and_without_a_task():
    voice = wire.parse_event('{"type":"turn.started","turn":"u1","task":"t1","text":"fix it"}')
    typed = wire.parse_event('{"type":"turn.started","turn":"u2","task":null,"text":"ls"}')
    assert voice == wire.TurnStarted(turn="u1", task="t1", text="fix it")
    assert typed == wire.TurnStarted(turn="u2", task=None, text="ls")


def test_turn_step_carries_its_tools():
    line = ('{"type":"turn.step","turn":"u1","text":"Running the tests.",'
            '"tools":[{"name":"Bash","target":"npm test"},{"name":"Read","target":"src/a.ts"}]}')
    assert wire.parse_event(line) == wire.TurnStep(
        turn="u1", text="Running the tests.",
        tools=(wire.ToolUse("Bash", "npm test"), wire.ToolUse("Read", "src/a.ts")),
    )


def test_turn_ended_reasons():
    line = '{"type":"turn.ended","turn":"u1","answer":"Done.","reason":"aborted"}'
    assert wire.parse_event(line) == wire.TurnEnded(turn="u1", answer="Done.", reason="aborted")


def test_permission_and_state():
    assert wire.parse_event('{"type":"permission","tool":"Bash","target":"rm -rf build"}') == (
        wire.Permission(tool="Bash", target="rm -rf build"))
    waiting = '{"type":"state","status":"waiting","waiting_for":"permission prompt"}'
    assert wire.parse_event(waiting) == wire.SessionState("waiting", "permission prompt")
    assert wire.parse_event('{"type":"state","status":"busy"}') == wire.SessionState("busy", None)


def test_open_window():
    assert wire.parse_event('{"type":"open"}') == wire.OpenWindow()


@pytest.mark.parametrize("line", [
    '{"type":"turn.begun","turn":"u1"}',          # an unknown type
    '{"type":"turn.ended","turn":"u1"}',          # a missing field
    '{"type":"turn.ended","turn":"u1","answer":"x","reason":"later"}',  # an unknown reason
    '{"type":"typed","text":5}',                   # a field of the wrong type
    'not json',
    '["typed"]',
])
def test_anything_unreadable_is_refused(line):
    with pytest.raises(wire.WireError):
        wire.parse_event(line)


def test_commands_are_one_line_each():
    lines = [
        wire.encode(wire.Ready(url="http://127.0.0.1:5000/abc/")),
        wire.encode(wire.Submit(task="t1", text="fix it\nand test it")),
        wire.encode(wire.Abort(turn="u1")),
        wire.encode(wire.Status(text="prism: listening")),
    ]
    assert all("\n" not in line for line in lines)
    assert [json.loads(line) for line in lines] == [
        {"type": "ready", "url": "http://127.0.0.1:5000/abc/"},
        {"type": "submit", "task": "t1", "text": "fix it\nand test it"},
        {"type": "abort", "turn": "u1"},
        {"type": "status", "text": "prism: listening"},
    ]
