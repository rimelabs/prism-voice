"""The bridge, as the plugin runs it: `uv run prism-voice-bridge`, held open by Claude Code.

stdin carries the plugin's events, one JSON line each; stdout carries the bridge's commands
and nothing else, so everything else that writes to stdout is pointed at stderr. The bridge
ends when stdin closes or SIGTERM comes, as Claude Code sends both at `/prism off`, when the
plugin unloads, and when the session ends.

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
  PRISM_VOICE_RUNTIME_DIR   where this user's bridges meet to hand the voice over (tests)
  PRISM_VOICE_NO_WINDOW     set to open no window (tests)
  RIME_API_KEY              the Rime API key; needed only for Rime's hosted Prism (*.rime.ai)

The port is fixed by default so it can be forwarded once (ssh -L, VS Code) and the browser
keeps its mic permission for the page's origin between sessions.
"""

from __future__ import annotations

import asyncio
import os
import signal
import sys
from collections.abc import Mapping
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web

from . import wire
from .call import PRODUCTION_URL, CallSettings, Desk
from .eventlog import EventLog
from .handover import Holding, PortTaken, VoiceHandover, WindowKey, handover_folder
from .memory import MemoryPlaces
from .server import Bridge
from .view import Panel
from .window import is_remote, open_window

DEFAULT_PORT = 8790
RIME_DOMAIN = "rime.ai"
NO_KEY = ("No Rime API key. Set it with /plugin configure prism-voice@prism-voice, then run "
          "/prism again.")
REACH_BY_WINDOW = {"app window": wire.Reach.WINDOW, "browser tab": wire.Reach.WINDOW,
                   "remote": wire.Reach.REMOTE}
# How long a bridge that took the voice waits for the page the last one left open, before it
# opens a window. A waiting page asks every half second; in Chrome it joined within 0.5 s, 52
# times of 52. A hidden tab's timers run once a second, and this covers that twice. A link, where
# no window opens, is in the band at once.
PAGE_WAIT_S = 2.0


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


def is_rime_hosted(prism_url: str) -> bool:
    """Whether this Prism is Rime's hosted one: the only kind that needs a Rime key."""
    host = urlparse(prism_url).hostname or ""
    return host == RIME_DOMAIN or host.endswith("." + RIME_DOMAIN)


def rime_key_for(settings: CallSettings) -> str | None:
    """The key for the SDK, or None when Prism needs one and none is set. Only Rime's hosted
    Prism needs a key; any other (this machine, a team's Prism on a tailnet) gets a placeholder,
    since the SDK still wants one."""
    key = os.environ.get("RIME_API_KEY", "").strip()
    if key:
        return key
    return None if is_rime_hosted(settings.prism_url) else "local"


# The page shows it until the next bridge takes it: the window follows the voice.
MOVED_PAGE_NOTICE = "The voice is moving to another Claude Code session."


class PageService:
    """The voice page this bridge serves while it has the machine's one voice: taking the
    voice, finding the window the last bridge left open or opening one, giving the voice up when
    another session asks, and taking it back on /prism. VoiceHandover says where the bridge
    stands; the Bridge, whether a page is attached."""

    def __init__(self, handover: VoiceHandover, runner: web.AppRunner, bridge: Bridge,
                 desk: Desk, settings: CallSettings, log: EventLog):
        self.handover = handover
        self.runner = runner
        self.bridge = bridge
        self.desk = desk
        self.settings = settings
        self.log = log
        self.url = ""
        self.key: WindowKey | None = None

    async def take(self, after_handover: bool) -> bool:
        """Binds the port and serves the page; False, with the band saying why, if the port is
        held by something that won't hand it over."""
        self.key = key = self.handover.window_key()
        self.bridge.window_key = key.value
        try:
            port = await self.handover.hold(self.runner, self.give_up, after_handover)
        except PortTaken as taken:
            self.log("bridge", "port.busy", port=taken.port, error=str(taken))
            if not key.page_may_wait:
                self.handover.let_go_of_window_key(window_open=False)  # The one just made.
            self.desk.panel.call(wire.Voice.CLOSED, taken.notice)
            return False
        # localhost, not 127.0.0.1: the name a forwarded port is opened under too.
        self.url = f"http://localhost:{port}/{key.value}/"
        self.log("bridge", "ready", port=port, prism=self.settings.prism_url,
                 delegation=self.settings.delegation.value, log=str(self.log.path))
        self.desk.panel.page_served(self.url, reach_without_window(os.environ))
        self.desk.panel.call(wire.Voice.WAITING_FOR_PAGE)  # Taken back: no longer moved.
        return True

    async def show_window(self) -> None:
        """The window the last bridge left open joins this one; only when none does is a window
        opened."""
        assert self.key is not None
        if self.key.page_may_wait and await self.bridge.page_attached_within(PAGE_WAIT_S):
            self.log("bridge", "window.reused")
        elif not self.bridge.has_page:
            show_page(self.url, self.desk.panel)

    async def give_up(self) -> None:
        """Another session asked for the voice: this call ends, as if its page had left, and
        its memory record is written before the port goes. The page waits for the next bridge.
        Work Claude Code is doing goes on, and its results wait for this session to have the
        voice again."""
        self.handover.let_go_of_window_key(window_open=self.bridge.window.open)
        await self.bridge.end_call(MOVED_PAGE_NOTICE)
        self.desk.remember_call()  # Also when no call ran, or it was cut off: nothing else would.
        self.desk.panel.call(wire.Voice.MOVED)

    async def open(self) -> None:
        """/prism again in this session: opens a window if none is attached, runs a new call on
        the page if Prism refused or failed the last, or takes the voice back."""
        if self.handover.holding is Holding.HOLDING:
            if not self.bridge.has_page:
                show_page(self.url, self.desk.panel)
            else:
                self.bridge.call_again()  # If Prism refused or failed it; a live call goes on.
        elif self.handover.holding in (Holding.HANDED_OVER, Holding.PORT_TAKEN):
            handed_over = await self.handover.ask_holder()
            # Read again: the call that had the voice meanwhile is an earlier call now.
            self.desk.memory.reload()
            if await self.take(handed_over):
                await self.show_window()

    async def stop(self) -> None:
        """The bridge exits, however it was asked to: /prism off, the session ended, or the call
        ended by voice. An open window waits for the next bridge, and a keeper holds the port
        for it meanwhile."""
        holding = self.handover.holding is Holding.HOLDING
        self.handover.stop()
        await self.bridge.close()
        if holding:
            window_open = self.bridge.window.open
            self.handover.let_go_of_window_key(window_open)
            if window_open:
                await self.handover.pass_to_keeper(self.settings.log_dir)
        await self.handover.release()


async def serve(settings: CallSettings, rime_key: str, plugin: StdoutPlugin) -> int:
    """Serves the voice page until Claude Code stops the bridge or the user ends the call by
    voice; the exit status. An exit the plugin didn't ask for leaves the band saying voice
    stopped, and why. The one owner of the order the bridge stops in."""
    log = EventLog(settings.log_dir, "bridge")
    handover = VoiceHandover(handover_folder(os.environ), port_from(os.environ), log)
    # Whoever has the voice hands it over first. It writes its memory record before it answers,
    # so in the same project the Desk below reads that call as an earlier one.
    handed_over = await handover.ask_holder()
    desk = Desk(settings, plugin, log)
    bridge = Bridge(settings, desk, rime_key=rime_key, log=log, window_key="",
                    serves_pages=lambda: handover.serves_pages)
    runner = web.AppRunner(bridge.app(), access_log=None)
    await runner.setup()
    pages = PageService(handover, runner, bridge, desk, settings, log)
    if not await pages.take(handed_over):
        await runner.cleanup()
        await desk.close()
        log.close()
        return 2
    # Events before the window: a page left open joins within a second, and its call should know
    # the session's history, which the plugin sends right after the bridge starts.
    events = asyncio.create_task(read_events(desk, pages, log))
    ended = asyncio.create_task(desk.ended.wait())
    terminated = asyncio.create_task(sigterm_received().wait())
    try:
        await pages.show_window()
        await asyncio.wait({events, ended, terminated}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        # The call's memory first: Claude Code kills the bridge 2 s after asking it to stop, 0.5 s
        # when the session exits (sigterm_received), and the steps after this can take longer:
        # hosted Prism took 1 s to close a call, and a keeper takes up to KEEPER_START_S to
        # start. desk.close() writes the record again, with what ending the call added.
        desk.remember_call()
        for task in (events, ended, terminated):
            task.cancel()
        await asyncio.gather(events, ended, terminated, return_exceptions=True)
        await pages.stop()
        await desk.close()
        await runner.cleanup()
        log("bridge", "exit")
        log.close()
    return 0


def sigterm_received() -> asyncio.Event:
    """Set when SIGTERM comes, which then means stop, as stdin's end does. Claude Code stops the
    bridge ($.process.close) by closing its stdin and, about 10 ms later, sending SIGTERM to its
    whole process tree, uv included; it kills the tree 2 s after that, or 0.5 s when the session
    itself exits (Claude Code 2.1.351). Python's default for SIGTERM is to die at once, before the
    call is remembered. Handled from when a call can run: before that, dying at once loses
    nothing."""
    received = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, received.set)
    return received


def show_page(url: str, panel: Panel) -> None:
    how = open_window(url, data_dir() / "browser")
    panel.page_served(url, REACH_BY_WINDOW.get(how, wire.Reach.LINK))


def reach_without_window(environ: Mapping[str, str]) -> wire.Reach:
    """How the user gets to the page when no window is opened for it, as open_window decides."""
    if is_remote(environ) and not environ.get("PRISM_VOICE_NO_WINDOW"):
        return wire.Reach.REMOTE
    return wire.Reach.LINK


async def read_events(desk: Desk, pages: PageService, log) -> None:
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
            await pages.open()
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
