"""What Prism is told: its instructions, its tools, its hand-off line and its greeting."""

from __future__ import annotations

from enum import Enum

from rimelabs_sdk import realtime as r

NO_ARGS = {"type": "object", "properties": {}}
QUIET = r.PrismFiller(type="none")

# Said when a reply hands a request to Claude Code before saying anything.
HANDOFF_LINE = "Claude Code is on it."


class DelegationMode(Enum):
    """How a request reaches Claude Code. CLIENT is Prism's client delegation (call_expert);
    TOOL is an ordinary client tool, for a Prism without delegation."""

    CLIENT = "client"
    TOOL = "tool"


def prism_tools(mode: DelegationMode) -> list[r.ToolDefinition]:
    tools = [
        r.ToolDefinition(
            name="check_claude_code",
            description="What Claude Code is doing right now: the running request, how long "
            "it has run, its latest steps, what is queued, and whether it waits for the user's "
            "OK. Use it whenever the user asks how it's going or whether it's done.",
            parameters=NO_ARGS,
            prism_filler=QUIET,
        ),
        r.ToolDefinition(
            name="stop_claude_code",
            description="Stop what Claude Code is doing and drop the voice requests waiting "
            "behind it. Use it when the user says stop, cancel or never mind.",
            parameters=NO_ARGS,
            prism_filler=QUIET,
        ),
    ]
    if mode is DelegationMode.TOOL:
        tools.insert(0, r.ToolDefinition(
            name="call_claude_code",
            description="Hand a coding request to Claude Code, which works in the user's "
            "terminal. It answers at once that the work started; the result is told to you "
            "later.",
            parameters={
                "type": "object",
                "properties": {"request": {
                    "type": "string",
                    "description": "The request in the user's own words, with what they "
                    "clarified.",
                }},
                "required": ["request"],
            },
            prism_filler=r.PrismFiller(type="text", text=HANDOFF_LINE),
        ))
    return tools


def delegation_settings(mode: DelegationMode, timeout_s: float) -> dict | None:
    """The first session.update's `delegation`, or None in tool mode."""
    if mode is DelegationMode.TOOL:
        return None
    return {"type": "client", "client": {"timeout_ms": int(timeout_s * 1000)},
            "filler": {"type": "text", "text": HANDOFF_LINE}}


def prism_instructions(mode: DelegationMode) -> str:
    hand_off = ("call call_expert with expert-1" if mode is DelegationMode.CLIENT
                else "call call_claude_code with the request in the user's words")
    return (
        "You are the voice of Claude Code, a coding agent that runs in the user's terminal and "
        "does all the work. You talk; it works. You can't read, run or change code yourself.\n\n"
        "How to work:\n"
        f"- For every request to look at, change, run or explain code or files, {hand_off}, "
        "even when it seems easy. Never answer such requests yourself, and never make up what "
        "Claude Code found.\n"
        "- If a request is too vague to act on, ask one short question first.\n"
        f"- When you hand a request over, say one short line such as: {HANDOFF_LINE} Never say "
        "it is done or what it found until the result comes back.\n"
        "- If the user asks how it's going, or whether it's done, call check_claude_code. Don't "
        "hand that question to Claude Code.\n"
        "- If the user says stop, cancel or never mind about the work, call stop_claude_code "
        "right away, without saying anything first; then say what it tells you.\n"
        "- A result that starts with Partial: is not the end. Say what it says; the rest "
        "comes later.\n"
        "- Claude Code may wait for the user's OK in the terminal. You can't approve it; tell "
        "them to answer it there.\n"
        "- The user also types to Claude Code in the terminal. Notes in this conversation tell "
        "you what they typed and what came back. Don't repeat those results unless asked.\n\n"
        "How to speak:\n"
        "- One or two short sentences, in plain spoken English.\n"
        "- When a result comes back, give its gist in one or two sentences. Never read code, "
        "file paths, symbols, URLs or markdown aloud; the details are in the terminal.\n"
        "- Small talk is fine; keep it brief."
    )


GREETING_INSTRUCTION = ("Greet the user in one short sentence: say you're listening and can "
                        "pass work to Claude Code in their terminal.")
