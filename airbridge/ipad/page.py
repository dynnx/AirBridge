"""The viewer page.  One string, so a bundled build needs no data files.

Two ways to show the video:
    WebCodecs + canvas   each frame is shown as soon as it is decoded; https pages only
    Media Source         works on the plain http page; the browser's player buffers a little
"""

PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>AirBridge</title>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<style>
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:#000;color:#f4f4f5;overflow:hidden;
  font:16px/1.45 -apple-system,"Segoe UI",sans-serif;-webkit-user-select:none;user-select:none}
video,canvas{position:fixed;inset:0;width:100%;height:100%;object-fit:contain;display:none}
#panel{position:fixed;inset:0;display:flex;flex-direction:column;align-items:center;justify-content:center;
  gap:14px;text-align:center;padding:24px}
#panel h1{font-size:24px;font-weight:600;margin:0}
#panel p{margin:0;color:#a9a9b1;max-width:28em}
form{display:none;gap:10px}
input{font:600 24px/1 ui-monospace,monospace;letter-spacing:.2em;width:9em;padding:12px;text-align:center;
  color:inherit;background:#262629;border:1px solid #36363b;border-radius:12px}
button{font:600 16px/1 inherit;font-family:inherit;color:#fff;background:#3b3b40;border:0;border-radius:12px;
  padding:13px 18px}
#bar{position:fixed;left:50%;bottom:calc(18px + env(safe-area-inset-bottom));transform:translateX(-50%);
  display:flex;gap:10px;opacity:0;pointer-events:none;transition:opacity .2s}
#bar.on{opacity:1;pointer-events:auto}
#bar button{background:rgba(40,40,44,.92)}
</style>
</head>
<body>
<video id="video" muted playsinline autoplay disableremoteplayback></video>
<canvas id="canvas"></canvas>
<div id="panel">
  <h1 id="title">Connecting…</h1>
  <p id="text"></p>
  <form id="form"><input id="code" inputmode="numeric" maxlength="6" autocomplete="off" aria-label="Code">
    <button>Connect</button></form>
</div>
<div id="bar"><button id="full">Full screen</button><button id="fast">Lower delay</button></div>
<script>
"use strict";
const $ = id => document.getElementById(id);
const video = $("video"), canvas = $("canvas");
const Source = window.ManagedMediaSource || window.MediaSource;
const fast = window.isSecureContext && "VideoDecoder" in window;
let key = new URLSearchParams(location.search).get("k") || "";
let session = 0, abort = null, lastReport = 0;

function panel(title, text = "", form = false) {
  $("panel").style.display = title ? "flex" : "none";
  $("title").textContent = title; $("text").textContent = text;
  $("form").style.display = form ? "flex" : "none";
  if (title) video.style.display = canvas.style.display = "none";
}
function report(ts) {                     // tells the PC which frame is on the glass now
  const now = performance.now();
  if (now - lastReport < 500) return;
  lastReport = now;
  fetch("/shown", {method: "POST", headers: {"X-Key": key}, body: String(ts)}).catch(() => {});
}
const hex = n => n.toString(16).padStart(2, "0");
const codecName = avcc => "avc1." + hex(avcc[1]) + hex(avcc[2]) + hex(avcc[3]);

// ---- WebCodecs: decode and draw at once
class FastPlayer {
  constructor(cfg, fail) {
    this.context = canvas.getContext("2d", {alpha: false, desynchronized: true});
    canvas.width = cfg.width; canvas.height = cfg.height;
    this.ready = false;
    this.decoder = new VideoDecoder({
      output: frame => {
        this.context.drawImage(frame, 0, 0, canvas.width, canvas.height);
        report(frame.timestamp); frame.close();
        if (!this.ready) { this.ready = true; panel(""); canvas.style.display = "block"; }
      },
      error: fail
    });
    this.decoder.configure({codec: codecName(cfg.avcc), description: cfg.avcc, codedWidth: cfg.width,
                            codedHeight: cfg.height, optimizeForLatency: true});
  }
  frame(data, isKey, ts) {
    this.decoder.decode(new EncodedVideoChunk({type: isKey ? "key" : "delta", timestamp: ts, data}));
  }
  close() { if (this.decoder.state !== "closed") this.decoder.close(); }
}

// ---- Media Source: one tiny fragmented-MP4 piece per frame
const u16 = n => [n >> 8 & 255, n & 255];
const u32 = n => [n >>> 24, n >>> 16 & 255, n >>> 8 & 255, n & 255];
const zeros = n => new Array(n).fill(0);
function join(parts) {
  let size = 0; for (const part of parts) size += part.length;
  const out = new Uint8Array(size); let at = 0;
  for (const part of parts) { out.set(part, at); at += part.length; }
  return out;
}
const box = (type, ...parts) => {
  const body = join(parts);
  return join([u32(body.length + 8), [...type].map(c => c.charCodeAt(0)), body]);
};
const SCALE = 90000;
const MATRIX = [...u32(65536), ...zeros(12), ...u32(65536), ...zeros(12), ...u32(0x40000000)];
function initSegment({width, height, avcc}) {
  const entry = box("avc1", zeros(6), u16(1), zeros(16), u16(width), u16(height), u32(0x480000), u32(0x480000),
                    zeros(4), u16(1), zeros(32), u16(24), [255, 255], box("avcC", avcc));
  const table = box("stbl", box("stsd", u32(0), u32(1), entry), box("stts", zeros(8)), box("stsc", zeros(8)),
                    box("stsz", zeros(12)), box("stco", zeros(8)));
  const media = box("minf", box("vmhd", u32(1), zeros(8)),
                    box("dinf", box("dref", u32(0), u32(1), box("url ", u32(1)))), table);
  const text = s => [...s].map(c => c.charCodeAt(0));
  return join([
    box("ftyp", text("isom"), u32(512), text("isomiso5avc1mp41")),
    box("moov",
      box("mvhd", zeros(12), u32(SCALE), zeros(4), u32(65536), u16(256), zeros(10), MATRIX, zeros(24), u32(2)),
      box("trak",
        box("tkhd", u32(3), zeros(8), u32(1), zeros(8), zeros(8), zeros(8), MATRIX,
            u16(width), [0, 0], u16(height), [0, 0]),
        box("mdia", box("mdhd", zeros(12), u32(SCALE), zeros(4), u16(0x55c4), u16(0)),
            box("hdlr", zeros(8), text("vide"), zeros(12), text("video"), [0]), media)),
      box("mvex", box("trex", u32(0), u32(1), u32(1), zeros(12))))]);
}
function fragment(number, duration, data, isKey) {
  const time = number * duration, flags = isKey ? 0x02000000 : 0x01010000;
  const build = offset => box("moof", box("mfhd", u32(0), u32(number + 1)),
    box("traf", box("tfhd", u32(0x020000), u32(1)),
      box("tfdt", u32(0x01000000), u32(Math.floor(time / 2 ** 32)), u32(time % 2 ** 32)),
      box("trun", u32(0x000701), u32(1), u32(offset), u32(duration), u32(data.length), u32(flags))));
  const size = build(0).length;
  return join([build(size + 8), u32(data.length + 8), [109, 100, 97, 116], data]);
}
class BufferedPlayer {
  constructor(cfg, fail) {
    this.duration = Math.round(SCALE / cfg.fps);
    this.number = 0; this.stamps = new Map(); this.pending = [initSegment(cfg)];
    this.closed = false; this.fail = fail; this.buffer = null;
    this.source = new Source();
    this.url = URL.createObjectURL(this.source);
    this.source.addEventListener("sourceopen", () => {
      if (this.closed || this.buffer) return;
      URL.revokeObjectURL(this.url);
      try {
        this.buffer = this.source.addSourceBuffer(`video/mp4; codecs="${codecName(cfg.avcc)}"`);
      } catch (error) { return fail(error); }
      this.buffer.addEventListener("updateend", () => this.flush());
      this.flush();
    });
    video.onerror = () => { if (!this.closed) fail(video.error); };
    this.target = 0.05; this.started = false;   // seconds kept in hand
    video.onplaying = () => { this.started = true; panel(""); video.style.display = "block"; };
    video.onwaiting = () => { if (this.started) this.target = Math.min(0.3, this.target * 1.4); };
    video.src = this.url;
    this.timer = setInterval(() => this.steer(), 100);
    const shown = (_now, info) => {
      if (this.closed) return;
      const at = Math.round(info.mediaTime * SCALE / this.duration), ts = this.stamps.get(at);
      if (ts) report(ts);
      for (const old of this.stamps.keys()) { if (old > at) break; this.stamps.delete(old); }
      video.requestVideoFrameCallback(shown);
    };
    if (video.requestVideoFrameCallback) video.requestVideoFrameCallback(shown);
  }
  frame(data, isKey, ts) {
    this.stamps.set(this.number, ts);
    if (this.stamps.size > 600) this.stamps.delete(this.stamps.keys().next().value);
    this.pending.push(fragment(this.number++, this.duration, data, isKey));
    this.flush();
  }
  flush() {
    if (this.closed || !this.buffer || this.buffer.updating || !this.pending.length) return;
    try {
      const ranges = this.buffer.buffered;
      if (ranges.length && video.currentTime - ranges.start(0) > 20)
        return this.buffer.remove(0, video.currentTime - 8);
      const data = join(this.pending); this.pending = [];
      this.buffer.appendBuffer(data);
    } catch (error) { this.fail(error); }
  }
  steer() {                               // stay just behind the newest frame
    if (this.closed || !this.buffer || !video.buffered.length) return;
    const end = video.buffered.end(video.buffered.length - 1), ahead = end - video.currentTime;
    if (video.paused) video.play().catch(() => {});
    const extra = ahead - this.target;
    if (extra > 0.45 || ahead < -0.1) video.currentTime = Math.max(0, end - this.target);
    else video.playbackRate = extra > 0.04 ? 1.1 : extra > 0.012 ? 1.03 : extra < -0.025 ? 0.96 : 1;
  }
  close() {
    this.closed = true; clearInterval(this.timer);
    video.onerror = video.onplaying = video.onwaiting = null; video.removeAttribute("src"); video.load();
  }
}

// ---- the connection
async function play(id) {
  abort = new AbortController();
  let player = null, failed = null;
  const fail = error => { failed = error || new Error("playback failed"); abort.abort(); };
  let watchdog = 0;
  const alive = () => { clearTimeout(watchdog); watchdog = setTimeout(() => abort.abort(), 6000); };
  try {
    alive();
    const response = await fetch("/stream", {headers: {"X-Key": key}, signal: abort.signal, cache: "no-store"});
    if (response.status === 403) return "code";
    if (!response.ok) return "retry";
    panel("Starting…");
    const reader = response.body.getReader();
    let chunks = [], have = 0, need = 16;
    for (;;) {
      const {done, value} = await reader.read();
      if (done || id !== session) return "retry";
      alive();
      chunks.push(value); have += value.length;
      if (have < need) continue;
      const data = join(chunks); let at = 0;
      const view = new DataView(data.buffer);
      for (;;) {
        if (data.length - at < 16) { need = 16; break; }
        const size = view.getUint32(at, true);
        if (data.length - at < 16 + size) { need = 16 + size; break; }
        const type = data[at + 4], isKey = !!(data[at + 5] & 1);
        const ts = Number(view.getBigUint64(at + 8, true)), body = data.slice(at + 16, at + 16 + size);
        at += 16 + size;
        if (type === 1) {
          if (player) player.close();
          const head = new DataView(body.buffer);
          const cfg = {width: head.getUint16(0, true), height: head.getUint16(2, true),
                       fps: head.getUint16(4, true), avcc: body.slice(8)};
          player = new (fast ? FastPlayer : BufferedPlayer)(cfg, fail);
        } else if (type === 2 && player) player.frame(body, isKey, ts);
      }
      chunks = at < data.length ? [data.slice(at)] : []; have = data.length - at;
    }
  } catch (error) {
    if (failed) console.error("AirBridge:", failed);
    return "retry";
  } finally {
    clearTimeout(watchdog); abort.abort();
    if (player) player.close();
  }
}
async function run() {
  const id = ++session;
  if (abort) abort.abort();
  if (!fast && !Source) return panel("This browser can't show the screen", "Please update it and try again.");
  while (id === session) {
    if (!key) return panel("Enter the code", "It is shown in AirBridge on your PC.", true);
    const result = await play(id);
    if (id !== session) return;
    if (result === "code") { key = ""; continue; }
    panel("Waiting for AirBridge", "Press Start in AirBridge on your PC. This page connects by itself.");
    await new Promise(done => setTimeout(done, 700));
  }
}
$("form").addEventListener("submit", async event => {
  event.preventDefault();
  try {
    const answer = await fetch("/code", {method: "POST", body: $("code").value.trim()});
    $("code").value = "";
    if (answer.status === 429) { $("text").textContent = "Too many wrong codes. Wait 10 seconds, then use the new code."; return; }
    if (!answer.ok) { $("text").textContent = "That code is not right. Check AirBridge and try again."; return; }
    key = await answer.text();
    history.replaceState(null, "", "/?k=" + encodeURIComponent(key));
    run();
  } catch { $("text").textContent = "AirBridge did not answer. Is it still started on your PC?"; }
});

// ---- controls (a tap shows them)
let hide = 0;
document.addEventListener("click", event => {
  if (event.target.closest("#panel") || event.target.closest("#bar")) return;
  $("bar").classList.toggle("on"); clearTimeout(hide);
  hide = setTimeout(() => $("bar").classList.remove("on"), 4000);
});
const root = document.documentElement, enter = root.requestFullscreen || root.webkitRequestFullscreen;
if (!enter || navigator.standalone) $("full").style.display = "none";
$("full").addEventListener("click", () => {
  $("bar").classList.remove("on");
  if (document.fullscreenElement || document.webkitFullscreenElement)
    (document.exitFullscreen || document.webkitExitFullscreen).call(document);
  else enter.call(root);
});
if (window.isSecureContext) $("fast").style.display = "none";
$("fast").addEventListener("click", () => {
  location.href = `https://${location.hostname}:__HTTPS_PORT__/?k=${encodeURIComponent(key)}`;
});
let lock = null;
async function stayAwake() { try { lock = await navigator.wakeLock.request("screen"); } catch {} }
document.addEventListener("visibilitychange", () => {
  if (document.hidden) { session++; if (abort) abort.abort(); } else { stayAwake(); run(); }
});
stayAwake(); run();
</script>
</body>
</html>
"""
