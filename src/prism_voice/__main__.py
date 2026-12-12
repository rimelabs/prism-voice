"""The bridge, as the plugin runs it: `uv run prism-voice-bridge`, held open by Claude Code.

stdin carries the plugin's events, one JSON line each; stdout carries the bridge's commands
and nothing else, so everything else that writes to stdout is pointed at stderr. The bridge
ends when stdin closes: the plugin unloaded, `/prism off`, or the session ended.

Settings come from the environment the plugin sets:
  PRISM_VOICE_PRISM_URL     Prism's /v1/realtime URL (default: Rime's production endpoint)
  PRISM_VOICE_DELEGATION    client (Prism's client delegation) or tool (an ordinary tool)
  PRISM_VOICE_VOICE         a Prism voice; empty for Prism's default
  PRISM_VOICE_LOG_DIR       where the JSONL event log goes
  PRISM_VOICE_NO_WINDOW     set to open no window (tests, a remote box)
  RIME_API_KEY              the Rime API key; not needed for a Prism on this machine
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

from . import wire
from .call import PRODUCTION_URL, CallSettings, Desk
from .eventlog import EventLog
from .server import Bridge
from .window import open_window

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
NO_KEY = ("prism: no Rime API key. Set it with /config (prism-voice, Rime API key) "
          "or RIME_API_KEY, then run /prism again.")


class StdoutPlugin:
    """The plugin's end of the wire: one command per line on the real stdout."""

    def __init__(self, stream) -> None:
        self._stream = stream

    def send(self, command: wire.Command) -> None:
        self._stream.write(wire.encode(command) + "\n")
        self._stream.flush()


def settings_from_env() -> CallSettings:
    log_dir = os.environ.get("PRISM_VOICE_LOG_DIR") or str(
        Path(os.environ.get("CLAUDE_PLUGIN_DATA") or Path.home() / ".cache" / "prism-voice")
        / "logs")
    return CallSettings(
        prism_url=os.environ.get("PRISM_VOICE_PRISM_URL") or PRODUCTION_URL,
        delegation=os.environ.get("PRISM_VOICE_DELEGATION") or "client",
        voice=os.environ.get("PRISM_VOICE_VOICE") or None,
        log_dir=Path(log_dir),
    )


def rime_key_for(settings: CallSettings) -> str | None:
    key = os.environ.get("RIME_API_KEY", "").strip()
    if key:
        return key
    # A Prism on this machine (one built from source) takes no key; the SDK still wants one.
    return "local" if urlparse(settings.prism_url).hostname in LOCAL_HOSTS else None


async def serve(settings: CallSettings, rime_key: str, plugin: StdoutPlugin) -> None:
    log = EventLog(settings.log_dir, "bridge")
    desk = Desk(settings, plugin, log)
    bridge = Bridge(settings, desk, rime_key=rime_key, log=log, token=secrets.token_urlsafe(16))
    runner = web.AppRunner(bridge.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", int(os.environ.get("PRISM_VOICE_PORT") or 0))
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    url = f"http://127.0.0.1:{port}/{bridge.token}/"
    log("bridge", "ready", port=port, prism=settings.prism_url,
        delegation=settings.delegation.value, log=str(log.path))
    plugin.send(wire.Ready(url=url))
    show_window(url, plugin)
    try:
        await read_events(desk, url, plugin, log)
    finally:
        await bridge.close()
        await desk.close()
        await runner.cleanup()
        log("bridge", "exit")
        log.close()


def show_window(url: str, plugin: StdoutPlugin) -> None:
    how = open_window(url)
    where = "opened" if how in ("app window", "browser tab") else "open it at"
    plugin.send(wire.Status(text=f"prism: voice window {where} {url}"))


async def read_events(desk: Desk, url: str, plugin: StdoutPlugin, log) -> None:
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
            show_window(url, plugin)
        else:
            desk.on_plugin_event(event)


def main() -> None:
    protocol_out = sys.stdout
    sys.stdout = sys.stderr  # Nothing but protocol lines may reach the plugin.
    plugin = StdoutPlugin(protocol_out)
    settings = settings_from_env()
    rime_key = rime_key_for(settings)
    if rime_key is None:
        plugin.send(wire.Status(text=NO_KEY))
        sys.exit(2)
    try:
        asyncio.run(serve(settings, rime_key, plugin))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
