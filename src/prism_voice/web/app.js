// The voice page: the mic and the speaker of a Prism call. Nothing else: the call's state and
// its controls (Mute, Stop) are in Claude Code's band, above the prompt.
//
// One window per machine. Every session's bridge serves this page under the same key, so the
// page outlives them: when a bridge lets the voice go (/prism in another session, /prism off,
// the session ended), the page drops that call, frees the mic, and waits for the next bridge on
// the port. It never reloads: a reload would need another Start click in a plain browser tab,
// while the audio contexts it keeps stay allowed to play after the first one.
"use strict";

const $ = (id) => document.getElementById(id);

// Hidden tabs run timers once a second at most; fetch, unlike a failed WebSocket, isn't slowed
// down further when it keeps failing.
const LOOK_EVERY_MS = 500;
const WAITING_TEXT = "Voice is off. /prism in a Claude Code session talks through this window.";
const OUT_OF_DATE_TEXT = "This window is out of date. Use the link above Claude Code's prompt.";

// Where the page stands. enter() is the only thing that changes it.
//
//   WAITING ──a bridge with the voice serves this page──► JOINING ──its call starts──► IN_CALL
//   WAITING ──nothing on the port, or the bridge there is letting go──► WAITING (look again)
//   WAITING ──the bridge there serves another window──► OUT_OF_DATE
//   JOINING ──another window has the call──► ANOTHER_WINDOW
//   IN_CALL ──Prism failed, the call ended, or the voice is moving──► CALL_OVER
//   CALL_OVER ──/prism in that session after Prism failed: a new call──► IN_CALL
//   JOINING, IN_CALL, CALL_OVER ──the bridge closed the socket──► WAITING
const State = Object.freeze({
  WAITING: "no bridge has this page; it looks for one, mic off",
  JOINING: "a socket is open; the bridge's first word says whether this window gets the call",
  IN_CALL: "the mic and the speaker of a bridge's call",
  CALL_OVER: "the bridge's call is over; the page says why, mic off, until it closes or runs another",
  ANOTHER_WINDOW: "another window has the call; this one stays out, mic off",
  OUT_OF_DATE: "the port serves another window's key; this one stays out, mic off",
});

let state = null;
let ws = null; // The socket to the bridge: JOINING, IN_CALL and CALL_OVER only.
let lookTimer = null; // The next look for a bridge: WAITING only.

// Kept for the window's life, so one Start click is enough.
let playCtx = null;
let gain = null;
let micGraph = null; // A promise of the mic's context and the worklet that makes its frames.

// The call's own, dropped when it ends, so nothing of one call reaches the next.
let mic = null; // { stream, source } once asked for, in IN_CALL only.
let cursor = 0; // When the last scheduled reply audio ends, in playCtx time.
const outputs = new Map(); // Reply outputs being played, by output id.

function enter(next, text, kind) {
  const was = state;
  state = next;
  clearTimeout(lookTimer);
  if (next !== State.IN_CALL) dropCall();
  if (text !== undefined) setStatus(text, kind);
  if ([State.WAITING, State.ANOTHER_WINDOW, State.OUT_OF_DATE].includes(next)) closeSocket();
  if (next === State.WAITING) lookTimer = setTimeout(look, was === null ? 0 : LOOK_EVERY_MS);
}

// --- Finding the bridge that has the voice --------------------------------------------------

async function look() {
  let answer;
  try {
    answer = await fetch(location.href, { method: "HEAD", cache: "no-store" });
  } catch (error) {
    if (state === State.WAITING) enter(State.WAITING, WAITING_TEXT); // Nothing on the port.
    return;
  }
  if (state !== State.WAITING) return;
  if (answer.status === 404) return enter(State.OUT_OF_DATE, OUT_OF_DATE_TEXT, "bad");
  if (!answer.ok) return enter(State.WAITING); // A bridge letting go of the voice: 503.
  join();
}

function join() {
  enter(State.JOINING);
  const socket = new WebSocket(`ws://${location.host}${location.pathname.replace(/\/$/, "")}/ws`);
  socket.binaryType = "arraybuffer";
  socket.onmessage = (event) => { if (socket === ws) handle(JSON.parse(event.data)); };
  socket.onclose = () => {
    if (socket !== ws) return;
    ws = null;
    enter(State.WAITING, WAITING_TEXT);
  };
  ws = socket;
}

function closeSocket() {
  if (!ws) return;
  const socket = ws;
  ws = null; // Its handlers check for this: what it says now belongs to no state.
  socket.close();
}

function send(message) {
  if (state === State.IN_CALL && ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}

function handle(m) {
  if (m.type === "status") return onStatus(m);
  if (state !== State.IN_CALL) return;
  switch (m.type) {
    case "audio.open": return outputs.set(m.output, { id: m.output, sources: [], chunks: [], done: false });
    case "audio": return playChunk(m);
    case "audio.end": return endOutput(m.output);
    case "audio.interrupt": return interrupt(m.outputs);
    case "audio.stop": return stopAll();
  }
}

function setStatus(text, kind) {
  $("status").textContent = text;
  $("status").className = `status ${kind || ""}`;
}

function onStatus(m) {
  if (m.state === "busy") return enter(State.ANOTHER_WINDOW, m.detail, "bad");
  if (m.state === "connecting") {
    if (state !== State.IN_CALL) enter(State.IN_CALL);
    setStatus("Connecting to Prism…");
  } else if (m.state === "listening") {
    if (state !== State.IN_CALL) enter(State.IN_CALL);
    setStatus("Connected. Talk to Claude Code.", "live");
    startAudio();
  } else if (m.state === "paused") {
    // The mic keeps sending: the bridge resumes the call when it hears speech.
    setStatus(m.detail || "Paused. Speak to resume.");
  } else {
    // "closed" (Prism refused or failed), "ended" (by voice) or "moved" (another session).
    enter(State.CALL_OVER, m.detail, m.state === "closed" ? "bad" : "");
  }
}

// --- The mic and the speaker ----------------------------------------------------------------

// Starts both at once when the browser lets audio play without a click: the app window the
// bridge opens does, and so does a tab after its first Start click. Otherwise Start resumes them.
async function startAudio() {
  if (mic) return; // Asked for already: "listening" comes again after Prism reconnects.
  const mine = (mic = { stream: null, source: null });
  if (!playCtx) {
    playCtx = new AudioContext();
    gain = playCtx.createGain();
    gain.connect(playCtx.destination);
  }
  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
  } catch (error) {
    if (mic === mine) setStatus(`No microphone: ${error.message}`, "bad");
    return;
  }
  if (mic !== mine) return stopTracks(stream); // The call ended while the browser asked.
  mine.stream = stream;
  const { ctx, node } = await micContext();
  if (mic !== mine) return; // dropCall stopped the stream meanwhile.
  mine.source = ctx.createMediaStreamSource(stream);
  mine.source.connect(node);
  if (playCtx.state === "running" && ctx.state === "running") return audioReady();
  $("start").hidden = false;
  setStatus("Click Start to turn on the mic and the speaker.");
}

function micContext() {
  micGraph ??= (async () => {
    const ctx = new AudioContext();
    await ctx.audioWorklet.addModule("mic-worklet.js");
    const node = new AudioWorkletNode(ctx, "mic-capture");
    node.port.onmessage = (event) => {
      if (state === State.IN_CALL && ws && ws.readyState === WebSocket.OPEN) ws.send(event.data);
    };
    const sink = ctx.createGain();
    sink.gain.value = 0;
    node.connect(sink).connect(ctx.destination);
    return { ctx, node };
  })();
  return micGraph;
}

function audioReady() {
  $("start").hidden = true;
  setStatus("Connected. Talk to Claude Code.", "live");
  send({ type: "can_play" }); // Audio can play now, so Prism may greet.
}

$("start").onclick = async () => {
  const { ctx } = await micContext();
  await Promise.all([playCtx.resume(), ctx.resume()]);
  if (state === State.IN_CALL && mic) audioReady();
};

function stopTracks(stream) {
  for (const track of stream.getTracks()) track.stop();
}

// Ends what the call had going: its audio, the mic (the browser's recording mark goes too) and
// the Start button. The audio contexts stay, allowed to play.
function dropCall() {
  $("start").hidden = true;
  stopAll();
  if (mic) {
    if (mic.source) mic.source.disconnect();
    if (mic.stream) stopTracks(mic.stream);
    mic = null;
  }
}

// --- Reply audio --------------------------------------------------------------------------

function playChunk(m) {
  const out = outputs.get(m.output);
  if (!out || out.done) return;
  const bytes = Uint8Array.from(atob(m.pcm), (c) => c.charCodeAt(0));
  const pcm = new Int16Array(bytes.buffer, 0, bytes.length >> 1);
  const ms = (pcm.length / m.rate) * 1000;
  if (!playCtx || playCtx.state !== "running") { out.chunks.push({ start: null, ms }); return; }
  const buffer = playCtx.createBuffer(1, pcm.length, m.rate);
  const channel = buffer.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
  const source = playCtx.createBufferSource();
  source.buffer = buffer;
  source.connect(gain);
  const begin = Math.max(playCtx.currentTime + 0.03, cursor);
  source.start(begin);
  cursor = begin + buffer.duration;
  out.sources.push(source);
  out.chunks.push({ start: begin, ms });
}

function playedMs(out) {
  if (!playCtx) return 0;
  const now = playCtx.currentTime;
  let ms = 0;
  for (const chunk of out.chunks) {
    if (chunk.start === null || now <= chunk.start) continue;
    ms += Math.min(chunk.ms, (now - chunk.start) * 1000);
  }
  return Math.round(ms);
}

function endOutput(id) {
  const out = outputs.get(id);
  if (!out) return;
  const last = out.chunks.filter((c) => c.start !== null).pop();
  const waitMs = last && playCtx ? Math.max(0, (last.start - playCtx.currentTime) * 1000 + last.ms) : 0;
  out.timer = setTimeout(() => finishOutput(out), waitMs + 50);
}

// Tells the bridge how much of a reply the user heard.
function finishOutput(out) {
  if (out.done) return;
  out.done = true;
  clearTimeout(out.timer);
  send({ type: "played", output: out.id, played_ms: playedMs(out) });
  outputs.delete(out.id);
}

function interrupt(ids) {
  for (const id of ids) {
    const out = outputs.get(id);
    if (!out) continue;
    const heard = playedMs(out);
    for (const source of out.sources) { try { source.stop(); } catch (e) { /* already ended */ } }
    out.chunks = [];
    out.done = true;
    clearTimeout(out.timer);
    send({ type: "played", output: out.id, played_ms: heard });
    outputs.delete(out.id);
  }
  if (playCtx) cursor = playCtx.currentTime;
}

function stopAll() {
  for (const out of outputs.values()) {
    for (const source of out.sources) { try { source.stop(); } catch (e) { /* already ended */ } }
    clearTimeout(out.timer);
  }
  outputs.clear();
  if (playCtx) cursor = playCtx.currentTime;
}

enter(State.WAITING);
