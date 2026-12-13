"""What Claude Code receives for a voice request: what was said since the last hand-off."""

import asyncio

from prism_voice.conversation import PROMPT_CHARS, VOICE_HEADER, Conversation

WAIT_S = 0.2


def said(lines: Conversation, item_id: str, text: str) -> None:
    lines.user_started(item_id)
    lines.user_transcribed(item_id, text)


def prism(lines: Conversation, response_id: str, text: str) -> None:
    lines.prism_started(response_id)
    lines.prism_said(response_id, f"item_{response_id}", text)


async def prompt(lines: Conversation) -> str:
    return (await lines.take(WAIT_S)).prompt(None)


async def test_the_users_words_go_as_they_were_said():
    lines = Conversation()
    said(lines, "item_1", "add a test for the parser")
    said(lines, "item_2", "for empty input")
    assert await prompt(lines) == "add a test for the parser\nfor empty input"


async def test_each_request_takes_only_what_came_after_the_last_one():
    lines = Conversation()
    said(lines, "item_1", "run the tests")
    await lines.take(WAIT_S)
    said(lines, "item_2", "and then commit")
    assert await prompt(lines) == "and then commit"


async def test_a_request_waits_for_the_transcript_of_the_turn_that_asked():
    lines = Conversation()
    lines.user_started("item_1")
    take = asyncio.ensure_future(lines.take(5.0))
    await asyncio.sleep(0.05)
    assert not take.done()
    lines.user_transcribed("item_1", "rename the module")
    assert (await take).prompt(None) == "rename the module"


async def test_prisms_lines_go_too_labelled_in_the_order_they_started():
    lines = Conversation()
    # Prism starts reading a result out; the user talks over it before its text is done.
    lines.prism_started("resp_1")
    lines.user_started("item_1")
    lines.user_transcribed("item_1", "and the docs?")
    lines.prism_said("resp_1", "item_resp_1", "Tests pass. Want me to commit them now?")
    # Prism answers before the user's transcript is in.
    lines.user_started("item_2")
    lines.prism_started("resp_2")
    lines.user_transcribed("item_2", "Yes, commit.")
    lines.prism_said("resp_2", "item_resp_2", "Okay, docs too.")
    taken = await lines.take(WAIT_S)
    assert taken.user_words == "and the docs?\nYes, commit."  # The task's name.
    assert taken.prompt(None) == (
        f"{VOICE_HEADER}\n"
        "Voice assistant: Tests pass. Want me to commit them now?\n"
        "User: and the docs?\n"
        "User: Yes, commit.\n"
        "Voice assistant: Okay, docs too.")


async def test_status_lines_and_tool_only_replies_are_left_out():
    lines = Conversation()
    said(lines, "item_1", "what's in this repo?")
    prism(lines, "resp_1", "Let me check on that.\n\n")
    prism(lines, "resp_2", "")
    prism(lines, "resp_3", "Ah. Claude Code is on it.")
    prism(lines, "resp_4", "Sure, Claude Code is on it.")
    prism(lines, "resp_5", "Claude Code is waiting for your okay in the terminal to run a shell "
                           "command. I'll tell you the result when it's done.")
    assert await prompt(lines) == "what's in this repo?"


async def test_a_status_sentence_goes_but_the_rest_of_its_line_stays():
    lines = Conversation()
    prism(lines, "resp_1", "Claude Code is still working on it. So far it has run the tests.")
    prism(lines, "resp_2", "The divide function is added. Want me to commit it?")
    said(lines, "item_1", "Yes.")
    assert await prompt(lines) == (
        f"{VOICE_HEADER}\n"
        "Voice assistant: So far it has run the tests.\n"
        "Voice assistant: The divide function is added. Want me to commit it?\n"
        "User: Yes.")


async def test_an_interrupted_line_keeps_only_what_was_played():
    lines = Conversation()
    prism(lines, "resp_1", "Powers and modulo are added. Want me to commit them?")
    lines.prism_cut("item_resp_1", "Powers and modulo are added.")
    said(lines, "item_1", "wait, run the tests first")
    assert await prompt(lines) == (
        f"{VOICE_HEADER}\n"
        "Voice assistant: Powers and modulo are added.\n"
        "User: wait, run the tests first")


async def test_a_long_exchange_keeps_the_newest_lines_that_fit():
    lines = Conversation()
    for index in range(40):
        prism(lines, f"resp_{index}", f"line {index:02d} " + "x" * 90)
        said(lines, f"item_{index}", f"answer {index:02d}")
    text = await prompt(lines)
    assert len(text) <= len(VOICE_HEADER) + 1 + PROMPT_CHARS
    assert text.endswith("User: answer 39")
    assert "line 00" not in text
