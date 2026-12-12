"""The bridge as the plugin runs it: a child process speaking JSON lines on stdin and stdout.

A fake Prism listens on a real local socket, and the test is the plugin (it writes events to the
child's stdin and reads commands from its stdout) and the voice window (its WebSocket).
"""

import asyncio
import contextlib
import json
import os
import sys
from pathlib import Path

import aiohttp
from aiohttp import web
from fakes import FakePrism

ROOT = Path(__file__).resolve().parents[1]
COMMAND_TYPES = {"ready", "submit", "abort", "status"}


async def fake_prism_server(prisms: list[FakePrism]):
    async def handler(request):
        ws = web.WebSocketResponse()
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
           "PRISM_VOICE_LOG_DIR": str(tmp_path / "logs"), "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)  # A local Prism needs no key.
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    seen: list[str] = []
    try:
        ready = await read_command(child.stdout, "ready", seen)
        assert seen[0] == seen[-1], "the first line the plugin reads is ready"
        url = ready["url"]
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


async def test_without_a_key_for_a_remote_prism_it_says_so_and_exits(tmp_path):
    env = {**os.environ, "PRISM_VOICE_PRISM_URL": "wss://prism.example/v1/realtime",
           "PRISM_VOICE_NO_WINDOW": "1", "PRISM_VOICE_LOG_DIR": str(tmp_path / "logs"),
           "PYTHONPATH": str(ROOT / "src")}
    env.pop("RIME_API_KEY", None)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "prism_voice", env=env, cwd=tmp_path,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE)
    async with asyncio.timeout(10):
        out, _ = await child.communicate()
    assert child.returncode == 2
    [line] = out.decode().splitlines()
    status = json.loads(line)
    assert status["type"] == "status" and "Rime API key" in status["text"]
    with contextlib.suppress(ProcessLookupError):
        child.kill()
