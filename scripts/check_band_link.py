"""The band shows the voice page's URL whole, on one screen row, at each terminal width.

VS Code's terminal opens the URL it reads on screen, not the hyperlink under it, so a URL wrapped
across two rows opens its first half: a 404. For each width this starts Claude Code in a
pseudo-terminal with the plugin installed from this folder, types /prism, and looks for the
page's URL (the hyperlink's target) whole on one row. No prompt reaches the model and no Prism is
called; the session's API key (--anthropic-key-file, else ANTHROPIC_API_KEY) is only needed to
reach the prompt.

    uv run --with pyte python scripts/check_band_link.py --out /tmp/band-link

Use a port no other /prism holds. Each width's screen is under --out; the exit status is 1 when
any width fails.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import time
from pathlib import Path
from types import SimpleNamespace

from real_run import LINK, Terminal, claude_env, install_plugin, key_from, make_project

# 60: "Prism: open" and the URL don't fit on one row together, and the URL must not be what gives.
WIDTHS = (60, 80, 100, 160)
# The hyperlink as the terminal received it: OSC 8, its params, its target, then BEL or ST.
HYPERLINK = re.compile(rb"\x1b\]8;[^;\x07\x1b]*;(" + LINK.pattern.encode() + rb")(?:\x07|\x1b\\)")
# Nothing listens here; the bridge dials Prism only once the page is open, which it never is.
NO_PRISM = "ws://127.0.0.1:9/v1/realtime"


async def page_url(term: Terminal, raw: Path, timeout: float) -> str:
    """The voice page's URL, from the first hyperlink to it the terminal received."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        term.raw.flush()
        if match := HYPERLINK.search(raw.read_bytes()):
            return match.group(1).decode()
        await asyncio.sleep(0.2)
    raise TimeoutError(f"no link to the voice page after {timeout}s\n{term.text()}")


async def check(columns: int, args: argparse.Namespace) -> bool:
    out = args.out / f"{columns}-columns"
    project, config = out / "project", out / "claude-config"
    make_project(project)
    install_plugin(config, project, SimpleNamespace(
        model="sonnet", prism_url=NO_PRISM, delegation="client", port=args.port))
    env = claude_env(config, args.anthropic_key)
    # As over SSH or VS Code Remote: no window opens, and the band gives its longest hint.
    env.setdefault("SSH_CONNECTION", "127.0.0.1 50000 127.0.0.1 22")
    raw = out / "terminal.raw"
    term = Terminal(["claude"], env, project, raw, rows=40, cols=columns)
    try:
        await term.wait_for("❯", 60)
        await asyncio.sleep(2)
        await term.type_line("/prism")
        url = await page_url(term, raw, 90)
        await asyncio.sleep(2)  # The band's last redraw.
        screen = term.text()
        (out / "screen.txt").write_text(screen + "\n")
        whole = any(found.group(0) == url for row in screen.splitlines()
                    for found in LINK.finditer(row))
        print(f"{columns} columns: {'ok' if whole else 'FAIL, the URL is not whole on one row'}"
              f" ({out / 'screen.txt'})")
        return whole
    finally:
        await term.type_line("/prism off")
        await asyncio.sleep(2)
        term.close()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--widths", default=",".join(map(str, WIDTHS)),
                        help="terminal widths to check, comma-separated")
    parser.add_argument("--port", type=int, default=8795)
    parser.add_argument("--anthropic-key-file", type=Path,
                        help="a file with the Anthropic API key (default: $ANTHROPIC_API_KEY)")
    args = parser.parse_args()
    args.anthropic_key = key_from(args.anthropic_key_file, "ANTHROPIC_API_KEY")
    # Absolute: Claude Code runs in the project folder and reads its config dir from there.
    args.out = args.out.resolve()
    if args.out.exists() and any(args.out.iterdir()):
        raise SystemExit(f"{args.out} is not empty")
    results = [await check(int(width), args) for width in args.widths.split(",")]
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
