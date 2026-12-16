"""The bridge between Prism and the user's Claude Code session.

Each test drives the fakes on their own wires (Prism's events, the plugin's events) and asserts
what the other side receives: the commands the plugin reads, the events Prism reads.
"""

import asyncio
import json

import pytest
from conftest import running_call

from prism_voice import wire
from prism_voice.conversation import VOICE_HEADER

QUIET_S = 0.3


def say(prism, item: str, text: str) -> None:
    prism.user_started(item)
    prism.user_said(item, text)


async def voice_task(call, text: str, delegation: str, turn: str) -> dict:
    """The user says text, Prism delegates, the plugin submits it and Claude Code starts it."""
    say(call.prism, f"item_{delegation}", text)
    call.prism.delegate(f"resp_{delegation}", delegation)
    submits = len(call.plugin.of("submit"))
    submit = await call.plugin.next("submit", submits + 1)
    call.desk.on_plugin_event(wire.TurnStarted(turn=turn, task=submit["task"], text=submit["text"]))
    return submit


async def quiet() -> None:
    await asyncio.sleep(QUIET_S)


async def test_first_update_turns_on_client_delegation(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        session = call.prism.settings
        assert session["delegation"]["type"] == "client"
        assert session["delegation"]["client"] == {"timeout_ms": 300000}
        names = {tool["function"]["name"] for tool in session["tools"]}
        assert names == {"check_claude_code", "stop_claude_code", "end_call", "set_voice"}
        # Its reply to the tool's output says the work stopped; a line before it would repeat it.
        assert ("call stop_claude_code right away, without saying anything first"
                in session["instructions"])


@pytest.mark.parametrize("delegation", ["client", "tool"])
async def test_prism_is_told_claude_code_can_search_the_web_and_can_you_is_a_request(
        monkeypatch, tmp_path, delegation):
    # Prism is trained as a voice assistant that can't browse: told only about code, it
    # answered "can you search the web for…" with no.
    async with running_call(monkeypatch, tmp_path, delegation=delegation) as call:
        instructions = call.prism.settings["instructions"]
        assert "Claude Code can read, write and run code" in instructions
        assert "search the web and read web pages" in instructions
        assert ('"Can you…?" about something Claude Code can do is a request: say yes and hand '
                "it over. Never say you can't do something Claude Code can do.") in instructions


@pytest.mark.parametrize("delegation", ["client", "tool"])
async def test_prism_is_told_questions_about_the_project_go_to_claude_code(
        monkeypatch, tmp_path, delegation):
    # Asked "where did we leave off?" in a fresh session, Prism said it had no record of
    # earlier work; the status tool's "It has not run anything yet" seemed to agree.
    async with running_call(monkeypatch, tmp_path, delegation=delegation) as call:
        session = call.prism.settings
        assert ("- You know only what was said in this call. Questions about the project are "
                "requests too: what was done before, where the work was left, what's left to "
                "do, what a file does. Hand them to Claude Code, which reads the code and its "
                "git history. Never say there is no record of earlier work.\n"
                ) in session["instructions"]
        check = next(tool["function"] for tool in session["tools"]
                     if tool["function"]["name"] == "check_claude_code")
        assert check["description"].endswith(
            "It knows nothing of the project's earlier work: hand questions about that to "
            "Claude Code.")
        call.prism.tool_call("resp_1", "tool_1", "check_claude_code", {})
        output = (await call.prism.tool_output_for("tool_1"))["item"]["output"]
        assert output == ("Claude Code is idle. Nothing has run in this call yet. That says "
                          "nothing about the project's earlier work: hand questions about that "
                          "to Claude Code.")


async def test_prism_is_told_to_hand_over_a_request_added_while_claude_code_works(monkeypatch,
                                                                                 tmp_path):
    # With a hand-off still open, Prism answered "Actually, add feet to meters too." with
    # "Got it, feet to meters as well." and handed nothing over. Tool mode has no open hand-off:
    # its tool is answered at once.
    line = ("- If the user adds to or changes a request while Claude Code is still working, call "
            "call_expert with expert-1 again, even when it sounds like part of the same request. "
            "Never say you'll add something without handing it over. Small talk and questions "
            "about how the work is going are not new requests.\n")
    async with running_call(monkeypatch, tmp_path) as call:
        assert line in call.prism.settings["instructions"]
    async with running_call(monkeypatch, tmp_path, delegation="tool") as call:
        assert "call_expert" not in call.prism.settings["instructions"]


async def test_prism_offers_its_voice_and_speed_when_asked_what_it_can_do(monkeypatch,
                                                                         tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        assert ("- Asked what you or Claude Code can do, say in one sentence what Claude Code "
                "can do, then offer that you can also change your voice or talk faster or "
                "slower, such as: If you like, I can also switch voices or talk faster or "
                "slower.\n") in call.prism.settings["instructions"]


async def test_prism_opens_a_result_in_words_of_its_own(monkeypatch, tmp_path):
    # Most results come back as the delegation's answer, read out under the instructions.
    # Said only under "How to speak", Prism opened 1 of 8 such answers this way; said with the
    # hand-off too, 10 of 15.
    async with running_call(monkeypatch, tmp_path) as call:
        instructions = call.prism.settings["instructions"]
        lead_in = ("open with a few words of your own that say the result is in and what it's "
                   "about, worded differently each time, then give its gist")
        assert ("Never say it is done or what it found until the result comes back. When "
                f"Claude Code's answer comes back, {lead_in}.\n") in instructions
        assert (f"- When a result comes back, {lead_in}, in one or two short sentences in "
                "all.") in instructions


async def test_a_spoken_request_reaches_claude_code_as_the_users_words(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "add a test for the parser")
        call.prism.delegate("resp_1", "call_1")
        submit = await call.plugin.next("submit")
        assert submit["text"] == "add a test for the parser"


async def test_prisms_own_question_goes_with_the_users_answer(monkeypatch, tmp_path):
    # Prism asked "Want me to commit them now?" on its own; "Yes." alone reached Claude Code,
    # which answered that nothing was committed and did nothing.
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "so is it committed?")
        call.prism.agent_said("resp_q", "No, not yet. Want me to commit it now?")
        say(call.prism, "item_2", "Yes.")
        call.prism.delegate("resp_1", "call_1")
        call.prism.agent_said("resp_filler", "Claude Code is on it.")  # Stock: left out.
        submit = await call.plugin.next("submit")
        assert submit["text"] == (
            f"{VOICE_HEADER}\n"
            "User: so is it committed?\n"
            "Voice assistant: No, not yet. Want me to commit it now?\n"
            "User: Yes.")
        # The band and Prism still name the task by the user's words.
        assert call.desk.board.latest().label() == '"so is it committed?\nYes."'


async def test_a_line_the_user_cut_off_goes_as_far_as_it_was_played(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.agent_said("resp_r", "Powers and modulo are added. Want me to commit them?")
        call.prism.emit("conversation.item.truncated", item_id="item_resp_r", content_index=0,
                        audio_end_ms=1800, prism_kept_text="Powers and modulo are added.")
        say(call.prism, "item_1", "run the tests again first")
        call.prism.delegate("resp_1", "call_1")
        submit = await call.plugin.next("submit")
        assert submit["text"] == (
            f"{VOICE_HEADER}\n"
            "Voice assistant: Powers and modulo are added.\n"
            "User: run the tests again first")


async def test_words_said_right_after_the_hand_off_join_the_request(monkeypatch, tmp_path):
    # Prism hands off the first half of a request the user paused in, then answers the second
    # half itself ("Got it, Celsius to Fahrenheit") with no new delegation.
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "Add a temperature conversion function to the calculator,")
        call.prism.delegate("resp_1", "call_1")
        await asyncio.sleep(0.05)  # The request is taken before the user goes on.
        call.prism.user_started("item_2")
        call.prism.agent_said("resp_2", "Got it, Celsius to Fahrenheit, with a test.")
        call.prism.user_said("item_2", "from Celsius to Fahrenheit, and write a test for it.")
        submit = await call.plugin.next("submit")
        assert submit["text"] == ("Add a temperature conversion function to the calculator,\n"
                                  "from Celsius to Fahrenheit, and write a test for it.")
        await quiet()
        assert len(call.plugin.of("submit")) == 1


async def test_words_said_right_after_the_hand_off_are_labelled_the_users(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.agent_said("resp_q", "Tests pass. Want me to commit them?")
        say(call.prism, "item_1", "Yes, commit them,")
        call.prism.delegate("resp_1", "call_1")
        await asyncio.sleep(0.05)  # The request is taken before the user goes on.
        call.prism.user_started("item_2")
        call.prism.agent_said("resp_2", "Got it, with a short message.")
        call.prism.user_said("item_2", "with a short message.")
        submit = await call.plugin.next("submit")
        assert submit["text"] == (
            f"{VOICE_HEADER}\n"
            "Voice assistant: Tests pass. Want me to commit them?\n"
            "User: Yes, commit them,\n"
            "User: with a short message.")


async def test_a_request_of_its_own_right_after_a_hand_off_stays_its_own(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "run the tests")
        call.prism.delegate("resp_1", "call_1")
        await asyncio.sleep(0.05)
        call.prism.user_started("item_2")
        call.prism.reply_started("resp_2")  # At the end of the turn, before its transcript.
        call.prism.user_said("item_2", "and also, what's the weather?")
        await asyncio.sleep(0.1)  # Prism takes a moment to decide it is a request.
        call.prism.delegate("resp_2", "call_2")
        await call.plugin.next("submit", 2)
        assert [submit["text"] for submit in call.plugin.of("submit")] == [
            "run the tests", "and also, what's the weather?"]


async def test_a_stop_while_a_request_waits_for_more_words_drops_it(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        say(call.prism, "item_1", "rewrite the parser")
        call.prism.delegate("resp_1", "call_1")
        await asyncio.sleep(0.05)
        call.prism.user_started("item_2")
        call.prism.tool_call("resp_2", "tool_2", "stop_claude_code", {})
        call.prism.user_said("item_2", "stop, never mind that")
        output = await call.prism.tool_output_for("tool_2")
        assert "Dropped 1 waiting request" in str(output)
        call.prism.end_response("resp_2")
        await quiet()  # Prism goes quiet: the stop's words must not go to the dropped request.
        say(call.prism, "item_3", "commit the changes")
        call.prism.delegate("resp_3", "call_3")
        submit = await call.plugin.next("submit")
        assert call.plugin.of("submit") == [submit]
        assert submit["text"] == "stop, never mind that\ncommit the changes"


async def test_a_stops_words_open_the_next_request(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "rewrite the parser", "call_1", "u1")
        # A transcript can come after the tool call it caused.
        call.prism.user_started("item_2")
        call.prism.tool_call("resp_2", "tool_2", "stop_claude_code", {})
        call.prism.user_said("item_2", "stop, never mind that")
        await call.prism.tool_output_for("tool_2")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="", reason="aborted"))
        say(call.prism, "item_3", "commit the changes")
        call.prism.delegate("resp_3", "call_3")
        submit = await call.plugin.next("submit", 2)
        # Claude Code's abort leaves no mark; these words tell it the parser rewrite is off.
        assert submit["text"] == "stop, never mind that\ncommit the changes"


async def test_the_result_answers_the_delegation_once_and_asks_for_no_reply(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "add a test for the parser", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnEnded(
            turn="u1", reason="answer",
            answer="I added **two tests**:\n\n```python\ndef test_empty(): ...\n```\n"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        await quiet()
        assert call.prism.answers("call_1") == [
            {"answer": "I added two tests: (code on screen)"}]
        assert call.prism.proactive_replies() == []


# --- Claude Code's suggested next prompt ------------------------------------------------------


async def finish_voice_task(call, text: str, delegation: str, turn: str, answer: str) -> None:
    await voice_task(call, text, delegation, turn)
    call.desk.on_plugin_event(wire.TurnEnded(turn=turn, answer=answer, reason="answer"))
    await call.prism.until(lambda: call.prism.answers(delegation))


async def test_after_a_voice_result_prism_offers_claude_codes_suggestion_and_a_yes_takes_it(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await finish_voice_task(call, "add multiply", "call_1", "u1", "Added multiply.")
        call.prism.agent_said("resp_result", "Multiply is added.")
        call.desk.on_plugin_event(wire.Suggested("run the tests"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        assert call.prism.system_notes()[-1] == (
            'Claude Code suggests the user\'s next request could be: "run the tests"')
        instruction = call.prism.proactive_replies()[-1]["response"]["prism_instruction"]
        assert instruction.startswith("Offer it to the user in one short question")
        say(call.prism, "item_2", "yes please")
        call.prism.delegate("resp_2", "call_2")
        submit = await call.plugin.next("submit", 2)
        # "yes please" alone would mean nothing to Claude Code: its suggestion isn't in its
        # conversation.
        assert submit["text"] == ('The user was offered your suggested next prompt, "run the '
                                  f'tests".\n{VOICE_HEADER}\n'
                                  "Voice assistant: Multiply is added.\n"
                                  "User: yes please")


@pytest.mark.parametrize(("read_out", "offered"), [
    ("Multiply is added, and the tests pass.", True),
    ("Multiply is added, and the tests pass. Want me to commit it?", False),
])
async def test_a_suggestion_is_offered_only_if_prism_asked_nothing_with_the_result(
        monkeypatch, tmp_path, read_out, offered):
    # Claude Code's reply often ends with an offer ("Want me to commit this?"), and its
    # suggestion is the same offer ("yes, commit it"). Prism reads the reply's offer out; the
    # suggestion offered after it asked the same thing twice.
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.agent_said("resp_hello", "Hi! What should Claude Code work on?")  # Earlier.
        await finish_voice_task(call, "add multiply", "call_1", "u1",
                                "Added multiply; tests pass. Want me to commit it?")
        # The suggestion comes before Prism starts reading the result out, while it is quiet.
        call.desk.on_plugin_event(wire.Suggested("yes, commit it"))
        await asyncio.sleep(QUIET_S)
        call.prism.agent_said("resp_tool", "")  # A reply that only called a tool says nothing.
        await asyncio.sleep(QUIET_S)
        call.prism.agent_said("resp_result", read_out)
        await asyncio.sleep(QUIET_S * 3)
        suggestion = 'Claude Code suggests the user\'s next request could be: "yes, commit it"'
        assert (suggestion in call.prism.system_notes()) is offered
        assert len(call.prism.proactive_replies()) == (1 if offered else 0)


async def test_a_suggestion_is_not_offered_after_a_typed_request_or_once_the_user_spoke(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.desk.on_plugin_event(wire.Typed("rename foo"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="rename foo"))
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Renamed.", reason="answer"))
        call.desk.on_plugin_event(wire.Suggested("commit this"))
        await asyncio.sleep(QUIET_S * 3)
        assert call.prism.proactive_replies() == []  # The terminal shows it already.

        await finish_voice_task(call, "add multiply", "call_2", "u2", "Added multiply.")
        call.desk.on_plugin_event(wire.Suggested("run the tests"))
        say(call.prism, "item_3", "thanks")  # Before Prism was quiet: the moment has passed.
        await asyncio.sleep(QUIET_S * 3)
        assert call.prism.proactive_replies() == []
        say(call.prism, "item_4", "now add divide")
        call.prism.delegate("resp_4", "call_4")
        submit = await call.plugin.next("submit", 2)
        assert submit["text"] == "thanks\nnow add divide"


async def test_a_failed_turn_answers_status_failed(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "deploy it", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="", reason="error"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        assert call.prism.answers("call_1") == [{"status": "failed"}]


async def test_a_typed_turn_is_told_to_prism_and_never_spoken(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.desk.on_plugin_event(wire.Typed("rename foo to bar in utils.py"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None,
                                                   text="rename foo to bar in utils.py"))
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", reason="answer",
                                                 answer="Renamed `foo` to `bar` in 3 places."))
        await call.prism.until(lambda: len(call.prism.system_notes()) == 2)
        await quiet()
        assert call.prism.system_notes() == [
            'The user typed to Claude Code in the terminal: "rename foo to bar in utils.py"',
            'Claude Code answered the typed request "rename foo to bar in utils.py": '
            "Renamed foo to bar in 3 places.",
        ]
        assert call.prism.proactive_replies() == []


async def test_check_answers_with_the_running_request_and_its_last_step(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "make the tests pass", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnStep(turn="u1", text="",
                                                tools=(wire.ToolUse("Bash", "npm test"),)))
        call.prism.tool_call("resp_2", "tool_1", "check_claude_code", {})
        output = (await call.prism.tool_output_for("tool_1"))["item"]["output"]
        assert '"make the tests pass"' in output and "ran npm test" in output


async def test_a_stop_prism_asks_for_is_told_by_the_tools_reply_alone(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, answer_by_s=0.3) as call:
        await voice_task(call, "rewrite the parser", "call_1", "u1")
        call.prism.tool_call("resp_2", "tool_1", "stop_claude_code", {})
        # The user's own words tell Claude Code: they open the next voice request.
        assert await call.plugin.next("abort") == {"type": "abort", "turn": "u1",
                                                   "note_for_next_prompt": ""}
        output = await call.prism.tool_output_for("tool_1")
        assert output["item"]["output"] == 'Stopped Claude Code\'s work on "rewrite the parser".'
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="", reason="aborted"))
        await asyncio.sleep(0.6)  # Past the delegation's answer deadline.
        # Prism reports an answered delegation on its own, after the tool's reply said it
        # already. Unanswered, the delegation times out, which Prism never reports.
        assert call.prism.answers("call_1") == []
        assert call.prism.proactive_replies() == []


async def test_stop_drops_a_queued_voice_task_and_aborts_it_if_its_turn_starts(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "rewrite the parser", "call_1", "u1")
        say(call.prism, "item_2", "then update the docs")
        call.prism.delegate("resp_2", "call_2")
        queued = await call.plugin.next("submit", 2)
        call.prism.tool_call("resp_3", "tool_1", "stop_claude_code", {})
        await call.plugin.next("abort")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="", reason="aborted"))
        # Claude Code had already queued the second prompt; it starts, and is aborted at once.
        call.desk.on_plugin_event(wire.TurnStarted(turn="u2", task=queued["task"],
                                                   text=queued["text"]))
        assert await call.plugin.next("abort", 2) == {"type": "abort", "turn": "u2",
                                                      "note_for_next_prompt": ""}
        output = await call.prism.tool_output_for("tool_1")
        assert output["item"]["output"].endswith("Dropped 1 waiting request.")
        await quiet()
        assert call.prism.answers("call_1") == [] and call.prism.answers("call_2") == []


async def test_a_permission_prompt_answers_the_open_delegation_early(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "clean the build folder", "call_1", "u1")
        call.desk.on_plugin_event(wire.Permission(tool="Bash", target="rm -rf build"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        assert call.prism.answers("call_1") == [{"answer": (
            "Partial: Claude Code is waiting for your OK in the terminal to run rm -rf build. "
            "I'll tell you the result when it's done.")}]
        # Once approved, the turn ends; the result is announced, not sent as a second answer.
        call.desk.on_plugin_event(wire.SessionState("busy", None))
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Removed build/.",
                                                 reason="answer"))
        await call.prism.until(lambda: len(call.prism.proactive_replies()) == 1)
        assert len(call.prism.answers("call_1")) == 1
        assert any("Removed build/." in note for note in call.prism.system_notes())


async def test_a_permission_prompt_without_a_delegation_is_announced(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.desk.on_plugin_event(wire.Typed("delete the logs"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="delete the logs"))
        call.desk.on_plugin_event(wire.Permission(tool="Bash", target="make clean"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        request = call.prism.proactive_replies()[0]
        instruction = request["response"]["prism_instruction"]
        assert "waiting for their OK in the terminal to run make clean" in instruction
        assert any("waiting for the user's OK in the terminal to run make clean" in note
                   for note in call.prism.system_notes())


@pytest.mark.parametrize("waiting_first", [True, False], ids=["waiting-first", "request-first"])
async def test_a_permission_prompt_names_its_tool_in_either_order(monkeypatch, tmp_path,
                                                                  waiting_first):
    async with running_call(monkeypatch, tmp_path) as call:
        call.desk.on_plugin_event(wire.Typed("delete the logs"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="delete the logs"))
        signals = [wire.SessionState("waiting", "permission prompt"),
                   wire.Permission(tool="Bash", target="make clean")]
        for event in signals if waiting_first else reversed(signals):
            call.desk.on_plugin_event(event)
        await call.prism.until(lambda: call.prism.proactive_replies())
        [request] = call.prism.proactive_replies()
        assert "their OK in the terminal to run make clean." in (
            request["response"]["prism_instruction"])


async def test_a_permission_prompt_whose_tool_never_comes_is_still_announced(monkeypatch,
                                                                            tmp_path):
    async with running_call(monkeypatch, tmp_path, permission_pair_s=0.2) as call:
        call.desk.on_plugin_event(wire.Typed("delete the logs"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="delete the logs"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        [request] = call.prism.proactive_replies()
        assert "their OK in the terminal to use a tool." in request["response"]["prism_instruction"]
        assert call.plugin.of("view")[-1]["work"] == "confirm"


@pytest.mark.parametrize("gone", [
    wire.SessionState("busy", None),  # Answered in the terminal.
    wire.TurnEnded(turn="u1", answer="", reason="aborted"),  # Stopped.
], ids=["answered", "stopped"])
async def test_a_permission_prompt_gone_before_prism_is_quiet_is_not_announced(
        monkeypatch, tmp_path, gone):
    async with running_call(monkeypatch, tmp_path, quiet_s=0.4) as call:
        call.desk.on_plugin_event(wire.Typed("delete the logs"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="delete the logs"))
        call.prism.user_started("item_talking")  # The user is talking: the announcement waits.
        call.desk.on_plugin_event(wire.Permission(tool="Bash", target="make clean"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        call.desk.on_plugin_event(gone)
        call.prism.user_said("item_talking", "okay")
        call.prism.agent_said("resp_okay", "Okay.")
        await asyncio.sleep(1.0)
        assert call.prism.proactive_replies() == []


async def test_past_the_deadline_partial_now_and_the_result_announced_later(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, answer_by_s=0.3) as call:
        await voice_task(call, "migrate the database", "call_1", "u1")
        call.desk.on_plugin_event(wire.TurnStep(turn="u1", text="",
                                                tools=(wire.ToolUse("Read", "/r/db/schema.sql"),)))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        [partial] = call.prism.answers("call_1")
        assert partial["answer"].startswith("Partial: Claude Code is still working on it.")
        assert "read schema.sql" in partial["answer"]
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Migrated 4 tables.",
                                                 reason="answer"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        assert len(call.prism.answers("call_1")) == 1
        assert any("Migrated 4 tables." in note for note in call.prism.system_notes())
        # Read out bare, a result came in abruptly: Prism opens it in words of its own.
        assert call.prism.proactive_replies()[0]["response"]["prism_instruction"] == (
            "Tell the user Claude Code's result: open with a few words of your own that say "
            "the result is in and what it's about, worded differently each time, then give its "
            "gist, in one or two short sentences in all. Don't read code, file paths or symbols "
            "aloud.")


async def test_an_announcement_waits_until_prism_is_quiet(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, answer_by_s=0.1, quiet_s=0.4) as call:
        await voice_task(call, "migrate the database", "call_1", "u1")
        await call.prism.until(lambda: call.prism.answers("call_1"))
        call.prism.user_started("item_talking")  # The user starts talking and keeps on.
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Migrated.", reason="answer"))
        await asyncio.sleep(0.8)
        assert call.prism.proactive_replies() == []
        call.prism.user_said("item_talking", "never mind")
        call.prism.agent_said("resp_okay", "Okay.")  # Prism answers, then is ready again.
        await call.prism.until(lambda: call.prism.proactive_replies(), timeout=3)


async def test_a_delegation_prism_gave_up_on_gets_no_late_answer(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "migrate the database", "call_1", "u1")
        call.prism.delegation_failed("call_1")
        await asyncio.sleep(0.1)
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Migrated.", reason="answer"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        assert call.prism.answers("call_1") == []
        assert any("Migrated." in note for note in call.prism.system_notes())


async def test_a_cancelled_delegation_stops_its_work_and_is_never_answered(
        monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, answer_by_s=0.3) as call:
        await voice_task(call, "migrate the database", "call_1", "u1")
        call.prism.delegation_cancelled("call_1")
        assert await call.plugin.next("abort") == {"type": "abort", "turn": "u1",
                                                   "note_for_next_prompt": ""}
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="", reason="aborted"))
        await asyncio.sleep(0.6)  # Past the delegation's answer deadline.
        assert call.prism.answers("call_1") == []
        assert call.prism.proactive_replies() == []


async def test_tool_mode_offers_call_claude_code_and_announces_the_result(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, delegation="tool") as call:
        session = call.prism.settings
        assert "delegation" not in session
        assert {tool["function"]["name"] for tool in session["tools"]} == {
            "call_claude_code", "check_claude_code", "stop_claude_code", "end_call", "set_voice"}
        call.prism.tool_call("resp_1", "tool_1", "call_claude_code",
                             {"request": "add a test for the parser"})
        submit = await call.plugin.next("submit")
        assert submit["text"] == "add a test for the parser"
        output = json.loads((await call.prism.tool_output_for("tool_1"))["item"]["output"])
        assert output["status"] == "pending"
        call.prism.end_response("resp_1")  # Prism says the hand-off line and ends the reply.
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=submit["task"],
                                                   text=submit["text"]))
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Added the test.",
                                                 reason="answer"))
        await call.prism.until(lambda: call.prism.proactive_replies())
        assert any("Added the test." in note for note in call.prism.system_notes())


async def test_in_tool_mode_prisms_own_question_goes_with_the_users_answer(monkeypatch, tmp_path):
    # 12-12: in tool mode Claude Code got only Prism's rewording of the request, so after
    # "Yes." to Prism's own question it didn't know what the yes was to.
    async with running_call(monkeypatch, tmp_path, delegation="tool") as call:
        call.prism.agent_said("resp_r", "Multiply is in. Want me to add divide too?")
        say(call.prism, "item_1", "Yes.")
        call.prism.tool_call("resp_1", "tool_1", "call_claude_code",
                             {"request": "Add a divide function too."})
        submit = await call.plugin.next("submit")
        assert submit["text"] == (
            f"{VOICE_HEADER}\n"
            "Voice assistant: Multiply is in. Want me to add divide too?\n"
            "User: Yes.\n"
            'The voice assistant handed this over as: "Add a divide function too."')
        # Prism's words name the task: "Yes." would tell the band nothing.
        assert call.desk.board.latest().label() == '"Add a divide function too."'


@pytest.mark.parametrize("handed_over, prompt", [
    ("Add a test for the parser.", "add a test for the parser"),
    ("Search the web for what's new in Python 3.14.",
     'add a test for the parser\n'
     'The voice assistant handed this over as: "Search the web for what\'s new in Python 3.14."'),
], ids=["same-words", "reworded"])
async def test_in_tool_mode_the_users_words_go_and_prisms_too_if_they_differ(
        monkeypatch, tmp_path, handed_over, prompt):
    async with running_call(monkeypatch, tmp_path, delegation="tool") as call:
        say(call.prism, "item_1", "add a test for the parser")
        call.prism.tool_call("resp_1", "tool_1", "call_claude_code", {"request": handed_over})
        submit = await call.plugin.next("submit")
        assert submit["text"] == prompt


async def test_in_tool_mode_prism_says_only_the_hand_off_line(monkeypatch, tmp_path):
    # Asked to go on after the pending output, Prism added "I'll let you know as soon as I have
    # the answer." to every hand-off, or guessed how long the work would take.
    async with running_call(monkeypatch, tmp_path, delegation="tool") as call:
        call.prism.tool_call("resp_1", "tool_1", "call_claude_code", {"request": "run the tests"})
        await call.prism.tool_output_for("tool_1")
        call.prism.end_response("resp_1")
        await quiet()
        # Any other tool's output is still for Prism to say.
        call.prism.tool_call("resp_2", "tool_2", "check_claude_code", {})
        await call.prism.tool_output_for("tool_2")
        call.prism.end_response("resp_2")
        await call.prism.until(lambda: continued(call.prism))
        await quiet()
        assert continued(call.prism) == ["resp_2"]


def continued(prism) -> list[str]:
    """The replies the bridge asked Prism to go on with after their tool outputs."""
    return [event["response"]["metadata"]["prism_parent_response_id"]
            for event in prism.sent_of("response.create")
            if event["response"]["metadata"].get("prism_cause") == "tool_continuation"]


# --- The band's view and buttons ---------------------------------------------------------------


def voices(call) -> list[str]:
    seen = [view["voice"] for view in call.plugin.of("view")]
    return [v for i, v in enumerate(seen) if i == 0 or seen[i - 1] != v]


async def test_the_view_is_listening_then_speaking_while_the_page_plays(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.prism.agent_spoke("resp_hi")
        opened = await call.page.wait_for(lambda m: m.get("type") == "audio.open")
        await call.page.wait_for(lambda m: m.get("type") == "audio.end")
        assert voices(call)[-1] == "speaking"
        call.page.push({"type": "played", "output": opened["output"], "played_ms": 200})
        async with asyncio.timeout(2):
            while voices(call)[-1] != "listening":
                await asyncio.sleep(0.02)
        assert voices(call) == ["connecting", "listening", "speaking", "listening"]


async def test_the_view_follows_claude_codes_work(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.desk.on_plugin_event(wire.Typed("run the tests"))
        call.desk.on_plugin_event(wire.TurnStarted(turn="u1", task=None, text="run the tests"))
        call.desk.on_plugin_event(wire.Permission(tool="Bash", target="npm test"))
        call.desk.on_plugin_event(wire.SessionState("waiting", "permission prompt"))
        call.desk.on_plugin_event(wire.SessionState("busy", None))
        call.desk.on_plugin_event(wire.TurnEnded(turn="u1", answer="Green.", reason="answer"))
        work = [(view["work"], view["task"]) for view in call.plugin.of("view")]
        work = [w for i, w in enumerate(work) if i == 0 or work[i - 1] != w]
        assert work == [("idle", ""), ("working", "run the tests"), ("confirm", "run the tests"),
                        ("working", "run the tests"), ("idle", "")]


async def test_muted_the_mic_reaches_prism_as_silence(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        speech = b"\x10\x20" * 320  # 20 ms of 16 kHz PCM16 that is not silence.
        call.page.push(speech)
        await call.prism.until(lambda: len(call.prism.audio) >= len(speech))
        call.desk.on_plugin_event(wire.Mute(muted=True))
        assert call.plugin.of("view")[-1]["muted"] is True
        heard = len(call.prism.audio)
        call.page.push(speech)
        await call.prism.until(lambda: len(call.prism.audio) >= heard + len(speech))
        assert bytes(call.prism.audio[heard:]) == bytes(len(speech))
        call.desk.on_plugin_event(wire.Mute(muted=False))
        call.page.push(speech)
        await call.prism.until(lambda: len(call.prism.audio) >= heard + 2 * len(speech))
        assert bytes(call.prism.audio[heard + len(speech):]) == speech


async def test_the_bands_stop_aborts_the_running_turn(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "rename the parser", "call_1", "u5")
        call.desk.on_plugin_event(wire.Stop())
        # A button has no words: the plugin puts this note on the next prompt Claude Code gets.
        assert await call.plugin.next("abort") == {
            "type": "abort", "turn": "u5", "note_for_next_prompt": (
                'The user pressed Stop on this request before it finished: "rename the parser". '
                "Don't pick it up again unless they ask.")}
        # No tool reply tells the user here: the delegation's answer does, once, and it is final.
        await call.prism.until(lambda: call.prism.answers("call_1"))
        assert call.prism.answers("call_1") == [
            {"answer": "Stopped before it finished, as the user asked."}]


async def test_a_stop_in_the_terminal_answers_the_delegation_as_final(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        await voice_task(call, "rename the parser", "call_1", "u6")
        call.desk.on_plugin_event(wire.TurnEnded(turn="u6", answer="", reason="aborted"))
        await call.prism.until(lambda: call.prism.answers("call_1"))
        assert call.prism.answers("call_1") == [
            {"answer": "Stopped in the terminal before it finished."}]


async def test_when_the_page_leaves_the_band_asks_for_it_again(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path) as call:
        call.page.close()
        async with asyncio.timeout(5):
            while voices(call)[-1] != "waiting for page":
                await asyncio.sleep(0.02)
