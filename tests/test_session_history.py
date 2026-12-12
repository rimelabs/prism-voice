"""/prism in a session with history: Prism starts knowing what the user was doing.

The plugin sends the session's prompts and replies once, as the bridge starts. Each test
asserts what Prism receives: the note that opens the conversation and the greeting's
instruction.
"""

import asyncio

from conftest import running_call

from prism_voice import wire
from prism_voice.instructions import GREETING_AFTER_HISTORY_INSTRUCTION, GREETING_INSTRUCTION
from prism_voice.recap import HISTORY_CHARS


def history(*pairs: tuple[str, str]) -> wire.SessionHistory:
    return wire.SessionHistory(tuple(wire.PastMessage(role, text) for role, text in pairs))


async def greeted(call) -> dict:
    call.page.push({"type": "can_play"})
    await call.prism.until(lambda: call.prism.proactive_replies())
    return call.prism.proactive_replies()[0]


async def test_a_session_with_history_opens_with_its_last_prompts_and_greets_with_them(
        monkeypatch, tmp_path):
    earlier = history(
        ("user", "add a divide function"),
        ("assistant", "Added divide, with a test for division by zero."),
        ("user", "now add unit conversions, feet to meters first"),
        ("assistant", "Added feet to meters. Next I can do miles and kilometers."),
    )
    async with running_call(monkeypatch, tmp_path, before_call=[earlier]) as call:
        greeting = await greeted(call)
        [note] = call.prism.system_notes()
        assert note == (
            "Before this call, the user worked with Claude Code in the terminal. The latest of "
            "it, oldest first:\n"
            '- The user typed: "add a divide function"\n'
            '- Claude Code answered: "Added divide, with a test for division by zero."\n'
            '- The user typed: "now add unit conversions, feet to meters first"\n'
            '- Claude Code answered: "Added feet to meters. Next I can do miles and kilometers."\n'
            "Use this to answer questions about it. Don't repeat it unless asked.")
        assert greeting["response"]["prism_instruction"] == GREETING_AFTER_HISTORY_INSTRUCTION
        # The note is in before Prism is asked to greet.
        sent = [kind for kind in call.prism.order if kind != "input_audio_buffer.append"]
        assert sent.index("conversation.item.create") < sent.index("response.create")


async def test_a_fresh_session_sends_no_note_and_the_plain_greeting(monkeypatch, tmp_path):
    async with running_call(monkeypatch, tmp_path, before_call=[history()]) as call:
        greeting = await greeted(call)
        await asyncio.sleep(0.1)
        assert call.prism.system_notes() == []
        assert greeting["response"]["prism_instruction"] == GREETING_INSTRUCTION


async def test_the_history_is_capped_and_keeps_the_newest(monkeypatch, tmp_path):
    long = " ".join(["word"] * 400)
    earlier = history(*[("user" if n % 2 == 0 else "assistant", f"message {n:02d} {long}")
                        for n in range(60)])
    async with running_call(monkeypatch, tmp_path, before_call=[earlier]) as call:
        await greeted(call)
        [note] = call.prism.system_notes()
        lines = [line for line in note.splitlines() if line.startswith("- ")]
        assert sum(len(line) - 2 for line in lines) <= HISTORY_CHARS  # About 1.5k tokens.
        assert "message 59" in lines[-1]
        assert "message 00" not in note


async def test_code_and_claude_codes_wrappers_are_left_out(monkeypatch, tmp_path):
    earlier = history(
        ("user", "<command-name>/model</command-name>\n<command-args>opus</command-args>"),
        ("user", "<local-command-stdout>Set model to opus</local-command-stdout>"),
        ("user", "fix the parser"),
        ("assistant", "Fixed it:\n\n```python\ndef parse_secret(text):\n    return 42\n```\n"
                      "The tests pass."),
    )
    async with running_call(monkeypatch, tmp_path, before_call=[earlier]) as call:
        await greeted(call)
        [note] = call.prism.system_notes()
        assert "parse_secret" not in note and "return 42" not in note
        assert "command-name" not in note and "Set model to opus" not in note
        assert '- The user typed: "fix the parser"' in note
        assert '- Claude Code answered: "Fixed it: The tests pass."' in note
