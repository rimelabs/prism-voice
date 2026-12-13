"""The bridge, as the plugin runs it: `uv run prism-voice-bridge`, held open by Claude Code.

stdin carries the plugin's events, one JSON line each; stdout carries the bridge's commands
and nothing else, so everything else that writes to stdout is pointed at stderr. The bridge
ends when stdin closes: the plugin unloaded, `/prism off`, or the session ended.

Settings come from the environment the plugin sets:
  PRISM_VOICE_PRISM_URL     Prism's /v1/realtime URL (default: Rime's production endpoint)
  PRISM_VOICE_DELEGATION    client (Prism's client delegation) or tool (an ordinary tool)
  PRISM_VOICE_VOICE         a Prism voice; empty for Prism's default
  PRISM_VOICE_PORT          the voice page's port on 127.0.0.1 (default 8790; 0 for any free one)
  PRISM_VOICE_PROGRESS_LINES  false for no spoken progress lines during long tasks
  PRISM_VOICE_MEMORY        false for no memory of earlier calls and sessions
  PRISM_VOICE_PROJECT       the session's project root: whose memory it is (none: no memory)
  PRISM_VOICE_TRANSCRIPT    the session's transcript; its folder holds the project's sessions
  PRISM_VOICE_CLAUDE_MEMORY Claude Code's memory index (MEMORY.md) for the project, if any
  PRISM_VOICE_DATA_DIR      where logs, the call memory and the app window's profile go
  PRISM_VOICE_LOG_DIR       where the JSONL event log goes, if not under the data folder
  PRISM_VOICE_NO_WINDOW     set to open no window (tests)
  RIME_API_KEY              the Rime API key; needed only for Rime's hosted Prism (*.rime.ai)

The port is fixed by default so it can be forwarded once (ssh -L, VS Code) and the browser
keeps its mic permission for the page's origin between sessions.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

from . import wire
from .call import PRODUCTION_URL, CallSettings, Desk
from .eventlog import EventLog
from .memory import MemoryPlaces
from .server import Bridge
from .view import Panel
from .window import open_window

DEFAULT_PORT = 8790
RIME_DOMAIN = "rime.ai"
NO_KEY = ("No Rime API key. Set it with /plugin configure prism-voice@prism-voice, then run "
          "/prism again.")
REACH_BY_WINDOW = {"app window": wire.Reach.WINDOW, "browser tab": wire.Reach.WINDOW,
                   "remote": wire.Reach.REMOTE}


class StdoutPlugin:
    """The plugin's end of the wire: one command per line on the real stdout."""

    def __init__(self, stream) -> None:
        self._stream = stream

    def send(self, command: wire.Command) -> None:
        self._stream.write(wire.encode(command) + "\n")
        self._stream.flush()


def port_from(environ: Mapping[str, str]) -> int:
    value = environ.get("PRISM_VOICE_PORT", "").strip()
    return int(value) if value else DEFAULT_PORT


def data_dir() -> Path:
    return Path(os.environ.get("PRISM_VOICE_DATA_DIR") or os.environ.get("CLAUDE_PLUGIN_DATA")
                or Path.home() / ".cache" / "prism-voice")


def settings_from_env() -> CallSettings:
    log_dir = os.environ.get("PRISM_VOICE_LOG_DIR") or str(data_dir() / "logs")
    return CallSettings(
        prism_url=os.environ.get("PRISM_VOICE_PRISM_URL") or PRODUCTION_URL,
        delegation=os.environ.get("PRISM_VOICE_DELEGATION") or "client",
        voice=os.environ.get("PRISM_VOICE_VOICE") or None,
        progress_line_every_s=(None if progress_lines_off(os.environ)
                               else CallSettings.progress_line_every_s),
        log_dir=Path(log_dir),
        memory=memory_places(os.environ),
    )


def progress_lines_off(environ: Mapping[str, str]) -> bool:
    return _is_off(environ, "PRISM_VOICE_PROGRESS_LINES")


def memory_places(environ: Mapping[str, str]) -> MemoryPlaces | None:
    """Where the memory is read and written; None when it is off or no project is named."""
    project = environ.get("PRISM_VOICE_PROJECT", "").strip()
    if _is_off(environ, "PRISM_VOICE_MEMORY") or not project:
        return None
    return MemoryPlaces(store=data_dir(), project=project,
                        transcript=_path(environ, "PRISM_VOICE_TRANSCRIPT"),
                        claude_memory=_path(environ, "PRISM_VOICE_CLAUDE_MEMORY"))


def _is_off(environ: Mapping[str, str], name: str) -> bool:
    return environ.get(name, "").strip().lower() in ("false", "0", "no")


def _path(environ: Mapping[str, str], name: str) -> Path | None:
    value = environ.get(name, "").strip()
    return Path(value) if value else None


def rime_key_for(settings: CallSettings) -> str | None:
    """The key for the SDK, or None when Prism needs one and none is set. Only Rime's hosted
    Prism needs a key; any other (this machine, a team's Prism on a tailnet) gets a placeholder,
    since the SDK still wants one."""
    key = os.environ.get("RIME_API_KEY", "").strip()
    if key:
        return key
    host = urlparse(settings.prism_url).hostname or ""
    is_rime_hosted = host == RIME_DOMAIN or host.endswith("." + RIME_DOMAIN)
    return None if is_rime_hosted else "local"


async def serve(settings: CallSettings, rime_key: str, plugin: StdoutPlugin) -> int:
    """Serves the voice page until stdin closes or the user ends the call by voice; the exit
    status. An exit the plugin didn't ask for leaves the band saying voice stopped, and why."""
    log = EventLog(settings.log_dir, "bridge")
    desk = Desk(settings, plugin, log)
    bridge = Bridge(settings, desk, rime_key=rime_key, log=log, token=secrets.token_urlsafe(16))
    runner = web.AppRunner(bridge.app(), access_log=None)
    await runner.setup()
    port = port_from(os.environ)
    try:
        site = web.TCPSite(runner, "127.0.0.1", port)
        await site.start()
    except OSError as error:
        log("bridge", "port.busy", port=port, error=str(error))
        desk.panel.call(wire.Voice.CLOSED, (
            f"Port {port} is in use, maybe by /prism in another session. Close that, or set "
            "another port in /config (prism-voice, Port)."))
        await runner.cleanup()
        await desk.close()
        log.close()
        return 2
    port = site._server.sockets[0].getsockname()[1]
    # localhost, not 127.0.0.1: the name a forwarded port is opened under too.
    url = f"http://localhost:{port}/{bridge.token}/"
    log("bridge", "ready", port=port, prism=settings.prism_url,
        delegation=settings.delegation.value, log=str(log.path))
    show_page(url, desk.panel)
    events = asyncio.create_task(read_events(desk, url, log))
    ended = asyncio.create_task(desk.ended.wait())
    try:
        await asyncio.wait({events, ended}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for task in (events, ended):
            task.cancel()
        await asyncio.gather(events, ended, return_exceptions=True)
        await bridge.close()
        await desk.close()
        await runner.cleanup()
        log("bridge", "exit")
        log.close()
    return 0


def show_page(url: str, panel: Panel) -> None:
    how = open_window(url, data_dir() / "browser")
    panel.page_served(url, REACH_BY_WINDOW.get(how, wire.Reach.LINK))


async def read_events(desk: Desk, url: str, log) -> None:
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=1 << 22)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    while line := await reader.readline():
        try:
            event = wire.parse_event(line.decode())
        except wire.WireError as error:
            log("bridge", "wire.refused", error=str(error))
            print(f"prism-voice: refused a line from the plugin: {error}", file=sys.stderr)
            continue
        if isinstance(event, wire.OpenWindow):
            show_page(url, desk.panel)
        else:
            desk.on_plugin_event(event)


def main() -> None:
    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # Nothing but protocol lines may reach the plugin.
    plugin = StdoutPlugin(protocol_out)
    settings = settings_from_env()
    rime_key = rime_key_for(settings)
    if rime_key is None:
        Panel(plugin).call(wire.Voice.CLOSED, NO_KEY)
        sys.exit(2)
    try:
        sys.exit(asyncio.run(serve(settings, rime_key, plugin)))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
