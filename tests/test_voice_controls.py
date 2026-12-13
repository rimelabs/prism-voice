"""The call's own controls, by voice: ending the call, and changing the voice or its speed.

As in test_call, each test drives the fakes on their wires and asserts what the other side
receives: the page's status, the band's view, the events Prism reads.
"""

import asyncio

from conftest import running_call
from fakes import FakePage, FakePrism
from rimelabs_sdk import Rime
from rimelabs_sdk.realtime import _client as realtime_client
from test_call import say, voice_task
from test_view import Clock

from prism_voice import wire
from prism_voice.call import VoiceCall
from prism_voice.eventlog import EventLog
from prism_voice.view import TIP_EVERY_S, TIP_FIRST_S, Tip

ENDED = {"type": "status", "state": "ended",
         "detail": "You ended the call. Run /prism in Claude Code to talk again."}


def page_ended(call) -> bool:
    return ENDED in call.page.shown


async def end_call(call, response: str, tool: str) -> str:
    call.prism.tool_call(response, tool, "end_call", {})
    return (await call.prism.tool_output_for(tool))["item"]["output"]


async def test_end_call_when_idle_ends_the_call_after_the_goodbye_has_played(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "OK, let's stop here.")
        output = await end_call(call, "resp_1", "tool_1")
        assert output.startswith("The call ends after this reply.")
        call.prism.end_response("resp_1")
        call.prism.agent_spoke("resp_bye", audio_ms=300)  # "Okay, bye for now."
        opened = await call.page.wait_for(lambda m: m["type"] == "audio.open")
        await asyncio.sleep(0.3)
        # Not while the goodbye is still playing: closing the page cuts it off.
        assert not page_ended(call) and not call.desk.ended.is_set()
        call.page.push({"type": "played", "output": opened["output"], "played_ms": 300})
        await call.page.wait_for(lambda m: m == ENDED)
        await asyncio.wait_for(call.desk.ended.wait(), 3)
        view = call.plugin.of("view")[-1]
        assert (view["voice"], view["notice"]) == ("closed", "You ended the call.")
        # The call let go of Prism: the conversation is closed.
        await call.prism.until(lambda: call.prism.closed)


async def test_end_call_while_claude_code_works_asks_first_and_a_yes_ends_it(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "write a long tutorial", "call_1", "u1")
        say(call.prism, "item_2", "OK, let's stop here.")
        output = await end_call(call, "resp_2", "tool_2")
        assert output == ('Not ended: Claude Code is still working on "write a long tutorial". '
                          "Ask the user if they want to end the call anyway; the work goes on "
                          "in the terminal. If they say yes, call end_call again.")
        call.prism.end_response("resp_2")
        await asyncio.sleep(0.5)
        assert not page_ended(call) and not call.desk.ended.is_set()
        assert call.plugin.of("abort") == []  # The work goes on either way.

        say(call.prism, "item_3", "Yes, end the call.")
        output = await end_call(call, "resp_3", "tool_3")
        assert output.startswith("The call ends after this reply.")
        call.prism.end_response("resp_3")  # The goodbye is the reply that continues the round.
        await call.page.wait_for(lambda m: m == ENDED)
        assert call.plugin.of("abort") == []


async def test_a_goodbye_that_never_comes_still_ends_the_call(monkeypatch, tmp_path):
    import prism_voice.call as call_module

    monkeypatch.setattr(call_module, "GOODBYE_CAP_S", 0.5)
    async with running_call(monkeypatch, tmp_path) as call:
        await end_call(call, "resp_1", "tool_1")
        # The round never closes, so no goodbye reply starts.
        await call.page.wait_for(lambda m: m == ENDED, timeout=3)


async def test_set_voice_changes_the_voice_and_speed_from_the_next_reply(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.tool_call("resp_1", "tool_1", "set_voice", {"voice": "Lyra", "speed": 1.6})
        output = (await call.prism.tool_output_for("tool_1"))["item"]["output"]
        update = call.prism.sent_of("session.update")[-1]["session"]
        # Only what changes, and a speed past Prism's range is its fastest.
        assert update == {"voice": "lyra", "speed": 1.3}
        assert output == ("Done: from now on you speak as lyra at speed 1.3. Say one short line "
                          "in the new voice.")


async def test_the_voice_it_already_speaks_in_changes_nothing_and_prism_is_told_to_pick_another(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.tool_call("resp_1", "tool_1", "set_voice", {"voice": "lyra", "speed": 1.1})
        await call.prism.tool_output_for("tool_1")
        updates = len(call.prism.sent_of("session.update"))
        call.prism.tool_call("resp_2", "tool_2", "set_voice", {"voice": "Lyra", "speed": 1.1})
        output = (await call.prism.tool_output_for("tool_2"))["item"]["output"]
        assert output == ("Nothing changed: you already speak as lyra at speed 1.1. For a "
                          "different voice, call set_voice again with another one from its list.")
        assert len(call.prism.sent_of("session.update")) == updates


async def test_the_band_stops_tipping_what_the_user_has_done(monkeypatch, tmp_path):
    clock = Clock()
    async with running_call(monkeypatch, tmp_path, clock=clock) as call:
        call.desk.panel.call(wire.Voice.LISTENING)
        call.prism.tool_call("resp_1", "tool_1", "set_voice", {"speed": 1.2})
        await call.prism.tool_output_for("tool_1")
        for _ in range(int(3 * (TIP_FIRST_S + TIP_EVERY_S))):
            clock.now += 1
            call.desk.panel.tick()
        tips = {view["tip"] for view in call.plugin.of("view")}
        assert tips == {"", Tip.VOICE.value}  # Speed was changed: its tip never shows.


async def test_an_unknown_voice_changes_nothing_and_prism_is_told_to_offer_others(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.tool_call("resp_1", "tool_1", "set_voice", {"voice": "banana"})
        output = (await call.prism.tool_output_for("tool_1"))["item"]["output"]
        assert output == ("Nothing changed: there is no voice named banana. Offer the user a few "
                          "from set_voice's list.")
        assert call.desk.speech.voice is None


async def test_a_chosen_voice_holds_for_the_next_page_too(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.tool_call("resp_1", "tool_1", "set_voice", {"voice": "orion", "speed": 0.9})
        await call.prism.tool_output_for("tool_1")
        desk = call.desk

    # The page was closed and opened again: a new call, on the same Desk.
    prism = FakePrism()

    async def connect(endpoint, **kwargs):
        return prism

    monkeypatch.setattr(realtime_client, "connect", connect)
    page = FakePage()
    log = EventLog(tmp_path / "logs2", "test")
    async with Rime(api_key="local") as rime:
        runner = asyncio.create_task(VoiceCall(desk.settings, desk, page, rime, log).run())
        first = await prism.next_sent("session.update")
        page.close()
        await asyncio.wait_for(runner, 5)
    log.close()
    assert (first["session"]["voice"], first["session"]["speed"]) == ("orion", 0.9)


async def test_prism_is_offered_end_call_and_set_voice_with_the_voices_it_can_pick(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        tools = {tool["function"]["name"]: tool["function"] for tool in call.prism.settings["tools"]}
        assert "stop_claude_code" in tools["end_call"]["description"]
        for voice in ("astra", "aurora", "brando", "lyra"):
            assert voice in tools["set_voice"]["description"]
        assert "marielle" not in tools["set_voice"]["description"]
