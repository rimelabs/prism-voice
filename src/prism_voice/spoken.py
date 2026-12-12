"""Claude Code's words, made fit for Prism to speak from.

Prism shortens and speaks; these helpers only take out what can't be spoken (code, markdown)
and name tools the way a person would.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .wire import ToolUse

ANSWER_LIMIT = 1200
CODE_ON_SCREEN = "(code on screen)"

_FENCE = re.compile(r"```.*?(?:```|$)", re.DOTALL)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*(.*?)\s*#*\s*$", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")


def spoken(answer: str, limit: int = ANSWER_LIMIT) -> str:
    text = _FENCE.sub(f"\n{CODE_ON_SCREEN}\n", answer)
    sentences = []
    for line in text.splitlines():
        heading = _HEADING.fullmatch(line)
        item = _BULLET.match(line)
        line = heading.group(1) if heading else _BULLET.sub("", line, count=1)
        line = _EMPHASIS.sub(r"\2", _LINK.sub(r"\1", line)).replace("`", "").strip()
        if not line:
            continue
        # A heading or a list item is a sentence of its own, even without a stop.
        if (heading or item) and not line.endswith((".", ":", "?", "!")):
            line += "."
        sentences.append(line)
    text = re.sub(r"\s+", " ", " ".join(sentences)).strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:") + "…"


# Tools whose target is a file path: a person names the file, not the whole path.
_PATH_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit"}


def _base(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


_STEP_VERBS = {
    "Bash": "ran", "Read": "read", "Edit": "edited", "MultiEdit": "edited", "Write": "wrote",
    "NotebookEdit": "edited", "Grep": "searched for", "Glob": "looked for files matching",
    "WebFetch": "fetched", "WebSearch": "searched the web for", "Task": "started a helper for",
    "Agent": "started a helper for",
}

_ASK_VERBS = {
    "Bash": "run", "Read": "read", "Edit": "edit", "MultiEdit": "edit", "Write": "write",
    "NotebookEdit": "edit", "WebFetch": "fetch", "WebSearch": "search the web for",
}


# A command Prism may say as it is: a few plain words, like "npm test". Anything with paths or
# shell syntax would be read aloud symbol by symbol.
_PLAIN_COMMAND = re.compile(r"[\w .=@:+-]{1,40}")


def _phrase(verbs: dict[str, str], fallback: str, use: ToolUse) -> str:
    verb = verbs.get(use.name)
    if verb is None or not use.target:
        return f"{fallback} {use.name}"
    if use.name == "Bash" and not _PLAIN_COMMAND.fullmatch(use.target):
        return f"{verb} a shell command"
    return f"{verb} {_base(use.target) if use.name in _PATH_TOOLS else use.target}"


def step_words(tools: Iterable[ToolUse]) -> str:
    """What a step did, for example "ran npm test, edited app.ts"."""
    return ", ".join(_phrase(_STEP_VERBS, "used", use) for use in tools)


def permission_words(tool: str, target: str) -> str:
    """What Claude Code asks to do, for example "run npm test"."""
    return _phrase(_ASK_VERBS, "use", ToolUse(tool, target))
