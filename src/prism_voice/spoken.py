"""Claude Code's words, made fit for Prism to speak from.

Prism shortens and speaks; these helpers only take out what can't be spoken (code, markdown)
and name tools the way a person would.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import NamedTuple
from urllib.parse import urlparse

from .wire import ToolUse

ANSWER_LIMIT = 1200
CODE_ON_SCREEN = "(code on screen)"

_FENCE = re.compile(r"```.*?(?:```|$)", re.DOTALL)
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*(.*?)\s*#*\s*$", re.MULTILINE)
_BULLET = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_)(?=\S)(.+?)(?<=\S)\1")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
# Claude Code's own wrappers in a transcript: slash commands, their output, reminders.
_TAGGED = re.compile(r"<([a-z][a-z-]*)>.*?</\1>", re.DOTALL)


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


def prose(text: str, limit: int) -> str:
    """A message's prose: no code blocks, no Claude Code wrappers, no markdown."""
    return spoken(_FENCE.sub(" ", _TAGGED.sub(" ", text)), limit)


def clipped(text: str, limit: int) -> str:
    """The text on one line, cut to `limit` characters with an ellipsis."""
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


# Tools whose target is a file path: a person names the file, not the whole path.
_PATH_TOOLS = {"Read", "Edit", "MultiEdit", "Write", "NotebookEdit"}


def _base(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


class _ToolWords(NamedTuple):
    ask: str  # Followed by the target: "run" npm test.
    did: str  # "ran" npm test.
    ask_alone: str  # When there's no target that can be said.
    did_alone: str


_TOOL_WORDS = {
    "Bash": _ToolWords("run", "ran", "run a shell command", "ran a shell command"),
    "Read": _ToolWords("read", "read", "read a file", "read a file"),
    "Edit": _ToolWords("edit", "edited", "edit a file", "edited a file"),
    "MultiEdit": _ToolWords("edit", "edited", "edit a file", "edited a file"),
    "Write": _ToolWords("write", "wrote", "write a file", "wrote a file"),
    "NotebookEdit": _ToolWords("edit", "edited", "edit a notebook", "edited a notebook"),
    "Grep": _ToolWords("search for", "searched for", "search the files", "searched the files"),
    "Glob": _ToolWords("look for files matching", "looked for files matching",
                       "look for files", "looked for files"),
    "WebFetch": _ToolWords("fetch", "fetched", "fetch a web page", "fetched a web page"),
    "WebSearch": _ToolWords("search the web for", "searched the web for", "search the web",
                            "searched the web"),
    "Task": _ToolWords("start a helper for", "started a helper for", "start a helper",
                       "started a helper"),
    "Agent": _ToolWords("start a helper for", "started a helper for", "start a helper",
                        "started a helper"),
}


# A command Prism may say as it is: a few plain words, like "npm test". Anything with paths or
# shell syntax would be read aloud symbol by symbol.
_PLAIN_COMMAND = re.compile(r"[\w .=@:+-]{1,40}")


def _sayable_target(use: ToolUse) -> str | None:
    """The tool's target as a person would say it, or None when it can't be said."""
    if not use.target:
        return None
    if use.name == "Bash":
        return use.target if _PLAIN_COMMAND.fullmatch(use.target) else None
    if use.name in _PATH_TOOLS:
        return _base(use.target)
    if use.name == "WebFetch":  # A URL read aloud is noise; its site is what a person says.
        host = urlparse(use.target).hostname
        return f"a page from {host}" if host else None
    return use.target


def _phrase(use: ToolUse, *, done: bool) -> str:
    words = _TOOL_WORDS.get(use.name)
    if words is None:
        return f"{'used' if done else 'use'} {use.name}"
    target = _sayable_target(use)
    if target is None:
        return words.did_alone if done else words.ask_alone
    return f"{words.did if done else words.ask} {target}"


def step_words(tools: Iterable[ToolUse]) -> str:
    """What a step did, for example "ran npm test, edited app.ts"."""
    return ", ".join(_phrase(use, done=True) for use in tools)


def permission_words(tool: str, target: str) -> str:
    """What Claude Code asks to do, for example "run npm test"."""
    return _phrase(ToolUse(tool, target), done=False)
