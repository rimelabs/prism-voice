// The voice page: the mic and the speaker of a Prism call. Nothing else: the call's state and
// its controls (Mute, Stop) are in Claude Code's band, above the prompt.
"use strict";

const $ = (id) => document.getElementById(id);

let ws = null;
let over = false; // The call is over; keep its last status on screen.
let playCtx = null;
let gain = null;
let cursor = 0; // When the last scheduled reply audio ends, in playCtx time.
let micCtx = null;
let micStream = null;
const outputs = new Map(); // Reply outputs being played, by output id.

// --- Connection ---------------------------------------------------------------------------

function connect() {
  ws = new WebSocket(`ws://${location.host}${location.pathname.replace(/\/$/, "")}/ws`);
  ws.binaryType = "arraybuffer";
  ws.onmessage = (event) => handle(JSON.parse(event.data));
  ws.onclose = () => {
    if (!over) setStatus("Disconnected. Run /prism in Claude Code to talk again.", "bad");
    callOver();
  };
}

function send(message) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}

function handle(m) {
  switch (m.type) {
    case "status": return onStatus(m);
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
  if (over) return;
  if (m.state === "connecting") {
    setStatus("Connecting to Prism…");
  } else if (m.state === "listening") {
    setStatus("Connected. Talk to Claude Code.", "live");
    start();
  } else if (m.state === "ended") {
    over = true;
    setStatus(m.detail);
    callOver();
  } else if (m.state === "moved") {
    // /prism in another session has the voice. Its page is a new one under its own token, so
    // nothing of this call carries over; this window closes if the browser lets it.
    over = true;
    setStatus(m.detail);
    callOver();
    window.close();
  } else if (m.state === "paused") {
    // The mic keeps sending: the bridge resumes the call when it hears speech.
    setStatus(m.detail || "Paused. Speak to resume.");
  } else {
    over = true;
    setStatus(m.detail || "A call is already open for this session.", "bad");
    callOver();
  }
}

function callOver() {
  $("start").hidden = true;
  stopAll();
  if (micStream) for (const track of micStream.getTracks()) track.stop();
  if (micCtx) micCtx.close();
  micStream = micCtx = null;
}

// --- Starting the mic and the speaker -----------------------------------------------------

// Starts both at once when the browser lets audio play without a click (the app window the
// bridge opens does); otherwise the Start button resumes them.
async function start() {
  if (micCtx || over) return;
  playCtx = new AudioContext();
  gain = playCtx.createGain();
  gain.connect(playCtx.destination);
  try {
    micStream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1 },
    });
  } catch (error) {
    setStatus(`No microphone: ${error.message}`, "bad");
    return;
  }
  micCtx = new AudioContext();
  await micCtx.audioWorklet.addModule("mic-worklet.js");
  const node = new AudioWorkletNode(micCtx, "mic-capture");
  node.port.onmessage = (event) => { if (ws && ws.readyState === WebSocket.OPEN) ws.send(event.data); };
  const sink = micCtx.createGain();
  sink.gain.value = 0;
  micCtx.createMediaStreamSource(micStream).connect(node);
  node.connect(sink).connect(micCtx.destination);
  if (playCtx.state === "running" && micCtx.state === "running") return audioReady();
  $("start").hidden = false;
  setStatus("Click Start to turn on the mic and the speaker.");
}

async function audioReady() {
  $("start").hidden = true;
  setStatus("Connected. Talk to Claude Code.", "live");
  send({ type: "can_play" }); // Audio can play now, so Prism may greet.
}

$("start").onclick = async () => {
  await Promise.all([playCtx.resume(), micCtx.resume()]);
  audioReady();
};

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

connect();
