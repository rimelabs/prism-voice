"""The real path, end to end: a real Claude Code session with the plugin installed, the voice
page in headless Chromium with synthesized speech as the mic, and every reply Prism plays
recorded from the page and transcribed.

    uv run --with pyte python scripts/real_run.py --prism-url ws://127.0.0.1:8793/v1/realtime \
        --out /tmp/prism-voice-run

Claude Code runs in a pseudo-terminal with its own config directory under --out: the plugin is
installed there from this folder's marketplace, as a reader would install it, and the session
bills the Anthropic API key. The Rime key pays for the synthesized speech and the transcripts,
and for the call itself when Prism is Rime's hosted one, as it is without --prism-url: then it
goes into the run's plugin config under --out, as /plugin configure would set it. Each key
comes from --anthropic-key-file and --rime-key-file when given, else from ANTHROPIC_API_KEY and
RIME_API_KEY. Neither key is printed.

--page-only URL skips Claude Code: it opens a voice page already served (say, one forwarded
from another machine) with Chromium's own fake microphone playing --mic-wav, and records what
the page plays. That checks a forwarded page gets the mic and plays sound.

Twelve scenarios (--scenarios picks some, in the order given): a quick question, a coding
task, a typed message Prism is then asked about, a progress question mid-task, a stop, a
permission prompt, a follow-up that leans on the coding task ("do the same for divide"), a task
stopped with the band's Stop button before its first reply, then a new task (1 to 8); "can you
search the web" (9), Claude Code's suggested next prompt offered and taken (a), another voice
(b), and ending the call by voice (c, which ends the run's voice, so it goes last). Each writes
its reply audio and transcript under --out; summary.json has them all, and prompts.json has
every prompt Claude Code received, from its own transcript.
"""

from __future__ import annotations

import argparse
import array
import asyncio
import base64
import fcntl
import io
import json
import os
import pty
import re
import shutil
import struct
import subprocess
import termios
import time
import wave
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pyte
from playwright.async_api import Page, async_playwright
from prism_voice.__main__ import is_rime_hosted
from prism_voice.call import PRODUCTION_URL
from rimelabs_sdk import AudioFormat, Rime

REPO = Path(__file__).resolve().parent.parent
# The session reads its Anthropic key from here through apiKeyHelper. Not ANTHROPIC_API_KEY:
# an interactive session stops to ask before it uses a key it finds there.
SESSION_KEY_VARIABLE = "PRISM_VOICE_RUN_ANTHROPIC_KEY"
RATE = 16000
LINK = re.compile(r"http://localhost:\d+/[A-Za-z0-9_-]+/")
# Claude Code's permission dialog. It takes the prompt's place, and the band with it.
PERMISSION_DIALOG = "Do you want to proceed?"

# The page's mic is a stream the harness plays speech into, and whatever the page sends to its
# speaker is also decimated to 16 kHz PCM16 and kept for the harness to take.
PAGE_HOOKS = """
(() => {
  const voiceCtx = new AudioContext();
  const voice = voiceCtx.createMediaStreamDestination();
  window.__say = async (b64) => {
    const bytes = Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
    const buffer = await voiceCtx.decodeAudioData(bytes.buffer);
    const source = voiceCtx.createBufferSource();
    source.buffer = buffer;
    source.connect(voice);
    source.start();
    return buffer.duration;
  };
  if (window.__fakeMic) navigator.mediaDevices.getUserMedia = async () => voice.stream;

  window.__heard = [];
  window.__takeHeard = () => {
    const chunks = window.__heard;
    window.__heard = [];
    let length = 0;
    for (const c of chunks) length += c.length;
    const all = new Int16Array(length);
    let at = 0;
    for (const c of chunks) { all.set(c, at); at += c.length; }
    let text = "";
    const bytes = new Uint8Array(all.buffer);
    for (let i = 0; i < bytes.length; i += 0x8000) {
      text += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    }
    return btoa(text);
  };
  const connect = AudioNode.prototype.connect;
  AudioNode.prototype.connect = function (target, ...rest) {
    const result = connect.call(this, target, ...rest);
    // The reply gain feeds the speaker; the mic's sink also does, at gain 0.
    if (target instanceof AudioDestinationNode && this instanceof GainNode
        && this.gain.value > 0 && !this.__tapped) {
      this.__tapped = true;
      const ctx = this.context;
      const tap = ctx.createScriptProcessor(4096, 1, 1);
      const step = ctx.sampleRate / 16000;
      let phase = 0, sum = 0, count = 0;
      tap.onaudioprocess = (event) => {
        const input = event.inputBuffer.getChannelData(0);
        const out = new Int16Array(Math.ceil(input.length / step) + 1);
        let n = 0;
        for (let i = 0; i < input.length; i++) {
          sum += input[i]; count += 1; phase += 1;
          if (phase >= step) {
            phase -= step;
            out[n++] = Math.max(-1, Math.min(1, sum / count)) * 0x7fff;
            sum = 0; count = 0;
          }
        }
        window.__heard.push(out.subarray(0, n));
      };
      connect.call(this, tap);
      connect.call(tap, ctx.destination);
    }
    return result;
  };
})();
"""


def wav_bytes(pcm: bytes, rate: int = RATE) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(pcm)
    return buffer.getvalue()


FRAME = 640  # 20 ms of 16 kHz PCM16, in bytes.


def loud(frame: bytes, threshold: int = 600) -> bool:
    """Whether 20 ms of PCM16 has sound in it (RMS over a fixed floor, about -35 dBFS)."""
    samples = array.array("h", frame)
    if not samples:
        return False
    return (sum(s * s for s in samples) / len(samples)) ** 0.5 > threshold


def has_sound(pcm: bytes) -> bool:
    return any(loud(pcm[i:i + FRAME]) for i in range(0, len(pcm), FRAME))


class Terminal:
    """Claude Code in a pseudo-terminal, read through a VT100 screen."""

    def __init__(self, argv: list[str], env: dict[str, str], cwd: Path, log: Path,
                 rows: int = 50, cols: int = 160):
        self.screen = pyte.Screen(cols, rows)
        self.stream = pyte.ByteStream(self.screen)
        self.raw = log.open("wb")
        pid, fd = pty.fork()
        if pid == 0:
            fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
            os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        self.pid, self.fd = pid, fd
        asyncio.get_running_loop().add_reader(fd, self._read)

    def _read(self) -> None:
        try:
            data = os.read(self.fd, 65536)
        except OSError:
            asyncio.get_running_loop().remove_reader(self.fd)
            return
        self.raw.write(data)
        self.stream.feed(data)

    def text(self) -> str:
        return "\n".join(line.rstrip() for line in self.screen.display)

    def send(self, keys: str) -> None:
        os.write(self.fd, keys.encode())

    async def type_line(self, text: str) -> None:
        self.send(text)
        await asyncio.sleep(0.5)
        self.send("\r")

    async def seen(self, pattern: str, timeout: float) -> re.Match | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if match := re.search(pattern, self.text()):
                return match
            await asyncio.sleep(0.2)
        return None

    async def wait_for(self, pattern: str, timeout: float) -> re.Match:
        if match := await self.seen(pattern, timeout):
            return match
        raise TimeoutError(f"not on screen after {timeout}s: {pattern!r}\n{self.text()}")

    def close(self) -> None:
        asyncio.get_running_loop().remove_reader(self.fd)
        try:
            os.kill(self.pid, 15)
        except ProcessLookupError:
            pass
        self.raw.close()


@dataclass
class Downlink:
    """Everything the page played, as one 16 kHz timeline the harness slices replies from."""

    page: Page
    pcm: bytearray = field(default_factory=bytearray)
    last_sound: int = -1  # Byte offset of the last 20 ms frame with sound in it.
    scanned: int = 0

    async def pull(self) -> None:
        self.pcm += base64.b64decode(await self.page.evaluate("window.__takeHeard()"))
        while self.scanned + FRAME <= len(self.pcm):
            if loud(self.pcm[self.scanned:self.scanned + FRAME]):
                self.last_sound = self.scanned
            self.scanned += FRAME

    @property
    def now(self) -> int:
        return len(self.pcm)

    async def run(self) -> None:
        while True:
            await self.pull()
            await asyncio.sleep(0.25)

    def sound_since(self, start: int) -> bool:
        return self.last_sound >= start

    def quiet_for(self, seconds: float) -> bool:
        return self.scanned - max(self.last_sound, 0) >= int(seconds * RATE) * 2


class BridgeLog:
    """The bridge's own event log: what the plugin, Prism and the desk did."""

    def __init__(self, root: Path):
        self.root = root

    def records(self) -> list[dict]:
        paths = sorted(self.root.rglob("*-bridge.jsonl"), key=lambda p: p.stat().st_mtime)
        if not paths:
            return []
        return [json.loads(line) for line in paths[-1].read_text().splitlines() if line.strip()]

    def count(self, src: str, event: str) -> int:
        return sum(1 for r in self.records() if r["src"] == src and r["event"] == event)


@dataclass
class Run:
    out: Path
    rime: Rime
    downlink: Downlink
    page: Page
    log: BridgeLog | None = None
    terminal: Terminal | None = None
    results: list[dict] = field(default_factory=list)
    auto_ok: bool = True  # Answer permission prompts Yes; off where a scenario wants to see one.
    oks: int = 0

    async def approve_prompts(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            if self.auto_ok and self.terminal and PERMISSION_DIALOG in self.terminal.text():
                await asyncio.sleep(1.0)
                self.terminal.send("\r")
                self.oks += 1
                print(f"(answered a permission prompt Yes; {self.oks} so far)")
                await asyncio.sleep(2.0)

    async def press_band_stop(self) -> list[str]:
        """Presses the band's Stop from the keyboard: ctrl+x tab focuses the band, Enter presses
        the focused button. With a call live, Mute comes first: a Mute pressed by mistake is
        pressed again, and the focus moves on. Returns the buttons the bridge heard pressed."""
        pressed = []
        log = self.log

        def count() -> tuple[int, int]:
            return log.count("plugin", "Stop"), log.count("plugin", "Mute")

        self.terminal.send("\x18\t")
        await asyncio.sleep(1.0)
        for move in ("", "\t", "\x1b[C"):  # Stay, Tab, Right arrow.
            stops, mutes = count()
            self.terminal.send(move + "\r")
            await asyncio.sleep(1.0)
            if count()[0] > stops:
                pressed.append("Stop")
                break
            if count()[1] > mutes:
                pressed.append("Mute")
                self.terminal.send("\r")  # Unmute.
                await asyncio.sleep(1.0)
                pressed.append("Mute")
        self.terminal.send("\x1b")  # The keys go back to the prompt.
        return pressed

    async def say(self, text: str) -> int:
        """Speaks into the page's mic; the downlink position when the speech started."""
        audio = await self.rime.tts.synthesize_to_buffer(text, audio_format=AudioFormat.WAV,
                                                         sample_rate=RATE)
        start = self.downlink.now
        seconds = await self.page.evaluate("(b) => window.__say(b)",
                                           base64.b64encode(audio).decode())
        await asyncio.sleep(seconds)
        return start

    async def reply(self, name: str, start: int, *, until: Callable[[], bool] = lambda: True,
                    quiet_s: float = 3.0, cap_s: float = 240.0, speak_s: float = 20.0) -> str:
        """Transcribes what played from `start` until Prism is done: `until` holds, then Prism
        speaks (within `speak_s`) and goes quiet. What it says about an event comes after it,
        so a hand-off line before it does not count."""
        deadline = time.monotonic() + cap_s
        while not until() and time.monotonic() < deadline:
            await asyncio.sleep(0.5)
        if time.monotonic() >= deadline:
            print(f"[{name}] cap reached after {cap_s}s")
        mark = max(start, self.downlink.now - RATE * 2)  # One second back: playback lags.
        silent_by = time.monotonic() + speak_s
        while time.monotonic() < deadline + speak_s:
            await asyncio.sleep(0.5)
            spoke = self.downlink.sound_since(mark)
            if spoke and self.downlink.quiet_for(quiet_s):
                break
            if not spoke and time.monotonic() > silent_by:
                break
        return await self.keep(name, bytes(self.downlink.pcm[start:]))

    async def keep(self, name: str, pcm: bytes) -> str:
        audio = wav_bytes(pcm)
        (self.out / f"{name}.wav").write_bytes(audio)
        text = ""
        if has_sound(pcm):
            text = (await self.rime.stt.transcribe(audio, language="en", timeout=60)).text
        (self.out / f"{name}.txt").write_text(text + "\n")
        print(f"[{name}] heard ({len(pcm) / 2 / RATE:.1f}s): {text}")
        return text

    def screen(self, name: str) -> str:
        text = self.terminal.text() if self.terminal else ""
        (self.out / f"{name}.screen.txt").write_text(text + "\n")
        return text

    def record(self, name: str, **fields) -> None:
        entry = {"scenario": name, **fields}
        self.results.append(entry)
        print(json.dumps(entry, indent=1))


# --- Claude Code with the plugin, installed as a reader would ----------------------------------

PROJECT_FILES = {
    "calc.py": '''def add(a, b):
    return a + b


def subtract(a, b):
    return a - b
''',
    "test_calc.py": '''from calc import add, subtract


def test_add():
    assert add(2, 3) == 5


def test_subtract():
    assert subtract(5, 3) == 2
''',
}


def make_project(path: Path) -> None:
    path.mkdir(parents=True)
    for name, text in PROJECT_FILES.items():
        (path / name).write_text(text)
    git = ["git", "-C", str(path), "-c", "user.name=Run", "-c", "user.email=run@example.com"]
    subprocess.run([*git[:3], "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    subprocess.run([*git, "commit", "-qm", "A small calculator"], check=True)


def key_from(file: Path | None, variable: str) -> str:
    """The key in file when a flag gives one, else in the environment variable. The error names
    where it looked, never the key."""
    key = file.read_text().strip() if file else os.environ.get(variable, "").strip()
    if not key:
        raise SystemExit(f"no key in {file}" if file else f"{variable} is not set")
    return key


def claude_env(config: Path, anthropic_key: str | None = None) -> dict[str, str]:
    # A clean environment: this machine's own Claude Code variables stay out of the session.
    keep = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "PATH", "SSH_CONNECTION", "SSH_CLIENT",
            "XDG_RUNTIME_DIR")
    env = {name: os.environ[name] for name in keep if name in os.environ}
    # No auto-update: the run must not change the claude this machine has installed.
    env.update(TERM="xterm-256color", COLORTERM="truecolor", CLAUDE_CONFIG_DIR=str(config),
               DISABLE_AUTOUPDATER="1")
    if anthropic_key:
        env[SESSION_KEY_VARIABLE] = anthropic_key
    return env


def install_plugin(config: Path, project: Path, args) -> None:
    options = {"prism_url": args.prism_url, "delegation": args.delegation, "port": args.port}
    if is_rime_hosted(args.prism_url or PRODUCTION_URL):
        options["rime_api_key"] = args.rime_key
    config.mkdir(parents=True)
    (config / ".claude.json").write_text(json.dumps({
        "hasCompletedOnboarding": True,
        "theme": "dark",
        "projects": {str(project): {"hasTrustDialogAccepted": True,
                                    "hasCompletedProjectOnboarding": True}},
    }))
    (config / "settings.json").write_text(json.dumps({
        # The key stays out of the config: Claude Code runs this command to read it.
        "apiKeyHelper": f"printenv {SESSION_KEY_VARIABLE}",
        "model": args.model,
        # Prompts on, so the permission scenario gets one; edits and tests run without asking.
        "permissions": {"defaultMode": "default",
                        "allow": ["Edit", "Write", "Bash(python3 -m pytest:*)",
                                  "Bash(python -m pytest:*)", "Bash(pytest:*)", "Bash(cd:*)",
                                  "Bash(ls:*)", "Bash(cat:*)", "Bash(git ls-files:*)",
                                  "Bash(git status:*)"]},
        "pluginConfigs": {"prism-voice@prism-voice": {"options": options}},
    }, indent=1))
    env = claude_env(config)
    for command in (["plugin", "marketplace", "add", str(REPO)],
                    ["plugin", "install", "prism-voice@prism-voice"]):
        done = subprocess.run(["claude", *command], env=env, cwd=project, capture_output=True,
                              text=True, timeout=120, check=False)
        print(f"$ claude {' '.join(command)}\n{done.stdout}{done.stderr}")
        done.check_returncode()


def prompts_received(config: Path) -> list[str]:
    """Every prompt Claude Code received, in order, as its transcript has it."""
    prompts = []
    for path in sorted((config / "projects").rglob("*.jsonl"), key=lambda p: p.stat().st_mtime):
        for line in path.read_text().splitlines():
            entry = json.loads(line)
            content = (entry.get("message") or {}).get("content")
            if entry.get("type") != "user" or entry.get("isMeta"):
                continue
            if isinstance(content, list):  # Tool results come back as user entries too.
                content = "\n\n".join(b.get("text", "") for b in content
                                        if b.get("type") == "text")
            if content:
                prompts.append(content)
    return prompts


def session_cost(config: Path) -> float:
    """What the session's turns cost, from the usage Claude Code wrote to its transcript."""
    prices = {"sonnet": (3.0, 15.0, 0.30, 3.75), "opus": (15.0, 75.0, 1.50, 18.75),
              "haiku": (1.0, 5.0, 0.10, 1.25)}
    total = 0.0
    counted: set[str] = set()
    for path in (config / "projects").rglob("*.jsonl"):
        for line in path.read_text().splitlines():
            entry = json.loads(line)
            message = entry.get("message") or {}
            usage = message.get("usage")
            # One message is written as a line per content block, each with its usage.
            if entry.get("type") != "assistant" or not usage or message.get("id") in counted:
                continue
            counted.add(message.get("id"))
            model = str(message.get("model", ""))
            fresh, out, cached, written = next(
                (p for k, p in prices.items() if k in model), prices["opus"])
            total += (usage.get("input_tokens", 0) * fresh + usage.get("output_tokens", 0) * out
                      + usage.get("cache_read_input_tokens", 0) * cached
                      + usage.get("cache_creation_input_tokens", 0) * written) / 1e6
    return round(total, 4)


# --- The scenarios ------------------------------------------------------------------------------

async def output(*argv: str, cwd: Path) -> str:
    process = await asyncio.create_subprocess_exec(*argv, cwd=cwd, stdout=subprocess.PIPE,
                                                   stderr=subprocess.STDOUT)
    stdout, _ = await process.communicate()
    return stdout.decode()


def turns_ended(run: Run) -> int:
    return run.log.count("plugin", "TurnEnded")


async def quick_question(run: Run, project: Path) -> None:
    """Claude Code looks; Prism gives the gist."""
    ended = turns_ended(run)
    start = await run.say("What files are in this project?")
    heard = await run.reply("1-quick-question", start, until=lambda: turns_ended(run) > ended)
    run.record("1-quick-question", heard=heard, delegated=turns_ended(run) > ended)


async def coding_task(run: Run, project: Path) -> None:
    """A real change that Claude Code makes and tests."""
    ended = turns_ended(run)
    start = await run.say("Add a multiply function to the calculator, with a test for it, "
                          "and run the tests.")
    heard = await run.reply("2-coding-task", start, until=lambda: turns_ended(run) > ended,
                            cap_s=300)
    tests = await output("python3", "-m", "pytest", "-q", cwd=project)
    run.record("2-coding-task", heard=heard,
               multiply_in_calc="def multiply" in (project / "calc.py").read_text(),
               pytest=tests.strip().splitlines()[-1:])
    run.screen("2-coding-task")


async def follow_up(run: Run, project: Path) -> None:
    """A request that only makes sense after the coding task: Claude Code's own session history
    has to carry what "the same" means, as the voice request holds only the user's words."""
    ended = turns_ended(run)
    start = await run.say("Do the same for divide.")
    heard = await run.reply("7-follow-up", start, until=lambda: turns_ended(run) > ended,
                            cap_s=300)
    tests = await output("python3", "-m", "pytest", "-q", cwd=project)
    calc = (project / "calc.py").read_text()
    run.record("7-follow-up", heard=heard, divide_in_calc="def divide" in calc,
               test_divide="def test_divide" in (project / "test_calc.py").read_text(),
               pytest=tests.strip().splitlines()[-1:])


async def band_stop(run: Run, project: Path) -> None:
    """Stopped with the band's button before its first reply, then a new task: the stopped one
    must stay undone, though Claude Code reads the stopped prompt with the next one."""
    ended = turns_ended(run)
    start = await run.say("Write a changelog for this calculator in a file called CHANGELOG.md, "
                          "describing every function in detail.")
    await run.terminal.wait_for("Claude Code: working on", 60)
    pressed = await run.press_band_stop()
    heard = await run.reply("8-band-stop", start, until=lambda: turns_ended(run) > ended,
                            cap_s=60)
    run.screen("8-band-stop")
    ended = turns_ended(run)
    start = await run.say("Add a power function to the calculator, with a test for it, and run "
                          "the tests.")
    result = await run.reply("8-next-task", start, until=lambda: turns_ended(run) > ended,
                             cap_s=300)
    log_out = await output("git", "log", "--oneline", "-3", cwd=project)
    run.record("8-band-stop", pressed=pressed, heard=heard, next_task=result,
               changelog_written=(project / "CHANGELOG.md").exists(),
               power_in_calc="def power" in (project / "calc.py").read_text(),
               git_log=log_out.strip().splitlines())


async def typed_message(run: Run, project: Path) -> None:
    """Typed in the terminal: Prism stays quiet about it, then knows it when asked."""
    ended = turns_ended(run)
    quiet_from = run.downlink.now
    await run.terminal.type_line("Add a short docstring to the subtract function in calc.py.")
    typed_working = bool(await run.terminal.seen("Claude Code: working on", 30))
    run.screen("3-typed-working")
    deadline = time.monotonic() + 180
    while turns_ended(run) <= ended and time.monotonic() < deadline:
        await asyncio.sleep(0.5)
    await asyncio.sleep(5)
    spoken_after_typed = await run.keep("3-typed-while-quiet",
                                        bytes(run.downlink.pcm[quiet_from:]))
    start = await run.say("What did I just type to Claude Code, and did it finish?")
    heard = await run.reply("3-typed-asked", start)
    run.record("3-typed", band_showed_typed_work=typed_working,
               spoken_unasked=spoken_after_typed, heard_when_asked=heard,
               docstring='"""' in (project / "calc.py").read_text())


async def progress_question(run: Run, project: Path) -> None:
    """Asked how it's going while Claude Code is still at work."""
    ended = turns_ended(run)
    # Several changes, so the work outlasts the question.
    start = await run.say("Make every calculator function raise a TypeError for anything that "
                          "isn't a number, add a divide function that refuses division by zero, "
                          "test all of it, write a README, and run the tests.")
    await run.terminal.seen("Claude Code: working on", 60)
    await asyncio.sleep(2)  # The hand-off line plays first.
    handoff = await run.keep("4-handoff", bytes(run.downlink.pcm[start:]))
    asked_at = await run.say("How's it going?")
    progress = await run.reply("4-progress", asked_at, quiet_s=2.5, cap_s=60)
    working_when_answered = turns_ended(run) == ended
    result = ""
    if working_when_answered:
        result = await run.reply("4-result", run.downlink.now,
                                 until=lambda: turns_ended(run) > ended, cap_s=300)
    run.record("4-progress", handoff=handoff, progress=progress,
               still_working_when_answered=working_when_answered, result=result)


async def stop(run: Run, project: Path) -> None:
    """Told to stop: the task ends without finishing."""
    ended = turns_ended(run)
    start = await run.say("Write a long tutorial for this calculator in a file called "
                          "TUTORIAL.md, with lots of worked examples for every function.")
    await run.terminal.seen("Claude Code: working on", 60)
    await asyncio.sleep(3)  # Let it get going.
    handoff = await run.keep("5-handoff", bytes(run.downlink.pcm[start:]))
    stop_at = await run.say("Stop, never mind that.")
    heard = await run.reply("5-stop", stop_at, until=lambda: turns_ended(run) > ended, cap_s=60)
    run.screen("5-stop")
    run.record("5-stop", handoff=handoff, heard=heard, desk_stops=run.log.count("desk", "stop"),
               turn_ended=turns_ended(run) > ended,
               tutorial_written=(project / "TUTORIAL.md").exists())


async def permission_prompt(run: Run, project: Path) -> None:
    """Prism says a confirmation waits in the terminal; the terminal answers it."""
    ended = turns_ended(run)
    asks = run.log.count("plugin", "Permission")
    run.auto_ok = False
    start = await run.say("Commit all the changes to git with a short message.")
    heard = await run.reply("6-permission", start,
                            until=lambda: run.log.count("plugin", "Permission") > asks,
                            cap_s=120)
    screen = run.screen("6-permission")
    dialog = PERMISSION_DIALOG in screen
    run.auto_ok = True  # The terminal answers it, and any prompt after it: Yes.
    result = await run.reply("6-after-ok", run.downlink.now,
                             until=lambda: turns_ended(run) > ended, cap_s=180)
    log_out = await output("git", "log", "--oneline", "-3", cwd=project)
    run.record("6-permission", heard=heard, dialog_on_screen=dialog, after_ok=result,
               git_log=log_out.strip().splitlines())


async def web_search(run: Run, project: Path) -> None:
    """A "can you" question about something Claude Code can do: it goes to Claude Code."""
    ended = turns_ended(run)
    start = await run.say("Can you search the web for what's new in Python 3.14?")
    heard = await run.reply("9-web-search", start, until=lambda: turns_ended(run) > ended,
                            cap_s=240)
    run.record("9-web-search", heard=heard, delegated=turns_ended(run) > ended)


async def suggestion(run: Run, project: Path) -> None:
    """After a voice result, Prism offers Claude Code's suggested next prompt; a yes sends it."""
    ended = turns_ended(run)
    suggested = run.log.count("plugin", "Suggested")
    start = await run.say("Add a modulo function to the calculator, with a test for it.")
    result = await run.reply("10-result", start, until=lambda: turns_ended(run) > ended,
                             cap_s=300)
    deadline = time.monotonic() + 30
    while run.log.count("plugin", "Suggested") == suggested and time.monotonic() < deadline:
        await asyncio.sleep(0.5)
    offer = await run.reply("10-offer", run.downlink.now, quiet_s=3.0, cap_s=20)
    offers = [r for r in run.log.records()
              if r["event"] == "announced" and "suggests" in r.get("note", "")]
    yes = ""
    if offers:
        ended = turns_ended(run)
        start = await run.say("Yes, please.")
        yes = await run.reply("10-yes", start, until=lambda: turns_ended(run) > ended, cap_s=240)
    run.record("10-suggestion", result=result,
               suggestions=[r["text"] for r in run.log.records() if r["event"] == "Suggested"],
               offered=[r["note"] for r in offers], heard_offer=offer, after_yes=yes)


async def change_voice(run: Run, project: Path) -> None:
    """Asked for another voice: Prism changes it and says a line in it."""
    changes = run.log.count("prism", "voice.changed")
    start = await run.say("Can you use a different voice?")
    heard = await run.reply("11-voice", start, quiet_s=2.5, cap_s=40)
    run.record("11-voice", heard=heard, changed=[
        r for r in run.log.records() if r["event"] == "voice.changed"][changes:])


async def end_call(run: Run, project: Path) -> None:
    """"OK, let's stop here": Prism says goodbye, the call ends, and the band says so. Last."""
    start = await run.say("Okay, let's stop here.")
    heard = await run.reply("12-end-call", start, quiet_s=2.0, cap_s=30)
    band = await run.terminal.seen(r"Prism voice stopped: You ended the call\.", 30)
    run.record("12-end-call", heard=heard, band_stopped=bool(band),
               band=run.screen("12-end-call"))


SCENARIOS = {"1": quick_question, "2": coding_task, "3": typed_message, "4": progress_question,
             "5": stop, "6": permission_prompt, "7": follow_up, "8": band_stop,
             "9": web_search, "a": suggestion, "b": change_voice, "c": end_call}


# --- Entry points -------------------------------------------------------------------------------

async def with_claude_code(args, out: Path, rime: Rime) -> None:
    project = out / "project"
    config = out / "claude-config"
    make_project(project)
    install_plugin(config, project, args)
    env = claude_env(config, args.anthropic_key)
    if args.prompt_suggestions:
        # An API-key session like this one showed no prompt suggestions on its own (12-12).
        # The --prompt-suggestions flag is for print mode only.
        env["CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"] = "1"
    term = Terminal(["claude"], env, project, out / "terminal.raw")
    try:
        await term.wait_for("❯", 60)
        await asyncio.sleep(2)
        await term.type_line("/prism")
        link = (await term.wait_for(LINK.pattern, 120)).group(0)
        (out / "0-band-before-page.screen.txt").write_text(term.text() + "\n")
        print(f"voice page: {link}")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                executable_path=args.chrome, args=["--autoplay-policy=no-user-gesture-required"])
            page = await browser.new_page()
            await page.add_init_script("window.__fakeMic = true;" + PAGE_HOOKS)
            await page.goto(link)
            await page.wait_for_function(
                "document.getElementById('status').textContent.startsWith('Connected')",
                timeout=60000)
            downlink = Downlink(page)
            puller = asyncio.create_task(downlink.run())
            run = Run(out, rime, downlink, page, BridgeLog(config), term)
            approver = asyncio.create_task(run.approve_prompts())
            try:
                greeting = await run.reply("0-greeting", 0, quiet_s=2.0, cap_s=30)
                await term.wait_for("Prism: listening", 30)
                run.record("0-greeting", heard=greeting, band=run.screen("0-band-listening"))
                for key in args.scenarios:
                    await SCENARIOS[key](run, project)
                if args.linger_s:
                    # Stays on the call, to hear what Prism says unasked: say, when a stopped
                    # request's delegation times out.
                    start = run.downlink.now
                    await asyncio.sleep(args.linger_s)
                    heard = await run.keep("9-linger", bytes(run.downlink.pcm[start:]))
                    run.record("9-linger", seconds=args.linger_s, heard=heard)
            finally:
                puller.cancel()
                approver.cancel()
                (out / "downlink.wav").write_bytes(wav_bytes(bytes(downlink.pcm)))
                (out / "summary.json").write_text(json.dumps(run.results, indent=1))
                await browser.close()
    finally:
        await term.type_line("/cost")
        await asyncio.sleep(3)
        (out / "cost.screen.txt").write_text(term.text() + "\n")
        await term.type_line("/prism off")
        await asyncio.sleep(3)
        term.close()
        prompts = prompts_received(config)
        (out / "prompts.json").write_text(json.dumps(prompts, indent=1))
        print("Prompts Claude Code received:\n" + json.dumps(prompts, indent=1))
        cost = session_cost(config)
        print(f"Claude Code spend (from transcript usage): ${cost}")
        (out / "cost.txt").write_text(f"{cost}\n")


async def page_only(args, out: Path, rime: Rime) -> None:
    out.mkdir(parents=True, exist_ok=True)
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=args.chrome, args=[
            "--autoplay-policy=no-user-gesture-required",
            "--use-fake-ui-for-media-stream",
            "--use-fake-device-for-media-stream",
            f"--use-file-for-fake-audio-capture={args.mic_wav}",
        ])
        page = await browser.new_page()
        await page.add_init_script(PAGE_HOOKS)
        await page.goto(args.page_only)
        secure = await page.evaluate("window.isSecureContext")
        await page.wait_for_function(
            "document.getElementById('status').textContent.startsWith('Connected')",
            timeout=60000)
        downlink = Downlink(page)
        puller = asyncio.create_task(downlink.run())
        run = Run(out, rime, downlink, page)
        try:
            heard = await run.reply("forwarded", 0, until=lambda: downlink.now > 20 * RATE * 2,
                                    quiet_s=3.0, cap_s=60)
            mic = await page.evaluate(
                "navigator.mediaDevices.enumerateDevices().then(d => d.filter("
                "x => x.kind === 'audioinput').map(x => x.label))")
            run.record("forwarded-page", url=args.page_only, secure_context=secure,
                       mic_devices=mic, heard=heard)
        finally:
            puller.cancel()
            (out / "summary.json").write_text(json.dumps(run.results, indent=1))
            await browser.close()


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--prism-url", default="")
    parser.add_argument("--delegation", default="client", choices=["client", "tool"])
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--model", default="sonnet")
    parser.add_argument("--anthropic-key-file", type=Path,
                        help="a file with the Anthropic API key (default: $ANTHROPIC_API_KEY)")
    parser.add_argument("--rime-key-file", type=Path,
                        help="a file with the Rime API key (default: $RIME_API_KEY)")
    parser.add_argument("--chrome", help="a Chrome or Chromium to use instead of Playwright's")
    parser.add_argument("--scenarios", default="123456",
                        help="which scenarios to run, in the order given (default: 1-6)")
    parser.add_argument("--linger-s", type=float, default=0,
                        help="seconds to stay on the call after the scenarios, recording")
    parser.add_argument("--prompt-suggestions", action="store_true",
                        help="start Claude Code with its prompt suggestions turned on")
    parser.add_argument("--page-only", metavar="URL")
    parser.add_argument("--mic-wav", type=Path)
    args = parser.parse_args()
    if args.out.exists() and any(args.out.iterdir()) and not args.page_only:
        raise SystemExit(f"{args.out} is not empty")
    args.rime_key = key_from(args.rime_key_file, "RIME_API_KEY")
    if not args.page_only:
        if shutil.which("claude") is None:
            raise SystemExit("claude is not on PATH")
        args.anthropic_key = key_from(args.anthropic_key_file, "ANTHROPIC_API_KEY")
    args.out.mkdir(parents=True, exist_ok=True)
    async with Rime(api_key=args.rime_key) as rime:
        if args.page_only:
            await page_only(args, args.out, rime)
        else:
            await with_claude_code(args, args.out, rime)


if __name__ == "__main__":
    asyncio.run(main())
