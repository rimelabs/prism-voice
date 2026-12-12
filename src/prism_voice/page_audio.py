"""The page as the voice runner's microphone and speaker.

run_conversation reads mic audio from MicSource and plays replies through BrowserPlayback; both
talk to the browser page, which reports how much of each reply it played.
"""

from __future__ import annotations

import array
import asyncio
import base64
import time
from collections import deque
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from rimelabs_sdk import realtime as r


class Display(Protocol):
    def show(self, message: dict[str, Any]) -> None: ...


MIC_FORMAT = r.PCMFormat(sample_rate=16000, channels=1)
MIC_BYTES_PER_S = 16000 * 2
# About 5 s of the page's 20 ms chunks: a resumed call's pre-roll and the speech said while it
# reconnects. Older audio is dropped while Prism reconnects.
MIC_QUEUE_CHUNKS = 250
PREROLL_S = 1.0  # Kept while paused, so the words that resume the call reach Prism whole.
SPEECH_RMS = 600  # About -35 dBFS, as real_run.py's loud().
SPEECH_WINDOW_S = 0.5
SPEECH_LOUD_S = 0.2  # This much loud audio within the window is speech, not a click.
RECEIPT_GRACE_S = 15.0
INTERRUPT_RECEIPT_S = 2.0


class MicSource:
    """Mic audio from the page, for run_conversation. read() returns None once the page left."""

    def __init__(self) -> None:
        self._chunks: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._closed = False

    def push(self, pcm: bytes) -> None:
        if self._closed or not pcm or len(pcm) % 2:
            return
        if self._chunks.qsize() >= MIC_QUEUE_CHUNKS:
            self._chunks.get_nowait()
        self._chunks.put_nowait(pcm)

    def close(self) -> None:
        self._closed = True
        self._chunks.put_nowait(None)

    def clear(self) -> None:
        """Drop the audio not yet sent: a paused call sends none of it."""
        while not self._chunks.empty():
            if self._chunks.get_nowait() is None:
                self._chunks.put_nowait(None)
                return

    async def read(self) -> r.AudioChunk | None:
        if self._closed and self._chunks.empty():
            return None
        pcm = await self._chunks.get()
        if pcm is None:
            self._chunks.put_nowait(None)  # Every later read sees the end too.
            return None
        return r.AudioChunk(data=pcm, format=MIC_FORMAT)


class SpeechGate:
    """While the call is paused: holds the last PREROLL_S of mic audio and tells when the user
    starts to speak. Loud means a chunk's RMS over SPEECH_RMS; speech is SPEECH_LOUD_S of loud
    audio within SPEECH_WINDOW_S."""

    def __init__(self) -> None:
        self._preroll: deque[bytes] = deque()
        self._preroll_bytes = 0
        self._recent: deque[tuple[int, bool]] = deque()  # (bytes, loud) within the window.

    def hears_speech(self, pcm: bytes) -> bool:
        """Takes one chunk; True once it completes the onset of speech."""
        self._preroll.append(pcm)
        self._preroll_bytes += len(pcm)
        while self._preroll_bytes - len(self._preroll[0]) >= PREROLL_S * MIC_BYTES_PER_S:
            self._preroll_bytes -= len(self._preroll.popleft())
        self._recent.append((len(pcm), _rms(pcm) > SPEECH_RMS))
        while sum(size for size, _ in self._recent) > SPEECH_WINDOW_S * MIC_BYTES_PER_S:
            self._recent.popleft()
        loud = sum(size for size, is_loud in self._recent if is_loud)
        return loud >= SPEECH_LOUD_S * MIC_BYTES_PER_S

    def take_preroll(self) -> list[bytes]:
        """The audio held, oldest first; the gate starts empty again."""
        chunks = list(self._preroll)
        self._preroll.clear()
        self._preroll_bytes = 0
        self._recent.clear()
        return chunks


def _rms(pcm: bytes) -> float:
    samples = array.array("h", pcm[: len(pcm) - len(pcm) % 2])
    if not samples:
        return 0.0
    return (sum(s * s for s in samples) / len(samples)) ** 0.5


class BrowserOutput:
    """One reply output played by the page. The page reports how much it played."""

    def __init__(self, output_id: str, display: Display):
        self.output_id = output_id
        self.display = display
        self.sent_ms = 0.0
        self.opened_at = time.monotonic()
        self._sealed = asyncio.Event()
        self._interrupted_at: float | None = None
        self._receipt: asyncio.Future[float] = asyncio.get_running_loop().create_future()

    def write(self, chunk: r.AudioChunk) -> None:
        rate = chunk.format.sample_rate * chunk.format.channels
        self.sent_ms += len(chunk.data) / 2 / rate * 1000
        self.display.show({
            "type": "audio", "output": self.output_id,
            "pcm": base64.b64encode(chunk.data).decode("ascii"),
            "rate": chunk.format.sample_rate,
        })

    def end(self) -> None:
        if not self._sealed.is_set():
            self._sealed.set()
            self.display.show({"type": "audio.end", "output": self.output_id})

    def interrupted(self) -> None:
        self._interrupted_at = time.monotonic()
        self._sealed.set()

    def receive(self, played_ms: float) -> None:
        if not self._receipt.done():
            self._receipt.set_result(max(0.0, min(float(played_ms), self.sent_ms)))

    def give_up(self) -> None:
        self.receive(self._estimate())

    def _estimate(self) -> float:
        played = (time.monotonic() - self.opened_at) * 1000
        return min(self.sent_ms, played)

    async def completion(self) -> float:
        await self._sealed.wait()
        if self._interrupted_at is not None:
            deadline = INTERRUPT_RECEIPT_S
        else:
            # The page plays in real time; allow the audio left to play plus a grace period.
            left_ms = max(0.0, self.sent_ms - (time.monotonic() - self.opened_at) * 1000)
            deadline = left_ms / 1000 + RECEIPT_GRACE_S
        try:
            return await asyncio.wait_for(asyncio.shield(self._receipt), deadline)
        except TimeoutError:
            return self._estimate() if self._interrupted_at is not None else self.sent_ms


class BrowserPlayback:
    """The runner's speaker. Audio goes to the page; receipts come back from it.

    The page is playing from the first output opened until the last one's receipt:
    on_playing(True) and on_playing(False) mark those two moments.
    """

    def __init__(self, display: Display, on_playing: Callable[[bool], None] = lambda _: None):
        self.display = display
        self._on_playing = on_playing
        self._outputs: dict[str, BrowserOutput] = {}

    @property
    def playing(self) -> bool:
        return bool(self._outputs)

    def open(self, output: r.OutputRef) -> BrowserOutput:
        output_id = f"{output.response.response_id}:{output.item_id}"
        if not self._outputs:
            self._on_playing(True)
        self._outputs[output_id] = BrowserOutput(output_id, self.display)
        self.display.show({"type": "audio.open", "output": output_id})
        return self._outputs[output_id]

    def interrupt(self, outputs: Sequence[r.OutputRef]) -> None:
        ids = [f"{o.response.response_id}:{o.item_id}" for o in outputs]
        self.display.show({"type": "audio.interrupt", "outputs": ids})
        for output_id in ids:
            if output_id in self._outputs:
                self._outputs[output_id].interrupted()

    def receipt(self, output_id: str, played_ms: Any) -> None:
        output = self._outputs.pop(output_id, None)
        if output is not None and isinstance(played_ms, (int, float)):
            output.receive(played_ms)
        if output is not None and not self._outputs:
            self._on_playing(False)

    async def stop(self) -> None:
        self.display.show({"type": "audio.stop"})
        for output in self._outputs.values():
            output.give_up()
        if self._outputs:
            self._outputs.clear()
            self._on_playing(False)
