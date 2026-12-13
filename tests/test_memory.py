"""Prism remembers earlier calls and Claude Code sessions in the same project.

Each test asserts what Prism receives: the instructions of its first session.update and the
note that opens the conversation, or the voice it starts with.
"""

import asyncio
import json
import os
import re
import stat
import time

from conftest import running_call
from test_call import say, voice_task

from prism_voice import wire
from prism_voice.__main__ import memory_places
from prism_voice.conversation import VOICE_HEADER
from prism_voice.instructions import (
    GREETING_INSTRUCTION,
    ONLY_THIS_CALL,
    WITH_MEMORY,
    DelegationMode,
    prism_instructions,
)
from prism_voice.memory import (
    CALLS_HEADER,
    HEADER,
    INDEX_HEADER,
    PAST_CHARS,
    SESSIONS_HEADER,
    MemoryPlaces,
)

DAY_S = 24 * 3600
NOW_SESSION = "00000000-0000-4000-8000-000000000000"


def entry(kind: str, content, **fields) -> str:
    """One transcript line, as Claude Code writes it."""
    return json.dumps({"parentUuid": None, "isSidechain": False, "type": kind,
                       "message": {"role": kind, "content": content}, **fields},
                      separators=(",", ":"))


def text(words: str) -> list[dict]:
    return [{"type": "text", "text": words}]


def write_session(folder, number: int, lines: list[str], age_s: float = 0.0) -> None:
    path = folder / f"00000000-0000-4000-8000-{number:012d}.jsonl"
    path.write_text("\n".join(lines) + "\n")
    stamp = time.time() - age_s
    os.utime(path, (stamp, stamp))


def places(tmp_path, project="/work/calc", index: str | None = None) -> MemoryPlaces:
    sessions = tmp_path / "claude" / "projects" / "-work-calc"
    sessions.mkdir(parents=True, exist_ok=True)
    transcript = sessions / f"{NOW_SESSION}.jsonl"
    transcript.write_text(entry("user", "this session's own prompt") + "\n")
    claude_memory = None
    if index is not None:
        claude_memory = sessions / "memory" / "MEMORY.md"
        claude_memory.parent.mkdir(exist_ok=True)
        claude_memory.write_text(index)
    return MemoryPlaces(store=tmp_path / "data", project=project, transcript=transcript,
                        claude_memory=claude_memory)


def memory_block(instructions: str) -> str:
    return instructions[instructions.index(HEADER):] if HEADER in instructions else ""


async def test_prism_is_told_earlier_sessions_prompts_and_final_replies_and_claude_codes_notes(
        monkeypatch, tmp_path):
    where = places(tmp_path, index=(
        "# Memory\n"
        "- [Calculator rounds to 2 places](rounding.md) — the user asked for it\n"))
    folder = where.transcript.parent
    write_session(folder, 1, [
        entry("user", "add a divide function"),
        entry("assistant", text("I'll look at calc.py first.")),
        entry("assistant", [{"type": "tool_use", "id": "t1", "name": "Read",
                             "input": {"file_path": "calc.py"}}]),
        entry("user", [{"type": "tool_result", "tool_use_id": "t1",
                        "content": "def secret_tool_output(): pass"}]),
        entry("assistant", text("Added divide:\n\n```python\ndef divide(a, b):\n    return a / b"
                                "\n```\nIt refuses division by zero.")),
    ], age_s=2 * DAY_S)
    write_session(folder, 2, [
        entry("user", "<command-name>/prism</command-name>"),
        entry("user", "<local-command-caveat>Caveat</local-command-caveat>", isMeta=True),
        entry("user", f"{VOICE_HEADER}\nUser: add unit conversions\nVoice assistant: Which?\n"
                      "User: feet to meters"),
        entry("assistant", text("Added feet to meters, with a test.")),
        entry("user", "[Request interrupted by user]"),
        json.dumps({"type": "api-request-blob", "message": {"role": "user",
                    "content": "the system prompt"}}, separators=(",", ":")),
    ], age_s=60)

    async with running_call(monkeypatch, tmp_path, memory=where) as call:
        instructions = call.prism.settings["instructions"]

    assert instructions == prism_instructions(DelegationMode.CLIENT, memory_block(instructions))
    assert WITH_MEMORY in instructions and ONLY_THIS_CALL not in instructions
    assert memory_block(instructions) == (
        f"{HEADER}\n"
        f"{SESSIONS_HEADER}\n"
        '- Today, in Claude Code: the user asked: "add unit conversions feet to meters"; Claude '
        'Code answered: "Added feet to meters, with a test."\n'
        '- 2 days ago, in Claude Code: the user asked: "add a divide function"; Claude Code '
        'answered: "Added divide: It refuses division by zero."\n'
        f"{INDEX_HEADER}\n"
        "- Calculator rounds to 2 places — the user asked for it")


async def test_a_call_is_remembered_and_told_to_prism_at_the_next_prism(monkeypatch, tmp_path):
    where = places(tmp_path)
    # The call's session: its voice request is a prompt there too, and is told once.
    write_session(where.transcript.parent, 1, [
        entry("user", "add a multiply function"), entry("assistant", text("Added multiply."))])
    async with running_call(monkeypatch, tmp_path, memory=where) as call:
        await voice_task(call, "add a multiply function", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Added multiply.",
                                                 reason="answer"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        call.prism.agent_said("resp_result", "Multiply is in, and its test passes.")
        await voice_task(call, "write a README", "call_2", "u2")
        call.prism.tool_call("resp_voice", "tool_1", "set_voice", {"voice": "lyra", "speed": 1.1})
        await call.prism.tool_output_for("tool_1")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u2", answer="", reason="aborted"))
        call.desk.on_plugin_event(wire.Suggested("run the tests"))

    [stored] = (where.store / "memory").iterdir()
    assert stored.name == "-work-calc.json"
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert stat.S_IMODE(stored.parent.stat().st_mode) == 0o700

    async with running_call(monkeypatch, tmp_path / "second", memory=where) as call:
        session = call.prism.settings
        call.page.push({"type": "can_play"})
        await call.prism.until(lambda: call.prism.proactive_replies())
        greeting = call.prism.proactive_replies()[0]["response"]["prism_instruction"]

    assert memory_block(session["instructions"]) == (
        f"{HEADER}\n"
        f"{CALLS_HEADER}\n"
        '- Today, by voice: left unfinished: "write a README"; it was stopped before it '
        "finished.\n"
        '- Today, by voice: the user asked Claude Code: "add a multiply function"; you told '
        'them: "Multiply is in, and its test passes."\n'
        "- The user chose the voice lyra at speed 1.1; you speak so now.")
    assert (session["voice"], session["speed"]) == ("lyra", 1.1)
    assert greeting == GREETING_INSTRUCTION


async def test_a_pause_writes_the_call_down_and_the_resumed_call_is_not_told_it_as_earlier(
        monkeypatch, tmp_path):
    where = places(tmp_path)
    async with running_call(monkeypatch, tmp_path, memory=where) as call:
        await voice_task(call, "add a power function", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Added power.",
                                                 reason="answer"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        call.prism.idle_close()
        await call.page.wait_for(lambda m: m.get("state") == "paused")
        stored = json.loads((where.store / "memory" / "-work-calc.json").read_text())
        assert [r["asked"] for r in stored["calls"][0]["requests"]] == ["add a power function"]

        call.desk.on_plugin_event(wire.Typed("what's next?"))  # Resumes the call.
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.02)
        await call.connections[1].next_sent("session.update")
        # The recap note tells the renewed conversation about this call; memory doesn't.
        assert HEADER not in call.connections[1].settings["instructions"]


async def test_the_memory_and_the_sessions_history_share_one_budget_cut_at_whole_lines(
        monkeypatch, tmp_path):
    long = " ".join(["word"] * 400)
    where = places(tmp_path, index="".join(f"- note {n:03d} about the calculator\n"
                                           for n in range(200)))
    for number in range(1, 6):
        write_session(where.transcript.parent, number, [
            line for exchange in range(6) for line in (
                entry("user", f"session {number} prompt {exchange} {'x' * 100}"),
                entry("assistant", text(f"session {number} reply {exchange} {'y' * 200}")))
        ], age_s=(10 - number) * 3600)
    calls = [{"started": f"2026-01-0{n}T10:00:00+00:00", "ended": f"2026-01-0{n}T11:00:00+00:00",
              "requests": [{"asked": f"call {n} request {r} {'z' * 100}", "state": "done",
                            "outcome": f"call {n} outcome {r}"} for r in range(6)],
              "offered": "", "voice": None, "speed": None} for n in range(5, 0, -1)]
    (where.store / "memory").mkdir(parents=True)
    (where.store / "memory" / "-work-calc.json").write_text(
        json.dumps({"project": "/work/calc", "calls": calls}))
    history = wire.SessionHistory(tuple(
        wire.PastMessage("user" if n % 2 == 0 else "assistant", f"message {n:02d} {long}")
        for n in range(60)))

    async with running_call(monkeypatch, tmp_path, memory=where, before_call=[history]) as call:
        call.page.push({"type": "can_play"})
        await call.prism.until(lambda: call.prism.proactive_replies())
        block = memory_block(call.prism.settings["instructions"])
        [note] = call.prism.system_notes()

    history_lines = [line[2:] for line in note.splitlines() if line.startswith("- ")]
    assert len(block) + sum(len(line) for line in history_lines) <= PAST_CHARS
    assert len(block) >= PAST_CHARS // 2 - 300  # Memory gets about half against a long history.
    assert "message 59" in history_lines[-1]  # The history keeps its newest.
    bullets = [line for line in block.splitlines() if line.startswith("- ")]
    # Every line whole: no line was cut short, each ends as it was written.
    assert "…" not in block
    assert all(re.search(r'(outcome \d|y)"$|calculator$', line) for line in bullets), bullets
    # Newest first in each section, and each section has its share.
    assert '"call 5 request 5' in bullets[0]
    assert not any("call 1 " in line for line in bullets)
    sessions = [line for line in bullets if "in Claude Code" in line]
    assert sessions and "session 5 prompt 5" in sessions[0]
    assert any(line.startswith("note 000") for line in (b[2:] for b in bullets))


async def test_a_project_with_no_memory_gets_todays_instructions(monkeypatch, tmp_path):
    # No earlier call, session or notes: nothing to invent from, and "where were we?" still
    # goes to Claude Code.
    async with running_call(monkeypatch, tmp_path, memory=places(tmp_path)) as call:
        instructions = call.prism.settings["instructions"]
        await voice_task(call, "add a test", "call_1", "u1")
    assert instructions == prism_instructions(DelegationMode.CLIENT)
    assert ONLY_THIS_CALL in instructions and HEADER not in instructions


async def test_memory_off_reads_nothing_and_writes_nothing(monkeypatch, tmp_path):
    where = places(tmp_path)
    write_session(where.transcript.parent, 1, [entry("user", "add a divide function")])
    env = {"PRISM_VOICE_PROJECT": "/work/calc", "PRISM_VOICE_TRANSCRIPT": str(where.transcript),
           "PRISM_VOICE_DATA_DIR": str(where.store)}
    monkeypatch.setenv("PRISM_VOICE_DATA_DIR", str(where.store))
    assert memory_places(env) == MemoryPlaces(store=where.store, project="/work/calc",
                                              transcript=where.transcript)
    off = memory_places({**env, "PRISM_VOICE_MEMORY": "false"})
    assert off is None

    async with running_call(monkeypatch, tmp_path, memory=off) as call:
        instructions = call.prism.settings["instructions"]
        say(call.prism, "item_0", "hello")
        await voice_task(call, "add a test", "call_1", "u1")
        call.prism.tool_call("resp_voice", "tool_1", "set_voice", {"voice": "lyra"})
        await call.prism.tool_output_for("tool_1")
    assert instructions == prism_instructions(DelegationMode.CLIENT)
    assert not (where.store / "memory").exists()
