"""The voice page in a real browser, across bridges: the window left open drops the last call,
frees the mic while no session has the voice, and takes the next session's call with the mic on.

Headless Chromium with a fake mic, real bridge children and a fake Prism. The page's own script
is under test; the browser only records what it does with the mic and the speaker.
"""

import array
import asyncio
import base64
import contextlib
import glob
import math
from pathlib import Path

import pytest
from fakes import FakePrism
from test_main import fake_prism_server
from test_takeover import (A_HISTORY, B_HISTORY, C_HISTORY, Session, connected, everything_told,
                           free_port)

BROWSERS = sorted(glob.glob(str(Path.home() / ".cache/ms-playwright/chromium_headless_shell-*/"
                                "chrome-headless-shell-linux64/chrome-headless-shell")))
pytestmark = pytest.mark.skipif(not BROWSERS, reason="no headless Chromium (playwright install)")
WAITING = "/prism in a Claude Code session talks through this window"

# Records each mic track the page gets, and how loud what reaches the speaker is.
RECORDER = """
(() => {
  window.__tracks = [];
  const ask = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
  navigator.mediaDevices.getUserMedia = async (wanted) => {
    const stream = await ask(wanted);
    window.__tracks.push(...stream.getTracks());
    return stream;
  };
  window.__liveMics = () => window.__tracks.filter((t) => t.readyState === "live").length;
  window.__loudest = 0;
  const connect = AudioNode.prototype.connect;
  AudioNode.prototype.connect = function (target, ...rest) {
    const result = connect.call(this, target, ...rest);
    if (target instanceof AudioDestinationNode && this instanceof GainNode && this.gain.value > 0
        && !this.__tapped) {
      this.__tapped = true;
      const tap = this.context.createScriptProcessor(1024, 1, 1);
      tap.onaudioprocess = (event) => {
        for (const v of event.inputBuffer.getChannelData(0)) {
          window.__loudest = Math.max(window.__loudest, Math.abs(v));
        }
      };
      connect.call(this, tap);
      connect.call(tap, this.context.destination);
    }
    return result;
  };
})();
"""


def tone(seconds: float, rate: int = 24000) -> str:
    samples = array.array("h", (int(9000 * math.sin(2 * math.pi * 440 * i / rate))
                                for i in range(int(seconds * rate))))
    return base64.b64encode(samples.tobytes()).decode()


def speaks_long(prism: FakePrism, response_id: str, seconds: float) -> None:
    """A reply whose audio goes on for `seconds`: still playing when the voice moves."""
    prism.emit("response.created", response={"id": response_id, "metadata": {}})
    prism.emit("response.audio.delta", response_id=response_id, item_id=f"item_{response_id}",
               output_index=0, content_index=0, delta=tone(seconds))


@contextlib.asynccontextmanager
async def browser():
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        chromium = await pw.chromium.launch(executable_path=BROWSERS[-1], args=[
            "--use-fake-device-for-media-stream", "--use-fake-ui-for-media-stream",
            "--autoplay-policy=no-user-gesture-required"])
        try:
            yield chromium
        finally:
            await chromium.close()


async def open_window(chromium, url: str):
    page = await (await chromium.new_context()).new_page()
    await page.add_init_script(RECORDER)
    await page.goto(url)
    return page


async def shows(page, text: str) -> None:
    await page.wait_for_function(
        "(text) => document.getElementById('status').textContent.includes(text)", arg=text,
        timeout=10_000)


async def test_the_window_drops_the_last_call_frees_the_mic_and_takes_the_next_call(tmp_path):
    """B takes the voice while A's Prism speaks: the window goes quiet and takes B's call. Then
    B stops (/prism off, or its session ended): the window frees the mic, and takes C's call."""
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    sessions = [await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)]
    try:
        url = (await sessions[0].view_until("waiting for page"))["page"]
        async with browser() as chromium:
            window = await open_window(chromium, url)
            prism_a = await connected(prisms, 1)
            await window.wait_for_function("__liveMics() === 1", timeout=5_000)
            speaks_long(prism_a, "resp_long", 8.0)
            await window.wait_for_function("__loudest > 0.1", timeout=5_000)

            sessions.append(await Session.start(tmp_path, "b", prism_url, port, "/work/notes",
                                                B_HISTORY))
            prism_b = await connected(prisms, 2)
            await window.wait_for_function("__liveMics() === 1", timeout=5_000)
            await window.evaluate("__loudest = 0")
            await asyncio.sleep(1.0)
            assert await window.evaluate("__loudest") < 0.01  # A's reply went with A's call.
            assert "Connected" in await window.inner_text("#status")
            assert B_HISTORY in everything_told(prism_b)
            assert A_HISTORY not in everything_told(prism_b)

            await sessions[1].stop()
            await shows(window, WAITING)
            assert await window.evaluate("__liveMics()") == 0  # No recording mark either.

            sessions.append(await Session.start(tmp_path, "c", prism_url, port, "/work/site",
                                                C_HISTORY))
            prism_c = await connected(prisms, 3)
            await shows(window, "Connected")
            await window.wait_for_function("__liveMics() === 1", timeout=5_000)  # Asked again.
            async with asyncio.timeout(5):
                while prism_c.audio_bytes == 0:  # The mic reaches C's Prism.
                    await asyncio.sleep(0.05)
            assert sessions[2].served == url
    finally:
        for session in sessions:
            await session.stop()
        await runner.cleanup()


async def test_of_two_windows_left_open_only_one_takes_the_call(tmp_path):
    prisms: list[FakePrism] = []
    runner, prism_url = await fake_prism_server(prisms)
    port = free_port()
    a = await Session.start(tmp_path, "a", prism_url, port, "/work/calc", A_HISTORY)
    b = None
    try:
        url = (await a.view_until("waiting for page"))["page"]
        async with browser() as chromium:
            first = await open_window(chromium, url)
            await shows(first, "Connected")
            second = await open_window(chromium, url)
            await shows(second, "Another voice window has the call")
            assert await second.evaluate("__liveMics()") == 0

            b = await Session.start(tmp_path, "b", prism_url, port, "/work/notes", B_HISTORY)
            await connected(prisms, 2)
            await shows(first, "Connected")
            await asyncio.sleep(1.5)  # Three looks' time: the second stays out.
            assert "Another voice window" in await second.inner_text("#status")
            assert await second.evaluate("__liveMics()") == 0
            await first.wait_for_function("__liveMics() === 1", timeout=5_000)
            assert len(prisms) == 2  # One call each for A and B, both the first window's.
    finally:
        await a.stop()
        if b is not None:
            await b.stop()
        await runner.cleanup()
