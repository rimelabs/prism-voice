"""One voice per machine: /prism in a second session takes the voice from the first, and /prism
back in the first takes it back. One window per machine: the voice window left open takes the
next session's call, and a window opens only when none is left open.

Real bridge children, as the sessions' plugins run them, on the same port and one fake Prism
server. The test is the plugins (stdin and stdout), the voice page (a WebSocket that rejoins the
port as the page's script does) and, where it matters, the browser a window opens in (a fake
Chromium on PATH that writes down each window). It asserts what each gets: the band's view, the
page's status, the windows opened, and what each Prism hears.
"""

import asyncio
import contextlib
import json
import os
import socket
import sys
from pathlib import Path

import aiohttp
import pytest
from fakes import WAIT_S, FakePrism
from forwarding import DROP_S, VSCodeLikeForward
from test_main import ROOT, fake_prism_server

from prism_voice.__main__ import PAGE_WAIT_S
from prism_voice.instructions import RESULT_INSTRUCTION

A_HISTORY = "A's own typed prompt: rename the parser module"
B_HISTORY = "B's own typed prompt: write the release notes"
A_REQUEST = "add a test for the parser"
A_RESULT = "Added the parser test, and all tests pass."
C_HISTORY = "C's own typed prompt: bump the version"
REMOTE_MARKS = ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY", "REMOTE_CONTAINERS", "CODESPACES")
HANDOVER_CAP_S = 10.0  # The holder closes its Prism conversation and writes memory first.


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
                    history: str, desktop: Path | None = None) -> "Session":
        """desktop: a folder with a browser in it; the session then runs on a desktop and may
        open windows. Without one, it opens none."""
        env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
               "PRISM_VOICE_DATA_DIR": str(tmp_path / "data"), "PRISM_VOICE_PORT": str(port),
               "PRISM_VOICE_LOG_DIR": str(tmp_path / f"logs-{name}"),
               "PRISM_VOICE_PROJECT": project, "PYTHONPATH": str(ROOT / "src")}
        env.pop("RIME_API_KEY", None)
        if desktop is not None:
            for name in (*REMOTE_MARKS, "PRISM_VOICE_NO_WINDOW"):
                env.pop(name, None)
            env.update(PATH=str(desktop), DISPLAY=":0")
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

    @property
    def served(self) -> str:
        """The page's URL, as the band last showed it."""
        return [c["page"] for c in self.commands if c["type"] == "view" and c["page"]][-1]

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


async def page_rejoins(http: aiohttp.ClientSession, url: str):
    """What the voice page left open does once its bridge lets go: asks the port until a bridge
    that has the voice serves its key, then joins it."""
    async with asyncio.timeout(HANDOVER_CAP_S):
        while True:
            with contextlib.suppress(aiohttp.ClientConnectionError):
                async with http.head(url) as answer:
                    if answer.status == 200:
                        return await open_page(http, url)
                    assert answer.status == 503, answer.status  # A bridge letting go.
            await asyncio.sleep(0.1)


def desktop(tmp_path: Path) -> tuple[Path, Path]:
    """A desktop's PATH with only a Chromium in it, which writes down each window it opens
    instead; and that record."""
    folder, record = tmp_path / "bin", tmp_path / "windows-opened"
    folder.mkdir()
    browser = folder / "chromium"
    browser.write_text('#!/bin/sh\nfor arg in "$@"; do case "$arg" in --app=*) '
                       f'echo "${{arg#--app=}}" >> {record};; esac; done\n')
    browser.chmod(0o755)
    return folder, record


def windows_opened(record: Path) -> list[str]:
    return record.read_text().split() if record.exists() else []


async def until_windows(record: Path, count: int) -> list[str]:
    async with asyncio.timeout(WAIT_S):
        while len(windows_opened(record)) < count:
            await asyncio.sleep(0.02)
    return windows_opened(record)


async def page_statuses_until(page, state: str) -> list[dict]:
    seen = []
    async with asyncio.timeout(WAIT_S):
        while not seen or seen[-1]["state"] != state:
            message = await page.receive()
            assert message.type is aiohttp.WSMsgType.TEXT, f"closed first; saw {seen}"
            if (status := json.loads(message.data))["type"] == "status":
                seen.append(status)
    return seen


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


async def test_prism_in_another_session_takes_the_voice_and_its_window_and_a_result_waits(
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
            # A gave the voice up: its band says so, its page was told and closed, its Prism
            # conversation is closed, and its port is B's.
            assert (await a.view_until("moved"))["work"] == "working"
            statuses = await page_statuses_until_closed(page_a)
            assert statuses[-1]["state"] == "moved"
            assert "another Claude Code session" in statuses[-1]["detail"]
            assert prism_a.closed
            # The window stays: B serves the page where A did, and the page joins B's call.
            page_b = await page_rejoins(http, url_a)
            prism_b = await connected(prisms, 2)
            assert b.served == url_a
            first_b = await page_statuses_until(page_b, "listening")
            assert [m["state"] for m in first_b] == ["connecting", "listening"]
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

            # /prism in A takes the voice back, and the window with it; the result is said there.
            await a.send({"type": "open"})
            assert (await b.view_until("moved"))["voice"] == "moved"
            await page_statuses_until_closed(page_b)
            assert prism_b.closed
            page_a2 = await page_rejoins(http, url_a)
            prism_a2 = await connected(prisms, 3)
            assert a.served == url_a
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


async def test_a_window_left_open_takes_the_next_sessions_call_and_no_window_opens(tmp_path):
    """(a) B takes the voice from A, then (b, c) B stops (/prism off, or its session ended) and
    C starts: the one window serves all three calls."""
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    on_path, record = desktop(tmp_path)
    sessions = []
    try:
        a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY, on_path)
        sessions.append(a)
        url = (await a.view_until("waiting for page"))["page"]
        assert await until_windows(record, 1) == [url]  # The first window there is.
        async with aiohttp.ClientSession() as http:
            page = await open_page(http, url)
            await connected(prisms, 1)

            b = await Session.start(tmp_path, "b", prism_url, port, "/work/notes", B_HISTORY,
                                    on_path)
            sessions.append(b)
            await page_statuses_until_closed(page)
            page = await page_rejoins(http, url)
            prism_b = await connected(prisms, 2)
            await b.view_until("listening")
            assert B_HISTORY in everything_told(prism_b)

            await b.stop()  # Its plugin closed stdin: /prism off, or the session ended.
            await page_statuses_until_closed(page)
            c = await Session.start(tmp_path, "c", prism_url, port, "/work/site", C_HISTORY,
                                    on_path)
            sessions.append(c)
            page = await page_rejoins(http, url)
            prism_c = await connected(prisms, 3)
            await c.view_until("listening")
            told_c = everything_told(prism_c)
            assert C_HISTORY in told_c and B_HISTORY not in told_c and A_HISTORY not in told_c
            await asyncio.sleep(0.3)  # A window opened late would show by now.
            assert windows_opened(record) == [url]
            await page.close()
    finally:
        for session in sessions:
            await session.stop()
        await runner.cleanup()


async def test_with_no_window_left_open_the_next_session_opens_one_at_once(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    on_path, record = desktop(tmp_path)
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY, on_path)
    b = None
    try:
        url_a = (await a.view_until("waiting for page"))["page"]
        await until_windows(record, 1)
        async with aiohttp.ClientSession() as http:
            page = await open_page(http, url_a)
            # The page's files come on another connection, which the browser keeps open.
            async with http.get(url_a + "app.js") as loaded:
                assert loaded.status == 200 and await loaded.read()
            await connected(prisms, 1)
            await page.close()  # The user closed the window.
            await a.view_until("waiting for page")

            started = asyncio.get_running_loop().time()
            b = await Session.start(tmp_path, "b", prism_url, port, "/work/notes", B_HISTORY,
                                    on_path)
            opened = await until_windows(record, 2)
            assert asyncio.get_running_loop().time() - started < PAGE_WAIT_S  # No wait for it.
            # Under a new key: no page waits on the old one.
            assert opened[1] == b.served != url_a
            async with http.get(b.served) as loaded:  # Not on the connection A kept open.
                assert loaded.status == 200
    finally:
        await a.stop()
        if b is not None:
            await b.stop()
        await runner.cleanup()




async def hang_up_by_voice(prism: FakePrism, call_id: str) -> None:
    """The user says goodbye: Prism calls end_call, then says its goodbye."""
    prism.tool_call(f"resp_{call_id}", call_id, "end_call", {})
    output = await prism.tool_output_for(call_id)
    prism.end_response(f"resp_{call_id}")  # Its continuation is the goodbye.
    return output


async def ends_how(how: str, session: Session, prism: FakePrism, page) -> None:
    """The call ends, and the bridge exits, as the user asked."""
    if how == "/prism off just as the window's connection broke":
        page._response.connection.transport.abort()  # No close frame: the window is still open.
        await asyncio.sleep(0.3)
        session.child.stdin.close()
        async with asyncio.timeout(WAIT_S):
            assert await session.child.wait() == 0
        return
    if how == "/prism off":  # Or the session ended: the plugin closes the bridge's stdin.
        session.child.stdin.close()
    else:
        if how == "by voice while Claude Code works":
            await voice_task(session, prism, A_REQUEST, "call_1")
            assert "Not ended" in json.dumps(await hang_up_by_voice(prism, "tool_0"))
        await hang_up_by_voice(prism, "tool_1")
    seen = await page_statuses_until_closed(page)  # The bridge exits, and its socket.
    if how != "/prism off":
        assert [m for m in seen if m["type"] == "status"][-1]["state"] == "ended"
    async with asyncio.timeout(WAIT_S):
        assert await session.child.wait() == 0


@pytest.mark.parametrize("how, next_session", [
    ("by voice", "the same session"), ("by voice", "another session"),
    ("by voice while Claude Code works", "the same session"),
    ("/prism off", "the same session"), ("/prism off", "another session"),
    ("/prism off just as the window's connection broke", "another session")])
async def test_after_the_call_ends_the_window_waits_and_takes_the_next_call(
        tmp_path, how, next_session):
    """On a remote machine, through a port forward like VS Code's, which goes when nothing listens
    on the port for a while: the window the call ended in takes the next /prism's call."""
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    on_path, record = desktop(tmp_path)
    forward = VSCodeLikeForward(port)
    await forward.start()
    sessions = []
    try:
        a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY, on_path)
        sessions.append(a)
        served = (await a.view_until("waiting for page"))["page"]
        assert await until_windows(record, 1) == [served]
        url = forward.url(served)  # The browser is on the user's own machine.
        async with aiohttp.ClientSession() as http:
            page = await page_rejoins(http, url)
            await ends_how(how, a, await connected(prisms, 1), page)
            await asyncio.sleep(DROP_S + 1.0)  # The user takes a few seconds.

            # /prism again: a new bridge, for this session or another one.
            if next_session == "the same session":
                project, history = "/work/calc", A_HISTORY
            else:
                project, history = "/work/notes", B_HISTORY
            again = await Session.start(tmp_path, "again", prism_url, port, project, history,
                                        on_path)
            sessions.append(again)
            page = await page_rejoins(http, url)
            prism = await connected(prisms, 2)
            await again.view_until("listening")
            assert history in everything_told(prism)
            await asyncio.sleep(0.3)  # A window opened late would show by now.
            assert windows_opened(record) == [served]  # No new window,
            assert {c["page"] for c in again.commands
                    if c["type"] == "view" and c["page"]} <= {served}  # nor a new link.
            assert forward.drops == 0  # The port listened all along.
            await page.close()
    finally:
        for session in sessions:
            await session.stop()
        await forward.stop()
        await runner.cleanup()


async def test_a_result_that_came_while_voice_was_off_is_said_when_the_session_has_it_again(
        tmp_path):
    """A goodbye by voice while Claude Code works; the result comes while voice is off; /prism in
    the same session. The plugin tells the new bridge of the turn and how it ended, and the new
    call says the result right after its greeting, once."""
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)
    again = None
    try:
        url = (await a.view_until("waiting for page"))["page"]
        async with aiohttp.ClientSession() as http:
            page = await open_page(http, url)
            await ends_how("by voice while Claude Code works", a, await connected(prisms, 1), page)

            again = await Session.start(tmp_path, "again", prism_url, port, "/work/calc",
                                        A_HISTORY)
            await again.send({"type": "turn.from_earlier_call", "turn": "turn_call_1",
                              "request": A_REQUEST})
            await again.send({"type": "turn.ended", "turn": "turn_call_1", "answer": A_RESULT,
                              "reason": "answer"})
            page = await page_rejoins(http, url)
            await page.send_json({"type": "can_play"})
            prism = await connected(prisms, 2)
            with contextlib.suppress(TimeoutError):
                await prism.until(lambda: len(prism.proactive_replies()) >= 2, timeout=5)
            await asyncio.sleep(1.5)  # A second read-out would be asked for by now.
            asked = [r["response"]["prism_instruction"] for r in prism.proactive_replies()]
            assert asked[0].startswith("Greet the user")
            assert asked[1:] == [RESULT_INSTRUCTION]
            # Told as a result to say, once; the recap before the greeting has it as said.
            result_note = f'Claude Code finished "{A_REQUEST}": {A_RESULT}'
            assert prism.system_notes().count(result_note) == 1
            assert again.view["work"] == "idle"
            # The plugin names the turn to the next bridge with the request's words.
            [submit] = [c for c in a.commands if c["type"] == "submit"]
            assert submit.get("request") == A_REQUEST
            await page.close()
    finally:
        await a.stop()
        if again is not None:
            await again.stop()
        await runner.cleanup()
