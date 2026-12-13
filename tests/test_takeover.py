"""One voice per machine: /prism in a second session takes the voice from the first, and /prism
back in the first takes it back.

Two real bridge children, as two sessions' plugins run them, on the same port and one fake
Prism server. The test is both plugins (stdin and stdout) and both voice pages (WebSockets), and
asserts what each gets: the band's view, the page's status, and what each Prism hears.
"""

import asyncio
import contextlib
import json
import os
import socket
import sys
from pathlib import Path

import aiohttp
from fakes import WAIT_S, FakePrism
from test_main import ROOT, fake_prism_server

A_HISTORY = "A's own typed prompt: rename the parser module"
B_HISTORY = "B's own typed prompt: write the release notes"
A_REQUEST = "add a test for the parser"
A_RESULT = "Added the parser test, and all tests pass."


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Session:
    """One Claude Code session's bridge child: what its plugin writes and reads."""

    def __init__(self, child: asyncio.subprocess.Process):
        self.child = child
        self.commands: list[dict] = []
        self._changed = asyncio.Event()
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls, tmp_path: Path, name: str, prism_url: str, port: int, project: str,
                    history: str) -> "Session":
        env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
               "PRISM_VOICE_DATA_DIR": str(tmp_path / "data"), "PRISM_VOICE_PORT": str(port),
               "PRISM_VOICE_LOG_DIR": str(tmp_path / f"logs-{name}"),
               "PRISM_VOICE_PROJECT": project, "PYTHONPATH": str(ROOT / "src")}
        env.pop("RIME_API_KEY", None)
        child = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
        session = cls(child)
        await session.send({"type": "history", "messages": [{"role": "user", "text": history}]})
        return session

    async def _read(self) -> None:
        while line := await self.child.stdout.readline():
            self.commands.append(json.loads(line))
            self._changed.set()

    async def send(self, event: dict) -> None:
        self.child.stdin.write((json.dumps(event) + "\n").encode())
        await self.child.stdin.drain()

    @property
    def view(self) -> dict:
        return [c for c in self.commands if c["type"] == "view"][-1]

    async def until(self, predicate, timeout: float = WAIT_S) -> None:
        async with asyncio.timeout(timeout):
            while not predicate():
                self._changed.clear()
                await self._changed.wait()

    async def view_until(self, voice: str) -> dict:
        await self.until(lambda: any(c["type"] == "view" for c in self.commands)
                         and self.view["voice"] == voice)
        return self.view

    async def stop(self) -> None:
        if self.child.returncode is None:
            self.child.stdin.close()
            try:
                async with asyncio.timeout(5):
                    await self.child.wait()
            except TimeoutError:
                self.child.kill()
                await self.child.wait()
        self._reader.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._reader


async def open_page(http: aiohttp.ClientSession, url: str):
    origin = "/".join(url.split("/", 3)[:3])
    return await http.ws_connect(url + "ws", headers={"Origin": origin})


async def page_statuses_until_closed(page) -> list[dict]:
    seen = []
    async with asyncio.timeout(WAIT_S):
        async for message in page:
            if message.type is aiohttp.WSMsgType.TEXT:
                seen.append(json.loads(message.data))
    return seen


async def connected(prisms: list[FakePrism], count: int) -> FakePrism:
    async with asyncio.timeout(WAIT_S):
        while len(prisms) < count or prisms[count - 1].settings is None:
            await asyncio.sleep(0.02)
    return prisms[count - 1]


def everything_told(prism: FakePrism) -> str:
    """All a Prism conversation was given: its instructions, notes and replies asked for."""
    return json.dumps(prism.sent)


async def voice_task(session: Session, prism: FakePrism, words: str, call_id: str) -> str:
    """A request the user makes by voice; its turn starts in Claude Code. The task's id."""
    prism.user_started(f"item_{call_id}")
    prism.user_said(f"item_{call_id}", words)
    prism.delegate(f"resp_{call_id}", call_id)
    await session.until(lambda: any(c["type"] == "submit" for c in session.commands))
    submit = [c for c in session.commands if c["type"] == "submit"][-1]
    await session.send({"type": "turn.started", "turn": f"turn_{call_id}", "task": submit["task"],
                        "text": submit["text"]})
    return submit["task"]


def remembered(tmp_path: Path, project: str) -> list[list[str]]:
    """The memory file's calls, newest first, each as the requests it holds."""
    name = "".join(c if c.isalnum() else "-" for c in project)
    data = json.loads((tmp_path / "data" / "memory" / f"{name}.json").read_text())
    return [[r["asked"] for r in call["requests"]] for call in data["calls"]]


async def test_prism_in_another_session_takes_the_voice_and_a_result_waits_for_its_session(
        tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)
    b = None
    try:
        url_a = (await a.view_until("waiting for page"))["page"]
        assert f":{port}/" in url_a
        async with aiohttp.ClientSession() as http:
            page_a = await open_page(http, url_a)
            prism_a = await connected(prisms, 1)
            await voice_task(a, prism_a, A_REQUEST, "call_1")

            b = await Session.start(tmp_path, "b", prism_url, port, "/work/notes", B_HISTORY)
            url_b = (await b.view_until("waiting for page"))["page"]
            # A gave the voice up: its band says so, its page was told and closed, its Prism
            # conversation is closed, and its port is B's.
            assert (await a.view_until("moved"))["work"] == "working"
            statuses = await page_statuses_until_closed(page_a)
            assert statuses[-1]["state"] == "moved"
            assert "another Claude Code session" in statuses[-1]["detail"]
            assert prism_a.closed
            assert f":{port}/" in url_b and url_b != url_a
            # A's page can't reach B: B serves its own token only, so B's page starts afresh.
            async with http.get(url_a) as response:
                assert response.status == 404

            page_b = await open_page(http, url_b)
            prism_b = await connected(prisms, 2)
            await prism_b.until(lambda: prism_b.system_notes())  # The recap: B's history.
            told_b = everything_told(prism_b)
            assert B_HISTORY in told_b
            assert A_HISTORY not in told_b and A_REQUEST not in told_b

            # A's task ends while B has the voice: nobody says its result yet.
            await a.send({"type": "turn.ended", "turn": "turn_call_1", "answer": A_RESULT,
                          "reason": "answer"})
            await a.until(lambda: a.view["work"] == "idle")
            await asyncio.sleep(0.5)
            assert len(prisms) == 2
            assert not any(A_RESULT in everything_told(prism) for prism in prisms)
            # Nor does the result take the voice back: B keeps it until /prism in A.
            assert a.view["voice"] == "moved" and b.view["voice"] == "listening"

            # /prism in A takes the voice back; the result is said there.
            await a.send({"type": "open"})
            assert (await b.view_until("moved"))["voice"] == "moved"
            url_a2 = (await a.view_until("waiting for page"))["page"]
            await page_statuses_until_closed(page_b)
            assert prism_b.closed
            page_a2 = await open_page(http, url_a2)
            prism_a2 = await connected(prisms, 3)
            await prism_a2.until(lambda: A_RESULT in everything_told(prism_a2))
            assert A_RESULT not in everything_told(prism_b)
            await page_a2.close()
            await page_b.close()
    finally:
        await a.stop()
        if b is not None:
            await b.stop()
        await runner.cleanup()


async def test_in_the_same_project_each_session_reads_the_others_call_and_keeps_it(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)
    b = None
    try:
        url_a = (await a.view_until("waiting for page"))["page"]
        async with aiohttp.ClientSession() as http:
            page_a = await open_page(http, url_a)
            await voice_task(a, await connected(prisms, 1), A_REQUEST, "call_1")
            await page_a.close()  # The page left while the task runs: its record says so.
            await a.view_until("waiting for page")
            await a.send({"type": "turn.ended", "turn": "turn_call_1", "answer": A_RESULT,
                          "reason": "answer"})
            await a.until(lambda: a.view["work"] == "idle")

            # B in the same project: A writes its record, done now, before B reads memory.
            b = await Session.start(tmp_path, "b", prism_url, port, "/work/calc", B_HISTORY)
            url_b = (await b.view_until("waiting for page"))["page"]
            assert remembered(tmp_path, "/work/calc") == [[A_REQUEST]]
            page_b = await open_page(http, url_b)
            prism_b = await connected(prisms, 2)
            instructions_b = prism_b.settings["instructions"]
            assert f'the user asked Claude Code: "{A_REQUEST}"' in instructions_b
            # A's call, as its record has it; never A's own session or conversation.
            assert A_HISTORY not in everything_told(prism_b)
            await voice_task(b, prism_b, "write the changelog", "call_2")
            await b.send({"type": "turn.ended", "turn": "turn_call_2", "answer": "Written.",
                          "reason": "answer"})

            # A takes the voice back: B's call is written, and A reads it as an earlier one.
            await a.send({"type": "open"})
            url_a2 = (await a.view_until("waiting for page"))["page"]
            assert remembered(tmp_path, "/work/calc") == [["write the changelog"], [A_REQUEST]]
            page_a2 = await open_page(http, url_a2)
            prism_a2 = await connected(prisms, 3)
            assert ('the user asked Claude Code: "write the changelog"'
                    in prism_a2.settings["instructions"])
            await page_a2.close()
            await page_b.close()
        await b.stop()
        await a.stop()
        # Each wrote last what it knew, and neither dropped the other's call.
        assert remembered(tmp_path, "/work/calc") == [[A_REQUEST], ["write the changelog"]]
    finally:
        await a.stop()
        if b is not None:
            await b.stop()
        await runner.cleanup()


async def test_an_idle_session_holding_the_port_hands_it_over(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)
    b = None
    try:
        await a.view_until("waiting for page")  # Served, never opened: idle since.
        b = await Session.start(tmp_path, "b", prism_url, port, "/work/notes", B_HISTORY)
        assert f":{port}/" in (await b.view_until("waiting for page"))["page"]
        await a.view_until("moved")
        assert not prisms  # Neither opened a Prism conversation for it.
    finally:
        await a.stop()
        if b is not None:
            await b.stop()
        await runner.cleanup()
