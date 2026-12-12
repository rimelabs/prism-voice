// The voice window: mic in, Prism's voice out, the transcript, and one line on Claude Code.
"use strict";

const $ = (id) => document.getElementById(id);

// The mic's one state. "held" is push-to-talk: muted, but Space is down.
const Mic = { OFF: "off", LIVE: "live", MUTED: "muted", HELD: "held" };
let mic = Mic.OFF;
let micNode = null;
let micStream = null;
let micCtx = null;

let ws = null;
let ended = false; // The call is over; keep that on screen.
let playCtx = null;
let gain = null;
let cursor = 0; // When the last scheduled reply audio ends, in playCtx time.
const outputs = new Map(); // Reply outputs being played, by output id.
const lines = new Map(); // Transcript elements, by item id.

// --- Connection ---------------------------------------------------------------------------

function connect() {
  ws = new WebSocket(`ws://${location.host}${location.pathname.replace(/\/$/, "")}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onmessage = (event) => handle(JSON.parse(event.data));
  ws.onclose = () => {
    if (!ended) setStatus("Disconnected. Run /prism to talk again.", "bad");
    callOver();
  };
}

function send(message) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}

function handle(m) {
  switch (m.type) {
    case "status": return onStatus(m);
    case "transcript": return onTranscript(m);
    case "task": return onTask(m);
    case "permission": return $("work").classList.toggle("waiting", m.waiting);
    case "note": return addLine("note", m.text);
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
  if (ended) return;
  if (m.state === "ready") {
    setStatus("Ready", "ready");
    $("mic").disabled = false;
  } else if (m.state === "starting") {
    setStatus("Connecting to Prism…");
  } else if (m.state === "reconnecting") {
    setStatus("Reconnecting…");
  } else {
    ended = true;
    const said = { ended: "Call ended.", busy: m.detail, closed: m.detail };
    setStatus(said[m.state] || m.state, "bad");
    callOver();
  }
}

function callOver() {
  for (const id of ["mic", "stop", "end-call"]) $(id).disabled = true;
  stopAll();
  if (micStream) for (const track of micStream.getTracks()) track.stop();
  if (micCtx) micCtx.close();
  micNode = micStream = micCtx = null;
  mic = Mic.OFF;
}

function endCall() {
  ended = true;
  setStatus("Call ended. Run /prism to talk again.", "bad");
  if (ws && ws.readyState === WebSocket.OPEN) send({ type: "end" });
  else if (ws) ws.close();
  callOver();
}

// --- Mic ----------------------------------------------------------------------------------

function setMic(state) {
  mic = state;
  if (micNode) micNode.port.postMessage({ muted: state === Mic.MUTED });
  const button = $("mic");
  button.textContent = { off: "Start", live: "Mute", muted: "Unmute", held: "Talking…" }[state];
  button.className = state === Mic.MUTED ? "muted" : state === Mic.OFF ? "" : "live";
}

async function startMic() {
  ensurePlayback();
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
  });
  if (ended) { for (const track of stream.getTracks()) track.stop(); return; }
  const ctx = new AudioContext();
  micStream = stream;
  micCtx = ctx;
  await ctx.audioWorklet.addModule("mic-worklet.js");
  micNode = new AudioWorkletNode(ctx, "mic-capture");
  // A muted mic still sends frames, of silence: Prism needs a steady stream to judge turns.
  micNode.port.onmessage = (event) => { if (ws && ws.readyState === WebSocket.OPEN) ws.send(event.data); };
  const sink = ctx.createGain();
  sink.gain.value = 0;
  ctx.createMediaStreamSource(stream).connect(micNode);
  micNode.connect(sink).connect(ctx.destination);
  setMic(Mic.LIVE);
}

function pressMic() {
  if (mic === Mic.OFF) return startMic().catch((error) => addLine("note", `Mic: ${error.message}`));
  setMic(mic === Mic.LIVE ? Mic.MUTED : Mic.LIVE);
}

document.addEventListener("keydown", (event) => {
  if (event.code !== "Space" || event.repeat || event.target.tagName === "BUTTON") return;
  if (mic === Mic.MUTED) { event.preventDefault(); setMic(Mic.HELD); }
});
document.addEventListener("keyup", (event) => {
  if (event.code === "Space" && mic === Mic.HELD) setMic(Mic.MUTED);
});

// --- Reply audio --------------------------------------------------------------------------

function ensurePlayback() {
  if (playCtx) return;
  playCtx = new AudioContext();
  gain = playCtx.createGain();
  gain.connect(playCtx.destination);
  send({ type: "can_play" }); // Audio can play now, so Prism may greet.
}

function playChunk(m) {
  const out = outputs.get(m.output);
  if (!out || out.done) return;
  const bytes = Uint8Array.from(atob(m.pcm), (c) => c.charCodeAt(0));
  const pcm = new Int16Array(bytes.buffer, 0, bytes.length >> 1);
  const ms = (pcm.length / m.rate) * 1000;
  if (!playCtx) { out.chunks.push({ start: null, ms }); return; }
  const buffer = playCtx.createBuffer(1, pcm.length, m.rate);
  const channel = buffer.getChannelData(0);
  for (let i = 0; i < pcm.length; i++) channel[i] = pcm[i] / 32768;
  const source = playCtx.createBufferSource();
  source.buffer = buffer;
  source.connect(gain);
  const start = Math.max(playCtx.currentTime + 0.03, cursor);
  source.start(start);
  cursor = start + buffer.duration;
  out.sources.push(source);
  out.chunks.push({ start, ms });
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

// --- Transcript and Claude Code's line ----------------------------------------------------

function addLine(kind, text) {
  const el = document.createElement("div");
  el.className = `line ${kind}`;
  el.textContent = text;
  $("transcript").appendChild(el);
  el.scrollIntoView({ block: "end" });
  return el;
}

function onTranscript(m) {
  const key = m.item ? `${m.role}:${m.item}` : null;
  let el = key && lines.get(key);
  if (!el) {
    el = addLine(m.role, "");
    if (key) lines.set(key, el);
  }
  if (m.final) {
    el.textContent = m.text;
    el.classList.remove("partial");
  } else {
    el.textContent += m.delta;
    el.classList.add("partial");
  }
  el.scrollIntoView({ block: "end" });
}

function onTask(m) {
  const by = m.origin === "voice" ? "said" : m.origin === "typed" ? "typed" : "other";
  const what = m.request ? `“${m.request}” (${by})` : "a turn";
  const step = m.state === "running" && m.step ? ` — ${m.step}` : "";
  $("task").textContent = `${m.state}: ${what}${step}`;
}

// --- Controls -----------------------------------------------------------------------------

$("mic").onclick = pressMic;
$("stop").onclick = () => send({ type: "stop" });
$("end-call").onclick = endCall;

connect();
