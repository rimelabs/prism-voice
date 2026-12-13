"""A port forward that behaves like VS Code's automatic one, for the voice page on a remote machine.

VS Code scans the remote's listening ports every 2 seconds or more. It drops the forward of a port
that stopped listening, and forwards it again only at a scan after the port listens again: the
browser can't reach a bridge that bound the port a moment ago. Here, deterministically: the forward
goes once the port has not listened for DROP_S, and comes back REFORWARD_S after it listens again.
"""

import asyncio
import contextlib
import socket

DROP_S = 1.0
REFORWARD_S = 3.0  # Longer than the next bridge's wait for the window left open.
CHECK_S = 0.05


def listens(port: int) -> bool:
    """Whether something listens on 127.0.0.1:port, read as VS Code reads it."""
    wanted = f"0100007F:{port:04X}"
    with open("/proc/net/tcp") as table:
        for line in table.readlines()[1:]:
            fields = line.split()
            if fields[1] == wanted and fields[3] == "0A":  # 0A: LISTEN.
                return True
    return False


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class VSCodeLikeForward:
    """localhost:local_port in the browser, forwarded to 127.0.0.1:remote_port."""

    def __init__(self, remote_port: int):
        self.remote_port = remote_port
        self.local_port = free_port()
        self.drops = 0
        self._server: asyncio.Server | None = None
        self._pipes: set[asyncio.Task] = set()
        self._watch: asyncio.Task | None = None

    def url(self, bridge_url: str) -> str:
        return bridge_url.replace(f":{self.remote_port}/", f":{self.local_port}/")

    async def start(self) -> None:
        self._watch = asyncio.create_task(self._follow())

    async def stop(self) -> None:
        if self._watch is not None:
            self._watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._watch
        await self._drop()

    async def _follow(self) -> None:
        loop = asyncio.get_running_loop()
        changed_at = loop.time()
        was = listens(self.remote_port)
        while True:
            now = listens(self.remote_port)
            if now != was:
                was, changed_at = now, loop.time()
            quiet = loop.time() - changed_at
            if self._server is None and now and (quiet >= REFORWARD_S or self.drops == 0):
                self._server = await asyncio.start_server(self._pipe, "127.0.0.1",
                                                          self.local_port)
            elif self._server is not None and not now and quiet >= DROP_S:
                self.drops += 1
                await self._drop()
            await asyncio.sleep(CHECK_S)

    async def _drop(self) -> None:
        if self._server is not None:
            self._server.close()
            self._server = None
        for pipe in list(self._pipes):
            pipe.cancel()

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._pipes.add(task)
        try:
            up_reader, up_writer = await asyncio.open_connection("127.0.0.1", self.remote_port)
        except OSError:
            writer.close()
            self._pipes.discard(task)
            return

        async def copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError, ConnectionError):
                while data := await source.read(65536):
                    sink.write(data)
                    await sink.drain()
            with contextlib.suppress(OSError, ConnectionError, RuntimeError):
                sink.write_eof()

        try:
            await asyncio.gather(copy(reader, up_writer), copy(up_reader, writer))
        finally:
            for side in (writer, up_writer):
                side.close()
            self._pipes.discard(task)
