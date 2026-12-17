"""Long tasks and quiet stretches: the call stays open while Claude Code works, pauses when
nothing runs, resumes on speech or work, and keeps its context across Prism conversations.

The Desk's clock is a FakeClock the tests move; Prism's 300 s idle close is FakePrism.idle_close.
Each test asserts what Prism or the user receives: notes and replies in the conversation, the
audio Prism hears, the call's state on the page and in the band.
"""

import asyncio
import json

import pytest
from conftest import running_call
from fakes import FakeClock
from test_call import say, voice_task

from prism_voice import wire
from prism_voice.progress import PROGRESS_INSTRUCTION

SETTLE_S = 0.15  # Real time for the bridge's loops to act on a clock move.
CHUNK = 640  # 20 ms of 16 kHz PCM16, as the page sends it.
FAST = dict(answer_by_s=0.05, progress_check_s=0.01, quiet_s=1.0)


async def settle() -> None:
    await asyncio.sleep(SETTLE_S)


async def long_voice_task(call, clock: FakeClock) -> None:
    """The user asks for the slow check; it runs past its Partial answer."""
    await voice_task(call, "run the slow check", "call_1", "u1")
    call.desk.on_plugin_event(wire.TurnStep(
        turn="u1", text="", tools=(wire.ToolUse("Bash", "python3 -m pytest -q test_slow.py"),)))
    await call.prism.until(lambda: call.prism.answers("call_1"))
    [partial] = call.prism.answers("call_1")
    assert partial["answer"].startswith("Partial:")


async def pause(call) -> None:
    call.prism.idle_close()
    await call.page.wait_for(lambda m: m.get("type") == "status" and m["state"] == "paused")


def views(call) -> list[str]:
    seen = [view["voice"] for view in call.plugin.of("view")]
    return [v for i, v in enumerate(seen) if i == 0 or seen[i - 1] != v]


def logged(call, src: str, event: str) -> list[dict]:
    records = [json.loads(line) for line in call.log_path.read_text().splitlines()]
    return [r for r in records if r["src"] == src and r["event"] == event]


def speech(chunks: int) -> list[bytes]:
    """Loud, distinct 20 ms chunks: each one can be found in what Prism heard."""
    return [bytes([n % 251 + 1, 40]) * (CHUNK // 2) for n in range(chunks)]


# --- Keeping the conversation open while work runs ---------------------------------------------


async def test_a_long_task_sends_a_note_before_prism_would_close_the_call(monkeypatch, tmp_path):
    clock = FakeClock()
    async with running_call(monkeypatch, tmp_path, clock=clock, progress_line_every_s=None,
                            **FAST) as call:
        await long_voice_task(call, clock)
        notes = len(call.prism.system_notes())
        clock.advance(239)
        await settle()
        assert len(call.prism.system_notes()) == notes
        clock.advance(2)
        await call.prism.until(lambda: len(call.prism.system_notes()) == notes + 1)
        assert call.prism.system_notes()[-1] == (
            'Claude Code is working on "run the slow check", for 4 minutes so far. '
            "Latest: ran python3 -m pytest -q test_slow.py.")
        clock.advance(241)
        await call.prism.until(lambda: len(call.prism.system_notes()) == notes + 2)
        assert "for 8 minutes so far" in call.prism.system_notes()[-1]
        assert call.prism.proactive_replies() == []  # Notes only: Prism says nothing.


async def test_nothing_running_sends_no_note(monkeypatch, tmp_path):
    clock = FakeClock()
    # The result comes before the Partial is due, so it answers the delegation.
    async with running_call(monkeypatch, tmp_path, clock=clock,
                            **{**FAST, "answer_by_s": 20.0}) as call:
        await voice_task(call, "add a test", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Added it.", reason="answer"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        notes = len(call.prism.system_notes())
        for _ in range(10):
            clock.advance(100)
            await asyncio.sleep(0.03)
        await settle()
        assert len(call.prism.system_notes()) == notes
        assert call.prism.proactive_replies() == []


# --- Spoken progress lines ------------------------------------------------------------------------


async def test_a_progress_line_after_five_minutes_of_silence(monkeypatch, tmp_path):
    clock = FakeClock()
    async with running_call(monkeypatch, tmp_path, clock=clock, **FAST) as call:
        await long_voice_task(call, clock)
        clock.advance(299)
        await settle()
        assert call.prism.proactive_replies() == []
        clock.advance(2)
        await call.prism.until(lambda: call.prism.proactive_replies())
        [line] = call.prism.proactive_replies()
        assert line["response"]["prism_instruction"] == PROGRESS_INSTRUCTION
        assert call.prism.system_notes()[-1].startswith(
            'Claude Code is working on "run the slow check", for 5 minutes so far.')
        # The user speaks at 400 s: the next line waits for 5 minutes after that.
        clock.advance(99)
        say(call.prism, "item_how", "okay")
        call.prism.agent_said("resp_okay", "Sure.")
        await settle()
        clock.advance(299)
        await settle()
        assert len(call.prism.proactive_replies()) == 1
        clock.advance(2)
        await call.prism.until(lambda: len(call.prism.proactive_replies()) == 2)


async def test_progress_lines_off_says_nothing_but_still_keeps_the_call(monkeypatch, tmp_path):
    clock = FakeClock()
    async with running_call(monkeypatch, tmp_path, clock=clock, progress_line_every_s=None,
                            **FAST) as call:
        await long_voice_task(call, clock)
        notes = len(call.prism.system_notes())
        for _ in range(12):
            clock.advance(100)
            await asyncio.sleep(0.03)
        await settle()
        assert call.prism.proactive_replies() == []
        assert len(call.prism.system_notes()) >= notes + 4


# --- Pausing and resuming -------------------------------------------------------------------------


async def test_an_idle_close_with_nothing_running_pauses_and_does_not_reconnect(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, **FAST) as call:
        await pause(call)
        await asyncio.sleep(0.5)
        assert len(call.connections) == 1
        assert views(call)[-1] == "paused"
        assert call.plugin.of("view")[-1]["notice"] == "Paused while nothing runs. Speak to resume."
        [closed] = logged(call, "prism", "closed")
        assert closed == {**closed, "reason": "idle", "idle_timeout_s": 300.0}
        # Silence and room noise don't resume it.
        for _ in range(100):
            call.page.push(bytes([3, 0]) * (CHUNK // 2))
        await asyncio.sleep(0.3)
        assert len(call.connections) == 1


async def test_speech_resumes_a_paused_call_and_its_first_words_reach_prism(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, **FAST) as call:
        await pause(call)
        for _ in range(100):  # 2 s of silence: more than the pre-roll keeps.
            call.page.push(bytes(CHUNK))
        words = speech(50)
        for chunk in words:
            call.page.push(chunk)
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        resumed = call.connections[1]
        await resumed.until(lambda: len(resumed.audio) >= len(b"".join(words)))
        heard = bytes(resumed.audio)
        start = heard.find(b"".join(words))
        assert start >= 0  # Every word, the first chunk included, in order.
        assert start <= 32000  # At most a second of what came before.
        assert views(call)[-3:] == ["paused", "connecting", "listening"]


async def test_a_typed_prompt_resumes_a_paused_call(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, **FAST) as call:
        await pause(call)
        call.desk.on_plugin_event(wire.Typed("run the linter"))
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        resumed = call.connections[1]
        await resumed.until(lambda: resumed.system_notes())
        assert 'The user typed to Claude Code: "run the linter"' in resumed.system_notes()[0]


async def test_an_idle_close_while_work_runs_reconnects_and_the_result_is_announced(
        monkeypatch, tmp_path):
    clock = FakeClock()
    async with running_call(monkeypatch, tmp_path, clock=clock, **FAST) as call:
        await long_voice_task(call, clock)
        call.prism.idle_close()  # A Prism whose idle timeout is shorter than the keepalive.
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        assert "paused" not in views(call)
        resumed = call.connections[1]
        await call.page.wait_for(lambda m: m.get("type") == "status" and m["state"] == "listening"
                                 and len(call.connections) == 2)
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="The slow check passed.",
                                                 reason="answer"))
        clock.advance(2)
        await resumed.until(lambda: resumed.proactive_replies())
        assert any('Claude Code finished "run the slow check": The slow check passed.' in note
                   for note in resumed.system_notes())


async def test_a_notice_while_paused_resumes_the_call_and_is_said(monkeypatch, tmp_path):
    clock = FakeClock()
    async with running_call(monkeypatch, tmp_path, clock=clock, **FAST) as call:
        await pause(call)
        # A turn no one asked for by voice or typing (a background task's notification).
        call.desk.on_plugin_event(wire.TurnStarted(turn="u7", task=None, text=""))
        await asyncio.sleep(0.2)
        assert len(call.connections) == 1  # It alone doesn't need Prism.
        call.desk.on_plugin_event(wire.Permission(tool="Bash", target="make clean"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        resumed = call.connections[1]
        await call.page.wait_for(lambda m: m.get("type") == "status" and m["state"] == "listening"
                                 and len(call.connections) == 2)
        clock.advance(2)
        await resumed.until(lambda: resumed.proactive_replies())
        assert "run make clean" in resumed.proactive_replies()[0]["response"]["prism_instruction"]


# --- Context across conversations -----------------------------------------------------------------


async def test_the_new_conversation_starts_with_what_was_said_before(monkeypatch, tmp_path):
    # The result comes before the Partial is due, so it answers the delegation.
    async with running_call(monkeypatch, tmp_path, **{**FAST, "answer_by_s": 20.0}) as call:
        await voice_task(call, "run the slow check", "call_1", "u1")
        call.prism.agent_said("resp_on_it", "Claude Code is on it.")
        await settle()
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", reason="answer",
                                                 answer="The slow check passed in 11 minutes."))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        await settle()
        await pause(call)
        for chunk in speech(20):
            call.page.push(chunk)
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        resumed = call.connections[1]
        await resumed.until(lambda: resumed.system_notes() and resumed.audio)
        recap = resumed.system_notes()[0]
        assert recap == (
            "The connection was renewed. Earlier in this call, oldest first:\n"
            '- The user said: "run the slow check"\n'
            '- You said: "Claude Code is on it."\n'
            '- Claude Code finished "run the slow check": The slow check passed in 11 minutes.\n'
            "Use this to answer questions about it. Don't repeat it unless asked.")
        # Before the words that resumed the call: Prism has it when it answers them.
        sent = [kind for kind in resumed.order if kind != "session.update"]
        assert sent[0] == "conversation.item.create"
        assert "input_audio_buffer.append" in sent[1:]


@pytest.mark.parametrize(("delegation", "opener"), [("client", {"type": "none"}), ("tool", None)])
async def test_every_client_delegation_conversation_turns_off_prisms_barge_in_opener(
        monkeypatch, tmp_path, delegation, opener):
    # Prism opens a reply after the user cut one off with "Okay." or "Hmm." unless the
    # conversation's first update turns that off, so a resumed conversation must say it again.
    # Tool mode leaves the setting out: it is for Prisms older than it.
    async with running_call(monkeypatch, tmp_path, delegation=delegation, **FAST) as call:
        await pause(call)
        call.desk.on_plugin_event(wire.Typed("run the linter"))
        async with asyncio.timeout(3):
            while len(call.connections) < 2:
                await asyncio.sleep(0.01)
        await call.connections[1].next_sent("session.update")
        for conversation in call.connections:
            assert conversation.settings.get("barge_in_opener") == opener


# --- Ending the call --------------------------------------------------------------------------------


async def test_a_call_the_user_ended_stays_ended_after_an_idle_close(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, **FAST) as call:
        await voice_task(call, "write a long tutorial", "call_1", "u1")
        # While work runs, the first end_call asks; the second ends the call.
        for n in (2, 3):
            call.prism.tool_call(f"resp_{n}", f"tool_{n}", "end_call", {})
            await call.prism.tool_output_for(f"tool_{n}")
        call.prism.idle_close()  # Before the goodbye: work runs, yet nothing reopens the call.
        await asyncio.wait_for(call.desk.ended.wait(), 3)
        await asyncio.sleep(0.3)
        assert len(call.connections) == 1
        assert "paused" not in views(call)
        assert call.plugin.of("view")[-1]["notice"] == "You ended the call."
