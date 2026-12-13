"""One voice per machine: the bridge that has it serves the voice page; /prism in another
session takes it over, and /prism back here takes it back.

Each /prism session runs its own bridge and Prism call. Two at once can't share the port, and on
two ports both pages would hear the mic and both Prisms could answer. So bridges find each other
through a Unix socket in the user's runtime folder (mode 700: only this user's bridges can ask),
and a bridge asks the one that has the voice to hand it over before it binds its port.
VoiceHandover owns where this bridge stands:

    TAKING ──the holder handed over, or there was none──► (port bound) HOLDING
    TAKING ──the port is held by something that isn't a bridge──► PORT_TAKEN
    HOLDING ──another bridge asks──► HANDING_OVER
    HANDING_OVER ──call ended, memory written, port released──► HANDED_OVER
    HANDED_OVER, PORT_TAKEN ──/prism in this session──► TAKING
    HOLDING ──/prism off, the session ended, or the call ended by voice──► STOPPING

Only a HOLDING bridge takes a page. The holder answers only once its call has ended and its
memory record is written, so a bridge in the same project that reads memory after the answer
sees that call.

One window per machine: every bridge serves the page under the same window key, kept in the same
folder (mode 600), so a page left open finds whichever bridge holds the port next and takes its
call, with no new window and no new link. A bridge that lets go of the voice while its window is
open (WindowSeen says) keeps the key for it; otherwise it deletes it, so the next bridge knows no
window waits and opens one at once, under a new key. The key never leaves this user's files, the
band and the browser: other users on the machine can reach the port but can't read the folder.

A bridge that exits while its window is open hands its port, still listening, to a keeper
(keeper.py) instead of freeing it. A forwarded port (VS Code's) goes when nothing listens on it,
and comes back only seconds after the next bridge listens: the window couldn't reach that bridge
in time, and the user would get a new link. The keeper holds the port and answers asks as a
holder would.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import secrets
import socket
import stat
import subprocess
import sys
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from aiohttp import web

SOCKET_NAME = "voice.sock"
WINDOW_KEY_NAME = "window.key"
WINDOW_KEY = re.compile(r"[A-Za-z0-9_-]{22,64}")  # As secrets.token_urlsafe(16) and longer.
ASK = {"type": "hand over"}
HANDED_OVER_REPLY = {"type": "handed over"}
NOT_HOLDING_REPLY = {"type": "not holding"}
# The holder ends its call first: Prism's close takes up to a few seconds.
HANDOVER_WAIT_S = 15.0
BIND_TRIES = 20  # Right after a handover the port is free; this covers a slow close.
BIND_RETRY_S = 0.1
# An ask can reach a bridge on its way out, before its keeper has taken the socket: ask again.
ASK_AGAIN_FOR_S = 3.0
ASK_AGAIN_EVERY_S = 0.1
KEEPER_START_S = 5.0
CLOSE_CONNECTIONS_S = 1.0  # By now the call is over; a request still running gets this long.


class Holding(Enum):
    TAKING = "asking the bridge that has the voice to hand it over, then binding the port"
    HOLDING = "this bridge has the voice: its page is served on the port"
    HANDING_OVER = "another bridge asked: the call ends, memory is written, the port goes"
    HANDED_OVER = "another session has the voice; /prism here takes it back"
    PORT_TAKEN = "the port is held by something that isn't a bridge; /prism here tries again"
    STOPPING = "this bridge is exiting: no new page; the port goes"


@dataclass(frozen=True)
class WindowKey:
    """The voice page's path on the port: http://localhost:<port>/<value>/."""

    value: str
    # An earlier bridge let go with its page attached: that page may be waiting for this one.
    page_may_wait: bool


class PortTaken(Exception):
    """The port is held by something that didn't hand it over: another program, or a bridge
    too old to know about handing over."""

    def __init__(self, port: int, error: OSError):
        super().__init__(f"port {port}: {error}")
        self.port = port
        self.notice = (f"Port {port} is in use by another program, or by an older prism-voice. "
                       "Close it, or set another port in /config (prism-voice, Port).")


def handover_folder(environ: Mapping[str, str]) -> Path:
    """Where this user's bridges meet: PRISM_VOICE_RUNTIME_DIR (tests), else the user's
    runtime folder, else a folder of the user's own under the temp folder."""
    if explicit := environ.get("PRISM_VOICE_RUNTIME_DIR", "").strip():
        return Path(explicit)
    if runtime := environ.get("XDG_RUNTIME_DIR", "").strip():
        return Path(runtime) / "prism-voice"
    return Path(tempfile.gettempdir()) / f"prism-voice-{os.getuid()}"


class VoiceHandover:
    """This bridge's hold on the machine's one voice: its page's port, and the socket other
    bridges ask it on."""

    def __init__(self, folder: Path, port: int, log: Callable[..., None]):
        self.folder = folder
        self.port = port
        self.log = log
        self.holding = Holding.TAKING
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._asks: asyncio.Server | None = None
        self._give_up: Callable[[], Awaitable[None]] | None = None
        self._asks_inode: int | None = None

    @property
    def _socket(self) -> Path:
        return self.folder / SOCKET_NAME

    @property
    def _window_key_file(self) -> Path:
        return self.folder / WINDOW_KEY_NAME

    @property
    def serves_pages(self) -> bool:
        return self.holding is Holding.HOLDING

    # --- Taking the voice --------------------------------------------------------------------
    async def ask_holder(self) -> bool:
        """Asks the bridge or keeper that has the voice, if any, to hand it over; True once it
        has: its call has ended, its memory is written and its port is free."""
        self.holding = Holding.TAKING
        if not self._folder_is_private():
            return False
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + ASK_AGAIN_FOR_S
        was_exiting = False  # A holder on its way out: its port goes, or to its keeper.
        while (reply := await self._ask_once()) == NOT_HOLDING_REPLY and loop.time() < give_up_at:
            was_exiting = True
            await asyncio.sleep(ASK_AGAIN_EVERY_S)
        handed = reply == HANDED_OVER_REPLY or (reply is None and was_exiting)
        if reply is not None or was_exiting:
            self.log("handover", "asked", handed_over=handed)
        return handed

    async def _ask_once(self) -> dict | None:
        """The holder's reply; None when nobody listens on the socket, or the ask failed."""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(self._socket)), 2.0)
        except (OSError, TimeoutError):
            return None  # Nobody has it, or a bridge that died left its socket behind.
        try:
            writer.write((json.dumps(ASK) + "\n").encode())
            await writer.drain()
            return _message(await asyncio.wait_for(reader.readline(), HANDOVER_WAIT_S))
        except (OSError, TimeoutError) as error:
            self.log("handover", "ask.failed", error=repr(error))
            return None
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def hold(self, runner: web.AppRunner, give_up: Callable[[], Awaitable[None]],
                   after_handover: bool, listening: socket.socket | None = None) -> int:
        """Binds the port, or serves on the listening socket a bridge passed on, and listens for
        other bridges' asks; the port. give_up ends this bridge's call and writes its memory,
        when another bridge asks for the voice."""
        self._give_up = give_up
        tries = BIND_TRIES if after_handover else 1
        for attempt in range(tries):
            site = (web.SockSite(runner, listening) if listening is not None
                    else web.TCPSite(runner, "127.0.0.1", self.port))
            try:
                await site.start()
                break
            except OSError as error:
                if attempt == tries - 1:
                    self.holding = Holding.PORT_TAKEN
                    raise PortTaken(self.port, error) from None
                await asyncio.sleep(BIND_RETRY_S)
        self._runner, self._site = runner, site
        await self._listen()
        self.holding = Holding.HOLDING
        port = site._server.sockets[0].getsockname()[1]  # The port 0 became.
        self.log("handover", "holding", port=port)
        return port

    async def _listen(self) -> None:
        if not self._folder_is_private():
            self.log("handover", "unshared", folder=str(self.folder))
            return
        with contextlib.suppress(FileNotFoundError):
            self._socket.unlink()  # The last holder's, or one a dead bridge left.
        self._asks = await asyncio.start_unix_server(self._answer, path=str(self._socket))
        os.chmod(self._socket, 0o600)
        self._asks_inode = os.stat(self._socket).st_ino

    # --- The window key ----------------------------------------------------------------------
    def window_key(self) -> WindowKey:
        """The key the last holder left, or a new one saved for the next bridge. Read after the
        holder has answered: it decides, as it lets go, whether to leave its key."""
        if not self._folder_is_private():
            return WindowKey(secrets.token_urlsafe(16), page_may_wait=False)
        if (left := self._read_window_key()) is not None:
            return WindowKey(left, page_may_wait=True)
        key = secrets.token_urlsafe(16)
        try:
            self._write_window_key(key)
        except OSError as error:
            self.log("handover", "window_key.unsaved", error=type(error).__name__)
        return WindowKey(key, page_may_wait=False)

    def let_go_of_window_key(self, window_open: bool) -> None:
        """As this bridge lets go of the voice: an open window keeps the key, to find the next
        bridge; with none, the key goes, so the next bridge opens a window at once."""
        if window_open:
            return
        with contextlib.suppress(FileNotFoundError):
            self._window_key_file.unlink()

    def saved_window_key(self) -> str | None:
        return self._read_window_key() if self._folder_is_private() else None

    def _read_window_key(self) -> str | None:
        """The saved key, if the file is this user's own, private, and holds a key."""
        try:
            fd = os.open(self._window_key_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            return None
        with os.fdopen(fd) as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077):
                return None
            key = file.read(100).strip()
        return key if WINDOW_KEY.fullmatch(key) else None

    def _write_window_key(self, key: str) -> None:
        """Written whole under another name, then renamed: a reader never sees half a key."""
        draft = self.folder / f"{WINDOW_KEY_NAME}.{os.getpid()}"
        with contextlib.suppress(FileNotFoundError):
            draft.unlink()
        fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as file:
            file.write(key)
        os.replace(draft, self._window_key_file)

    def _folder_is_private(self) -> bool:
        """The folder exists, is this user's, and no one else can enter it."""
        try:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = os.lstat(self.folder)
        except OSError:
            return False
        return (stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and not info.st_mode & 0o077)

    # --- Handing it over ---------------------------------------------------------------------
    async def _answer(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), 5.0)
            if _message(line) != ASK or self.holding is not Holding.HOLDING:
                writer.write((json.dumps(NOT_HOLDING_REPLY) + "\n").encode())
                return
            self.holding = Holding.HANDING_OVER
            self.log("handover", "asked.by_another")
            assert self._give_up is not None
            try:
                await self._give_up()
            except Exception as error:  # The user asked for the voice there: it goes anyway.
                self.log("handover", "give_up.failed", error=repr(error))
            await self.release()
            self.holding = Holding.HANDED_OVER
            writer.write((json.dumps(HANDED_OVER_REPLY) + "\n").encode())
            await writer.drain()
            self.log("handover", "handed_over")
        except (OSError, TimeoutError) as error:
            self.log("handover", "answer.failed", error=repr(error))
        finally:
            writer.close()

    @property
    def asks_reach_here(self) -> bool:
        """Whether the socket in the folder is still this one's: its folder could be gone."""
        try:
            return os.stat(self._socket).st_ino == self._asks_inode
        except OSError:
            return False

    def stop(self) -> None:
        """The bridge is exiting: no new page attaches while the port goes."""
        self.holding = Holding.STOPPING

    async def pass_to_keeper(self, log_dir: Path) -> bool:
        """Hands the listening port to a keeper process of its own, which outlives this bridge
        and takes over the asks; True once it has. Call before release()."""
        if self._site is None or not self._folder_is_private():
            return False
        listening = self._site._server.sockets[0]  # The socket itself: no moment unbound.
        port = listening.getsockname()[1]
        try:
            # Its own session: it outlives this bridge and the Claude Code session around it.
            keeper = subprocess.Popen(
                [sys.executable, "-m", "prism_voice.keeper", str(listening.fileno()), str(port),
                 str(self.folder), str(log_dir)],
                pass_fds=(listening.fileno(),), start_new_session=True,
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as error:
            self.log("handover", "keeper.failed", error=repr(error))
            return False
        try:
            line = await asyncio.wait_for(asyncio.to_thread(keeper.stdout.readline),
                                          KEEPER_START_S)
        except TimeoutError:
            line = b""
        kept = line.strip() == b"keeping"
        if not kept:
            keeper.kill()
        keeper.stdout.close()
        self.log("handover", "keeper", started=kept, pid=keeper.pid)
        return kept

    async def release(self) -> None:
        """Frees the port, closes the connections browsers keep open to it, and stops listening
        for asks."""
        if self._asks is not None:
            self._asks.close()  # Unlinks the socket, unless another holder's replaced it.
            self._asks = None
        if self._site is not None:
            await self._site.stop()
            self._site = None
        if self._runner is not None and self._runner.server is not None:
            # A browser reuses an idle connection for its next request to the port, even one
            # for the next bridge's page: closed, the request goes to whoever binds it next.
            # Idle ones close at once; a request still running gets CLOSE_CONNECTIONS_S.
            self._runner.server.pre_shutdown()
            await self._runner.server.shutdown(CLOSE_CONNECTIONS_S)


def _message(line: bytes) -> dict | None:
    with contextlib.suppress(ValueError):
        value = json.loads(line)
        return value if isinstance(value, dict) else None
    return None
