"""The bridge as the plugin runs it: a child process speaking JSON lines on stdin and stdout.

A fake Prism listens on a real local socket, and the test is the plugin (it writes events to the
child's stdin and reads commands from its stdout) and the voice window (its WebSocket).
"""

import asyncio
import contextlib
import json
import os
import signal
import sys
from pathlib import Path

import socket

import aiohttp
import pytest
from aiohttp import web
from fakes import FakePrism

from prism_voice.__main__ import DEFAULT_PORT, port_from, settings_from_env
from prism_voice.handover import VoiceHandover
from prism_voice.memory import MemoryPlaces, ProjectMemory

ROOT = Path(__file__).resolve().parents[1]
COMMAND_TYPES = {"view", "submit", "abort"}


async def fake_prism_server(prisms: list[FakePrism], close_takes_s: float = 0.0):
    """A Prism on a local socket. close_takes_s: how long it takes to answer the bridge's close,
    as a hosted Prism's does over the network; the bridge's call ends only once it has."""
    async def handler(request):
        ws = web.WebSocketResponse(autoclose=False)
        await ws.prepare(request)
        prism = FakePrism()
        prisms.append(prism)

        async def downlink():
            async for event in prism:
                await ws.send_str(event)

        down = asyncio.create_task(downlink())
        async for message in ws:
            if message.type is aiohttp.WSMsgType.TEXT:
                await prism.send(message.data)
        await asyncio.sleep(close_takes_s)
        await ws.close()
        await prism.close()
        down.cancel()
        return ws

    app = web.Application()
    app.router.add_get("/v1/realtime", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"ws://127.0.0.1:{port}/v1/realtime"


async def read_command(stdout, kind: str, seen: list[str], timeout: float = 10.0) -> dict:
    async with asyncio.timeout(timeout):
        while True:
            line = (await stdout.readline()).decode()
            assert line, "the bridge closed stdout"
            seen.append(line)
            command = json.loads(line)
            if command["type"] == kind:
                return command


async def test_the_bridge_child_speaks_json_lines_and_answers_a_delegation(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
           "PRISM_VOICE_DATA_DIR": str(tmp_path), "PRISM_VOICE_PORT": "0",
           "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)  # A local Prism needs no key.
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    seen: list[str] = []
    try:
        view = await read_command(child.stdout, "view", seen)
        assert seen[0] == seen[-1], "the first line the plugin reads is the view"
        assert (view["voice"], view["reach"]) == ("waiting for page", "link")
        url = view["page"]
        assert url.startswith("http://localhost:")
        origin = url.split("/", 3)[:3]
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "ws", headers={"Origin": "/".join(origin)}) as page:
                async with asyncio.timeout(10):
                    while not prisms or prisms[0].settings is None:
                        await asyncio.sleep(0.05)
                prism = prisms[0]
                await asyncio.sleep(0.2)
                prism.user_started("item_1")
                prism.user_said("item_1", "add a test for the parser")
                prism.delegate("resp_1", "call_1")
                submit = await read_command(child.stdout, "submit", seen)
                assert submit["text"] == "add a test for the parser"
                for event in (
                    {"type": "turn.started", "turn": "u1", "task": submit["task"],
                     "text": submit["text"]},
                    {"type": "turn.ended", "turn": "u1", "answer": "Added it.", "reason": "answer"},
                ):
                    child.stdin.write((json.dumps(event) + "\n").encode())
                await child.stdin.drain()
                await prism.until(lambda: prism.answers("call_1"), timeout=10)
                assert prism.answers("call_1") == [{"answer": "Added it."}]
                await page.close()
        child.stdin.close()
        async with asyncio.timeout(5):
            rest, _ = await child.communicate()
        seen.extend(line + "\n" for line in rest.decode().splitlines())
        assert child.returncode == 0
        # Every line on stdout is a command the plugin knows.
        assert {json.loads(line)["type"] for line in seen} <= COMMAND_TYPES
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        await runner.cleanup()


async def test_ending_the_call_by_voice_ends_the_bridge_with_the_reason_in_the_last_view(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
           "PRISM_VOICE_DATA_DIR": str(tmp_path), "PRISM_VOICE_PORT": "0",
           "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    seen: list[str] = []
    try:
        url = (await read_command(child.stdout, "view", seen))["page"]
        origin = "/".join(url.split("/", 3)[:3])
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "ws", headers={"Origin": origin}) as page:
                async with asyncio.timeout(10):
                    while not prisms or prisms[0].settings is None:
                        await asyncio.sleep(0.05)
                prism = prisms[0]
                await asyncio.sleep(0.2)
                prism.tool_call("resp_1", "tool_1", "end_call", {})
                await prism.tool_output_for("tool_1", timeout=10)
                prism.end_response("resp_1")  # Its continuation is the goodbye.
                statuses = []
                async with asyncio.timeout(10):
                    async for message in page:
                        if message.type is aiohttp.WSMsgType.TEXT:
                            statuses.append(json.loads(message.data))
                assert [m for m in statuses if m["type"] == "status"][-1] == {
                    "type": "status", "state": "ended",
                    "detail": "You ended the call. Run /prism in Claude Code to talk again."}
        # The plugin closed nothing, stdin included: the bridge exits on its own, and the band
        # keeps its last word.
        async with asyncio.timeout(10):
            rest = await child.stdout.read()
            await child.wait()
        views = [json.loads(line) for line in [*seen, *rest.decode().splitlines()]
                 if json.loads(line)["type"] == "view"]
        assert child.returncode == 0
        assert (views[-1]["voice"], views[-1]["notice"]) == ("closed", "You ended the call.")
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        await runner.cleanup()


# How Claude Code ends a held child, at /prism off or the session's end ($.process.close), as
# measured on Claude Code 2.1.351: it closes the child's stdin, sends SIGTERM to the child's tree
# about 10 ms later, and kills the tree 2 s after that, or 0.5 s when the session itself exits.
SIGTERM_AFTER_S = 0.01
KILL_AFTER_PRISM_OFF_S = 2.0
KILL_AFTER_SESSION_EXIT_S = 0.5
# Hosted Prism took 1.0 s to close a call at /prism off (2026-12-17): long after SIGTERM, and
# after the kill when the session exits.
HOSTED_PRISM_CLOSE_S = 1.0


async def stop_as_claude_code_does(child, kill_after_s: float) -> None:
    child.stdin.close()
    await asyncio.sleep(SIGTERM_AFTER_S)
    child.send_signal(signal.SIGTERM)
    try:
        async with asyncio.timeout(kill_after_s):
            await child.wait()
    except TimeoutError:
        child.kill()
        await child.wait()


# /prism off leaves the bridge time to finish stopping; the session's exit kills it while Prism
# is still closing, and the memory is already written.
@pytest.mark.parametrize(("kill_after_s", "exit_status"), [
    (KILL_AFTER_PRISM_OFF_S, 0), (KILL_AFTER_SESSION_EXIT_S, -signal.SIGKILL)],
    ids=["prism off", "session exit"])
async def test_a_call_claude_code_stops_mid_call_is_remembered_by_the_next(
        tmp_path, own_handover_folder, kill_after_s, exit_status):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms, close_takes_s=HOSTED_PRISM_CLOSE_S)
    project = "/work/calculator"
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
           "PRISM_VOICE_DATA_DIR": str(tmp_path), "PRISM_VOICE_PORT": "0",
           "PRISM_VOICE_PROJECT": project, "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    seen: list[str] = []
    try:
        url = (await read_command(child.stdout, "view", seen))["page"]
        origin = "/".join(url.split("/", 3)[:3])
        async with aiohttp.ClientSession() as http:
            async with http.ws_connect(url + "ws", headers={"Origin": origin}):
                async with asyncio.timeout(10):
                    while not prisms or prisms[0].settings is None:
                        await asyncio.sleep(0.05)
                prism = prisms[0]
                await asyncio.sleep(0.2)
                prism.user_started("item_1")
                prism.user_said("item_1", "add a test for the parser")
                prism.delegate("resp_1", "call_1")
                submit = await read_command(child.stdout, "submit", seen)
                for event in (
                    {"type": "turn.started", "turn": "u1", "task": submit["task"],
                     "text": submit["text"]},
                    {"type": "turn.ended", "turn": "u1", "answer": "Added it.", "reason": "answer"},
                ):
                    child.stdin.write((json.dumps(event) + "\n").encode())
                await child.stdin.drain()
                await prism.until(lambda: prism.answers("call_1"), timeout=10)
                # Stopped with the page attached and Prism's conversation open.
                await stop_as_claude_code_does(child, kill_after_s)
        # What the next call in this project is told.
        remembered = ProjectMemory(MemoryPlaces(store=tmp_path, project=project)).block(0)
        assert 'the user asked Claude Code: "add a test for the parser"' in remembered
        assert child.returncode == exit_status
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
        # A keeper the bridge left for its open page lets go when the next bridge asks.
        await VoiceHandover(own_handover_folder, 0, lambda *_, **__: None).ask_holder()
        await runner.cleanup()


async def run_to_exit(tmp_path, **overrides) -> tuple[int, list[dict]]:
    env = {**os.environ, "PRISM_VOICE_NO_WINDOW": "1", "PRISM_VOICE_DATA_DIR": str(tmp_path),
           "PYTHONPATH": str(ROOT / "src"), **overrides}
    env.pop("RIME_API_KEY", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        async with asyncio.timeout(10):
            out, _ = await child.communicate()
    finally:
        with contextlib.suppress(ProcessLookupError):
            child.kill()
    return child.returncode, [json.loads(line) for line in out.decode().splitlines()]


@pytest.mark.parametrize("prism_url", ["", "wss://prism.api.rime.ai/v1/realtime"])
async def test_without_a_key_for_rimes_hosted_prism_it_says_so_and_exits(tmp_path, prism_url):
    code, lines = await run_to_exit(tmp_path, PRISM_VOICE_PRISM_URL=prism_url)
    assert code == 2
    [view] = lines
    assert view["type"] == "view" and view["voice"] == "closed"
    # /config doesn't list a sensitive option such as the key; /plugin configure does.
    assert "No Rime API key" in view["notice"]
    assert "/plugin configure prism-voice@prism-voice" in view["notice"]


@pytest.mark.parametrize("prism_url", ["wss://prism.example.ts.net:8793/v1/realtime",
                                       "ws://127.0.0.1:9/v1/realtime"])
async def test_any_other_prism_needs_no_key(tmp_path, prism_url):
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": prism_url, "PRISM_VOICE_NO_WINDOW": "1",
           "PRISM_VOICE_DATA_DIR": str(tmp_path), "PRISM_VOICE_PORT": "0",
           "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        view = await read_command(child.stdout, "view", [])
        assert view["voice"] == "waiting for page", view["notice"]
        child.stdin.close()
        async with asyncio.timeout(5):
            await child.wait()
    finally:
        with contextlib.suppress(ProcessLookupError):
            child.kill()


async def test_a_busy_port_is_named_and_the_bridge_exits(tmp_path):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        code, lines = await run_to_exit(tmp_path, PRISM_VOICE_PRISM_URL="ws://127.0.0.1:9/v1",
                                        PRISM_VOICE_PORT=str(port))
    assert code == 2
    [view] = lines
    assert view["voice"] == "closed" and f"Port {port} is in use" in view["notice"]


def test_the_port_is_fixed_unless_set():
    assert port_from({}) == DEFAULT_PORT == 8790
    assert port_from({"PRISM_VOICE_PORT": "9001"}) == 9001
    assert port_from({"PRISM_VOICE_PORT": ""}) == DEFAULT_PORT


def test_progress_lines_are_on_unless_the_option_turns_them_off(monkeypatch):
    monkeypatch.delenv("PRISM_VOICE_PROGRESS_LINES", raising=False)
    assert settings_from_env().progress_line_every_s == 300.0
    monkeypatch.setenv("PRISM_VOICE_PROGRESS_LINES", "true")
    assert settings_from_env().progress_line_every_s == 300.0
    monkeypatch.setenv("PRISM_VOICE_PROGRESS_LINES", "false")
    assert settings_from_env().progress_line_every_s is None


async def test_on_another_machine_the_view_asks_for_the_link_through_a_forwarded_port(tmp_path):
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": "ws://127.0.0.1:9/v1/realtime",
           "PRISM_VOICE_DATA_DIR": str(tmp_path), "PRISM_VOICE_PORT": "0",
           "SSH_CONNECTION": "10.0.0.2 52144 10.0.0.9 22", "PYTHONPATH": str(ROOT / "src")}
    env.pop("PRISM_VOICE_NO_WINDOW", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    try:
        view = await read_command(child.stdout, "view", [])
        assert (view["voice"], view["reach"]) == ("waiting for page", "remote")
        child.stdin.close()
        async with asyncio.timeout(5):
            await child.wait()
    finally:
        with contextlib.suppress(ProcessLookupError):
            child.kill()
