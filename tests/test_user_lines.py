"""What Claude Code receives for a voice request: the user's words since the last hand-off."""

import asyncio

from prism_voice.prism_socket import UserLines

WAIT_S = 0.2


def said(lines: UserLines, item_id: str, text: str) -> None:
    lines.user_started(item_id)
    lines.user_transcribed(item_id, text)


async def test_the_users_words_go_as_they_were_said():
    lines = UserLines()
    said(lines, "item_1", "add a test for the parser")
    said(lines, "item_2", "for empty input")
    assert await lines.take(WAIT_S) == "add a test for the parser\nfor empty input"


async def test_each_request_takes_only_what_came_after_the_last_one():
    lines = UserLines()
    said(lines, "item_1", "run the tests")
    await lines.take(WAIT_S)
    said(lines, "item_2", "and then commit")
    assert await lines.take(WAIT_S) == "and then commit"


async def test_a_request_waits_for_the_transcript_of_the_turn_that_asked():
    lines = UserLines()
    lines.user_started("item_1")
    take = asyncio.ensure_future(lines.take(5.0))
    await asyncio.sleep(0.05)
    assert not take.done()
    lines.user_transcribed("item_1", "rename the module")
    assert await take == "rename the module"


async def test_a_long_chat_keeps_only_the_last_eight_lines():
    lines = UserLines()
    for index in range(12):
        said(lines, f"item_{index}", f"line {index}")
    assert (await lines.take(WAIT_S)).split("\n") == [f"line {index}" for index in range(4, 12)]


async def test_set_aside_words_never_reach_the_next_request():
    lines = UserLines()
    said(lines, "item_1", "how's it going?")
    await lines.set_aside(WAIT_S)
    said(lines, "item_2", "commit the changes")
    assert await lines.take(WAIT_S) == "commit the changes"


async def test_set_aside_waits_for_the_turn_that_asked_but_not_for_the_next_one():
    lines = UserLines()
    lines.user_started("item_1")
    set_aside = asyncio.ensure_future(lines.set_aside(5.0))
    await asyncio.sleep(0.05)
    assert not set_aside.done()
    lines.user_transcribed("item_1", "stop, never mind")
    await set_aside
    # With nothing left to transcribe, a set-aside returns at once instead of taking the next
    # words the user says.
    await asyncio.wait_for(lines.set_aside(5.0), timeout=0.1)
    said(lines, "item_2", "commit the changes")
    assert await lines.take(WAIT_S) == "commit the changes"
