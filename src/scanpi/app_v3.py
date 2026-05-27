"""ScanPi v0.3 — unified app with tool framework.

Architecture:
  - ToolRegistry holds all specialty tools (GMRS, Scanner, …).
  - SdrCoordinator arbitrates SDR access — only one SDR-needing tool runs at a time.
  - FastAPI main app mounts each tool's APIRouter at /tools/<id>/api/
    and serves each tool's page at /tools/<id>/.
  - Home ("/") renders the dashboard shell with nav + summary widgets.

Entry point: run_v3() — separate from legacy app.run() so v0.2 still works.
"""
from __future__ import annotations

import logging
import signal
import sys
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse

from .coordinator import SdrCoordinator
from .federation import bridge as federation_bridge
from .federation import correlator as federation_correlator
from .federation import discovery as federation_discovery
from .tools import Tool, ToolRegistry

log = logging.getLogger(__name__)


# HTML templates use plain __TITLE__ / __BODY__ placeholders and a simple
# .replace(). NOT str.format() — the body and shell contain JS object literals
# whose `{}` characters are a syntax nightmare to escape for .format().

SHELL_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>ScanPi :: __TITLE__</title>
<link rel="icon" type="image/svg+xml" href="/static/favicon.svg">
<link rel="stylesheet" href="/static/theme.css">
</head><body>
<header>
 <h1><span class="live-dot"></span>ScanPi</h1>
 <nav id="nav"></nav>
</header>
<div id="live-ticker" style="background:var(--bg-panel);border-top:1px solid var(--green-deep);border-bottom:1px solid var(--green-deep);padding:6px 12px;font-family:ui-monospace,monospace;font-size:11px;color:var(--green-dim);display:flex;align-items:center;gap:14px;overflow:hidden;white-space:nowrap">
  <span style="color:var(--amber);font-size:9px;letter-spacing:2px;text-transform:uppercase;flex-shrink:0">LIVE</span>
  <span id="ticker-content" style="overflow:hidden;text-overflow:ellipsis;flex:1;transition:color 0.4s ease,background 0.4s ease;padding:2px 6px">— waiting for activity —</span>
</div>
<main id="main">__BODY__</main>
<script>
async function loadNav(){
  const r = await fetch("/api/tools");
  const data = await r.json();
  const here = window.location.pathname;
  const nav = document.getElementById("nav");
  const dashClass = here === "/" ? "active" : "";
  const tunerClass = here === "/tuner" ? "active" : "";
  const insightsClass = here === "/insights" ? "active" : "";
  const lbandClass = here === "/lband" ? "active" : "";
  const settingsClass = here === "/settings" ? "active" : "";
  // L-band tab is OPTIONAL — only show if user enabled via localStorage
  const showLband = localStorage.getItem("scanpi.show_lband_tab") === "1";
  nav.innerHTML = '<a href="/" class="'+dashClass+'">dashboard</a>' +
    '<a href="/tuner" class="'+tunerClass+'">tuner</a>' +
    '<a href="/insights" class="'+insightsClass+'">insights</a>' +
    (showLband ? '<a href="/lband" class="'+lbandClass+'">l-band</a>' : '') +
    data.tools.map(t => {
      const active = here.startsWith("/tools/"+t.id);
      return '<a href="/tools/'+t.id+'/" class="'+(active?"active":"")+'">'+t.name+'</a>';
    }).join("") +
    '<a href="/settings" class="'+settingsClass+'">settings</a>';
}
loadNav();
</script>
</body></html>"""


TUNER_BODY = r"""
<style>
  .tuner-shell { display:grid; grid-template-columns: 260px 1fr 320px; gap:14px; height: calc(100vh - 150px); }
  .tuner-col { background: var(--bg-panel); border:1px solid var(--border); padding:10px; overflow-y:auto; }
  .tuner-col h3 { margin:0 0 8px; color:var(--amber); font-size:11px; letter-spacing:2px; text-transform:uppercase; }
  .source-btn { display:block; width:100%; text-align:left; padding:6px 8px; margin-bottom:4px; background:var(--bg); border:1px solid var(--border); color:var(--green); cursor:pointer; font-family:inherit; font-size:11px; }
  .source-btn:hover { color:var(--green-glow); border-color:var(--green-glow); }
  .source-btn.active { color:var(--amber); border-color:var(--amber); background:rgba(255,180,71,0.06); }
  .source-btn .src-meta { display:block; font-size:9px; color:var(--green-dim); margin-top:2px; }
  .source-tabs { display:flex; gap:4px; margin-bottom:10px; border-bottom:1px solid var(--border); }
  .source-tabs button { background:transparent; border:none; border-bottom:2px solid transparent; padding:6px 8px; color:var(--green-dim); font-family:inherit; font-size:10px; cursor:pointer; text-transform:uppercase; letter-spacing:1px; }
  .source-tabs button.active { color:var(--amber); border-color:var(--amber); }
  .console-display { background:#000; border:2px solid var(--green-deep); padding:18px; margin-bottom:14px; }
  .console-display .freq { font-family:"Consolas",monospace; font-size:36px; color:var(--green-glow); text-shadow:0 0 10px var(--green-glow); letter-spacing:2px; }
  .console-display .sub { font-size:11px; color:var(--amber); letter-spacing:2px; margin-top:6px; }
  .console-display .meta { font-size:10px; color:var(--green-dim); margin-top:8px; line-height:1.5; }
  .vu-meter { display:flex; gap:2px; height:18px; margin-top:8px; }
  .vu-meter .bar { flex:1; background:var(--bg); border:1px solid var(--border); }
  .vu-meter .bar.on1 { background:var(--green-deep); }
  .vu-meter .bar.on2 { background:var(--green); }
  .vu-meter .bar.on3 { background:var(--amber); }
  .vu-meter .bar.on4 { background:#ff5e5e; }
  .player-controls { display:grid; grid-template-columns: 1fr 1fr; gap:14px; }
  .control-group { padding:8px; border:1px solid var(--border); background:var(--bg); }
  .control-group label { display:block; font-size:9px; letter-spacing:2px; color:var(--amber-dim); text-transform:uppercase; margin-bottom:5px; }
  .control-group input[type="range"] { width:100%; }
  .control-group .val { font-size:11px; color:var(--green); margin-left:6px; }
  .control-group .btn-row { display:flex; gap:6px; }
  .control-group button { flex:1; background:var(--bg-panel); border:1px solid var(--border); color:var(--green); padding:6px; cursor:pointer; font-family:inherit; font-size:11px; }
  .control-group button.on { color:var(--amber); border-color:var(--amber); background:rgba(255,180,71,0.08); }
  .event-row { padding:6px 4px; border-bottom:1px dashed var(--border); cursor:pointer; font-size:11px; }
  .event-row:hover { background:rgba(0,255,102,0.06); }
  .event-row .ts { color:var(--amber); font-size:9px; }
  .event-row .label { color:var(--green); display:block; }
  .event-row .tx { color:var(--green-dim); font-size:10px; font-style:italic; }
</style>

<div class="tuner-shell">
  <!-- LEFT: source picker -->
  <div class="tuner-col">
    <h3>Source</h3>
    <div class="source-tabs">
      <button data-stab="hackrf" class="active">HackRF</button>
      <button data-stab="op25">P25 TGs</button>
      <button data-stab="recent">Recent</button>
    </div>
    <div id="source-list">Loading…</div>
  </div>

  <!-- CENTER: tuner display + player + controls -->
  <div class="tuner-col">
    <h3>Tuner</h3>
    <div class="console-display">
      <div class="freq" id="td-freq">———.————</div>
      <div class="sub" id="td-sub">SELECT A SOURCE</div>
      <div class="meta" id="td-meta">—</div>
      <div class="vu-meter" id="vu-meter">
        <div class="bar"></div><div class="bar"></div><div class="bar"></div><div class="bar"></div>
        <div class="bar"></div><div class="bar"></div><div class="bar"></div><div class="bar"></div>
        <div class="bar"></div><div class="bar"></div><div class="bar"></div><div class="bar"></div>
      </div>
    </div>
    <audio id="tuner-player" controls style="width:100%;margin-bottom:14px"></audio>
    <div class="player-controls">
      <div class="control-group">
        <label>Gain <span class="val" id="gain-val">2.5x</span></label>
        <input type="range" id="gain-slider" min="0.5" max="6" step="0.1" value="2.5">
      </div>
      <div class="control-group">
        <label>Speed <span class="val" id="speed-val">1.0x</span></label>
        <input type="range" id="speed-slider" min="0.5" max="2" step="0.1" value="1.0">
      </div>
      <div class="control-group">
        <label>Bass <span class="val" id="bass-val">0 dB</span></label>
        <input type="range" id="bass-slider" min="-12" max="12" step="1" value="0">
      </div>
      <div class="control-group">
        <label>Treble <span class="val" id="treble-val">0 dB</span></label>
        <input type="range" id="treble-slider" min="-12" max="12" step="1" value="0">
      </div>
      <div class="control-group">
        <label>Mode</label>
        <div class="btn-row">
          <button id="btn-loop">Loop</button>
          <button id="btn-autonext" class="on">Auto-next</button>
          <button id="btn-compress" class="on">Compress</button>
        </div>
      </div>
      <div class="control-group">
        <label>Preset</label>
        <div class="btn-row">
          <button onclick="setPreset('voice')">Voice</button>
          <button onclick="setPreset('flat')">Flat</button>
          <button onclick="setPreset('loud')">Loud</button>
        </div>
      </div>
    </div>
  </div>

  <!-- RIGHT: event log for selected source -->
  <div class="tuner-col">
    <h3>Activity <span id="src-name" style="float:right;color:var(--green-dim);font-size:9px"></span></h3>
    <div id="event-list">Pick a source on the left.</div>
  </div>
</div>

<script>
let TUNER_STATE = {
  tab: "hackrf",
  source: null,        // {kind, label, freq_hz, host, channel}
  loop: false,
  autonext: true,
  compress: true,
  gain: 2.5,
  speed: 1.0,
  bass: 0,
  treble: 0,
};
let _audioCtx, _srcNode, _gainNode, _bassNode, _trebleNode, _compressorNode;

function _ensureAudioGraph() {
  if (_audioCtx) return;
  const el = document.getElementById("tuner-player");
  _audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  _srcNode = _audioCtx.createMediaElementSource(el);
  _bassNode = _audioCtx.createBiquadFilter();
  _bassNode.type = "lowshelf";
  _bassNode.frequency.value = 200;
  _trebleNode = _audioCtx.createBiquadFilter();
  _trebleNode.type = "highshelf";
  _trebleNode.frequency.value = 3000;
  _compressorNode = _audioCtx.createDynamicsCompressor();
  _compressorNode.threshold.value = -24;
  _compressorNode.knee.value = 30;
  _compressorNode.ratio.value = 8;
  _compressorNode.attack.value = 0.005;
  _compressorNode.release.value = 0.1;
  _gainNode = _audioCtx.createGain();
  _srcNode.connect(_bassNode).connect(_trebleNode).connect(_compressorNode).connect(_gainNode).connect(_audioCtx.destination);
  _applyControls();
}
function _applyControls() {
  if (_gainNode) _gainNode.gain.value = TUNER_STATE.gain;
  if (_bassNode) _bassNode.gain.value = TUNER_STATE.bass;
  if (_trebleNode) _trebleNode.gain.value = TUNER_STATE.treble;
  if (_compressorNode) {
    _compressorNode.ratio.value = TUNER_STATE.compress ? 8 : 1;
    _compressorNode.threshold.value = TUNER_STATE.compress ? -24 : 0;
  }
  document.getElementById("tuner-player").playbackRate = TUNER_STATE.speed;
  document.getElementById("tuner-player").loop = TUNER_STATE.loop;
  document.getElementById("gain-val").textContent = TUNER_STATE.gain.toFixed(1) + "x";
  document.getElementById("speed-val").textContent = TUNER_STATE.speed.toFixed(1) + "x";
  document.getElementById("bass-val").textContent = TUNER_STATE.bass + " dB";
  document.getElementById("treble-val").textContent = TUNER_STATE.treble + " dB";
}
function setPreset(p) {
  if (p === "voice") { TUNER_STATE.gain=3.0; TUNER_STATE.bass=-3; TUNER_STATE.treble=+6; TUNER_STATE.compress=true; }
  if (p === "flat")  { TUNER_STATE.gain=1.0; TUNER_STATE.bass=0;  TUNER_STATE.treble=0;  TUNER_STATE.compress=false; }
  if (p === "loud")  { TUNER_STATE.gain=5.0; TUNER_STATE.bass=+3; TUNER_STATE.treble=+3; TUNER_STATE.compress=true;  }
  document.getElementById("gain-slider").value = TUNER_STATE.gain;
  document.getElementById("bass-slider").value = TUNER_STATE.bass;
  document.getElementById("treble-slider").value = TUNER_STATE.treble;
  document.getElementById("btn-compress").classList.toggle("on", TUNER_STATE.compress);
  _applyControls();
}

// Wire sliders + buttons
["gain","speed","bass","treble"].forEach(k => {
  document.getElementById(k+"-slider").addEventListener("input", e => {
    TUNER_STATE[k] = parseFloat(e.target.value);
    _ensureAudioGraph();
    _applyControls();
  });
});
document.getElementById("btn-loop").addEventListener("click", () => {
  TUNER_STATE.loop = !TUNER_STATE.loop;
  document.getElementById("btn-loop").classList.toggle("on", TUNER_STATE.loop);
  _applyControls();
});
document.getElementById("btn-autonext").addEventListener("click", () => {
  TUNER_STATE.autonext = !TUNER_STATE.autonext;
  document.getElementById("btn-autonext").classList.toggle("on", TUNER_STATE.autonext);
});
document.getElementById("btn-compress").addEventListener("click", () => {
  TUNER_STATE.compress = !TUNER_STATE.compress;
  document.getElementById("btn-compress").classList.toggle("on", TUNER_STATE.compress);
  _ensureAudioGraph();
  _applyControls();
});

// Source tabs
document.querySelectorAll(".source-tabs button").forEach(b => {
  b.addEventListener("click", () => {
    document.querySelectorAll(".source-tabs button").forEach(x => x.classList.remove("active"));
    b.classList.add("active");
    TUNER_STATE.tab = b.dataset.stab;
    refreshSources();
  });
});

async function refreshSources() {
  const list = document.getElementById("source-list");
  list.innerHTML = "Loading…";
  if (TUNER_STATE.tab === "hackrf") {
    // Fetch peers + each peer's hackrf channels
    let peers = [];
    try { peers = (await fetch("/api/peers").then(r=>r.json())).peers || []; } catch(e){}
    let selfHost = "?";
    try { selfHost = (await fetch("/api/health").then(r=>r.json())).host; } catch(e){}
    // Add self
    const all = [{host: selfHost, dashboard_url: location.origin, self:true}, ...peers];
    let html = "";
    for (const p of all) {
      try {
        const base = p.self ? "" : (p.dashboard_url || ("http://"+p.ip+":"+p.port));
        const r = await fetch(base + "/tools/hackrf/api/channels").then(r=>r.json());
        if (!r.channels || r.channels.length === 0) continue;
        html += `<div style="color:var(--amber-dim);font-size:9px;letter-spacing:2px;margin:8px 0 4px">${p.host}</div>`;
        for (const c of r.channels) {
          const freqMhz = (c.freq_hz/1e6).toFixed(4);
          html += `<button class="source-btn" data-kind="hackrf" data-host="${p.host}" data-base="${base}" data-channel="${c.name}" data-freq="${c.freq_hz}">
            <span>${c.name}</span>
            <span class="src-meta">${freqMhz} MHz · RSSI ${c.last_rssi||"?"}</span>
          </button>`;
        }
      } catch(e) {}
    }
    list.innerHTML = html || '<div style="color:var(--green-dim);font-size:11px">no HackRF channels available</div>';
  } else if (TUNER_STATE.tab === "op25") {
    try {
      const fr = await fetch("/api/federation/canonical_calls?since_s=3600").then(r=>r.json());
      const tgs = {};
      for (const c of (fr.canonical_calls||[])) {
        const cc = c.canonical_call || {};
        const k = String(cc.tgid);
        if (!tgs[k] || cc.start_ts > tgs[k].ts) tgs[k] = {tg:k, name:cc.tg_name, ts:cc.start_ts, hosts:cc.capturing_hosts, count:(tgs[k]?.count||0)+1};
        else tgs[k].count++;
      }
      const sorted = Object.values(tgs).sort((a,b)=>b.count-a.count);
      list.innerHTML = sorted.length ? sorted.map(t => `<button class="source-btn" data-kind="op25" data-tg="${t.tg}" data-tgname="${t.name}">
        <span>${t.name}</span>
        <span class="src-meta">TG ${t.tg} · ${t.count} calls · via ${(t.hosts||[]).join(",")}</span>
      </button>`).join("") : '<div style="color:var(--green-dim);font-size:11px">no P25 TGs in last hour</div>';
    } catch(e) { list.innerHTML = "error"; }
  } else if (TUNER_STATE.tab === "recent") {
    try {
      const fr = await fetch("/api/federation/canonical_calls?since_s=600").then(r=>r.json());
      const calls = (fr.canonical_calls||[]).slice(0, 20);
      list.innerHTML = calls.length ? calls.map(c => {
        const cc = c.canonical_call || {};
        const cap = (c.captures||[])[0] || {};
        const ago = Math.floor((Date.now()/1000) - (cc.start_ts||0));
        return `<button class="source-btn" data-kind="call" data-url="${cap.audio_url||""}" data-tg="${cc.tg_name||""}">
          <span>${cc.tg_name||"?"}</span>
          <span class="src-meta">${ago}s ago · ${(cc.transcript||"").slice(0,40)}</span>
        </button>`;
      }).join("") : '<div style="color:var(--green-dim);font-size:11px">no recent calls</div>';
    } catch(e) { list.innerHTML = "error"; }
  }
  // Wire clicks
  document.querySelectorAll(".source-btn").forEach(btn => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".source-btn").forEach(x => x.classList.remove("active"));
      btn.classList.add("active");
      tuneSource(btn.dataset);
    });
  });
}

async function tuneSource(d) {
  TUNER_STATE.source = d;
  const player = document.getElementById("tuner-player");
  if (d.kind === "call") {
    document.getElementById("td-freq").textContent = (d.tg || "");
    document.getElementById("td-sub").textContent = "ONE-SHOT PLAYBACK";
    document.getElementById("td-meta").textContent = "single call";
    player.src = d.url;
    _ensureAudioGraph();
    if (_audioCtx.state === "suspended") _audioCtx.resume();
    player.play().catch(()=>{});
    return;
  }
  if (d.kind === "op25") {
    document.getElementById("td-freq").textContent = d.tgname || "";
    document.getElementById("td-sub").textContent = "TG " + d.tg;
    document.getElementById("td-meta").textContent = "auto-playing newest call";
    document.getElementById("src-name").textContent = d.tgname;
    await refreshEvents();
  }
  if (d.kind === "hackrf") {
    const freqMhz = (parseInt(d.freq)/1e6).toFixed(4);
    document.getElementById("td-freq").textContent = freqMhz;
    document.getElementById("td-sub").textContent = "HACKRF " + d.channel;
    document.getElementById("td-meta").textContent = "via " + d.host;
    document.getElementById("src-name").textContent = d.channel + " @ " + freqMhz + " MHz";
    await refreshEvents();
  }
}

async function refreshEvents() {
  const list = document.getElementById("event-list");
  const d = TUNER_STATE.source;
  if (!d) return;
  if (d.kind === "op25") {
    try {
      const fr = await fetch("/api/federation/canonical_calls?since_s=3600").then(r=>r.json());
      const matches = (fr.canonical_calls||[]).filter(c => String((c.canonical_call||{}).tgid) === d.tg).slice(0, 30);
      list.innerHTML = matches.length ? matches.map(c => {
        const cc = c.canonical_call || {};
        const cap = (c.captures||[])[0] || {};
        const ago = Math.floor((Date.now()/1000) - (cc.start_ts||0));
        return `<div class="event-row" data-url="${cap.audio_url||""}">
          <div class="ts">${ago}s ago · via ${(cc.capturing_hosts||[]).join(",")}</div>
          <div class="label">${cc.tg_name||"?"}</div>
          <div class="tx">"${(cc.transcript||"").slice(0,80)}"</div>
        </div>`;
      }).join("") : '<div style="color:var(--green-dim);font-size:11px">no recent calls for this TG</div>';
      // Auto-play newest if autonext on
      const newest = matches[0];
      if (newest && TUNER_STATE.autonext) {
        const cap = (newest.captures||[])[0];
        if (cap && cap.audio_url) {
          const player = document.getElementById("tuner-player");
          if (player.src !== cap.audio_url) {
            player.src = cap.audio_url;
            _ensureAudioGraph();
            if (_audioCtx.state === "suspended") _audioCtx.resume();
            player.play().catch(()=>{});
          }
        }
      }
    } catch(e) { list.innerHTML = "error"; }
  } else if (d.kind === "hackrf") {
    // For HackRF channels we don't have per-channel audio recordings yet;
    // show RSSI history + the channel's open state
    try {
      const r = await fetch((d.base||"") + "/tools/hackrf/api/channels").then(r=>r.json());
      const ch = (r.channels||[]).find(c => c.name === d.channel);
      if (ch) {
        document.getElementById("td-meta").textContent = "via " + d.host + " · RSSI " + ch.last_rssi + " dB" + (ch.open ? " · OPEN" : "");
        // Render VU from RSSI: -80 → 0, 0 → 12 bars lit
        const bars = document.querySelectorAll("#vu-meter .bar");
        const lit = Math.max(0, Math.min(12, Math.round((ch.last_rssi + 80) / 6.7)));
        bars.forEach((b, i) => {
          b.className = "bar";
          if (i < lit) b.classList.add(i < 6 ? "on1" : i < 9 ? "on2" : i < 11 ? "on3" : "on4");
        });
        list.innerHTML = `<div style="font-size:11px;line-height:1.6">
          <div><b>Channel:</b> ${ch.name}</div>
          <div><b>Freq:</b> ${(ch.freq_hz/1e6).toFixed(4)} MHz</div>
          <div><b>Squelch:</b> ${ch.squelch_db} dB</div>
          <div><b>Demod:</b> ${ch.demod}</div>
          <div><b>BW:</b> ${ch.bw_hz/1000} kHz</div>
          <div><b>RSSI:</b> ${ch.last_rssi} dB</div>
          <div><b>Peak:</b> ${ch.peak_rssi} dB</div>
          <div style="margin-top:10px;color:var(--amber-dim);font-size:10px">Live HackRF audio streaming not yet wired — this panel shows per-channel signal stats. Will surface captured audio when channel opens long enough to record.</div>
        </div>`;
      }
    } catch(e) { list.innerHTML = "error"; }
  }
}

// Auto-refresh events every 5s on selected source
setInterval(() => { if (TUNER_STATE.source) refreshEvents(); }, 5000);

// Auto-next: when audio ends, refresh and let auto-play pick newest
document.getElementById("tuner-player").addEventListener("ended", () => {
  if (TUNER_STATE.autonext) refreshEvents();
});

refreshSources();
</script>
"""


DASHBOARD_BODY = """
<style>
  /* ── 90s scanner main page ─────────────────────────────── */
  #scanner-wrap { display:grid; grid-template-columns: minmax(420px, 1fr) minmax(320px, 380px); gap:14px; align-items:start; }
  @media (max-width: 900px) { #scanner-wrap { grid-template-columns: 1fr; } }

  .scanner-panel { border:1px solid var(--border); background:var(--bg-panel); padding:14px; position:relative; }
  .scanner-panel > h3 { color:var(--amber); font-size:11px; text-transform:uppercase; letter-spacing:2px; margin:0 0 10px; border-bottom:1px dashed var(--border); padding-bottom:6px; }

  /* big LED-style display */
  .led-display { background:#000; padding:14px 18px; margin:8px 0 12px; font-family: "Share Tech Mono","Consolas",monospace; }
  .led-freq { font-size:38px; color:var(--green-glow); text-shadow:0 0 8px var(--green-glow); letter-spacing:2px; font-variant-numeric:tabular-nums; line-height:1.1; }
  .led-freq.idle { color:var(--green-dim); text-shadow:none; }
  .led-sub { font-size:13px; color:var(--amber); text-transform:uppercase; letter-spacing:2px; margin-top:6px; min-height:18px; }
  .led-tg { font-size:18px; color:var(--green); margin-top:6px; }
  .led-tg.silent { color:var(--green-deep); }

  /* status LEDs row */
  .status-leds { display:flex; gap:14px; margin:4px 0 10px; font-size:10px; letter-spacing:1px; text-transform:uppercase; }
  .led { display:inline-flex; align-items:center; gap:5px; color:var(--green-dim); }
  .led .dot { width:8px; height:8px; border-radius:50%; background:#222; box-shadow:inset 0 0 2px #000; }
  .led.on { color:var(--green); }
  .led.on .dot { background:var(--green-glow); box-shadow:0 0 6px var(--green-glow); }
  .led.warn { color:var(--amber); }
  .led.warn .dot { background:var(--amber); box-shadow:0 0 6px var(--amber); }
  .led.bad { color:#ff6b6b; }
  .led.bad .dot { background:#ff6b6b; box-shadow:0 0 6px #ff6b6b; }

  /* filter chips */
  .filter-chip { background:transparent; border:1px solid var(--border); color:var(--green-dim); padding:4px 10px; font-family:inherit; font-size:11px; letter-spacing:1px; text-transform:uppercase; cursor:pointer; }
  .filter-chip:hover:not(:disabled) { color:var(--green); border-color:var(--green-dim); }
  .filter-chip.active { color:var(--green-glow); border-color:var(--green-glow); background:rgba(0,255,102,0.08); }
  .filter-chip:disabled { opacity:0.4; cursor:not-allowed; }
  .call-row.filtered-out { opacity:0.35; }
  .call-row.filtered-out .play-icon { color:var(--green-deep); }

  /* now-playing player */
  .np-led { color:var(--green-dim); margin-right:8px; }
  .np-led.playing { color:var(--green-glow); text-shadow:0 0 6px var(--green-glow); }
  .np-led.paused { color:var(--amber); }
  #player-panel.disabled #np-tg { color:var(--green-deep); }
  audio#player::-webkit-media-controls-panel { background-color: var(--bg-panel); }

  /* conversation grouping — research item #6: collapse back-to-back same-TG calls */
  .conv-badge { display:inline-block; margin-right:6px; padding:1px 6px; font-size:10px; letter-spacing:1px; color:var(--amber); border:1px solid var(--amber-dim); cursor:pointer; background:transparent; }
  .conv-badge:hover { color:var(--amber); border-color:var(--amber); background:rgba(255,179,71,0.06); }
  .conv-badge.expanded { color:var(--green-glow); border-color:var(--green-dim); }
  .conv-children { padding:0 0 6px 12px; background:rgba(0,0,0,0.18); border-bottom:1px dashed var(--border); }
  .conv-child { display:grid; grid-template-columns: 28px 22px 70px 1fr 60px; gap:8px; padding:4px 6px 4px 12px; font-size:11px; align-items:center; cursor:pointer; border-left:6px solid transparent; }
  .conv-child:hover { background:rgba(111,255,157,0.06); }
  .conv-child.playing { background:rgba(0,255,102,0.10); }
  .conv-child .play-icon { color:var(--green-dim); font-size:12px; text-align:center; }
  .conv-child.playing .play-icon { color:var(--green-glow); }
  .conv-child .ts { color:var(--amber); font-variant-numeric:tabular-nums; font-family: "Consolas",monospace; }
  .conv-child .label { color:var(--green-dim); font-style:italic; }
  .conv-child .dur { color:var(--green-dim); font-variant-numeric:tabular-nums; font-size:10px; text-align:right; }

  /* multi-site federation badge (cross-node canonical call) */
  .multi-site-badge { color:var(--green-glow); font-size:10px; padding:1px 4px; margin-right:4px; border:1px solid var(--green-glow); border-radius:3px; letter-spacing:1px; }
  /* recent calls log — rows are clickable, no inline audio */
  #recent-log { max-height:440px; overflow-y:auto; }
  /* Per-row grid: [play-icon][star][ts][label][dur]. Star sits between
     the play glyph and timestamp so the click target is obvious. */
  .call-row { display:grid; grid-template-columns: 28px 22px 70px 1fr 60px; gap:8px; padding:8px 6px 8px 12px; border-bottom:1px dashed var(--border); font-size:12px; align-items:center; cursor:pointer; transition:background 0.1s; border-left:6px solid transparent; }
  .call-row:hover { background:rgba(111,255,157,0.06); }
  .call-row.playing { background:rgba(0,255,102,0.10); }
  .call-row .play-icon { color:var(--green-dim); font-size:13px; text-align:center; }
  .call-row.playing .play-icon { color:var(--green-glow); }
  .call-row .ts { color:var(--amber); font-variant-numeric:tabular-nums; font-family: "Consolas",monospace; }
  .call-row .label { color:var(--green); }
  /* Star toggle — ☆ idle, ⭐ active. We stop click propagation in JS so
     hitting the star doesn't also trigger row click → loadCall. */
  .call-row .star-btn,
  .conv-child .star-btn { background:transparent; border:none; color:var(--green-deep); font-size:14px; cursor:pointer; padding:0; line-height:1; text-align:center; transition:color 0.1s; }
  .call-row .star-btn:hover,
  .conv-child .star-btn:hover { color:var(--amber); }
  .call-row .star-btn.starred,
  .conv-child .star-btn.starred { color:#ffd45e; text-shadow:0 0 4px rgba(255,212,94,0.5); }
  /* Starred rows get an amber inset glow on the LEFT, separate from the
     6px category color stripe (which still owns border-left). This keeps
     category readable while making favorites pop. */
  .call-row.starred { box-shadow:inset 4px 0 0 rgba(255,212,94,0.45),
                                 0 0 8px rgba(255,212,94,0.10); }
  .conv-child.starred { box-shadow:inset 4px 0 0 rgba(255,212,94,0.45); }
  .call-row .label .src { color:var(--green-dim); font-size:10px; text-transform:uppercase; letter-spacing:1px; margin-right:6px; }
  .call-row .label .prio { color:var(--amber-dim); font-size:9px; text-transform:uppercase; letter-spacing:1px; margin-left:6px; padding:1px 5px; border:1px solid var(--border); border-radius:2px; }
  .call-row .dur { color:var(--green-dim); font-variant-numeric:tabular-nums; font-size:11px; text-align:right; }
  .call-tx { color:var(--green); margin-top:2px; font-size:11px; padding-left:112px; font-style:italic; }
  .call-tx.empty { color:var(--green-deep); }

  /* Per-TG priority shading — priority 1 = dispatch (always cut through),
     2 = tac, 3 = interop, 4 = service/utility (deprio), 5+ = unknown/normal.
     Greens glow for hi-prio, dim for lo-prio so scanning the list reads
     "who's doing real work right now". */
  .call-row[data-prio="1"] { background:rgba(0,255,102,0.05); box-shadow:inset 3px 0 0 var(--green-glow); }
  .call-row[data-prio="1"]:hover { background:rgba(0,255,102,0.12); }
  .call-row[data-prio="1"] .label { color:var(--green-glow); text-shadow:0 0 4px rgba(0,255,102,0.4); }
  .call-row[data-prio="1"] .label .prio { color:var(--green-glow); border-color:var(--green-glow); }
  .call-row[data-prio="2"] .label .prio { color:var(--green); border-color:var(--green-dim); }
  .call-row[data-prio="3"] .label .prio { color:var(--amber); border-color:var(--amber-dim); }
  .call-row[data-prio="4"] { opacity:0.55; }
  .call-row[data-prio="4"]:hover { opacity:0.85; }
  .call-row[data-prio="4"] .label .prio { color:var(--green-deep); }
  .call-tx[data-prio="4"] { opacity:0.55; }
  /* mute the row's tx preview on small screens */
  @media (max-width: 600px) { .call-tx { padding-left:8px; font-size:10px; } }

  /* ── category color codes — like a real hardware scanner ───────── */
  /* border-left + faint tint + tinted play-icon glyph per agency type */
  .call-row.cat-police  { border-left-color:#ff4a4a; background:rgba(255,74,74,0.05); }
  .call-row.cat-police .play-icon { color:#ff4a4a; }
  .call-row.cat-fire    { border-left-color:#ff8c1a; background:rgba(255,140,26,0.05); }
  .call-row.cat-fire .play-icon { color:#ff8c1a; }
  .call-row.cat-ems     { border-left-color:#1db954; background:rgba(29,185,84,0.05); }
  .call-row.cat-ems .play-icon { color:#1db954; }
  .call-row.cat-utility { border-left-color:#b44aff; background:rgba(180,74,255,0.05); }
  .call-row.cat-utility .play-icon { color:#b44aff; }
  .call-row.cat-interop { border-left-color:#ffaa00; background:rgba(255,170,0,0.05); }
  .call-row.cat-interop .play-icon { color:#ffaa00; }
  .call-row.cat-other   { border-left-color:#3a3a3a; }
  /* keep the "playing" tint on top — but don't lose the category color */
  .call-row.playing.cat-police  { background:rgba(255,74,74,0.18); }
  .call-row.playing.cat-fire    { background:rgba(255,140,26,0.18); }
  .call-row.playing.cat-ems     { background:rgba(29,185,84,0.18); }
  .call-row.playing.cat-utility { background:rgba(180,74,255,0.18); }
  .call-row.playing.cat-interop { background:rgba(255,170,0,0.18); }
  .call-row.playing.cat-other   { background:rgba(0,255,102,0.10); }

  /* category legend — small clickable dots above the call list */
  #cat-legend { display:flex; gap:10px; flex-wrap:wrap; margin:0 0 8px; font-size:10px; letter-spacing:1px; text-transform:uppercase; align-items:center; }
  .cat-dot { display:inline-flex; align-items:center; gap:5px; cursor:pointer; color:var(--green-dim); padding:2px 6px; border:1px solid transparent; user-select:none; }
  .cat-dot:hover { color:var(--green); }
  .cat-dot .dot { width:9px; height:9px; border-radius:50%; box-shadow:inset 0 0 2px #000; }
  .cat-dot.cat-police  .dot { background:#ff4a4a; }
  .cat-dot.cat-fire    .dot { background:#ff8c1a; }
  .cat-dot.cat-ems     .dot { background:#1db954; }
  .cat-dot.cat-utility .dot { background:#b44aff; }
  .cat-dot.cat-interop .dot { background:#ffaa00; }
  /* active filter pill */
  .cat-dot.active { color:var(--green-glow); border-color:var(--green-dim); background:rgba(0,255,102,0.06); }
  #cat-legend .cat-hint { color:var(--green-deep); font-size:10px; margin-left:4px; }

  /* aircraft panel */
  #aircraft-list { font-family: "Consolas",monospace; font-size:12px; }
  .ac-row { display:grid; grid-template-columns: 90px 60px 60px 60px; gap:8px; padding:4px 0; border-bottom:1px dashed var(--border); color:var(--green); font-variant-numeric:tabular-nums; }
  .ac-row .cs { color:var(--green-glow); }
  .ac-empty { color:var(--green-deep); padding:8px 0; font-style:italic; }

  /* hamburger drawer — push header right so button doesn't cover "ScanPi" */
  body > header { padding-left:54px; }
  #ham-btn { position:fixed; top:10px; left:10px; z-index:10; background:var(--bg-panel); border:1px solid var(--border); color:var(--green); font-size:18px; padding:6px 10px; cursor:pointer; line-height:1; }
  #ham-btn:hover { color:var(--green-glow); border-color:var(--green-dim); }
  #tools-drawer { position:fixed; top:0; left:-360px; width:340px; height:100vh; background:var(--bg-panel); border-right:1px solid var(--border); z-index:9; overflow-y:auto; padding:50px 12px 12px; transition:left 0.25s ease; }
  #tools-drawer.open { left:0; box-shadow:4px 0 20px rgba(0,0,0,0.6); }
  #tools-drawer h3 { color:var(--amber); font-size:11px; text-transform:uppercase; letter-spacing:2px; margin:0 0 10px; }
  #tools-drawer .card { margin-bottom:10px; padding:10px; border:1px solid var(--border); background:var(--bg); }
  #tools-drawer .card h4 { font-size:13px; color:var(--green); margin:0 0 4px; }
  #tools-drawer .card .desc { font-size:10px; color:var(--green-dim); margin-bottom:6px; }
  #tools-drawer .card .meta { font-size:10px; color:var(--green-dim); }
  #tools-drawer .card .tag { display:inline-block; font-size:9px; padding:1px 5px; margin-left:4px; border:1px solid var(--border); }
  #tools-drawer .card .tag.running { color:var(--green); border-color:var(--green-dim); }
  #tools-drawer .card .tag.stopped { color:var(--green-deep); }
  #tools-drawer .card .tag.warn { color:var(--amber); border-color:var(--amber); }
  #tools-drawer .card .tag.active { color:var(--green-glow); border-color:var(--green-glow); }
  #tools-drawer .card a.inline { color:var(--green); font-size:11px; text-decoration:none; }
  #tools-drawer .card a.inline:hover { color:var(--green-glow); }
  #tools-drawer .card button { font-size:10px; padding:3px 8px; background:transparent; border:1px solid var(--border); color:var(--green); cursor:pointer; margin-top:6px; }
  /* Customize dashboard section in drawer */
  #customize-list .cust-row { display:grid; grid-template-columns: 22px 1fr 22px 22px; gap:6px; align-items:center; padding:4px 0; border-bottom:1px dashed var(--border); font-size:12px; }
  #customize-list .cust-row.dim { opacity:0.45; }
  #customize-list .cust-row input[type="checkbox"] { accent-color: var(--green); cursor:pointer; }
  #customize-list .cust-row .name { color:var(--green); font-size:11px; }
  #customize-list .cust-row .arrow { background:transparent; border:1px solid var(--border); color:var(--green); cursor:pointer; padding:0; font-size:10px; line-height:18px; text-align:center; }
  #customize-list .cust-row .arrow:hover { color:var(--green-glow); border-color:var(--green-glow); }
  #customize-list .cust-row .arrow:disabled { opacity:0.25; cursor:not-allowed; }
  /* Widget hidden state */
  .widget.widget-hidden { display:none !important; }
</style>

<button id="ham-btn" onclick="toggleDrawer()" title="Tools">☰</button>
<aside id="tools-drawer">
  <h3>Family Mesh — other nodes</h3>
  <div id="peer-links" style="margin-bottom:14px">Loading…</div>
  <h3>Optional tabs</h3>
  <div style="margin-bottom:14px;font-size:11px">
    <label style="color:var(--green);cursor:pointer">
      <input type="checkbox" id="opt-lband-tab" onchange="toggleLbandTab(this.checked)" style="accent-color:var(--green)">
      L-band decode tab
    </label>
    <div style="color:var(--green-dim);font-size:10px;margin:2px 0 0 18px">
      Iridium / Inmarsat AERO / STD-C / GPS decode pipeline status
    </div>
  </div>
  <h3>Customize dashboard</h3>
  <div id="customize-list">Loading…</div>
  <button id="customize-reset" style="font-size:10px;padding:3px 8px;background:transparent;border:1px solid var(--border);color:var(--amber);cursor:pointer;margin-top:8px;letter-spacing:1px">RESET TO DEFAULT</button>
  <h3 style="margin-top:18px">Tools / receivers</h3>
  <div id="tools-grid">Loading…</div>
</aside>

<section id="scanner-wrap">
  <!-- Left column: live readout + recent calls -->
  <div data-widget-column="left">
    <div class="scanner-panel widget" data-widget="now-receiving">
      <h3>Now Receiving</h3>
      <div class="led-display">
        <div class="led-freq idle" id="led-freq">———.————</div>
        <div class="led-sub" id="led-sub">— STANDBY —</div>
        <div class="led-tg silent" id="led-tg">(no traffic)</div>
      </div>
      <div class="status-leds" id="status-leds">
        <span class="led" id="led-pwr"><span class="dot"></span>PWR</span>
        <span class="led" id="led-rx"><span class="dot"></span>RX</span>
        <span class="led" id="led-scan"><span class="dot"></span>SCAN</span>
        <span class="led" id="led-sql"><span class="dot"></span>SQL</span>
        <span class="led" id="led-net"><span class="dot"></span>NET</span>
      </div>
      <div style="font-size:11px;color:var(--green-dim);text-align:right" id="scanner-stats">— / — calls today · — TGs</div>
    </div>

    <div class="scanner-panel widget" style="margin-top:14px;position:relative" id="player-panel" data-widget="now-playing">
      <div id="tune-overlay" style="display:none;position:absolute;inset:0;background:rgba(6,10,7,0.93);z-index:5;align-items:center;justify-content:center;flex-direction:column;cursor:pointer;border:1px solid var(--green-glow)">
        <div style="font-size:48px;color:var(--green-glow);text-shadow:0 0 12px var(--green-glow);margin-bottom:8px">▶</div>
        <div style="color:var(--green-glow);font-size:14px;letter-spacing:3px;text-transform:uppercase">Tap to listen</div>
        <div style="color:var(--green-dim);font-size:11px;margin-top:6px">Browsers block autoplay until you interact</div>
      </div>
      <h3>
        <span id="np-state" class="np-led">▶</span>
        Now Playing
        <span id="np-mode" style="float:right;color:var(--amber-dim);font-weight:normal;font-size:10px;letter-spacing:1px">SMART · ● live</span>
      </h3>
      <div id="playback-mode-bar" style="display:flex;gap:6px;flex-wrap:wrap;margin:4px 0 8px;font-size:11px;align-items:center">
        <button class="filter-chip" data-pmode="latest">LATEST</button>
        <button class="filter-chip active" data-pmode="smart">SMART</button>
        <button class="filter-chip" data-pmode="catchup">CATCH-UP</button>
        <span id="np-queue-depth" style="color:var(--green-dim);font-size:10px;letter-spacing:1px;margin-left:6px">● live</span>
      </div>
      <div id="np-meta" style="font-size:13px;color:var(--green);margin:6px 0">
        <span id="np-tg">(nothing queued — click a call below or wait for live)</span>
        <span id="np-tool" style="color:var(--green-dim);font-size:10px;text-transform:uppercase;letter-spacing:1px;margin-left:8px"></span>
        <span id="np-ts" style="color:var(--amber);float:right;font-variant-numeric:tabular-nums"></span>
      </div>
      <div id="np-tx" style="color:var(--green);font-size:12px;font-style:italic;min-height:18px;margin-bottom:8px">…</div>
      <audio id="player" preload="metadata" style="width:100%;height:40px"></audio>
      <div style="display:flex;gap:8px;margin-top:6px;align-items:center">
        <button class="filter-chip" id="np-skip-btn" title="Skip to next call (also K)">▶▶ SKIP</button>
        <span style="font-size:10px;color:var(--green-dim);letter-spacing:1px;flex:1">
          SPACE = play/pause · J = prev call · K = next call · L = jump to newest · M = mute · S = cycle playback mode
        </span>
      </div>
    </div>

    <div class="scanner-panel widget" style="margin-top:14px" data-widget="recent-calls">
      <h3>Recent calls <span id="feed-count" style="float:right;color:var(--amber);font-weight:normal;letter-spacing:1px"></span></h3>
      <div id="filter-bar" style="display:flex;gap:6px;flex-wrap:wrap;margin:6px 0 10px;font-size:11px">
        <button class="filter-chip active" data-mode="scan">SCAN ALL</button>
        <button class="filter-chip" data-mode="hold-tg" id="chip-hold-tg" disabled>HOLD TG</button>
        <button class="filter-chip" data-mode="hold-town" id="chip-hold-town" disabled>HOLD TOWN</button>
        <span style="color:var(--green-dim);font-size:10px;align-self:center;margin-left:6px" id="filter-hint">(click a call to enable HOLD)</span>
      </div>
      <div id="cat-legend">
        <span class="cat-dot cat-police"  data-cat="police"><span class="dot"></span>Police</span>
        <span class="cat-dot cat-fire"    data-cat="fire"><span class="dot"></span>Fire</span>
        <span class="cat-dot cat-ems"     data-cat="ems"><span class="dot"></span>EMS</span>
        <span class="cat-dot cat-utility" data-cat="utility"><span class="dot"></span>Utility</span>
        <span class="cat-dot cat-interop" data-cat="interop"><span class="dot"></span>Interop</span>
        <span class="cat-hint" id="cat-hint">(click a dot to filter)</span>
      </div>
      <div id="recent-log"><div class="ac-empty">Loading…</div></div>
    </div>
  </div>

  <!-- Right column: skies + bursts + simple system info -->
  <div data-widget-column="right">
    <div class="scanner-panel widget" data-widget="skies">
      <h3>Skies <span style="float:right;color:var(--green-dim);font-weight:normal" id="ac-count">— aircraft</span></h3>
      <div id="aircraft-list"><div class="ac-empty">Loading…</div></div>
    </div>

    <div class="scanner-panel widget" style="margin-top:14px" id="bursts-panel" data-widget="bursts">
      <h3>Bursts (last hour)
        <span style="float:right;color:var(--amber-dim);font-weight:normal;font-size:10px;letter-spacing:1px" id="bursts-meta">—</span>
      </h3>
      <div id="bursts-list" style="font-size:11px;color:var(--green-dim);line-height:1.5">Loading…</div>
    </div>

    <div class="scanner-panel widget" style="margin-top:14px" data-widget="system">
      <h3>System</h3>
      <div style="font-size:11px;color:var(--green-dim);line-height:1.7" id="sys-info">Loading…</div>
    </div>

    <div class="scanner-panel widget widget-hidden" style="margin-top:14px" data-widget="mesh-overview" id="mesh-panel">
      <h3>Family Mesh
        <span style="float:right;color:var(--amber-dim);font-weight:normal;font-size:10px;letter-spacing:1px" id="mesh-meta">—</span>
      </h3>
      <div id="mesh-peers" style="display:grid;grid-template-columns:1fr;gap:6px;margin-bottom:8px"></div>
      <div style="font-size:10px;color:var(--amber-dim);letter-spacing:1px;text-transform:uppercase;margin:6px 0 3px">Cross-site activity</div>
      <div id="mesh-cross" style="font-size:11px;color:var(--green-dim);line-height:1.5">—</div>
      <div style="font-size:10px;color:var(--amber-dim);letter-spacing:1px;text-transform:uppercase;margin:8px 0 3px">Future pillars</div>
      <div style="font-size:10px;color:var(--green-dim);opacity:0.55;line-height:1.7">
        <span title="LoRa mesh — when hardware added">○ Meshtastic</span> ·
        <span title="Packet radio 144.39">○ APRS</span> ·
        <span title="NOAA emergency alerts">○ NOAA SAME</span> ·
        <span title="Multi-node direction finding">○ TDoA geolocate</span>
      </div>
    </div>
  </div>
</section>

<script>
const fmtAgo = ts => {
  if(!ts) return "never";
  const a = Date.now()/1000 - ts;
  if(a < 60) return Math.floor(a)+"s ago";
  if(a < 3600) return Math.floor(a/60)+"m ago";
  return Math.floor(a/3600)+"h ago";
};
const fmtFreq = mhz => {
  if(mhz == null || mhz === "?" || mhz === "") return "———.————";
  const n = parseFloat(mhz);
  return isNaN(n) ? "———.————" : n.toFixed(5);
};

// ── Drawer toggle ──
function toggleDrawer(){ document.getElementById("tools-drawer").classList.toggle("open"); }
document.addEventListener("click", e => {
  const drawer = document.getElementById("tools-drawer");
  const btn = document.getElementById("ham-btn");
  if(drawer.classList.contains("open") && !drawer.contains(e.target) && e.target !== btn){
    drawer.classList.remove("open");
  }
});

// ── Live ticker — surfaces every new transcript / alert prominently ───
let _lastTickerKey = null;
async function renderTicker(){
  const el = document.getElementById("ticker-content");
  if (!el) return;
  try {
    const tools = await fetch("/api/tools").then(r=>r.json());
    let bestPreview = null, bestSeverity = "low";
    for (const t of tools.tools || []) {
      const s = t.summary || {};
      if (s.preview && s.last_activity_ts) {
        if (!bestPreview || s.last_activity_ts > bestPreview.ts) {
          bestPreview = {
            ts: s.last_activity_ts,
            text: s.preview,
            tg: s.preview_tg || s.top_tg_name || t.name,
            tool: t.id,
          };
        }
      }
    }
    if (!bestPreview) return;
    const key = `${bestPreview.tool}:${bestPreview.ts}:${bestPreview.text}`;
    if (key === _lastTickerKey) return;
    _lastTickerKey = key;
    const ago = Math.max(0, Math.floor((Date.now()/1000 - bestPreview.ts)));
    el.innerHTML =
      `<span style="color:var(--amber);font-size:9px;margin-right:6px">[${ago}s ago]</span>`
      + `<strong style="color:var(--green-glow)">${bestPreview.tg}</strong>`
      + ` <span style="color:var(--green)">— "${bestPreview.text}"</span>`;
    // Flash: brief background color change
    el.style.background = "rgba(0,255,102,0.18)";
    setTimeout(() => { el.style.background = ""; }, 800);
  } catch (e) {}
}
setInterval(renderTicker, 4000);
renderTicker();

// Optional L-band tab toggle (persists via localStorage, nav re-renders next page load)
function toggleLbandTab(on) {
  localStorage.setItem("scanpi.show_lband_tab", on ? "1" : "0");
  // reload nav immediately
  loadNav();
}
// Init the checkbox state on load
window.addEventListener("DOMContentLoaded", () => {
  const cb = document.getElementById("opt-lband-tab");
  if (cb) cb.checked = localStorage.getItem("scanpi.show_lband_tab") === "1";
});

// ── Peer-links panel — direct dashboard links to every other scanpi node
async function renderPeerLinks(){
  const target = document.getElementById("peer-links");
  if (!target) return;
  let peers = [], selfHost = "?";
  try {
    const [p, h] = await Promise.all([
      fetch("/api/peers").then(r=>r.json()),
      fetch("/api/health").then(r=>r.json()),
    ]);
    peers = p.peers || [];
    selfHost = h.host || "?";
  } catch (e) {
    target.innerHTML = '<div style="color:var(--amber);font-size:11px">peers api unreachable</div>';
    return;
  }
  if (peers.length === 0) {
    target.innerHTML = '<div style="color:var(--green-dim);font-size:11px">no peers discovered yet</div>';
    return;
  }
  const now = Date.now() / 1000;
  target.innerHTML = peers.map(p => {
    const age = now - (p.last_seen || 0);
    const online = age < 60;
    const dot = online ? '<span style="color:var(--green)">●</span>' : '<span style="color:var(--amber)">○</span>';
    const url = p.dashboard_url || ('http://' + (p.ip || '?') + ':' + (p.port || 8080) + '/');
    const status = online ? 'online' : ('last seen ' + Math.floor(age) + 's ago');
    return '<a href="' + url + '" target="_blank" style="display:block;padding:8px 10px;margin-bottom:6px;border:1px solid var(--border);background:var(--bg);text-decoration:none;color:var(--green);font-size:12px">'
         + dot + ' <strong>' + (p.host || '?') + '</strong>'
         + '<div style="color:var(--green-dim);font-size:10px;margin-top:2px">' + status + ' &middot; ' + (p.ip || '?') + ':' + (p.port || 8080) + '</div>'
         + '</a>';
  }).join('');
}

// ── Tools drawer (the old tools grid, now in the sidebar) ──
async function renderTools(){
  renderPeerLinks();   // also refresh peer links each tick
  const [sdr, tools] = await Promise.all([
    fetch("/api/coordinator/status").then(r=>r.json()),
    fetch("/api/tools").then(r=>r.json()),
  ]);
  const grid = document.getElementById("tools-grid");
  grid.innerHTML = "";
  for(const t of tools.tools){
    const card = document.createElement("div");
    card.className = "card";
    const isActive = sdr.active === t.id;
    const running = t.status && t.status.running;
    const healthy = t.status && t.status.healthy !== false;
    const tagClass = !healthy ? "warn" : (running ? "running" : "stopped");
    const tagText = !healthy ? "warn" : (running ? "on" : "off");
    const activeTag = isActive ? '<span class="tag active">SDR</span>' : '';
    let controls = '';
    if(t.needs_sdr){
      if(isActive){
        controls = '<button onclick="deactivate()">Release SDR</button>';
      } else {
        controls = '<button onclick="activate(\\''+t.id+'\\')">Activate</button>';
      }
    }
    const statusMsg = t.status && t.status.message ? t.status.message : '';
    card.innerHTML =
      '<h4>'+t.name+' <span class="tag '+tagClass+'">'+tagText+'</span>'+activeTag+'</h4>'+
      '<div class="desc">'+t.description+'</div>'+
      '<div class="meta">'+statusMsg+'</div>'+
      '<div style="margin-top:6px"><a class="inline" href="/tools/'+t.id+'/">Open →</a> '+controls+'</div>';
    grid.appendChild(card);
  }
}
async function activate(id){
  await fetch("/api/coordinator/activate", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({tool_id:id})});
  renderTools(); renderScanner();
}
async function deactivate(){
  await fetch("/api/coordinator/deactivate", {method:"POST"});
  renderTools(); renderScanner();
}

// ── Scanner readout (Now Receiving panel + status LEDs) ──
async function renderScanner(){
  try {
    const [tools, op25Live, health] = await Promise.all([
      fetch("/api/tools").then(r=>r.json()),
      fetch("/tools/op25/api/live").then(r=>r.ok?r.json():null).catch(()=>null),
      fetch("/api/health").then(r=>r.json()).catch(()=>null),
    ]);
    const op25 = tools.tools.find(t => t.id==="op25");
    const sum = (op25 && op25.summary) || {};
    const st = (op25 && op25.status) || {};
    const cc = op25Live ? op25Live.cc_freq_mhz : null;
    const active = op25Live && op25Live.active_calls && op25Live.active_calls.length > 0;
    document.getElementById("led-freq").textContent = fmtFreq(cc);
    document.getElementById("led-freq").classList.toggle("idle", !cc);
    document.getElementById("led-sub").textContent = cc
      ? (active ? "● ACTIVE CALL" : "TRUNK SCAN · CSWN")
      : "— STANDBY —";
    const tgEl = document.getElementById("led-tg");
    if(active && op25Live.active_calls[0]){
      const c = op25Live.active_calls[0];
      tgEl.textContent = "▶ " + (c.tg_name || ("TG "+c.tgid));
      tgEl.classList.remove("silent");
    } else if(sum.preview_tg && sum.preview_ts && (Date.now()/1000 - sum.preview_ts) < 120){
      tgEl.textContent = "last: " + sum.preview_tg;
      tgEl.classList.remove("silent");
    } else {
      tgEl.textContent = "(no traffic)";
      tgEl.classList.add("silent");
    }
    // status LEDs
    const setLed = (id, on, warn) => {
      const el = document.getElementById(id);
      el.classList.remove("on","warn","bad");
      if(warn === "bad") el.classList.add("bad");
      else if(warn) el.classList.add("warn");
      else if(on) el.classList.add("on");
    };
    const running = st.running;
    const healthy = st.healthy !== false;
    setLed("led-pwr", true);
    setLed("led-rx", running, !healthy ? "warn" : false);
    setLed("led-scan", running);
    setLed("led-sql", active);
    setLed("led-net", true);
    document.getElementById("scanner-stats").textContent =
      (sum.total_calls_24h || 0)+" calls · "+(sum.active_tgs_24h || 0)+" TGs · last: "+fmtAgo(sum.last_activity_ts);
    // system info panel
    const sdr = await fetch("/api/coordinator/status").then(r=>r.json()).catch(()=>({active:null}));
    document.getElementById("sys-info").innerHTML =
      '<div>active SDR: <span style="color:var(--green)">'+(sdr.active || "(none)")+'</span></div>'+
      '<div>tools loaded: '+(health ? health.tools.length : "?")+'</div>'+
      '<div>uptime: <span id="up">…</span></div>'+
      '<div style="margin-top:8px"><a href="/settings" style="color:var(--amber-dim);font-size:10px">settings →</a></div>';
  } catch(e) {
    document.getElementById("led-sub").textContent = "ERR: "+e;
  }
}

// ── Persistent now-playing player + clickable recent calls log ──
// One <audio> element lives at #player and is NEVER torn down by list refresh.
// Each row is a clickable button that loads its call into the player.
//
// Playback modes (Broadcastify-style three-way):
//   - latest : any new call interrupts whatever's playing (always near-live).
//   - smart  : queue new calls while one is playing; advance through queue
//              when current ends; idle ("● live") once caught up.
//   - catchup: like smart, but never skip — every call after the catch-up
//              anchor gets played in order even if hours behind.
// Press S to cycle modes. SPACE/J/K/L/M = play-pause / prev / next / jump-latest / mute.

let _items = [];             // current ordered list of calls (priority + ts)
let _newestChronoItem = null; // most recent by start_ts — used to detect new arrivals (priority sort would mask them)
let _currentId = null;       // id of the call loaded in the player
let _currentToolId = null;
let _currentLabel = null;    // label of the currently-playing call (for HOLD modes)
const _PLAYBACK_MODES = ["latest", "smart", "catchup"];
let _playbackMode = "smart"; // "latest" | "smart" | "catchup"
// _catchupAnchorTs: in catch-up mode, the timestamp we promised to play
// forward from. Set when catch-up mode is activated (or when a call ends in
// catch-up mode, it becomes that call's ts so we don't replay it). Compared
// using strict > so we never replay the anchored call itself.
let _catchupAnchorTs = null;
// _seenCallKeys: in catch-up mode, set of "tool:id" we've already played
// from the anchor forward (defensive against timestamp ties).
const _seenCallKeys = new Set();
let _userScrolled = false;   // suppress auto-scroll while user is browsing
let _filterMode = "scan";    // scan | hold-tg | hold-town
let _filterAnchor = null;    // label being held (TG name or town prefix)
let _userHasGestured = false; // set true once user has clicked play / a row — unlocks autoplay
let _catFilters = new Set(); // optional set of category names to AND with focus filter
let _expandedConvs = new Set(); // group keys (tool+tg+first_id) currently expanded
const _CONV_WINDOW_S = 30;   // conversation-grouping window — matches _call_grouping.py default

// ── Engagement instrumentation (docs/architecture-vision.md §3 #2) ──
// Emit play / skip / star events so the NUC's relevance ranker has signal.
// Star state ALSO lives in localStorage for graceful degradation when the
// server endpoint is unreachable — the row glow still works offline.
//
// "played" is only emitted after the listener actually heard ≥1s of audio
// (player.currentTime > 1 in a 'timeupdate' tick). A click → skip in <1s
// emits "skipped" instead. This is the cleanest signal for the ranker:
// "did the user listen, or did they bail?"
const _STAR_LS_KEY = "scanpi.engagement.stars.v1";
const _PLAYED_THRESHOLD_S = 1.0;
// "playedEmittedFor" — set of "tool:id" we've already counted as a play
// in this page-load. Stops duplicate emits on pause/resume.
const _playedEmittedFor = new Set();
// Tracks the most-recent loadCall — used to emit "skipped" when the user
// loads another call (or hits skip/J/K) before crossing the play threshold.
let _activePlayEvent = null;  // { tool, callId, tgName, startedAt }

function _loadStarSet() {
  try {
    const raw = localStorage.getItem(_STAR_LS_KEY);
    if (!raw) return new Set();
    const arr = JSON.parse(raw);
    return new Set(Array.isArray(arr) ? arr : []);
  } catch (_) { return new Set(); }
}
function _saveStarSet(s) {
  try { localStorage.setItem(_STAR_LS_KEY, JSON.stringify(Array.from(s))); }
  catch (_) { /* localStorage may be disabled — degrade silently */ }
}
let _starredKeys = _loadStarSet();
function _isStarred(it) { return _starredKeys.has(_itemKey(it)); }

// Best-effort fire-and-forget. We DO NOT await this — engagement is
// telemetry, not part of the playback critical path. Errors are silently
// swallowed (network down, server restarting, etc.).
function _engagementSend(payload) {
  try {
    fetch("/v1/engagement", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      keepalive: true,  // survive page unload mid-emit
    }).catch(()=>{});
  } catch (_) { /* unreachable browsers: just drop */ }
}

// Mark the previous active call as "skipped" if it never crossed the play
// threshold. Called whenever the user navigates away — loadCall, J/K, skip
// button, ended event in some modes. Idempotent via _activePlayEvent reset.
function _maybeEmitSkipForActive() {
  if (!_activePlayEvent) return;
  const ev = _activePlayEvent;
  _activePlayEvent = null;
  const key = ev.tool + ":" + ev.callId;
  if (_playedEmittedFor.has(key)) return;  // already counted as a play
  _engagementSend({
    tool: ev.tool, call_id: ev.callId, event: "skipped",
    tg_name: ev.tgName || null,
  });
}

// Toggle star state and emit starred/unstarred. Persists in localStorage
// IMMEDIATELY so the UI reflects truth even if the server emit fails.
function _toggleStar(it) {
  if (!it) return;
  const key = _itemKey(it);
  const wasStarred = _starredKeys.has(key);
  if (wasStarred) _starredKeys.delete(key);
  else _starredKeys.add(key);
  _saveStarSet(_starredKeys);
  _engagementSend({
    tool: it.tool, call_id: it.id,
    event: wasStarred ? "unstarred" : "starred",
    tg_name: it.label || null,
  });
  // Re-render star glyph + amber glow on this row (and any child / parent
  // mirror) without re-fetching the whole feed.
  _refreshStarVisuals(key);
}
function _refreshStarVisuals(key) {
  const isStarred = _starredKeys.has(key);
  document.querySelectorAll(`[data-key="${CSS.escape(key)}"]`).forEach(el => {
    el.classList.toggle("starred", isStarred);
    const btn = el.querySelector(".star-btn");
    if (btn) {
      btn.textContent = isStarred ? "★" : "☆";
      btn.classList.toggle("starred", isStarred);
      btn.title = isStarred ? "Unstar" : "Star";
    }
  });
}

// Rough "town" inference: first word of the TG name, lowercase.
// "Groton Town PD" -> "groton", "Norwich Fire" -> "norwich", "CSP Troop D Dispatch" -> "csp".
// Good enough for the common case; users can manually pick a different TG to re-anchor.
function _townOf(label) {
  if (!label) return null;
  const m = String(label).trim().match(/^([A-Za-z]+)/);
  return m ? m[1].toLowerCase() : null;
}

// Agency-type classifier — see research item #13. Maps a TG name to one of:
//   "police" | "fire" | "ems" | "utility" | "interop" | "other"
// Order matters: fire is checked before "engine" can be misread elsewhere, EMS
// before utility because "ambulance" is unambiguous, interop is the catch-all
// for TAC / patches before "other".
function classifyCall(label) {
  if (!label) return "other";
  const s = String(label);
  if (/\bPD\b|police|trooper|sheriff|csp|state pol/i.test(s)) return "police";
  if (/\bfd\b|fire(?!work)|engine|truck|ladder|battalion/i.test(s)) return "fire";
  if (/\bems\b|medic|ambulance|amb\b|hospital|cmed/i.test(s)) return "ems";
  if (/\bdpw\b|utilities|highway|transit|bus|ConnDOT|public works/i.test(s)) return "utility";
  if (/\biop\b|interop|tac|patch|hotline|coord|comm/i.test(s)) return "interop";
  return "other";
}

function _passesFocusFilter(it) {
  if (_filterMode === "scan" || !_filterAnchor) return true;
  if (_filterMode === "hold-tg") return (it.label === _filterAnchor);
  if (_filterMode === "hold-town") return (_townOf(it.label) === _filterAnchor);
  return true;
}
function _passesCatFilter(it) {
  // Empty set ⇒ no category filter active ⇒ everything passes.
  if (_catFilters.size === 0) return true;
  return _catFilters.has(classifyCall(it.label));
}
function _passesFilter(it) {
  return _passesFocusFilter(it) && _passesCatFilter(it);
}

// ── Conversation grouping (research item #6) ─────────────────────────────
// Mirror of scanpi._call_grouping.group_calls — collapse consecutive calls
// on the same (tool, tg_name) within _CONV_WINDOW_S into one "conversation".
// The Python helper at src/scanpi/_call_grouping.py is the contract; if you
// change one, update the other.
function groupCalls(items, windowS) {
  if (!items || items.length === 0) return [];
  const w = (windowS == null) ? _CONV_WINDOW_S : windowS;
  const out = [];
  let cur = [items[0]];
  for (let i = 1; i < items.length; i++) {
    const prev = items[i-1];
    const it = items[i];
    const sameTool = it.tool === prev.tool;
    const sameTg = it.label === prev.label;
    const gap = Math.abs((it.ts || 0) - (prev.ts || 0));
    if (sameTool && sameTg && gap <= w) {
      cur.push(it);
    } else {
      out.push(_finalizeGroup(cur));
      cur = [it];
    }
  }
  out.push(_finalizeGroup(cur));
  return out;
}
function _finalizeGroup(calls) {
  const first = calls[0];
  const last = calls[calls.length - 1];
  let totalDur = 0;
  let sawAny = false;
  for (const c of calls) {
    if (c.duration != null && !isNaN(c.duration)) {
      totalDur += Number(c.duration);
      sawAny = true;
    }
  }
  const parts = calls.map(c => (c.transcript || "").trim()).filter(s => s.length > 0);
  return {
    kind: calls.length > 1 ? "conversation" : "single",
    count: calls.length,
    tool: first.tool,
    label: first.label,
    ts: first.ts,
    end_ts: last.ts,
    duration: sawAny ? totalDur : null,
    transcript: parts.join(" … "),
    calls: calls,
    // stable group key — used for "playing" highlight + expand/collapse state
    key: first.tool + ":" + first.id,
  };
}

function _toggleCatFilter(cat) {
  if (_catFilters.has(cat)) _catFilters.delete(cat);
  else _catFilters.add(cat);
  document.querySelectorAll("#cat-legend .cat-dot").forEach(d => {
    d.classList.toggle("active", _catFilters.has(d.dataset.cat));
  });
  const hint = document.getElementById("cat-hint");
  if (hint) {
    hint.textContent = _catFilters.size === 0
      ? "(click a dot to filter)"
      : "filtering: " + Array.from(_catFilters).join(", ");
  }
  renderRecent();
}
function _setFilterMode(mode) {
  // mode: "scan" | "hold-tg" | "hold-town"
  _filterMode = mode;
  if (mode === "scan") _filterAnchor = null;
  else if (mode === "hold-tg") _filterAnchor = _currentLabel;
  else if (mode === "hold-town") _filterAnchor = _townOf(_currentLabel);
  // update chip visuals (scope to filter chips only — playback chips also
  // use .filter-chip styling but have data-pmode instead of data-mode)
  document.querySelectorAll(".filter-chip[data-mode]").forEach(c => {
    c.classList.toggle("active", c.dataset.mode === mode);
  });
  const hint = document.getElementById("filter-hint");
  if (mode === "scan") hint.textContent = "(all talkgroups · click a call to enable HOLD)";
  else if (mode === "hold-tg") hint.textContent = `holding TG: ${_filterAnchor || "(none)"}`;
  else if (mode === "hold-town") hint.textContent = `holding town: ${_filterAnchor || "(none)"}`;
  renderRecent(); // re-render to show filter highlights
}

function _itemKey(it) { return it.tool + ":" + it.id; }
function _findItemByKey(key) {
  for (const it of _items) if (_itemKey(it) === key) return it;
  return null;
}
function _itemIndexByCurrent() {
  if (_currentId == null) return -1;
  return _items.findIndex(it => it.id === _currentId && it.tool === _currentToolId);
}

// ── Playback-mode plumbing ──
// Queue depth = clip-bearing, filter-passing items strictly newer than the
// current playhead (in catch-up mode: strictly newer than the catch-up
// anchor). Used both for the badge and for "what should I play next?".
function _currentPlayheadTs() {
  if (_playbackMode === "catchup" && _catchupAnchorTs != null) {
    return _catchupAnchorTs;
  }
  const i = _itemIndexByCurrent();
  if (i >= 0) return _items[i].ts;
  // No current call: in latest/smart, "behind" means everything new is
  // queued; treat playhead as -Infinity so all items count as queued.
  return -Infinity;
}
function _queuedItems() {
  const playheadTs = _currentPlayheadTs();
  const playheadKey = (_currentId != null) ? (_currentToolId + ":" + _currentId) : null;
  return _items.filter(it => {
    if (!it.has_clip) return false;
    if (!_passesFilter(it)) return false;
    if (it.ts <= playheadTs) return false;
    if (playheadKey && _itemKey(it) === playheadKey) return false;
    return true;
  });
}
function _oldestQueued() {
  const q = _queuedItems();
  // _items is newest-first; oldest queued = last element of queue slice
  return q.length ? q[q.length - 1] : null;
}
function _newestQueued() {
  const q = _queuedItems();
  return q.length ? q[0] : null;
}
function _updateModeBadges() {
  // chip active state
  document.querySelectorAll("#playback-mode-bar .filter-chip").forEach(c => {
    c.classList.toggle("active", c.dataset.pmode === _playbackMode);
  });
  // top-right mode label + queue-depth badge
  const depth = (_playbackMode === "latest") ? 0 : _queuedItems().length;
  const modeLabel = _playbackMode === "latest" ? "LATEST · interrupt-on-new"
                  : _playbackMode === "smart"  ? "SMART · auto-advance"
                  : "CATCH-UP · strict order";
  const subBadge = (_playbackMode === "latest") ? "● live"
                 : (depth === 0 ? "● live" : ("+" + depth + " queued"));
  const np = document.getElementById("np-mode");
  if (np) np.textContent = modeLabel + " · " + subBadge;
  const qd = document.getElementById("np-queue-depth");
  if (qd) {
    qd.textContent = subBadge;
    qd.style.color = (depth > 0 && _playbackMode !== "latest") ? "var(--amber)" : "var(--green-dim)";
  }
}
function _setPlaybackMode(mode) {
  if (!_PLAYBACK_MODES.includes(mode)) return;
  _playbackMode = mode;
  if (mode === "catchup") {
    // Anchor at current playhead so we don't replay the call already
    // playing, but we DO play every subsequent call in order.
    const i = _itemIndexByCurrent();
    _catchupAnchorTs = (i >= 0) ? _items[i].ts : -Infinity;
    _seenCallKeys.clear();
    if (i >= 0) _seenCallKeys.add(_itemKey(_items[i]));
  } else {
    _catchupAnchorTs = null;
    _seenCallKeys.clear();
  }
  _updateModeBadges();
}
function _cyclePlaybackMode() {
  const i = _PLAYBACK_MODES.indexOf(_playbackMode);
  _setPlaybackMode(_PLAYBACK_MODES[(i + 1) % _PLAYBACK_MODES.length]);
}

function loadCall(it, autoplay = true) {
  if (!it || !it.has_clip) return;
  const player = document.getElementById("player");
  // If we're switching away from a different call that we never crossed
  // the "played" threshold on, emit a "skipped" for it BEFORE we forget.
  // Same-clip reload (e.g. user clicks the row again) shouldn't count as
  // a skip — the key check below handles that.
  if (_activePlayEvent &&
      (_activePlayEvent.tool !== it.tool || _activePlayEvent.callId !== it.id)) {
    _maybeEmitSkipForActive();
  }
  // No cache-buster — clip URLs are content-addressable (call id won't change
  // what the server returns). Cache-buster breaks browser audio progressive
  // playback in some cases.
  // Multi-site picking: if this call has a cross-node canonical record with
  // a best_audio_url, play THAT (peer-reachable URL chosen by max SNR) so
  // the strongest receive plays instead of always the local capture.
  let url = `/tools/${it.tool}/api/clip/${it.id}`;
  const canon = (it.tool === "op25") ? _canonicalByLocal.get(String(it.id)) : null;
  if (canon && canon.canonical_call && canon.canonical_call.best_audio_url) {
    url = canon.canonical_call.best_audio_url;
  }
  // only swap src if it's a different clip — avoids re-fetching the same audio
  if (player.dataset.key !== _itemKey(it)) {
    player.src = url;
    player.dataset.key = _itemKey(it);
    player.load();
  }
  _currentId = it.id;
  _currentToolId = it.tool;
  _currentLabel = it.label;
  // Stage the new "active play" — turned into "played" by timeupdate once
  // we cross _PLAYED_THRESHOLD_S, or "skipped" if loadCall fires again first.
  _activePlayEvent = {
    tool: it.tool, callId: it.id, tgName: it.label,
    startedAt: Date.now() / 1000,
  };
  // catch-up: remember we've played this one so it won't re-queue
  if (_playbackMode === "catchup") {
    _seenCallKeys.add(_itemKey(it));
    // Advance the anchor monotonically — we never want to go backwards in
    // catch-up mode (a manual J would otherwise stash the anchor too early).
    if (_catchupAnchorTs == null || it.ts > _catchupAnchorTs) {
      _catchupAnchorTs = it.ts;
    }
  }
  // enable hold chips now that we have something to anchor to
  document.getElementById("chip-hold-tg").disabled = false;
  document.getElementById("chip-hold-town").disabled = false;
  // if a HOLD mode is active, keep the anchor in sync if the user clicked a different call to re-anchor
  if (_filterMode === "hold-tg") _filterAnchor = it.label;
  else if (_filterMode === "hold-town") _filterAnchor = _townOf(it.label);
  document.getElementById("np-tg").textContent = it.label || ("TG " + it.id);
  document.getElementById("np-tool").textContent = it.tool;
  document.getElementById("np-ts").textContent = new Date(it.ts*1000).toLocaleTimeString([], {hour12:false});
  const txEl = document.getElementById("np-tx");
  txEl.textContent = it.transcript ? '"' + it.transcript + '"' : "(no transcript)";
  txEl.style.fontStyle = it.transcript ? "italic" : "normal";
  txEl.style.color = it.transcript ? "var(--green)" : "var(--green-deep)";
  document.getElementById("player-panel").classList.remove("disabled");
  _updateRowHighlights();
  _updateModeBadges();
  // Only actually call .play() if the user has interacted with the page at
  // least once. Browsers block autoplay before any gesture, and swallowing
  // the rejected Promise silently gives the "nothing happens" experience.
  if (autoplay && _userHasGestured) {
    player.play().catch(err => {
      console.warn("audio play() blocked:", err);
      _showTuneInOverlay();
    });
  } else if (autoplay && !_userHasGestured) {
    // Surface the overlay so the user knows what to do.
    _showTuneInOverlay();
  }
}

function _markUserGestured() {
  if (_userHasGestured) return;
  _userHasGestured = true;
  const ov = document.getElementById("tune-overlay");
  if (ov) ov.style.display = "none";
}

function _showTuneInOverlay() {
  if (_userHasGestured) return;
  const ov = document.getElementById("tune-overlay");
  if (ov) ov.style.display = "flex";
}

function _updateRowHighlights() {
  // Parent rows: highlight if ANY call in the conversation is the current one.
  // This keeps the "playing" indicator visible even when the user has loaded
  // a non-first member of a collapsed conversation via the expand UI.
  document.querySelectorAll("#recent-log .call-row").forEach(r => {
    let isCur = (_currentId != null && r.dataset.id == String(_currentId) && r.dataset.tool === _currentToolId);
    if (!isCur && _currentId != null) {
      // Walk the expanded children container (if any) to look for a match.
      const k = r.dataset.convKey;
      if (k) {
        const children = document.querySelector(`#recent-log [data-conv-children="${CSS.escape(k)}"]`);
        if (children) {
          isCur = !!children.querySelector(`.conv-child[data-id="${String(_currentId)}"][data-tool="${_currentToolId}"]`);
        }
      }
    }
    r.classList.toggle("playing", isCur);
  });
  // Child rows: only the exact match gets the highlight.
  document.querySelectorAll("#recent-log .conv-child").forEach(r => {
    const isCur = (_currentId != null && r.dataset.id == String(_currentId) && r.dataset.tool === _currentToolId);
    r.classList.toggle("playing", isCur);
  });
}

function _playerStateLed(state) {
  const el = document.getElementById("np-state");
  el.classList.remove("playing","paused");
  if (state === "playing") { el.textContent = "▶"; el.classList.add("playing"); }
  else if (state === "paused") { el.textContent = "⏸"; el.classList.add("paused"); }
  else { el.textContent = "■"; }
}

function _nextItemAfterCurrent() {
  // "newer than current" is index-1 because list is newest-first
  const i = _itemIndexByCurrent();
  if (i <= 0) return null;
  for (let k = i - 1; k >= 0; k--) if (_items[k].has_clip && _passesFilter(_items[k])) return _items[k];
  return null;
}
function _prevItemBeforeCurrent() {
  const i = _itemIndexByCurrent();
  const start = (i < 0) ? 0 : (i + 1);
  for (let k = start; k < _items.length; k++) if (_items[k].has_clip && _passesFilter(_items[k])) return _items[k];
  return null;
}

// Smart-mode auto-advance: jump to the FIRST call of the next conversation,
// not the next call within the conversation we just finished. Implemented
// by re-grouping _items and walking groups newer than the current one.
function _nextConversationAfterCurrent() {
  if (!_items.length || _currentId == null) return null;
  const groups = groupCalls(_items, _CONV_WINDOW_S);
  // Find which group the current call belongs to.
  let curGroupIdx = -1;
  for (let g = 0; g < groups.length; g++) {
    for (const c of groups[g].calls) {
      if (c.id === _currentId && c.tool === _currentToolId) { curGroupIdx = g; break; }
    }
    if (curGroupIdx !== -1) break;
  }
  if (curGroupIdx === -1) return null;
  // Newer = lower index because list is newest-first.
  for (let g = curGroupIdx - 1; g >= 0; g--) {
    const grp = groups[g];
    // pick the first call in the group that has a clip + passes filter
    for (const c of grp.calls) {
      if (c.has_clip && _passesFilter(c)) return c;
    }
  }
  return null;
}

// keyboard shortcuts
document.addEventListener("keydown", e => {
  if (e.target && (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA")) return;
  const p = document.getElementById("player");
  if (e.code === "Space") { e.preventDefault(); if (p.paused) p.play(); else p.pause(); }
  else if (e.key === "j" || e.key === "J") { const n = _prevItemBeforeCurrent(); if (n) loadCall(n); }
  else if (e.key === "k" || e.key === "K") { const n = _nextItemAfterCurrent(); if (n) loadCall(n); }
  else if (e.key === "l" || e.key === "L") { if (_items.length && _items[0].has_clip) loadCall(_items[0]); }
  else if (e.key === "m" || e.key === "M") { p.muted = !p.muted; }
  else if (e.key === "s" || e.key === "S") {
    _cyclePlaybackMode();
  }
});

// player event handlers
window.addEventListener("DOMContentLoaded", () => {
  const p = document.getElementById("player");
  if (!p) return;
  p.addEventListener("play", () => { _markUserGestured(); _playerStateLed("playing"); });
  p.addEventListener("pause", () => _playerStateLed("paused"));
  // ENGAGEMENT: emit "played" once player.currentTime crosses 1s of actual
  // playback (the spec's "after 1s of actual playback" criterion). This is
  // stricter than "1s of wall-clock" — a paused player doesn't accumulate.
  // We also re-arm only when loadCall() refreshes _activePlayEvent.
  p.addEventListener("timeupdate", () => {
    if (!_activePlayEvent) return;
    if (p.currentTime < _PLAYED_THRESHOLD_S) return;
    const ev = _activePlayEvent;
    const key = ev.tool + ":" + ev.callId;
    if (_playedEmittedFor.has(key)) return;  // already counted
    _playedEmittedFor.add(key);
    _engagementSend({
      tool: ev.tool, call_id: ev.callId, event: "played",
      tg_name: ev.tgName || null,
      // duration_s here is "elapsed playback so far" — not clip length.
      // The listener may pause / skip mid-call; the emit at threshold is
      // a single best-effort sample. We accept the noise as an MVP tradeoff
      // (a more accurate measurement would emit again on pause / ended /
      // unload, deduping server-side).
      duration_s: Number(p.currentTime.toFixed(2)),
    });
    // Played counts — clear active so a subsequent loadCall doesn't ALSO
    // emit a skip for the same row.
    _activePlayEvent = null;
  });
  p.addEventListener("ended", () => {
    _playerStateLed("idle");
    // Latest mode: don't auto-advance from here — new calls interrupt via
    // renderRecent(), and once caught up we sit idle on the last call.
    if (_playbackMode === "latest") {
      _updateModeBadges();
      return;
    }
    // Smart / Catch-up: advance to the OLDEST queued call (filter-passing,
    // strictly newer than playhead/anchor). Falls back to next-conversation
    // (research item #6) so we don't replay individual calls inside a group
    // we've already moved past. If neither finds anything, idle.
    const n = _oldestQueued() || _nextConversationAfterCurrent() || _nextItemAfterCurrent();
    if (n) {
      setTimeout(() => loadCall(n), 250);
    } else {
      _updateModeBadges(); // shows "● live" when caught up
    }
  });
  p.addEventListener("error", () => {
    document.getElementById("np-tx").textContent = "(playback error — clip may still be transcoding)";
  });
  // Skip button — manual next + emit "skipped" for current if not yet played.
  const skipBtn = document.getElementById("np-skip-btn");
  if (skipBtn) {
    skipBtn.addEventListener("click", () => {
      _markUserGestured();
      const n = _nextItemAfterCurrent();
      if (n) loadCall(n);
      else _maybeEmitSkipForActive();  // no next → still record the skip
    });
  }
  // Page unload — best-effort flush any in-flight skip so the ranker
  // sees it. keepalive flag on fetch makes this survive the navigation.
  window.addEventListener("beforeunload", () => { _maybeEmitSkipForActive(); });
  // Detect user scrolling the call list (so we don't yank their view on refresh)
  const log = document.getElementById("recent-log");
  if (log) {
    log.addEventListener("scroll", () => { _userScrolled = log.scrollTop > 20; });
  }
  // Filter chip handlers
  document.querySelectorAll(".filter-chip[data-mode]").forEach(chip => {
    chip.addEventListener("click", () => {
      if (chip.disabled) return;
      _markUserGestured();
      _setFilterMode(chip.dataset.mode);
    });
  });
  // Category legend dot handlers — clicking a dot toggles that category
  // filter on/off. Multiple selected categories are OR'd internally but
  // visually AND'd with the focus filter (HOLD-TG / HOLD-TOWN).
  document.querySelectorAll("#cat-legend .cat-dot").forEach(dot => {
    dot.addEventListener("click", () => {
      _markUserGestured();
      _toggleCatFilter(dot.dataset.cat);
    });
  });
  // Playback-mode chip handlers (Latest / Smart / Catch-up)
  document.querySelectorAll("#playback-mode-bar .filter-chip[data-pmode]").forEach(chip => {
    chip.addEventListener("click", () => {
      _markUserGestured();
      _setPlaybackMode(chip.dataset.pmode);
    });
  });
  _updateModeBadges();
  // Tap-to-listen overlay click → counts as gesture, then auto-plays latest
  const ov = document.getElementById("tune-overlay");
  if (ov) {
    ov.addEventListener("click", () => {
      _markUserGestured();
      // play whatever is loaded; if nothing, load latest
      const p = document.getElementById("player");
      if (p.dataset.key) {
        p.play().catch(()=>{});
      } else {
        const target = _items.find(it => it.has_clip && _passesFilter(it));
        if (target) loadCall(target);
      }
    });
  }
});

// Priority normalization: 1=dispatch (always cut through), 2=tac,
// 3=interop, 4=service/utility (deprio — explicitly lowest), 5+ =
// unknown/normal ("play normally").  Unknown TGs / non-numeric / missing
// field → 5 (treated as normal).
function _prioOf(it) {
  const p = parseInt(it && it.priority, 10);
  if (!isFinite(p) || p < 1) return 5;
  return p;
}
// Sort key: three buckets — high (1-3), normal (5+ / unknown), deprio (4).
// Within each bucket, sort by priority number then newest-first.
//   - high bucket has finer ordering: P1 above P2 above P3.
//   - normal bucket is just newest-first (P5 default).
//   - deprio bucket is always last (P4 = "only if nothing else is going on").
// Spec: priority 1 calls float to the top BUT still time-ordered within
// their bucket; priority ≥4 calls drop below 1-3 calls even if newer. P5
// behaves like P3-ish (play normally) but sits below the high bucket.
function _bucketOf(p) {
  if (p <= 3) return 0;       // high
  if (p === 4) return 2;      // deprio (intentionally below normal)
  return 1;                   // normal (5+ / unknown)
}
function _sortKey(a, b) {
  const pa = _prioOf(a), pb = _prioOf(b);
  const ba = _bucketOf(pa), bb = _bucketOf(pb);
  if (ba !== bb) return ba - bb;
  if (pa !== pb) return pa - pb;
  return b.ts - a.ts;
}

// Cache of {local_host}:{call_id} → canonical record, refreshed each
// renderRecent tick from /api/federation/canonical_calls. When a row's
// (local_host, call_id) appears in any capture's canonical, we render a
// "+N nodes" badge and swap the audio src to canonical.best_audio_url so
// the dashboard plays whichever node had the strongest receive.
let _canonicalByLocal = new Map();   // call_id (number-as-string) -> canonical record
let _localHost = "";                 // pi's own hostname (from /api/health)

async function _refreshCanonical(localHost) {
  try {
    const r = await fetch("/api/federation/canonical_calls?since_s=900").then(r=>r.json());
    const map = new Map();
    for (const c of (r.canonical_calls || [])) {
      const caps = c.captures || [];
      for (const cap of caps) {
        if (cap.source_host === localHost && cap.call_id != null) {
          map.set(String(cap.call_id), c);
        }
      }
    }
    _canonicalByLocal = map;
  } catch (_) {
    _canonicalByLocal = new Map();
  }
}

async function renderRecent(){
  try {
    // First time only, fetch our own hostname so we can correlate local
    // calls against canonical records.
    if (!_localHost) {
      try { _localHost = (await fetch("/api/health").then(r=>r.json())).host || ""; }
      catch(_) { _localHost = ""; }
    }
    // Refresh canonical map alongside per-tool recents — same network round
    // so the data is consistent.
    const canonicalPromise = _localHost ? _refreshCanonical(_localHost) : Promise.resolve();
    const toolsResp = await fetch("/api/tools").then(r=>r.json());
    const items = [];
    for(const t of toolsResp.tools){
      try{
        const rec = await fetch(`/tools/${t.id}/api/recent?limit=20`).then(r=>r.json());
        const list = rec.events || rec.calls || [];
        for(const e of list) items.push({
          ts:e.start_ts, tool:t.id, toolName:t.name,
          label:e.tg_name || ("Ch "+e.channel) || "(unlabeled)",
          duration:e.duration_s, transcript:e.transcript,
          id:e.id, has_clip:!!e.clip_path,
          priority: e.priority,
          via_host: _localHost,  // origin: this node
        });
      } catch(_) {}
    }
    await canonicalPromise;
    // ALSO merge in peer-only calls from the federation correlator. Every
    // canonical call has captures[]; if none of those captures came from
    // our local host, surface them as PEER calls in the same feed so
    // scanpi1 sees NUC's calls (and vice versa).
    try {
      const fr = await fetch("/api/federation/canonical_calls?since_s=1800").then(r=>r.json());
      for (const c of fr.canonical_calls || []) {
        const cc = c.canonical_call || {};
        const captures = c.captures || [];
        const fromLocal = captures.some(cap => cap.source_host === _localHost);
        if (fromLocal) continue;   // already in our local list
        // Use the freshest capture as the rendered call
        const best = captures.reduce((a,b) => (b.start_ts > a.start_ts ? b : a), captures[0]);
        if (!best) continue;
        items.push({
          ts: best.start_ts || cc.start_ts,
          tool: "op25",
          toolName: "OP25 (peer)",
          label: best.tg_name || cc.tg_name || ("TG-" + (best.tgid||"?")),
          duration: best.duration_s,
          transcript: best.transcript || cc.transcript,
          id: best.call_id,
          has_clip: !!best.audio_url,
          peer_audio_url: best.audio_url,
          via_host: best.source_host,
          priority: best.alert_kind ? 9 : 0,
        });
      }
    } catch (_) {}
    // Two views: chronological (for newest-arrival detection) and display
    // (sorted by priority then ts). _items keeps the display order so that
    // J/K next/prev navigate exactly what the user sees.
    const chronoSorted = [...items].sort((a,b) => b.ts - a.ts);
    items.sort(_sortKey);
    const top = items.slice(0, 40);
    // Track the chronologically-newest item for "did a new call arrive?"
    // checks — without this, sorting by priority would mask new low-prio
    // arrivals.
    const newestChrono = chronoSorted[0] || null;
    const prevNewest = _newestChronoItem;
    _newestChronoItem = newestChrono;
    // prevTop captures the previous priority-sorted head before we reassign
    // _items below — Latest-mode arrival logic compares to it to decide
    // whether to interrupt. Without it (dropped in the 3-way merge today)
    // the dashboard threw ReferenceError: prevTop is not defined.
    const prevTop = _items[0];
    _items = top;
    document.getElementById("feed-count").textContent = items.length+" events";
    const log = document.getElementById("recent-log");
    if(!top.length){
      log.innerHTML = '<div class="ac-empty">(quiet)</div>';
      return;
    }
    // Group consecutive same-TG calls into conversations (research item #6).
    // Each group's data-key uses the FIRST call's tool+id — stable across
    // refresh as long as that first call is still in the window. Group also
    // carries the priority of its anchor call (from improve-watchdog-priority)
    // so HOLD-TG / smart-mode interrupt logic can act on whole conversations.
    const groups = groupCalls(top, _CONV_WINDOW_S);
    const fmtDur = d => d == null ? "—" : (d < 60 ? d.toFixed(1)+"s" : (d/60).toFixed(1)+"m");
    log.innerHTML = groups.map(g => {
      const first = g.calls[0];
      const prio = _prioOf(first);
      const dur = fmtDur(g.duration);
      const ts = new Date(g.ts*1000).toLocaleTimeString([], {hour12:false});
      const icon = first.has_clip ? "▶" : "·";
      // Filter passes if ANY child call passes — a conversation hides only
      // when every member is filtered out. Stops users from losing a whole
      // conversation just because some members fail the category filter.
      const groupPasses = g.calls.some(c => _passesFilter(c));
      const filterClass = groupPasses ? "" : " filtered-out";
      const catClass = " cat-" + classifyCall(g.label);
      const isExpanded = _expandedConvs.has(g.key);
      const badge = g.count >= 2
        ? `<span class="conv-badge${isExpanded?' expanded':''}" data-conv-key="${g.key}" title="${g.count} back-to-back calls — click to expand">[+${g.count}]</span>`
        : "";
      // Multi-site federation badge — when the cross-node correlator has
      // matched this call to captures from peer nodes too, show "+N nodes"
      // so the user knows the call has multiple receivers. Tooltip lists
      // capturing hosts. Audio src below also gets swapped to the canonical
      // best_audio_url (chosen by correlator on max SNR).
      const canon = first.tool === "op25" ? _canonicalByLocal.get(String(first.id)) : null;
      const nNodes = canon ? (canon.canonical_call?.capturing_nodes || canon.captures?.length || 0) : 0;
      const fedBadge = (canon && nNodes >= 2)
        ? `<span class="multi-site-badge" title="captured by ${nNodes} nodes: ${(canon.captures||[]).map(c=>c.source_host).join(', ')} — playing best (highest SNR)">📡 +${nNodes}</span>`
        : "";
      // Show the priority chip only when the tool actually supplied one
      // (so GMRS rows — which have no TG priority — don't get a stale "P5").
      const prioChip = (first.priority != null) ? `<span class="prio">P${prio}</span>` : "";
      const txEsc = (g.transcript || "").replace(/</g,'&lt;');
      const tx = txEsc
        ? `<div class="call-tx${filterClass}" data-prio="${prio}">"${txEsc}"</div>`
        : `<div class="call-tx empty${filterClass}" data-prio="${prio}">(no transcript)</div>`;
      // Children: render only when expanded, but always present in markup so
      // the per-call click handler is in place. Hidden via CSS display:none.
      let children = "";
      if (g.count >= 2) {
        const childRows = g.calls.map(c => {
          const cIcon = c.has_clip ? "▶" : "·";
          const cTs = new Date(c.ts*1000).toLocaleTimeString([], {hour12:false});
          const cDur = fmtDur(c.duration);
          const cPrio = _prioOf(c);
          const cStarred = _isStarred(c);
          const cStarClass = cStarred ? " starred" : "";
          const cStarGlyph = cStarred ? "★" : "☆";
          return `<div class="conv-child${catClass}${cStarClass}" data-id="${c.id}" data-tool="${c.tool}" data-key="${_itemKey(c)}" data-prio="${cPrio}">
            <span class="play-icon">${cIcon}</span>
            <button class="star-btn${cStarClass}" title="${cStarred?'Unstar':'Star'}">${cStarGlyph}</button>
            <span class="ts">${cTs}</span>
            <span class="label">${(c.transcript || "(no transcript)").replace(/</g,'&lt;')}</span>
            <span class="dur">${cDur}</span>
          </div>`;
        }).join("");
        children = `<div class="conv-children" data-conv-children="${g.key}" style="display:${isExpanded?'block':'none'}">${childRows}</div>`;
      }
      const starred = _isStarred(first);
      const starClass = starred ? " starred" : "";
      const starGlyph = starred ? "★" : "☆";
      // Peer-call badge — when this row came from a peer node (not local)
      const viaPeer = (first.via_host && first.via_host !== _localHost)
        ? `<span class="peer-tag" title="captured by peer ${first.via_host}" style="display:inline-block;font-size:8px;letter-spacing:1px;padding:1px 4px;margin-right:4px;border:1px solid var(--amber-dim);color:var(--amber);background:rgba(255,180,71,0.08)">via ${first.via_host.replace('t4-NUC11TNFi7','nuc')}</span>`
        : "";
      return `<div class="call-row${filterClass}${catClass}${starClass}" data-id="${first.id}" data-tool="${first.tool}" data-key="${_itemKey(first)}" data-conv-key="${g.key}" data-conv-count="${g.count}" data-prio="${prio}">
        <span class="play-icon">${icon}</span>
        <button class="star-btn${starClass}" title="${starred?'Unstar':'Star'}">${starGlyph}</button>
        <span class="ts">${ts}</span>
        <span class="label">${viaPeer}${badge}${fedBadge}<span class="src">${g.tool}</span>${g.label}${prioChip}</span>
        <span class="dur">${dur}</span>
      </div>${tx}${children}`;
    }).join("");
    // Row click → play the FIRST call of the conversation (anchor).
    // [+N] badge click → toggle expand, swallowing the row click.
    // ⭐ button click → toggle star, swallowing the row click.
    // Child row click → play that specific call.
    log.querySelectorAll(".call-row").forEach(row => {
      row.addEventListener("click", e => {
        if (e.target.closest(".conv-badge")) return; // badge handler will run
        if (e.target.closest(".star-btn")) return;   // star handler will run
        _markUserGestured();
        const it = _findItemByKey(row.dataset.key);
        if (it) loadCall(it);
      });
    });
    log.querySelectorAll(".conv-badge").forEach(b => {
      b.addEventListener("click", e => {
        e.stopPropagation();
        _markUserGestured();
        const k = b.dataset.convKey;
        const wasExpanded = _expandedConvs.has(k);
        if (wasExpanded) _expandedConvs.delete(k); else _expandedConvs.add(k);
        b.classList.toggle("expanded", !wasExpanded);
        const children = log.querySelector(`[data-conv-children="${CSS.escape(k)}"]`);
        if (children) children.style.display = wasExpanded ? "none" : "block";
      });
    });
    // Star toggle — walks up to .call-row OR .conv-child, then to its data-key.
    log.querySelectorAll(".star-btn").forEach(btn => {
      btn.addEventListener("click", e => {
        e.stopPropagation();   // don't let the click bubble into loadCall
        const host = btn.closest("[data-key]");
        if (!host) return;
        const it = _findItemByKey(host.dataset.key);
        if (it) _toggleStar(it);
      });
    });
    log.querySelectorAll(".conv-child").forEach(row => {
      row.addEventListener("click", e => {
        if (e.target.closest(".star-btn")) return;
        _markUserGestured();
        const it = _findItemByKey(row.dataset.key);
        if (it) loadCall(it);
      });
    });
    _updateRowHighlights();
    // ── Per-mode arrival / advance logic ─────────────────────────────
    // Whether the head of the list changed since last refresh tells us if
    // genuinely-new calls arrived (else this is just a re-poll with no news).
    const headChanged = top[0] && (!prevTop || prevTop.id !== top[0].id || prevTop.tool !== top[0].tool);
    const newArrived = newestChrono && (!prevNewest
        || prevNewest.id !== newestChrono.id
        || prevNewest.tool !== newestChrono.tool);
    const p = document.getElementById("player");
    const idle = (!_currentId) || p.ended || (p.paused && p.currentTime === 0);

    // Compose priority-interrupt logic from improve-watchdog-priority with
    // the three-way playback mode from improve-playback-modes.
    //   LATEST  — newest filter-passing call always wins.
    //   SMART   — fill queue on arrival; if idle, jump to oldest queued.
    //             ALSO: a fresh P1-3 arrival can interrupt a mid-playing
    //             lower-priority call (real-scanner "priority scan" behavior).
    //   CATCHUP — strictly sequential from anchor; never interrupts.

    if (_playbackMode === "latest") {
      if (headChanged) {
        const target = top.find(it => it.has_clip && _passesFilter(it));
        if (target && _itemKey(target) !== (_currentToolId + ":" + _currentId)) {
          loadCall(target);
        }
      }
    } else if (_playbackMode === "smart") {
      if (idle && headChanged) {
        const target = _oldestQueued() || top.find(it => it.has_clip && _passesFilter(it));
        if (target) loadCall(target);
      } else if (newArrived && newestChrono && newestChrono.has_clip
                && _passesFilter(newestChrono)
                && _currentId != null
                && (newestChrono.id !== _currentId
                    || newestChrono.tool !== _currentToolId)) {
        // Priority interrupt — only mid-playback, only for P1-3 arrivals
        // that outrank the currently-playing call.
        const cur = _items.find(it => it.id === _currentId && it.tool === _currentToolId)
                 || chronoSorted.find(it => it.id === _currentId && it.tool === _currentToolId);
        const curPrio = cur ? _prioOf(cur) : 5;
        const arrPrio = _prioOf(newestChrono);
        if (arrPrio < curPrio && arrPrio <= 3) {
          loadCall(newestChrono);
        }
      }
    } else if (_playbackMode === "catchup") {
      if (idle && headChanged) {
        const target = _oldestQueued();
        if (target) loadCall(target);
      }
      // catchup never interrupts — that's the whole point of the mode
    }
    // Always refresh the queue-depth badge — every poll, items move
    // through it as they're played or as new ones land.
    _updateModeBadges();
    if (!_userScrolled) log.scrollTop = 0;
  } catch(e){
    document.getElementById("recent-log").innerHTML = '<div class="ac-empty">feed error: '+e+'</div>';
  }
}

// ── ADS-B / Skies panel ──
async function renderSkies(){
  try {
    const a = await fetch("/api/aircraft").then(r=>r.json());
    const list = (a.aircraft || []).filter(x => x.lat != null || x.flight || x.alt_baro);
    const count = list.length;
    document.getElementById("ac-count").textContent = count+" aircraft";
    const wrap = document.getElementById("aircraft-list");
    if(!count){
      wrap.innerHTML = '<div class="ac-empty">(no aircraft heard right now)</div>';
      return;
    }
    list.sort((x,y) => (x.seen||999) - (y.seen||999));
    wrap.innerHTML = list.slice(0, 12).map(x => {
      const cs = (x.flight||"").trim() || x.hex || "—";
      const alt = x.alt_baro != null ? (x.alt_baro+"ft") : (x.alt_geom != null ? x.alt_geom+"ft" : "—");
      const trk = x.track != null ? Math.round(x.track)+"°" : "—";
      const gs = x.gs != null ? Math.round(x.gs)+"kt" : "—";
      return `<div class="ac-row"><span class="cs">${cs}</span><span>${alt}</span><span>${trk}</span><span>${gs}</span></div>`;
    }).join("");
  } catch(e){
    document.getElementById("aircraft-list").innerHTML = '<div class="ac-empty">ADS-B unavailable</div>';
  }
}

// ── Bursts panel — per-TG Poisson anomaly burst detector ──
// docs/architecture-vision.md §3 #4. Surfaces recent burst alerts from
// the OP25 detector. Hidden gracefully when op25 isn't running (404
// means the tool isn't loaded; we just say "—").
async function renderBursts(){
  const list = document.getElementById("bursts-list");
  const meta = document.getElementById("bursts-meta");
  try {
    const r = await fetch("/tools/op25/api/bursts?hours=1&limit=10");
    if (!r.ok) {
      list.innerHTML = '<div class="ac-empty">(op25 not loaded)</div>';
      meta.textContent = "—";
      return;
    }
    const data = await r.json();
    const bursts = data.bursts || [];
    const snap = data.snapshot || {};
    const tgsTracked = snap.tg_count || 0;
    meta.textContent = bursts.length + " · " + tgsTracked + " TGs tracked";
    if (!bursts.length) {
      list.innerHTML = '<div class="ac-empty">(no bursts — calm)</div>';
      return;
    }
    list.innerHTML = bursts.map(b => {
      const ago = fmtAgo(b.start_ts);
      const label = b.tg_name || ("TG " + b.tgid);
      const match = (b.alert_match || "").replace(/</g, "&lt;");
      return `<div style="border-bottom:1px dashed var(--border);padding:4px 0">
        <div style="color:var(--amber);font-size:11px">${label}
          <span style="float:right;color:var(--green-dim)">${ago}</span>
        </div>
        <div style="color:var(--green-dim);font-size:10px;letter-spacing:1px">${match}</div>
      </div>`;
    }).join("");
  } catch (e) {
    list.innerHTML = '<div class="ac-empty">bursts unavailable</div>';
    meta.textContent = "—";
  }
}

// ── Dashboard customize: per-widget show/hide + reorder within column ──
// State lives in localStorage so each device (phone, tablet, PC) has its
// own layout. Server-side sync deferred — Tier 1 per docs/architecture-vision.md.
const _LAYOUT_KEY = "scanpi.dashboard.layout.v1";
const _WIDGET_META = {
  "now-receiving": { label: "Now Receiving",   col: "left" },
  "now-playing":   { label: "Now Playing",     col: "left" },
  "recent-calls":  { label: "Recent calls",    col: "left" },
  "skies":         { label: "Skies (ADS-B)",   col: "right" },
  "bursts":        { label: "Bursts",          col: "right" },
  "system":        { label: "System",          col: "right" },
  "mesh-overview": { label: "Family Mesh",     col: "right", defaultHidden: true },
};
const _WIDGET_DEFAULT_ORDER = ["now-receiving", "now-playing", "recent-calls", "skies", "bursts", "system", "mesh-overview"];

function _loadLayout() {
  try {
    const raw = JSON.parse(localStorage.getItem(_LAYOUT_KEY) || "{}") || {};
    // First-time load: seed hidden[] with widgets marked defaultHidden so dad's
    // dashboard stays familiar — opt-in widgets are off by default.
    if (!raw.hidden && !raw.order) {
      raw.hidden = Object.entries(_WIDGET_META)
        .filter(([_, m]) => m.defaultHidden)
        .map(([id]) => id);
    }
    return raw;
  }
  catch(e) { return {}; }
}
function _saveLayout(l) {
  try { localStorage.setItem(_LAYOUT_KEY, JSON.stringify(l)); } catch(e) {}
}
function _applyLayout() {
  const l = _loadLayout();
  const hidden = new Set(l.hidden || []);
  const order = l.order || _WIDGET_DEFAULT_ORDER;
  // Show/hide
  document.querySelectorAll(".widget[data-widget]").forEach(el => {
    el.classList.toggle("widget-hidden", hidden.has(el.dataset.widget));
  });
  // Reorder within each column (only sibling-rearrangement, not cross-column)
  ["left", "right"].forEach(col => {
    const colEl = document.querySelector(`[data-widget-column="${col}"]`);
    if (!colEl) return;
    const widgetIds = order.filter(id => _WIDGET_META[id]?.col === col);
    widgetIds.forEach(id => {
      const el = colEl.querySelector(`[data-widget="${id}"]`);
      if (el && el.parentElement === colEl) colEl.appendChild(el);
    });
  });
  _renderCustomize();
}
function _toggleWidget(id) {
  const l = _loadLayout();
  const hidden = new Set(l.hidden || []);
  if (hidden.has(id)) hidden.delete(id); else hidden.add(id);
  l.hidden = Array.from(hidden);
  _saveLayout(l); _applyLayout();
}
function _moveWidget(id, dir) {
  // dir = -1 (up) or +1 (down). Only swaps within same column.
  const l = _loadLayout();
  const order = (l.order || _WIDGET_DEFAULT_ORDER).slice();
  const col = _WIDGET_META[id]?.col;
  if (!col) return;
  const sameCol = order.filter(x => _WIDGET_META[x]?.col === col);
  const localIdx = sameCol.indexOf(id);
  const swap = sameCol[localIdx + dir];
  if (!swap) return;
  // Swap in the full order array
  const i = order.indexOf(id), j = order.indexOf(swap);
  order[i] = swap; order[j] = id;
  l.order = order;
  _saveLayout(l); _applyLayout();
}
function _resetLayout() {
  try { localStorage.removeItem(_LAYOUT_KEY); } catch(e) {}
  _applyLayout();
}
function _renderCustomize() {
  const list = document.getElementById("customize-list");
  if (!list) return;
  const l = _loadLayout();
  const hidden = new Set(l.hidden || []);
  const order = l.order || _WIDGET_DEFAULT_ORDER;
  list.innerHTML = "";
  ["left", "right"].forEach(col => {
    const header = document.createElement("div");
    header.style.cssText = "color:var(--amber-dim);font-size:9px;letter-spacing:2px;text-transform:uppercase;margin:6px 0 2px";
    header.textContent = col + " column";
    list.appendChild(header);
    const ids = order.filter(id => _WIDGET_META[id]?.col === col);
    ids.forEach((id, idx) => {
      const meta = _WIDGET_META[id];
      const isHidden = hidden.has(id);
      const row = document.createElement("div");
      row.className = "cust-row" + (isHidden ? " dim" : "");
      const cb = document.createElement("input");
      cb.type = "checkbox"; cb.checked = !isHidden;
      cb.addEventListener("change", () => _toggleWidget(id));
      const name = document.createElement("span");
      name.className = "name"; name.textContent = meta.label;
      const up = document.createElement("button");
      up.className = "arrow"; up.textContent = "↑"; up.disabled = (idx === 0);
      up.addEventListener("click", () => _moveWidget(id, -1));
      const dn = document.createElement("button");
      dn.className = "arrow"; dn.textContent = "↓"; dn.disabled = (idx === ids.length - 1);
      dn.addEventListener("click", () => _moveWidget(id, +1));
      row.appendChild(cb); row.appendChild(name); row.appendChild(up); row.appendChild(dn);
      list.appendChild(row);
    });
  });
}

// Wire up reset button + initial apply
window.addEventListener("DOMContentLoaded", () => {
  const reset = document.getElementById("customize-reset");
  if (reset) reset.addEventListener("click", () => { if (confirm("Reset dashboard layout to default?")) _resetLayout(); });
  _applyLayout();
});

// Family Mesh widget — renders peer status + cross-site activity. Skipped
// entirely when widget is hidden (dad opts in via hamburger checkmark).
async function renderMesh() {
  const panel = document.getElementById("mesh-panel");
  if (!panel || panel.classList.contains("widget-hidden")) return;
  const peersEl = document.getElementById("mesh-peers");
  const crossEl = document.getElementById("mesh-cross");
  const metaEl  = document.getElementById("mesh-meta");
  if (!peersEl || !crossEl) return;
  let peers = []; let canon = []; let selfHost = "?"; let acByHost = {};
  try {
    const p = await fetch("/api/peers").then(r=>r.json());
    peers = p.peers || [];
  } catch(e) { peersEl.innerHTML = '<div style="color:var(--amber)">peers api unreachable</div>'; return; }
  try {
    const h = await fetch("/api/health").then(r=>r.json());
    selfHost = h.host || "?";
  } catch(e) {}
  try {
    const c = await fetch("/api/federation/canonical_calls?since_s=3600").then(r=>r.json());
    canon = c.canonical_calls || c.calls || [];
  } catch(e) {}
  try {
    const fa = await fetch("/api/federation/aircraft").then(r=>r.json());
    Object.entries(fa.nodes || {}).forEach(([h, v]) => { acByHost[h] = v.count || 0; });
  } catch(e) {}
  const now = Date.now()/1000;
  // Build self row + peer rows.
  const rows = [];
  rows.push({host: selfHost, ip: "local", port: location.port||"80", last_seen: now, self: true, dashboard_url: "/"});
  peers.forEach(p => rows.push(Object.assign({}, p, {self:false})));
  peersEl.innerHTML = rows.map(p => {
    const age = now - (p.last_seen||0);
    const online = p.self || age < 60;
    const color = online ? "var(--green)" : "var(--amber)";
    const dot = online ? "●" : "○";
    const ageLabel = p.self ? "this device" : (age < 60 ? "online" : `last seen ${fmtAgo(p.last_seen)}`);
    const ac = acByHost[p.host];
    const acBadge = ac && ac > 0 ? `<span style="color:var(--green-dim);font-size:9px;margin-left:6px">✈ ${ac}</span>` : '';
    const link = p.dashboard_url ? `<a href="${p.dashboard_url}" target="_blank" style="color:var(--green);text-decoration:none;font-size:10px;border:1px solid var(--border);padding:2px 6px;border-radius:2px;margin-left:6px" title="Open ${p.host} dashboard">Open →</a>` : '';
    return `<div style="display:flex;justify-content:space-between;align-items:center;padding:5px 8px;border:1px solid var(--border);border-radius:3px">
      <span style="font-size:11px"><span style="color:${color};font-size:14px;margin-right:5px">${dot}</span><span style="color:var(--green)">${p.host||"?"}</span>${acBadge} ${p.self?'<span style="color:var(--amber-dim);font-size:9px;margin-left:4px">YOU</span>':''}</span>
      <span style="display:flex;align-items:center"><span style="font-size:10px;color:var(--green-dim)">${ageLabel}</span>${link}</span>
    </div>`;
  }).join("");
  // Cross-site rollup.
  const multi = (Array.isArray(canon) ? canon : []).filter(c => (c.capturing_nodes||c.peer_count||0) > 1);
  if (multi.length) {
    crossEl.innerHTML = `<span style="color:var(--green)">${multi.length}</span> calls heard by 2+ nodes in last hour`;
  } else {
    crossEl.innerHTML = '<span style="color:var(--green-dim)">no cross-site captures in last hour</span>';
  }
  if (metaEl) metaEl.textContent = `${rows.length} node${rows.length===1?'':'s'}`;
}

renderTools(); renderScanner(); renderRecent(); renderSkies(); renderBursts(); renderMesh();
// Refresh intervals — keep these MILD. Faster intervals cause visible
// page churn ("the site keeps refreshing itself"). The persistent player
// at the top is the only thing that absolutely must stay responsive, and
// it doesn't depend on these intervals — it advances itself via the
// "ended" event handler.
setInterval(renderScanner, 5000);   // status LEDs + frequency display
setInterval(renderRecent, 10000);   // call list (rebuilds full log)
setInterval(renderSkies, 8000);     // ADS-B aircraft list
setInterval(renderBursts, 15000);   // burst panel (anomaly detector)
setInterval(renderMesh, 20000);     // family mesh peer + cross-site rollup
setInterval(renderTools, 30000);    // hamburger drawer (only visible when open)
</script>
<script>
const fmtAgo = ts => {
  if(!ts) return "never";
  const a = Date.now()/1000 - ts;
  if(a < 60) return Math.floor(a)+"s ago";
  if(a < 3600) return Math.floor(a/60)+"m ago";
  return Math.floor(a/3600)+"h ago";
};

async function render(){
  const [sdr, tools] = await Promise.all([
    fetch("/api/coordinator/status").then(r=>r.json()),
    fetch("/api/tools").then(r=>r.json()),
  ]);
  const grid = document.getElementById("tools-grid");
  grid.innerHTML = "";
  for(const t of tools.tools){
    const card = document.createElement("div");
    card.className = "card";
    const isActive = sdr.active === t.id;
    const running = t.status && t.status.running;
    const healthy = t.status && t.status.healthy !== false;
    const tagClass = !healthy ? "active" : (running ? "running" : "stopped");
    const tagText = !healthy ? "warn" : (running ? "running" : "stopped");
    const activeTag = isActive ? '<span class="tag active">SDR-active</span>' : '';
    const sdrBadge = t.needs_sdr ? ' <span style="color:var(--warn);font-size:11px">needs SDR</span>' : '';
    let controls = '';
    if(t.needs_sdr){
      if(isActive){
        controls = '<button class="secondary" onclick="deactivate()">Stop (release SDR)</button>';
      } else {
        controls = '<button onclick="activate(\\''+t.id+'\\')">Activate</button>';
      }
    }
    const statusMsg = t.status && t.status.message ? t.status.message : '';
    const sm = t.summary || {};
    // Big stats block — "what's this tool doing lately" at a glance
    let stats = '';
    if (sm.running) {
      // Unify GMRS + OP25 field names for display
      const total24 = sm.total_tx_24h ?? sm.total_calls_24h ?? 0;
      const activeN = sm.active_channels_24h ?? sm.active_tgs_24h ?? 0;
      const activeLabel = sm.active_channels_24h != null ? "active ch" : "active TGs";
      const allTime = sm.all_time_count ?? 0;
      let topLabel = '—';
      if (sm.top_channel != null) {
        topLabel = `Ch ${sm.top_channel}${sm.top_freq_mhz ? ` · ${sm.top_freq_mhz} MHz` : ''}`;
      } else if (sm.top_tg_name) {
        topLabel = sm.top_tg_name;
      } else if (sm.top_tg != null) {
        topLabel = `TG ${sm.top_tg}`;
      }
      stats = '<div class="stat-row">'
        + '<div><div class="stat-big">'+total24+'</div><div class="stat-label">24h</div></div>'
        + '<div><div class="stat-big">'+activeN+'</div><div class="stat-label">'+activeLabel+'</div></div>'
        + '<div><div class="stat-big" style="font-size:14px;margin-top:4px">'+topLabel+'</div><div class="stat-label">busiest</div></div>'
        + '<div><div class="stat-big">'+allTime+'</div><div class="stat-label">all-time</div></div>'
        + '</div>';
    }
    const lastTs = (sm && sm.last_activity_ts) || (t.status && t.status.last_activity_ts);
    const lastActivity = lastTs ? '<div class="meta"><span>last activity: <strong>'+fmtAgo(lastTs)+'</strong></span></div>' : '';
    // Latest transcript preview — the "what did they say" blurb
    let preview = '';
    if (sm && sm.preview) {
      const sub = sm.preview_tg ? (sm.preview_tg + ' · ') : '';
      const when = sm.preview_ts ? (' · ' + fmtAgo(sm.preview_ts)) : '';
      preview = '<div class="last-line" style="margin:10px 0 6px">'
        + '<span style="color:var(--amber-dim);font-size:10px;text-transform:uppercase;letter-spacing:1px">'+sub+'latest heard'+when+'</span><br>'
        + '<span style="color:var(--green)">"'+sm.preview.replace(/</g,'&lt;')+'"</span>'
        + '</div>';
    }
    // Alert ribbon — 24h alert counts, clickable to open the tool page
    let alertRibbon = '';
    if (sm && sm.alert_counts) {
      const kinds = Object.entries(sm.alert_counts);
      if (kinds.length > 0) {
        const total = kinds.reduce((a, [,n]) => a + n, 0);
        const badges = kinds.map(([k, n]) =>
          `<span class="alert-badge ${k}">${k} ${n}</span>`
        ).join(' ');
        alertRibbon = `<div class="alert-banner" style="margin:10px 0 6px;padding:6px 10px;font-size:11px">`
          + `<strong>ALERTS 24h:</strong> ${total} · ${badges}</div>`;
      }
    }
    card.innerHTML =
      '<h3>'+t.name+' <span class="tag '+tagClass+'">'+tagText+'</span>'+activeTag+sdrBadge+'</h3>'+
      '<div class="desc">'+t.description+'</div>'+
      stats + alertRibbon + preview +
      '<div class="meta">'+statusMsg+'</div>'+lastActivity+
      '<div style="margin-top:10px;display:flex;gap:8px"><a class="inline" href="/tools/'+t.id+'/">Open →</a>'+controls+'</div>';
    grid.appendChild(card);
  }
}
async function activate(id){
  await fetch("/api/coordinator/activate", {method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({tool_id:id})});
  render();
}
async function deactivate(){
  await fetch("/api/coordinator/deactivate", {method:"POST"});
  render();
}
// Unified live feed — pulls Recent from each tool, merges by timestamp
async function renderFeed() {
  try {
    const toolsResp = await fetch("/api/tools").then(r => r.json());
    const items = [];
    for (const t of toolsResp.tools) {
      try {
        const rec = await fetch(`/tools/${t.id}/api/recent?limit=25`).then(r => r.json());
        const list = rec.events || rec.calls || [];
        for (const e of list) {
          items.push({
            ts: e.start_ts,
            tool: t.id,
            toolName: t.name,
            label: e.tg_name || ("Ch " + e.channel),
            category: e.category || (e.channel ? "gmrs" : "other"),
            duration: e.duration_s,
            transcript: e.transcript,
            alert_kind: e.alert_kind,
            id: e.id,
            has_clip: !!e.clip_path,
          });
        }
      } catch (err) {}
    }
    items.sort((a, b) => b.ts - a.ts);
    const top = items.slice(0, 25);
    document.getElementById("feed-count").textContent = `${items.length} recent events across tools`;
    const feed = document.getElementById("live-feed");
    if (!top.length) {
      feed.innerHTML = '<div style="color:var(--green-dim);font-size:11px">No activity yet.</div>';
      return;
    }
    feed.innerHTML = top.map(it => {
      const alertBadge = it.alert_kind ? `<span class="alert-badge ${it.alert_kind}">${it.alert_kind}</span>` : "";
      const dur = it.duration != null ? (it.duration < 60 ? it.duration.toFixed(1)+"s" : (it.duration/60).toFixed(1)+"m") : "—";
      const text = it.transcript
        ? `<span style="color:var(--green)">"${it.transcript.replace(/</g,"&lt;")}"</span>`
        : '<span style="color:var(--green-deep)">(no transcript)</span>';
      const timeStr = new Date(it.ts*1000).toLocaleTimeString();
      const audio = it.has_clip
        ? `<audio controls preload="none" src="/tools/${it.tool}/api/clip/${it.id}" style="height:24px;width:160px;vertical-align:middle"></audio>`
        : '<span style="color:var(--green-deep);font-size:10px">(no audio)</span>';
      return `<div style="border-bottom:1px dashed var(--border);padding:6px 0;font-size:12px">
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          <span style="color:var(--amber);font-variant-numeric:tabular-nums">${timeStr}</span>
          <a href="/tools/${it.tool}/" style="color:var(--green-dim);font-size:10px;text-transform:uppercase;letter-spacing:1px">${it.tool}</a>
          <span style="color:var(--fg)">${it.label}</span>
          <span style="color:var(--green-dim);font-size:11px">${dur}</span>
          ${alertBadge}
          ${audio}
        </div>
        <div style="margin-top:2px;margin-left:72px">${text}</div>
      </div>`;
    }).join("");
  } catch (e) {
    document.getElementById("live-feed").innerHTML = '<div style="color:var(--hot);font-size:11px">feed error: '+e+'</div>';
  }
}
render();
renderFeed();
setInterval(render, 3000);
setInterval(renderFeed, 4000);
</script>
"""


def _render_shell(title: str, body: str) -> str:
    return SHELL_HTML.replace("__TITLE__", title).replace("__BODY__", body)


_LBAND_PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ScanPi :: L-band Decode</title>
<link rel="stylesheet" href="/static/theme.css">
<style>
  body { font-family: ui-monospace,monospace; background: var(--bg); color: var(--green); margin:0; }
  header { padding:10px 14px; border-bottom:1px solid var(--green-deep); background:var(--bg-panel); display:flex; justify-content:space-between; align-items:center; }
  header h1 { margin:0; color:var(--green-glow); font-size:18px; letter-spacing:2px; }
  header a { color:var(--amber); text-decoration:none; margin-left:12px; font-size:11px; }
  main { padding:14px; display:grid; grid-template-columns:1fr 1fr; gap:14px; }
  @media (max-width:900px) { main { grid-template-columns:1fr; } }
  .panel { background:var(--bg-panel); border:1px solid var(--border); padding:10px 12px; }
  .panel h2 { margin:0 0 8px; color:var(--amber); font-size:11px; letter-spacing:2px; text-transform:uppercase; border-bottom:1px dashed var(--border); padding-bottom:6px; }
  .row { display:flex; justify-content:space-between; padding:3px 0; font-size:12px; border-bottom:1px dotted #1a3a2a; }
  .row .lbl { color:var(--green-dim); }
  .row .val { color:var(--green); }
  .row .val.good { color:var(--green-glow); }
  .row .val.bad { color:#ff5e5e; }
  .row .val.warn { color:var(--amber); }
  .file-row { display:grid; grid-template-columns:1fr 80px 90px; gap:8px; font-size:11px; padding:2px 0; }
  .file-row .name { color:var(--green); }
  .file-row .size { color:var(--amber); text-align:right; }
  .file-row .age { color:var(--green-dim); text-align:right; font-size:10px; }
  .meta { color:var(--green-dim); font-size:10px; }
  .total-banner { background:var(--bg-panel); border:1px solid var(--green-deep); padding:12px; margin:14px; display:flex; gap:30px; flex-wrap:wrap; }
  .total-banner .stat { flex:1; min-width:120px; }
  .total-banner .stat .n { font-size:28px; color:var(--green-glow); font-weight:bold; }
  .total-banner .stat .lbl { font-size:10px; text-transform:uppercase; color:var(--amber-dim); }
  .slot-now { font-size:13px; color:var(--green-glow); padding:8px; border:1px solid var(--green-deep); margin-top:8px; background:rgba(0,255,102,0.05); }
</style>
</head><body>
<header>
  <h1><span class="live-dot"></span>ScanPi :: L-BAND DECODE</h1>
  <div>
    <a href="/">← dashboard</a>
    <a href="/insights">insights</a>
    <a href="/tools/geo/">map</a>
  </div>
</header>

<div class="total-banner">
  <div class="stat"><div class="n" id="stat-iq-files">—</div><div class="lbl">IQ capture files</div></div>
  <div class="stat"><div class="n" id="stat-iq-total">—</div><div class="lbl">total IQ size (GB)</div></div>
  <div class="stat"><div class="n" id="stat-iridium">—</div><div class="lbl">Iridium frames decoded</div></div>
  <div class="stat"><div class="n" id="stat-rotator">—</div><div class="lbl">rotator status</div></div>
</div>

<main>
  <div class="panel" style="grid-column:1/-1">
    <h2>Current rotator slot</h2>
    <div class="slot-now" id="current-slot">loading…</div>
    <div class="meta">L-band rotator time-slices NESDR #2 across decoders. Edit /etc/scanpi/lband-rotation.yaml to add your own.</div>
  </div>

  <div class="panel">
    <h2>Decoder install status</h2>
    <div id="decoders">loading…</div>
    <div id="jaero-vnc-info" style="margin-top:10px"></div>
    <div class="meta" style="margin-top:8px">Each decoder unlocks a band:<br>
    iridium-extractor → 1626 MHz Iridium short bursts<br>
    JAERO → 1545 MHz Inmarsat AERO ACARS<br>
    Scytale-C → 1541 MHz Inmarsat STD-C SafetyNET<br>
    rtl_power → spectrum baselines</div>
  </div>

  <div class="panel">
    <h2>Iridium decode pipeline</h2>
    <div id="iridium-status">loading…</div>
    <div class="meta" style="margin-top:8px">Live decoder during iridium slot.
    Decoded frames go to /var/log/lband/iridium-decoded.bits.
    Process with iridium-parser.py for human-readable msgs.</div>
  </div>

  <div class="panel" style="grid-column:1/-1">
    <h2>IQ capture / decoded files</h2>
    <div class="file-row meta"><span>filename</span><span>size MB</span><span>age</span></div>
    <div id="files">loading…</div>
    <div class="meta" style="margin-top:8px">aero-iq.bin = raw Inmarsat AERO IQ (process with JAERO offline when installed).
    stdc-iq.bin = raw Inmarsat STD-C IQ (process with Scytale-C).
    gps-spectrum.csv = rtl_power baseline (heatmap.py).</div>
  </div>
</main>

<script>
function fmtAgo(ts) {
  if (!ts) return "—";
  const a = Date.now()/1000 - ts;
  if (a < 60) return Math.floor(a) + "s";
  if (a < 3600) return Math.floor(a/60) + "m";
  if (a < 86400) return Math.floor(a/3600) + "h";
  return Math.floor(a/86400) + "d";
}
async function load() {
  let d;
  try { d = await fetch("/api/lband").then(r => r.json()); }
  catch (e) { document.getElementById("current-slot").textContent = "API unreachable"; return; }

  // Banner stats
  const files = d.files || [];
  const iq = files.filter(f => f.name.endsWith(".bin") || f.name.endsWith(".bits"));
  document.getElementById("stat-iq-files").textContent = iq.length;
  const totalGB = (files.reduce((a,f) => a + f.size_mb, 0) / 1000).toFixed(2);
  document.getElementById("stat-iq-total").textContent = totalGB;
  document.getElementById("stat-iridium").textContent = d.iridium_decoded_frames || 0;
  document.getElementById("stat-rotator").textContent = d.rotator_running ? "✓ active" : "✗ off";
  document.getElementById("stat-rotator").style.color = d.rotator_running ? "var(--green-glow)" : "#ff5e5e";

  // Current slot
  document.getElementById("current-slot").textContent = d.current_slot || "(unknown — rotator may be idle)";

  // Decoders
  const decs = d.decoders || {};
  document.getElementById("decoders").innerHTML = Object.entries(decs).map(([name, info]) => {
    const cls = info.installed ? "good" : "bad";
    const txt = info.installed ? "✓ installed" : "✗ NOT installed";
    const path = info.path ? `<span class="meta"> (${info.path})</span>` : '';
    return `<div class="row"><span class="lbl">${name}</span><span class="val ${cls}">${txt}${path}</span></div>`;
  }).join("");

  // JAERO VNC info
  const vncEl = document.getElementById("jaero-vnc-info");
  if (vncEl) {
    if (d.jaero_vnc_running) {
      const host = window.location.hostname;
      vncEl.innerHTML = `<div class="row"><span class="lbl">JAERO VNC GUI</span><span class="val good">✓ running on port ${d.jaero_vnc_port}</span></div>
        <div class="meta" style="margin-top:4px;color:var(--green)">Connect VNC viewer to <b style="color:var(--amber)">${host}:${d.jaero_vnc_port}</b> to use JAERO interactively.</div>`;
    } else if (decs.JAERO && decs.JAERO.installed) {
      vncEl.innerHTML = `<div class="row"><span class="lbl">JAERO VNC GUI</span><span class="val warn">✗ not running</span></div>
        <div class="meta" style="margin-top:4px">Start with: <code>/opt/ScanPi/ops/lband-rotator/start-jaero-vnc.sh</code></div>`;
    }
  }

  // Iridium
  const iriHtml = [];
  iriHtml.push(`<div class="row"><span class="lbl">decoded frames file</span><span class="val">${d.iridium_decoded_frames || 0} frames</span></div>`);
  if (d.iridium_last_stats) {
    iriHtml.push(`<div class="row"><span class="lbl">last stats</span><span class="val meta" style="font-size:10px">${d.iridium_last_stats}</span></div>`);
  }
  document.getElementById("iridium-status").innerHTML = iriHtml.join("");

  // Files
  document.getElementById("files").innerHTML = files.map(f => `
    <div class="file-row">
      <span class="name">${f.name}</span>
      <span class="size">${f.size_mb.toFixed(1)}</span>
      <span class="age">${fmtAgo(f.modified)} ago</span>
    </div>`).join("");
}
load();
setInterval(load, 15000);
</script>
</body></html>
"""


_INSIGHTS_PAGE_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ScanPi :: Insights</title>
<link rel="stylesheet" href="/static/theme.css">
<style>
  body { font-family: ui-monospace,monospace; background: var(--bg); color: var(--green); margin:0; padding:0; }
  header { padding:10px 14px; border-bottom: 1px solid var(--green-deep); background: var(--bg-panel); display: flex; justify-content:space-between; align-items:center; }
  header h1 { margin:0; color: var(--green-glow); font-size: 18px; letter-spacing:2px; }
  header a { color: var(--amber); text-decoration:none; margin-left: 12px; font-size: 11px; }
  main { padding: 14px; display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
  .panel { background: var(--bg-panel); border:1px solid var(--border); padding: 10px 12px; }
  .panel h2 { margin:0 0 8px; color: var(--amber); font-size:11px; letter-spacing:2px; text-transform:uppercase; border-bottom: 1px dashed var(--border); padding-bottom:6px; }
  .row { display: flex; justify-content: space-between; align-items: center; padding: 2px 0; font-size: 12px; border-bottom: 1px dotted #1a3a2a; }
  .row .label { color: var(--green); flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; padding-right: 8px; }
  .row .count { color: var(--amber); font-weight: bold; margin-left: 8px; min-width: 60px; text-align: right; }
  .bar { background: var(--green-deep); height: 6px; margin-top: 2px; transition: width 0.4s ease; }
  .heatmap { display: grid; grid-template-columns: repeat(24, 1fr); gap: 1px; margin-top:4px; }
  .heatmap .hr { height: 22px; display:flex; align-items:center; justify-content:center; font-size: 8px; color: #000; background: rgba(0, 255, 102, 0.05); }
  .hrlabels { display: grid; grid-template-columns: repeat(24, 1fr); gap:1px; font-size: 8px; color: var(--green-dim); margin-top: 2px; text-align:center; }
  .controls { display: flex; gap: 8px; align-items: center; }
  .controls select { background: var(--bg); color: var(--green); border: 1px solid var(--border); font-family: inherit; padding: 3px 6px; font-size: 11px; }
  .alert-row { display: grid; grid-template-columns: 65px 70px 1fr; gap: 8px; padding: 4px 0; font-size: 11px; border-bottom: 1px dotted #1a3a2a; }
  .alert-row .sev { font-weight: bold; }
  .alert-row .sev.critical { color: #ff5e5e; }
  .alert-row .sev.high { color: #ffb347; }
  .alert-row .sev.medium { color: #ffd25e; }
  .alert-row .sev.low { color: var(--green-dim); }
  .badge { font-size: 9px; padding: 1px 5px; border:1px solid var(--border); margin-right:4px; }
  .word-cloud { line-height: 1.8; }
  .word-cloud .w { display: inline-block; margin: 0 5px; color: var(--green); }
  .word-cloud .w.s1 { font-size: 11px; opacity:0.5; }
  .word-cloud .w.s2 { font-size: 13px; opacity:0.7; }
  .word-cloud .w.s3 { font-size: 15px; color: var(--amber-dim); }
  .word-cloud .w.s4 { font-size: 18px; color: var(--amber); font-weight:bold; }
  .word-cloud .w.s5 { font-size: 22px; color: var(--green-glow); font-weight: bold; }
  .meta { color: var(--green-dim); font-size: 10px; margin-top: 4px; }
  .total-banner { background: var(--bg-panel); border:1px solid var(--green-deep); padding: 12px; margin: 14px; display: flex; gap: 30px; flex-wrap: wrap; }
  .total-banner .stat { flex: 1; min-width: 120px; }
  .total-banner .stat .n { font-size: 28px; color: var(--green-glow); font-weight: bold; }
  .total-banner .stat .lbl { font-size: 10px; letter-spacing:1px; text-transform:uppercase; color: var(--amber-dim); }
</style>
</head><body>
<header>
  <h1><span class="live-dot"></span>ScanPi :: INSIGHTS</h1>
  <div class="controls">
    <a href="/">← dashboard</a>
    <a href="/tools/geo/">map</a>
    <label style="color: var(--amber-dim); font-size:10px">window:
      <select id="window-select" onchange="window.location='?h='+this.value">
        <option value="1">1h</option>
        <option value="24" selected>24h</option>
        <option value="168">7d</option>
        <option value="720">30d</option>
        <option value="0">all time</option>
      </select>
    </label>
  </div>
</header>

<div class="total-banner">
  <div class="stat"><div class="n" id="stat-calls">—</div><div class="lbl">P25 calls</div></div>
  <div class="stat"><div class="n" id="stat-tgs">—</div><div class="lbl">unique TGs</div></div>
  <div class="stat"><div class="n" id="stat-rids">—</div><div class="lbl">unique RIDs</div></div>
  <div class="stat"><div class="n" id="stat-alerts">—</div><div class="lbl">alerts fired</div></div>
  <div class="stat"><div class="n" id="stat-words">—</div><div class="lbl">words transcribed</div></div>
</div>

<main>
  <div class="panel">
    <h2>Top talkgroups</h2>
    <div id="top-tgs">loading…</div>
  </div>

  <div class="panel">
    <h2>Activity by hour of day (local)</h2>
    <div class="heatmap" id="hourly-heat"></div>
    <div class="hrlabels" id="hourly-labels"></div>
    <div class="meta">Brightness = call volume. Peak hours show when this band is busiest.</div>
  </div>

  <div class="panel">
    <h2>Watchlist alert leaderboard</h2>
    <div id="alert-board">loading…</div>
  </div>

  <div class="panel">
    <h2>Recent alerts</h2>
    <div id="recent-alerts">loading…</div>
  </div>

  <div class="panel">
    <h2>Top active radios (RID)</h2>
    <div id="top-rids">loading…</div>
  </div>

  <div class="panel">
    <h2>Frequency hotspots</h2>
    <div id="top-freqs">loading…</div>
  </div>

  <div class="panel">
    <h2>Category breakdown</h2>
    <div id="categories">loading…</div>
  </div>

  <div class="panel">
    <h2>Geo hotspots (most-mentioned places)</h2>
    <div id="geo-hotspots">loading…</div>
  </div>

  <div class="panel" style="grid-column: 1 / -1">
    <h2>Top transcript words (word cloud)</h2>
    <div class="word-cloud" id="word-cloud">loading…</div>
    <div class="meta">Stopwords filtered. Larger = more frequent. Reveals what dispatch is actually talking about.</div>
  </div>
</main>

<script>
const params = new URLSearchParams(location.search);
const hParam = params.get("h") || "24";
document.getElementById("window-select").value = hParam;

function fmtAgo(ts) {
  if (!ts) return "—";
  const a = Date.now()/1000 - ts;
  if (a < 60) return Math.floor(a) + "s";
  if (a < 3600) return Math.floor(a/60) + "m";
  if (a < 86400) return Math.floor(a/3600) + "h";
  return Math.floor(a/86400) + "d";
}
function bar(items, key="count", label="label", limit=15) {
  if (!items || items.length === 0) return '<div class="meta">(no data)</div>';
  const max = Math.max(...items.map(i => i[key] || 0));
  return items.slice(0, limit).map(i => {
    const pct = max > 0 ? (i[key] / max * 100).toFixed(0) : 0;
    const lbl = i[label] !== undefined ? i[label] : (i.tg_name || i.rid || i.word || i.freq_mhz || "?");
    return '<div class="row"><span class="label">' + escapeHtml(String(lbl)) + '</span><span class="count">' + i[key] + '</span></div>'
         + '<div class="bar" style="width:' + pct + '%"></div>';
  }).join('');
}
function escapeHtml(s) {
  if (s == null) return '';
  return String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
}

async function load() {
  const r = await fetch("/api/insights?window_h=" + hParam);
  const d = await r.json();

  document.getElementById("stat-calls").textContent = d.total_calls || 0;
  document.getElementById("stat-tgs").textContent = (d.top_tgs || []).length === 15 ? "15+" : (d.top_tgs || []).length;
  document.getElementById("stat-rids").textContent = (d.top_rids || []).length === 10 ? "10+" : (d.top_rids || []).length;
  const alertTotal = (d.alert_severities || []).reduce((a, b) => a + b.count, 0);
  document.getElementById("stat-alerts").textContent = alertTotal;
  const wordTotal = (d.top_words || []).reduce((a, b) => a + b.count, 0);
  document.getElementById("stat-words").textContent = wordTotal.toLocaleString();

  // Top TGs
  document.getElementById("top-tgs").innerHTML = bar(d.top_tgs || [], "count", "tg_name", 15);

  // Hourly heatmap
  const hourly = {};
  (d.hourly || []).forEach(h => hourly[h.hour] = h.count);
  const maxHour = Math.max(...Object.values(hourly), 1);
  let heatHtml = '', lblHtml = '';
  for (let h = 0; h < 24; h++) {
    const c = hourly[h] || 0;
    const intensity = c / maxHour;
    const color = 'rgba(0,255,102,' + (0.05 + intensity * 0.85) + ')';
    heatHtml += '<div class="hr" style="background:' + color + '" title="' + h + ':00 — ' + c + ' calls">' + (c > 0 ? c : '') + '</div>';
    lblHtml += '<div>' + h + '</div>';
  }
  document.getElementById("hourly-heat").innerHTML = heatHtml;
  document.getElementById("hourly-labels").innerHTML = lblHtml;

  // Alert leaderboard
  document.getElementById("alert-board").innerHTML = (d.watchlist_leaderboard || []).map(a => {
    return '<div class="row"><span class="label">' + escapeHtml(a.rule) + (a.last_hit_ts ? ' <span class="meta">(' + fmtAgo(a.last_hit_ts) + ' ago)</span>' : '') + '</span><span class="count">' + a.hits + '</span></div>';
  }).join('') || '<div class="meta">(no watchlist hits)</div>';

  // Recent alerts
  document.getElementById("recent-alerts").innerHTML = (d.recent_alerts || []).map(a => {
    return '<div class="alert-row">'
         + '<span class="meta">' + fmtAgo(a.ts) + ' ago</span>'
         + '<span class="sev ' + (a.severity || 'low') + '">' + (a.severity || '?').toUpperCase() + '</span>'
         + '<span>' + escapeHtml(a.text || '') + (a.rules ? ' <span class="meta">[' + escapeHtml(a.rules) + ']</span>' : '') + '</span>'
         + '</div>';
  }).join('') || '<div class="meta">(no recent alerts)</div>';

  // Top RIDs
  document.getElementById("top-rids").innerHTML = bar(d.top_rids || [], "count", "rid", 10);

  // Top freqs (format MHz)
  document.getElementById("top-freqs").innerHTML = bar((d.top_freqs || []).map(f => ({...f, label: f.freq_mhz + ' MHz'})), "count", "label", 12);

  // Categories
  document.getElementById("categories").innerHTML = bar(d.categories || [], "count", "category", 10);

  // Geo hotspots
  document.getElementById("geo-hotspots").innerHTML = bar(d.geo_hotspots || [], "count", "label", 15);

  // Word cloud (size by frequency)
  const words = d.top_words || [];
  if (words.length === 0) {
    document.getElementById("word-cloud").innerHTML = '<div class="meta">(no transcribed words in this window)</div>';
  } else {
    const max = words[0].count;
    document.getElementById("word-cloud").innerHTML = words.map(w => {
      const size = Math.max(1, Math.min(5, Math.ceil(w.count / max * 5)));
      return '<span class="w s' + size + '" title="' + w.count + ' occurrences">' + escapeHtml(w.word) + '</span>';
    }).join('');
  }
}
load();
setInterval(load, 60000);
</script>
</body></html>
"""



def create_app(registry: ToolRegistry, coordinator: SdrCoordinator) -> FastAPI:
    from fastapi.staticfiles import StaticFiles
    app = FastAPI(title="ScanPi")

    # Profile + transcription target API at /v1/profile/*
    try:
        from .api_profile import router as profile_router
        app.include_router(profile_router)
    except Exception:
        log.exception("profile router failed to mount; continuing")

    static_dir = Path(__file__).parent / "web"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.get("/favicon.svg", include_in_schema=False)
    def favicon():
        from fastapi.responses import FileResponse
        f = static_dir / "favicon.svg"
        if f.exists():
            return FileResponse(f, media_type="image/svg+xml")

    @app.get("/", response_class=HTMLResponse)
    def dashboard():
        return _render_shell("Dashboard", DASHBOARD_BODY)

    @app.get("/api/aircraft")
    def aircraft():
        """Proxy /run/readsb/aircraft.json so the dashboard can show ADS-B
        without cross-port CORS. Returns the file as-is if present, or an
        empty aircraft list if pingusb-bridge / readsb isn't running on
        this host."""
        from fastapi.responses import JSONResponse
        for p in (Path("/run/readsb/aircraft.json"), Path("/run/dump1090-fa/aircraft.json")):
            try:
                if p.exists():
                    return JSONResponse(content=__import__("json").loads(p.read_text()))
            except Exception:
                pass
        return {"now": __import__("time").time(), "messages": 0, "aircraft": []}

    @app.get("/tuner", response_class=HTMLResponse)
    def tuner():
        return _render_shell("Tuner", TUNER_BODY)

    @app.get("/settings", response_class=HTMLResponse)
    def settings():
        f = static_dir / "settings.html"
        if f.exists():
            return f.read_text(encoding="utf-8")
        raise HTTPException(404)

    @app.get("/api/tools")
    def list_tools():
        return {
            "tools": [
                {
                    "id": t.id, "name": t.name, "description": t.description,
                    "needs_sdr": t.needs_sdr,
                    "status": _status_dict(t.status()),
                    "summary": t.summary(),
                }
                for t in registry.all()
            ]
        }

    @app.get("/api/coordinator/status")
    def coord_status():
        return {"active": coordinator.active}

    @app.post("/api/coordinator/activate")
    def coord_activate(body: dict):
        tid = body.get("tool_id")
        if not tid:
            raise HTTPException(400, "tool_id required")
        try:
            coordinator.activate(tid)
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"active": coordinator.active}

    @app.post("/api/coordinator/deactivate")
    def coord_deactivate():
        coordinator.deactivate()
        return {"active": coordinator.active}

    # ------------------------------------------------------------- engagement
    # Per docs/architecture-vision.md §3, item #2: collect play / skip /
    # star events from the dashboard player so the NUC's ranker has signal
    # to learn from. Returns 204 even on validation failure — engagement
    # is fire-and-forget telemetry, not a critical write path.
    @app.post("/v1/engagement", status_code=204)
    def engagement_record(body: dict):
        from fastapi.responses import Response as _R
        from .engagement import log_event as _log_event
        try:
            tool = str(body.get("tool", "") or "")
            event = str(body.get("event", "") or "")
            call_id = body.get("call_id")
            tg_name = body.get("tg_name")
            duration_s = body.get("duration_s")
            if duration_s is not None:
                try:
                    duration_s = float(duration_s)
                except (TypeError, ValueError):
                    duration_s = None
            _log_event(
                tool=tool, call_id=call_id, event=event,
                tg_name=tg_name, duration_s=duration_s,
            )
        except Exception:
            log.exception("engagement endpoint swallowed error")
        return _R(status_code=204)

    @app.get("/tools/{tool_id}/", response_class=HTMLResponse)
    def tool_page(tool_id: str):
        tool = registry.get(tool_id)
        if not tool:
            raise HTTPException(404, f"unknown tool: {tool_id}")
        page = tool.page_html()
        if page is None:
            return _render_shell(tool.name, f"<p><em>{tool.name} has no UI page.</em></p>")
        return page

    @app.get("/tools/{tool_id}", include_in_schema=False)
    def tool_page_redirect(tool_id: str):
        return RedirectResponse(url=f"/tools/{tool_id}/")

    # Mount each tool's APIRouter at /tools/<id>/api
    for tool in registry.all():
        router = tool.api_router()
        if router is not None:
            app.include_router(router, prefix=f"/tools/{tool.id}/api")

    @app.get("/api/health")
    def health():
        import socket as _sock
        return {
            "status": "ok",
            "tools": [t.id for t in registry.all()],
            "active_sdr": coordinator.active,
            "host": _sock.gethostname().split(".", 1)[0],  # dashboard needs this to key canonical lookups
        }

    # ---------------------------------------------------------------- federation
    #
    # mDNS peer discovery + mosquitto bridge auto-config. Per docs/federation.md,
    # every failure here is logged and swallowed so the rest of scanpi-v3 keeps
    # running standalone if the LAN / zeroconf / /etc/mosquitto isn't available.

    _bridge_task: dict = {"task": None}
    _correlator_state: dict = {"correlator": None, "client": None,
                                "prune_task": None}

    @app.get("/api/peers")
    def list_peers():
        """All currently-discovered scanpi peers on the LAN/Tailscale.

        Returns an empty list when discovery never started or no peers are
        visible — never 5xx."""
        try:
            peers = [p.to_dict() for p in federation_discovery.list_peers()]
        except Exception:   # noqa: BLE001 — must not 500 even if discovery exploded
            log.exception("/api/peers failed; returning empty list")
            peers = []
        return {
            "peers": peers,
            "count": len(peers),
            "discovery_running": federation_discovery.is_running(),
            "bridge_enabled": federation_bridge.enabled(),
            "correlator_running": (
                _correlator_state["correlator"] is not None
                and _correlator_state["correlator"].is_running()
            ),
        }

    @app.get("/api/federation/canonical_calls")
    def canonical_calls(since_s: float = 300.0):
        """Recent canonical (cross-node merged) P25 calls.

        Each record contains the canonical_call summary plus the list of
        per-node captures contributing to it. Returns an empty list when
        the correlator isn't running — never 5xx.
        """
        c = _correlator_state["correlator"]
        if c is None:
            return {
                "canonical_calls": [],
                "count": 0,
                "correlator_running": False,
                "since_s": since_s,
            }
        try:
            recs = c.recent_canonical(since_s=float(since_s))
        except Exception:   # noqa: BLE001
            log.exception("/api/federation/canonical_calls failed")
            recs = []
        return {
            "canonical_calls": recs,
            "count": len(recs),
            "correlator_running": c.is_running(),
            "since_s": since_s,
            "stats": c.stats(),
        }

    @app.get("/api/devices")
    def own_devices():
        """Local rtl_433-decoded consumer devices (TPMS, weather, etc.).
        Each scanpi running rtl_433 maintains /run/rtl433/devices.json."""
        import json as _json
        try:
            with open("/run/rtl433/devices.json", "rb") as fh:
                return _json.loads(fh.read())
        except Exception:
            return {"now": 0, "device_count": 0, "devices": []}

    @app.get("/api/federation/devices")
    def federation_devices():
        """Aggregate rtl_433 device sightings across self + peers. Each device
        record carries its source_host so the map can color by which scanpi heard it."""
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        self_host = _socket.gethostname().split(".", 1)[0]
        results: dict = {}
        try:
            local = own_devices()
            results[self_host] = {"count": local.get("device_count", 0),
                                   "devices": local.get("devices", [])}
        except Exception:
            results[self_host] = {"count": 0, "devices": []}
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            host = getattr(p, "host", "?")
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            if not ip:
                continue
            try:
                req = _ur.Request(f"http://{ip}:{port}/api/devices",
                                  headers={"User-Agent": "scanpi-fed-devices/1"})
                with _ur.urlopen(req, timeout=4) as resp:
                    body = _json.loads(resp.read())
                results[host] = {"count": body.get("device_count", 0),
                                  "devices": body.get("devices", [])}
            except (_ue.URLError, OSError, ValueError):
                results[host] = {"count": 0, "devices": []}
        total = sum(r["count"] for r in results.values())
        return {"nodes": results, "total_devices": total, "node_count": len(results)}

    @app.get("/api/meshtastic")
    def own_meshtastic():
        """Local Meshtastic nodes seen via the RAK4631 USB bridge.
        Read from /run/meshtastic/nodes.json maintained by meshtastic-bridge."""
        import json as _json
        try:
            with open("/run/meshtastic/nodes.json", "rb") as fh:
                return _json.loads(fh.read())
        except Exception:
            return {"now": 0, "node_count": 0, "via_host": "", "nodes": []}

    @app.get("/api/federation/meshtastic")
    def federation_meshtastic():
        """Aggregate Meshtastic node table across self + peers. Each node only
        has ONE source of truth (the scanpi that bridged it via USB), but every
        peer can serve up its own bridge's nodes — federation lets the map see
        all of them on every node's UI."""
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        self_host = _socket.gethostname().split(".", 1)[0]
        all_nodes: dict = {}
        try:
            local = own_meshtastic()
            for n in local.get("nodes", []):
                all_nodes[n["id"]] = n
        except Exception:
            pass
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            if not ip:
                continue
            url = f"http://{ip}:{port}/api/meshtastic"
            try:
                req = _ur.Request(url, headers={"User-Agent": "scanpi-fed-mesh/1"})
                with _ur.urlopen(req, timeout=4) as resp:
                    body = _json.loads(resp.read())
                for n in body.get("nodes", []):
                    # Last bridge wins if duplicated (shouldn't normally happen)
                    existing = all_nodes.get(n["id"])
                    if existing is None or n.get("last_seen", 0) > existing.get("last_seen", 0):
                        all_nodes[n["id"]] = n
            except (_ue.URLError, OSError, ValueError):
                pass
        return {
            "node_count": len(all_nodes),
            "nodes": list(all_nodes.values()),
        }

    @app.get("/api/federation/ships")
    def federation_ships():
        """Aggregate AIS ship positions across self + peers. Reads
        /run/ais/ships.json on each node (written by ais-aggregator service
        when rtl_ais is running)."""
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        self_host = _socket.gethostname().split(".", 1)[0]
        results: dict = {}
        try:
            with open("/run/ais/ships.json", "rb") as fh:
                data = _json.loads(fh.read())
            results[self_host] = {"count": data.get("ship_count", 0),
                                   "ships": data.get("ships", [])[:100],
                                   "error": None}
        except Exception as e:
            results[self_host] = {"count": 0, "ships": [], "error": str(e)[:80]}
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            host = getattr(p, "host", "?")
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            if not ip:
                continue
            url = f"http://{ip}:{port}/api/ships"
            try:
                req = _ur.Request(url, headers={"User-Agent": "scanpi-fed-ships/1"})
                with _ur.urlopen(req, timeout=4) as resp:
                    body = _json.loads(resp.read())
                results[host] = {"count": body.get("ship_count", 0),
                                  "ships": body.get("ships", [])[:100],
                                  "error": None}
            except (_ue.URLError, OSError, ValueError) as e:
                results[host] = {"count": 0, "ships": [], "error": str(e)[:80]}
        total = sum(r["count"] for r in results.values())
        return {"nodes": results, "total_ships": total, "node_count": len(results)}

    @app.get("/api/ships")
    def own_ships():
        """Local ship list from /run/ais/ships.json (rtl_ais + aggregator)."""
        import json as _json
        try:
            with open("/run/ais/ships.json", "rb") as fh:
                return _json.loads(fh.read())
        except Exception:
            return {"now": 0, "ship_count": 0, "ships": []}

    @app.get("/api/federation/peers_geo")
    def federation_peers_geo():
        """Each node's geographic location for map plotting. Lat/lon comes
        from the geo profile's default_center on each node (each pi knows
        where it is via its own config). Self is included with self=true."""
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        from .profile import get as _pget
        self_host = _socket.gethostname().split(".", 1)[0]
        center = _pget("geo.default_center", [None, None]) or [None, None]
        tools = [t.id for t in registry.all()]
        results = [{
            "host": self_host,
            "self": True,
            "lat": center[0] if len(center) > 0 else None,
            "lon": center[1] if len(center) > 1 else None,
            "ip": "127.0.0.1",
            "port": 8080,
            "tools": tools,
            "dashboard_url": f"http://{self_host}.local/",
            "last_seen": __import__("time").time(),
        }]
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            host = getattr(p, "host", "?")
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            lat = lon = None
            if ip:
                try:
                    req = _ur.Request(f"http://{ip}:{port}/api/location",
                                      headers={"User-Agent": "scanpi-fed-geo/1"})
                    with _ur.urlopen(req, timeout=3) as resp:
                        loc = _json.loads(resp.read())
                    lat = loc.get("lat")
                    lon = loc.get("lon")
                except Exception:
                    pass
            results.append({
                "host": host,
                "self": False,
                "lat": lat,
                "lon": lon,
                "ip": ip,
                "port": port,
                "tools": getattr(p, "tools", []) or [],
                "dashboard_url": getattr(p, "dashboard_url", None),
                "last_seen": getattr(p, "last_seen", 0),
            })
        return {"nodes": results, "count": len(results)}

    @app.get("/api/location")
    def own_location():
        """This node's geographic location from profile. Used by peers'
        federation_peers_geo to plot us on their maps."""
        from .profile import get as _pget
        center = _pget("geo.default_center", [None, None]) or [None, None]
        return {
            "lat": center[0] if len(center) > 0 else None,
            "lon": center[1] if len(center) > 1 else None,
        }

    @app.get("/api/insights")
    def own_insights(window_h: float = 24.0):
        """Aggregate learnings from this node's historical data — top TGs,
        top RIDs, hourly activity, alert leaderboard, severity distribution,
        most-mentioned locations. Powers the /insights page.

        window_h limits to the last N hours (default 24). Set to 0 for all-time.
        """
        import sqlite3 as _sql
        import time as _time
        import os as _os
        from collections import Counter
        result = {"window_h": window_h, "now": _time.time()}

        # Resolve DB paths (scanpi default is ~/scanpi/<name>.db)
        from pathlib import Path
        scanpi_root = Path(_os.path.expanduser("~/scanpi"))
        op25_db = scanpi_root / "op25.db"
        alerts_db = scanpi_root / "alerts.db"
        geo_db = scanpi_root / "geo.db"

        cutoff = (_time.time() - window_h * 3600) if window_h > 0 else 0.0
        win_clause = "WHERE start_ts >= ?" if window_h > 0 else "WHERE 1"
        win_args = (cutoff,) if window_h > 0 else ()

        # ---- P25 stats ----
        try:
            c = _sql.connect(f"file:{op25_db}?mode=ro", uri=True)
            c.row_factory = _sql.Row
            # Total calls in window
            total = c.execute(f"SELECT COUNT(*) FROM p25_calls {win_clause}", win_args).fetchone()[0]
            result["total_calls"] = total
            # Top TGs
            rows = c.execute(
                f"SELECT tgid, tg_name, COUNT(*) as n FROM p25_calls {win_clause} "
                f"GROUP BY tgid ORDER BY n DESC LIMIT 15", win_args
            ).fetchall()
            result["top_tgs"] = [{"tgid": r["tgid"], "tg_name": r["tg_name"] or f"TG-{r['tgid']}",
                                  "count": r["n"]} for r in rows]
            # Top RIDs (radios)
            rows = c.execute(
                f"SELECT rid, COUNT(*) as n FROM p25_calls {win_clause} AND rid > 0 "
                f"GROUP BY rid ORDER BY n DESC LIMIT 10", win_args
            ).fetchall()
            result["top_rids"] = [{"rid": r["rid"], "count": r["n"]} for r in rows]
            # Category distribution
            rows = c.execute(
                f"SELECT COALESCE(category,'other') as cat, COUNT(*) as n FROM p25_calls "
                f"{win_clause} GROUP BY cat ORDER BY n DESC", win_args
            ).fetchall()
            result["categories"] = [{"category": r["cat"], "count": r["n"]} for r in rows]
            # Hourly heatmap (call counts per hour-of-day, 24 buckets)
            rows = c.execute(
                f"SELECT CAST(strftime('%H', start_ts, 'unixepoch', 'localtime') AS INT) as h, "
                f"COUNT(*) as n FROM p25_calls {win_clause} GROUP BY h ORDER BY h", win_args
            ).fetchall()
            result["hourly"] = [{"hour": r["h"], "count": r["n"]} for r in rows]
            # Frequency distribution (control channels + voice)
            rows = c.execute(
                f"SELECT freq_mhz, COUNT(*) as n FROM p25_calls {win_clause} "
                f"GROUP BY freq_mhz ORDER BY n DESC LIMIT 12", win_args
            ).fetchall()
            result["top_freqs"] = [{"freq_mhz": r["freq_mhz"], "count": r["n"]} for r in rows]
            # Top transcript keywords (simple word frequency, skipping fillers)
            STOP = set(("the a an i you he she it we they to of for on in at and or but is "
                        "are was were be been have has had do does did will would can could "
                        "this that these those my your his her its our their me him us them "
                        "with from by as so if not no yes okay ok yeah uh um").split())
            text_rows = c.execute(
                f"SELECT transcript FROM p25_calls {win_clause} AND transcript IS NOT NULL "
                f"AND length(transcript) > 5 LIMIT 5000", win_args
            ).fetchall()
            wc = Counter()
            for r in text_rows:
                for word in (r["transcript"] or "").lower().split():
                    w = "".join(ch for ch in word if ch.isalnum())
                    if w and len(w) >= 3 and w not in STOP and not w.isdigit():
                        wc[w] += 1
            result["top_words"] = [{"word": w, "count": n} for w, n in wc.most_common(30)]
            # Alert kinds within OP25 calls
            rows = c.execute(
                f"SELECT alert_kind, COUNT(*) as n FROM p25_calls {win_clause} "
                f"AND alert_kind IS NOT NULL AND alert_kind != '' "
                f"GROUP BY alert_kind ORDER BY n DESC", win_args
            ).fetchall()
            result["op25_alert_kinds"] = [{"kind": r["alert_kind"], "count": r["n"]} for r in rows]
            c.close()
        except Exception as e:
            result["op25_error"] = str(e)[:120]

        # ---- Alerts watchlist stats ----
        try:
            c = _sql.connect(f"file:{alerts_db}?mode=ro", uri=True)
            c.row_factory = _sql.Row
            rows = c.execute(
                "SELECT rule_name, hit_count, last_hit_ts FROM watchlist_history "
                "ORDER BY hit_count DESC LIMIT 20"
            ).fetchall()
            result["watchlist_leaderboard"] = [
                {"rule": r["rule_name"], "hits": r["hit_count"],
                 "last_hit_ts": r["last_hit_ts"]} for r in rows
            ]
            # Severity distribution in window
            rows = c.execute(
                "SELECT severity, COUNT(*) as n FROM alerts WHERE ts >= ? "
                "GROUP BY severity ORDER BY n DESC",
                (cutoff,)
            ).fetchall() if window_h > 0 else c.execute(
                "SELECT severity, COUNT(*) as n FROM alerts GROUP BY severity ORDER BY n DESC"
            ).fetchall()
            result["alert_severities"] = [{"severity": r["severity"], "count": r["n"]} for r in rows]
            # Recent alerts (most recent 15)
            rows = c.execute(
                "SELECT ts, source, severity, rules_matched, transcript FROM alerts "
                "ORDER BY ts DESC LIMIT 15"
            ).fetchall()
            result["recent_alerts"] = [
                {"ts": r["ts"], "source": r["source"], "severity": r["severity"],
                 "rules": r["rules_matched"], "text": (r["transcript"] or "")[:140]}
                for r in rows
            ]
            c.close()
        except Exception as e:
            result["alerts_error"] = str(e)[:120]

        # ---- Geo pin hotspots ----
        try:
            c = _sql.connect(f"file:{geo_db}?mode=ro", uri=True)
            c.row_factory = _sql.Row
            rows = c.execute(
                "SELECT COALESCE(label, '?') as label, COUNT(*) as n FROM pins "
                f"WHERE ts >= ? GROUP BY label ORDER BY n DESC LIMIT 15",
                (cutoff,)
            ).fetchall() if window_h > 0 else c.execute(
                "SELECT COALESCE(label, '?') as label, COUNT(*) as n FROM pins "
                "GROUP BY label ORDER BY n DESC LIMIT 15"
            ).fetchall()
            result["geo_hotspots"] = [{"label": r["label"], "count": r["n"]} for r in rows]
            c.close()
        except Exception as e:
            result["geo_error"] = str(e)[:120]

        return result

    @app.get("/insights", response_class=HTMLResponse)
    def insights_page():
        """Renders the insights / analytics page."""
        return _INSIGHTS_PAGE_HTML

    @app.get("/api/lband")
    def own_lband():
        """L-band SDR decode pipeline status — rotator state, IQ files,
        decoder install status, sample of decoded output per decoder.
        Powers the /lband tab. Reads from /var/log/lband/ and /run/lband/."""
        import json as _json
        import os as _os
        import shutil as _shutil
        import subprocess as _sp
        from pathlib import Path
        log_dir = Path("/var/log/lband")
        result = {
            "rotator_running": _os.system("systemctl is-active lband-rotator >/dev/null 2>&1") == 0,
            "current_slot": None,
            "files": [],
            "decoders": {},
        }
        # Files in log dir
        if log_dir.exists():
            for f in sorted(log_dir.glob("*")):
                try:
                    st = f.stat()
                    result["files"].append({
                        "name": f.name,
                        "size_mb": round(st.st_size / 1_000_000, 2),
                        "modified": st.st_mtime,
                    })
                except Exception:
                    pass
        # Current rotator slot — from MQTT retain or last log line
        try:
            for line in reversed((log_dir / "rotator.log").read_text().splitlines()):
                if "slot" in line and "freq=" in line:
                    result["current_slot"] = line.strip()[:200]
                    break
        except Exception:
            pass
        # Decoder install status
        for name, binary in [
            ("iridium-extractor", "iridium-extractor"),
            ("JAERO", "/home/t4/JAERO/JAERO/JAERO"),
            ("Scytale-C", "Scytale-C"),
            ("rtl_power", "rtl_power"),
            ("rtl_sdr", "rtl_sdr"),
        ]:
            # If absolute path given, just check it exists; else use which
            if binary.startswith("/"):
                path = binary if _os.path.exists(binary) else None
            else:
                path = _shutil.which(binary)
            result["decoders"][name] = {
                "installed": path is not None,
                "path": path,
            }
        # Check if JAERO VNC server is running
        try:
            import subprocess
            r = subprocess.run(["ss", "-tln"], capture_output=True, text=True, timeout=2)
            if ":5910" in r.stdout:
                result["jaero_vnc_running"] = True
                result["jaero_vnc_port"] = 5910
            else:
                result["jaero_vnc_running"] = False
        except Exception:
            result["jaero_vnc_running"] = False
        # Iridium stats — tail of stats log if it exists
        try:
            stats_file = log_dir / "iridium-stats.log"
            if stats_file.exists():
                lines = stats_file.read_text().splitlines()
                # Find last line with rate info
                for line in reversed(lines):
                    if "ok:" in line and "i:" in line:
                        result["iridium_last_stats"] = line.strip()[:200]
                        break
        except Exception:
            pass
        # Decoded bits file size
        try:
            bits_file = log_dir / "iridium-decoded.bits"
            if bits_file.exists():
                lines = sum(1 for _ in bits_file.open())
                result["iridium_decoded_frames"] = lines
        except Exception:
            pass
        return result

    @app.get("/lband", response_class=HTMLResponse)
    def lband_page():
        """L-band decode pipeline status + sample decoded output."""
        return _LBAND_PAGE_HTML

    @app.get("/api/rf_activity")
    def own_rf_activity():
        """Universal RF activity snapshot for the heatmap layer.

        Surfaces every signal this node is currently receiving — ADS-B
        aircraft (1090 MHz at their own position), AIS ships (162 MHz
        at their position), HackRF channels with open squelch (at our
        location), OP25 active control channel, ysone ISM hits.

        Each item: {lat, lon, freq_hz, rssi_dbm, type, label, ts}
        """
        import json as _json
        import time as _time
        from .profile import get as _pget
        center = _pget("geo.default_center", [None, None]) or [None, None]
        self_lat = center[0] if len(center) > 0 else None
        self_lon = center[1] if len(center) > 1 else None
        items: list = []

        # --- ADS-B aircraft (their own positions, 1090 MHz) ---
        try:
            with open("/run/readsb/aircraft.json", "rb") as fh:
                ac_data = _json.loads(fh.read())
            for a in (ac_data.get("aircraft") or []):
                if a.get("lat") is None or a.get("lon") is None:
                    continue
                items.append({
                    "lat": a["lat"], "lon": a["lon"],
                    "freq_hz": 1090_000_000,
                    "rssi_dbm": a.get("rssi"),
                    "type": "adsb",
                    "label": (a.get("flight") or a.get("hex") or "").strip(),
                })
        except Exception:
            pass

        # --- AIS ships (their own positions, ~162 MHz) ---
        try:
            with open("/run/ais/ships.json", "rb") as fh:
                ais_data = _json.loads(fh.read())
            for s in (ais_data.get("ships") or []):
                if s.get("lat") is None or s.get("lon") is None:
                    continue
                items.append({
                    "lat": s["lat"], "lon": s["lon"],
                    "freq_hz": 162_000_000,
                    "rssi_dbm": -30,
                    "type": "ais",
                    "label": (s.get("name") or f"MMSI {s.get('mmsi')}"),
                })
        except Exception:
            pass

        # --- HackRF active channels (at our receiver location) ---
        # Pull channels via local self-call to the HackRF tool's own API.
        if self_lat is not None and registry.get("hackrf") is not None:
            try:
                import urllib.request as _u
                import urllib.error as _ue
                with _u.urlopen("http://127.0.0.1:8080/tools/hackrf/api/channels",
                                timeout=2) as r:
                    ch_resp = _json.loads(r.read())
            except (_ue.URLError, OSError, ValueError):
                # Try the NUC's port too — same self-call pattern, different port
                try:
                    with _u.urlopen("http://127.0.0.1:8090/tools/hackrf/api/channels",
                                    timeout=2) as r:
                        ch_resp = _json.loads(r.read())
                except Exception:
                    ch_resp = {}
            for ch in (ch_resp.get("channels") or []):
                rssi = ch.get("last_rssi")
                squelch = ch.get("squelch_db", -25)
                if rssi is None or rssi < squelch - 5:
                    continue
                items.append({
                    "lat": self_lat, "lon": self_lon,
                    "freq_hz": ch.get("freq_hz"),
                    "rssi_dbm": rssi,
                    "type": "hackrf",
                    "label": ch.get("name", "?"),
                })

        # --- OP25 active (just the CC) ---
        op25 = registry.get("op25")
        if op25 is not None and self_lat is not None:
            try:
                st = op25.status() if hasattr(op25, "status") else None
                msg = (st.message if st else "") or ""
                # Parse "cc 773.93125 MHz" out of the status message
                import re
                m = re.search(r"cc\s+([\d.]+)\s*MHz", msg)
                if m:
                    cc_mhz = float(m.group(1))
                    items.append({
                        "lat": self_lat, "lon": self_lon,
                        "freq_hz": int(cc_mhz * 1_000_000),
                        "rssi_dbm": -25,
                        "type": "p25",
                        "label": f"P25 CC {cc_mhz} MHz",
                    })
            except Exception:
                pass

        # --- ysone (YS1 ISM sweep) — surface configured band as a marker ---
        ysone = registry.get("ysone")
        if ysone is not None and self_lat is not None:
            try:
                st = ysone.status() if hasattr(ysone, "status") else None
                if st and st.running:
                    extra = (st.extra or {})
                    start = float(extra.get("start_mhz", 915.0))
                    stop = float(extra.get("stop_mhz", 915.0))
                    items.append({
                        "lat": self_lat, "lon": self_lon,
                        "freq_hz": int(((start + stop) / 2) * 1_000_000),
                        "rssi_dbm": float(extra.get("threshold_dbm", -70)),
                        "type": "ysone",
                        "label": f"ISM sweep {start:.0f}-{stop:.0f} MHz",
                    })
            except Exception:
                pass

        return {
            "now": _time.time(),
            "source_host": __import__("socket").gethostname().split(".", 1)[0],
            "count": len(items),
            "items": items[:300],
        }

    @app.get("/api/federation/rf_activity")
    def federation_rf_activity():
        """Aggregate /api/rf_activity from self + all peers. Heatmap consumer."""
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        self_host = _socket.gethostname().split(".", 1)[0]
        nodes: dict = {}
        try:
            nodes[self_host] = own_rf_activity().get("items", [])
        except Exception:
            nodes[self_host] = []
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            host = getattr(p, "host", "?")
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            if not ip:
                continue
            url = f"http://{ip}:{port}/api/rf_activity"
            try:
                req = _ur.Request(url, headers={"User-Agent": "scanpi-fed-rf/1"})
                with _ur.urlopen(req, timeout=4) as resp:
                    body = _json.loads(resp.read())
                nodes[host] = body.get("items", [])
            except (_ue.URLError, OSError, ValueError):
                nodes[host] = []
        total = sum(len(v) for v in nodes.values())
        return {"nodes": nodes, "total_items": total, "node_count": len(nodes)}

    @app.get("/api/federation/aircraft")
    def federation_aircraft():
        """Aggregate ADS-B aircraft across self + all federation peers.

        Fetches each peer's /api/aircraft over Tailscale and merges. Used by
        the NUC fleet manager view so a user can see all family ADS-B coverage
        in one place. Best-effort: a slow/down peer becomes an empty entry,
        the response never 5xxs.
        """
        import socket as _socket
        import urllib.request as _ur
        import urllib.error as _ue
        import json as _json
        self_host = _socket.gethostname().split(".", 1)[0]
        results: dict = {}
        # Self first.
        try:
            with open("/run/readsb/aircraft.json", "rb") as fh:
                data = _json.loads(fh.read())
            ac = [a for a in (data.get("aircraft") or []) if a.get("lat") is not None]
            results[self_host] = {"count": len(ac), "aircraft": ac[:50], "error": None}
        except Exception as e:
            results[self_host] = {"count": 0, "aircraft": [], "error": str(e)[:80]}
        # Peers.
        try:
            peers = federation_discovery.list_peers()
        except Exception:
            peers = []
        for p in peers:
            host = getattr(p, "host", None) or "?"
            ip = getattr(p, "ip", None)
            port = getattr(p, "port", 8080)
            if not ip:
                results[host] = {"count": 0, "aircraft": [], "error": "no ip"}
                continue
            url = f"http://{ip}:{port}/api/aircraft"
            try:
                req = _ur.Request(url, headers={"User-Agent": "scanpi-fed-aircraft/1"})
                with _ur.urlopen(req, timeout=4) as resp:
                    body = _json.loads(resp.read())
                ac = [a for a in (body.get("aircraft") or []) if a.get("lat") is not None]
                results[host] = {"count": len(ac), "aircraft": ac[:50], "error": None}
            except (_ue.URLError, OSError, ValueError) as e:
                results[host] = {"count": 0, "aircraft": [], "error": str(e)[:80]}
        total = sum(r["count"] for r in results.values())
        return {"nodes": results, "total_aircraft": total, "node_count": len(results)}

    @app.on_event("startup")
    async def _federation_startup():
        import asyncio as _asyncio
        import socket as _socket

        # Discover the host's tool ids so peers know what we offer.
        tool_ids = [t.id for t in registry.all()]
        host = _socket.gethostname().split(".", 1)[0]
        try:
            from . import __version__ as _ver
        except Exception:
            _ver = ""
        meta = federation_discovery.AppMeta(
            host=host,
            port=8080,
            tools=tool_ids,
            role="pi",
            version=_ver,
            dashboard_url=f"http://{host}.local:8080/",
        )
        # Manual peer seeds (Tailscale MagicDNS names for cross-LAN federation
        # — mDNS is link-local and won't reach peers across separate physical
        # LANs even if they share a tailnet).
        try:
            from .profile import get as _profile_get
            _manual_peers = list(_profile_get("federation.peers", []) or [])
        except Exception:
            _manual_peers = []
        try:
            federation_discovery.start(_asyncio.get_event_loop(), meta,
                                       manual_peers=_manual_peers)
        except Exception:   # noqa: BLE001
            log.exception("federation discovery failed to start; continuing without it")
        # Start the bridge sync background task — polls list_peers() every
        # 10s and reconciles /etc/mosquitto/conf.d/peer-<host>.conf entries.
        try:
            loop = _asyncio.get_event_loop()
            _bridge_task["task"] = loop.create_task(
                federation_bridge.run_sync_loop(
                    federation_discovery.list_peers,
                    interval_s=10.0,
                )
            )
        except Exception:   # noqa: BLE001
            log.exception("federation bridge sync failed to start; continuing without it")

        # ------------------------------------------------------------------
        # Cross-node P25 correlator (architecture-vision.md item #1).
        # Subscribes to scanpi/+/op25/call/# on the LOCAL mosquitto broker.
        # The federation/bridge.py module is what makes peer messages arrive
        # on the local broker. If mosquitto isn't reachable we gracefully
        # disable — scanpi-v3 keeps running standalone.
        try:
            client = federation_correlator.make_local_mqtt_client()
            if client is None:
                log.info("correlator: local mosquitto unavailable; cross-node "
                         "correlation disabled (this is fine for standalone)")
            else:
                c = federation_correlator.Correlator(source_host=host)

                def _on_canonical(key: str, record: dict) -> None:
                    # Re-publish merged record so any peer browsing
                    # scanpi/+/op25/canonical_call/# sees the convergence.
                    federation_correlator.publish_canonical(
                        client, host, key, record,
                    )

                if c.start(client, on_canonical=_on_canonical):
                    _correlator_state["correlator"] = c
                    _correlator_state["client"] = client
                    # Periodic prune so memory stays bounded (10 min default).
                    async def _prune_loop():
                        try:
                            while True:
                                await _asyncio.sleep(60.0)
                                try:
                                    c.prune_old()
                                except Exception:   # noqa: BLE001
                                    log.exception("correlator prune failed; continuing")
                        except _asyncio.CancelledError:
                            pass

                    _correlator_state["prune_task"] = loop.create_task(_prune_loop())
                    log.info("federation correlator started")
                else:
                    log.warning("correlator failed to subscribe; disabling "
                                "(local mosquitto broker may have rejected the subscription)")
                    try:
                        client.loop_stop()
                        client.disconnect()
                    except Exception:   # noqa: BLE001
                        pass
        except Exception:   # noqa: BLE001
            log.exception("federation correlator failed to start; continuing without it")

    @app.on_event("shutdown")
    async def _federation_shutdown():
        t = _bridge_task.get("task")
        if t is not None:
            try:
                t.cancel()
            except Exception:   # noqa: BLE001
                pass
        # Correlator: prune task -> correlator stop -> disconnect client.
        pt = _correlator_state.get("prune_task")
        if pt is not None:
            try:
                pt.cancel()
            except Exception:   # noqa: BLE001
                pass
        c = _correlator_state.get("correlator")
        if c is not None:
            try:
                c.stop()
            except Exception:   # noqa: BLE001
                log.exception("correlator stop failed")
        cli = _correlator_state.get("client")
        if cli is not None:
            try:
                cli.loop_stop()
                cli.disconnect()
            except Exception:   # noqa: BLE001
                log.debug("correlator mqtt disconnect failed", exc_info=True)
        try:
            federation_discovery.stop()
        except Exception:   # noqa: BLE001
            log.exception("federation discovery stop failed")

    return app


def _status_dict(status) -> dict:
    return {
        "running": status.running, "healthy": status.healthy,
        "last_activity_ts": status.last_activity_ts,
        "message": status.message, "extra": status.extra,
    }


# ---------------------------------------------------------------- runner


def run_v3(host: str = "0.0.0.0", port: int = 8080,
           data_dir: Path | None = None):
    """Build registry with available tools, wire coordinator, start server."""
    import uvicorn
    from .tools.gmrs import GmrsTool
    from .tools.op25 import OP25Tool
    from .tools.ysone import YardstickTool

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )
    data_dir = data_dir or (Path.home() / "scanpi")
    data_dir.mkdir(parents=True, exist_ok=True)

    # Load active profile (lite vs full) — drives feature flags in every tool.
    try:
        from . import profile as _profile
        _profile.load_profile()
        log.info("profile %r loaded", _profile.get("profile.name", "?"))
    except Exception:
        log.exception("profile loading failed; falling back to defaults")

    registry = ToolRegistry()
    # Pin each RTL-SDR tool to a specific stick by serial so coordinator
    # treats them as distinct devices (→ parallel operation).
    # If the user has only one RTL-SDR, the 'rtl=serial=XXX' arg still works
    # when the serial matches the sole device; it falls back to rtl=0 if
    # we override via env SCANPI_GMRS_SDR / SCANPI_OP25_SDR / etc.
    import os as _os
    gmrs_sdr = _os.environ.get("SCANPI_GMRS_SDR", "numchan=1 rtl=00000001")
    op25_config = _os.environ.get("SCANPI_OP25_CONFIG", "clmrn_cfg_sdr1.json")
    registry.register(GmrsTool(config={
        "data_dir": str(data_dir),
        "sdr_args": gmrs_sdr,
        "sdr_device": 0,
        "gain": float(_os.environ.get("SCANPI_GMRS_GAIN", 32.0)),
        "squelch_db": float(_os.environ.get("SCANPI_GMRS_SQUELCH", -50.0)),
    }))
    registry.register(OP25Tool(config={
        "data_dir": str(data_dir),
        "op25_config": op25_config,
        "sdr_device": 1,   # different device_index → runs in parallel with GMRS
    }))
    # YS1 is on its own USB device (sdr_device=100) → coordinator treats
    # it as a separate radio, runs in parallel with an RTL-SDR tool.
    try:
        registry.register(YardstickTool(config={"data_dir": str(data_dir)}))
    except Exception:
        log.exception("YardstickTool failed to register (YS1 not present?); skipping")

    # ---- v0.4.0 tools — non-SDR (auto-start) ----
    try:
        from .tools.search import SearchTool
        registry.register(SearchTool(config={"data_dir": str(data_dir)}))
    except Exception:
        log.exception("SearchTool failed to register; skipping")

    try:
        from .tools.alerts import AlertsTool
        registry.register(AlertsTool(config={"data_dir": str(data_dir)}))
    except Exception:
        log.exception("AlertsTool failed to register; skipping")

    try:
        from .tools.geo import GeoTool
        registry.register(GeoTool(config={"data_dir": str(data_dir)}))
    except Exception:
        log.exception("GeoTool failed to register; skipping")

    # ---- v0.4.0 tools — SDR-holding (HackRF, sdr_device=200) ----
    # Guarded heavily because GR import + HackRF presence are both optional.
    try:
        from .tools.hackrf import HackrfTool
        registry.register(HackrfTool(config={"data_dir": str(data_dir)}))
    except Exception:
        log.warning("HackrfTool failed to register (gnuradio missing or no HackRF?); skipping")

    coord = SdrCoordinator(registry, state_file=data_dir / "coordinator.json")
    coord.start_non_sdr_tools()
    coord.resume_last()

    def _shutdown(sig, frame):
        log.info("signal %s — shutting down", sig)
        coord.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGINT, _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    app = create_app(registry, coord)
    log.info("ScanPi v0.3 running at http://%s:%d/", host, port)
    uvicorn.run(app, host=host, port=port, log_level="warning")
