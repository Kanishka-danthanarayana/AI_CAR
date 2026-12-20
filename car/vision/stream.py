"""Live Wi-Fi MJPEG video streamer, telemetry dashboard, manual jog & AI chat API."""

from __future__ import annotations

import hashlib
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional

import cv2
import numpy as np

from car.audio.relay import AudioRelay
from car.vision.camera import CameraStream


_DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>AI Car · Mission Control</title>
  <style>
    :root {
      --bg: #0b0d11; --bg2: #0e1014; --card: #151920; --card2: #1a1f28; --field: #0b0d11;
      --border: #242a35; --border2: #2e3542; --text: #eef1f6; --muted: #8a93a6; --faint: #5c6476;
      --accent: #4c8dff; --accent2: #6ba1ff; --accent-soft: rgba(76,141,255,0.14);
      --ok: #22c55e; --ok-soft: rgba(34,197,94,0.13); --warn: #f5a524; --warn-soft: rgba(245,165,36,0.13);
      --danger: #ef4444; --danger-soft: rgba(239,68,68,0.14);
      --radius: 14px; --radius-sm: 9px;
      --shadow: 0 1px 0 rgba(255,255,255,0.03) inset, 0 10px 30px rgba(0,0,0,0.25);
    }
    * { box-sizing: border-box; }
    html, body { margin: 0; background: var(--bg); color: var(--text); height: 100dvh; overflow: hidden; }
    body {
      font-family: "Inter", "Segoe UI Variable", "Segoe UI", system-ui, -apple-system, sans-serif;
      font-size: 13px; -webkit-font-smoothing: antialiased; display: flex; flex-direction: column;
    }
    .num { font-variant-numeric: tabular-nums; }

    /* Top bar */
    .topbar {
      flex: none; z-index: 10; display: flex; align-items: center; gap: 10px;
      padding: 7px 14px; background: rgba(11,13,17,0.92); backdrop-filter: blur(10px);
      border-bottom: 1px solid var(--border);
    }
    .brand { display: flex; align-items: center; gap: 9px; margin-right: auto; }
    .logo {
      width: 28px; height: 28px; border-radius: 8px; background: var(--accent);
      display: grid; place-items: center; font-weight: 800; font-size: 12px; color: #fff; letter-spacing: 0.02em;
    }
    .brand h1 { font-size: 13.5px; margin: 0; font-weight: 700; letter-spacing: 0.01em; line-height: 1.1; }
    .brand small { display: block; color: var(--muted); font-size: 11px; }
    .chips { display: flex; gap: 6px; flex-wrap: wrap; align-items: center; }
    .pill {
      display: inline-flex; align-items: center; gap: 5px; padding: 4px 9px; border-radius: 999px;
      font-size: 11.5px; font-weight: 600; background: var(--card); border: 1px solid var(--border); color: var(--text);
      white-space: nowrap;
    }
    .pill .k { color: var(--muted); font-weight: 500; }
    .pill[data-tone="ok"] { background: var(--ok-soft); border-color: rgba(34,197,94,0.35); color: #86efac; }
    .pill[data-tone="warn"] { background: var(--warn-soft); border-color: rgba(245,165,36,0.35); color: #fcd27a; }
    .pill[data-tone="danger"] { background: var(--danger-soft); border-color: rgba(239,68,68,0.4); color: #fca5a5; }
    .dot { width: 7px; height: 7px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 0 3px rgba(34,197,94,0.18); }
    .dot.off { background: var(--danger); box-shadow: 0 0 0 3px rgba(239,68,68,0.18); }
    .estop-top {
      border: none; background: var(--danger); color: #fff; font-weight: 800; letter-spacing: 0.06em;
      padding: 7px 14px; border-radius: 8px; font-size: 11.5px; cursor: pointer;
      box-shadow: 0 0 0 1px rgba(255,255,255,0.08) inset, 0 4px 14px rgba(239,68,68,0.28);
    }
    .estop-top:hover { background: #f25a5a; }
    .estop-top:active { transform: translateY(1px); }

    /* Single-screen edge-to-edge cockpit layout */
    main {
      flex: 1; min-height: 0; width: 100%; padding: 6px 10px 8px;
      display: grid; gap: 8px; grid-template-columns: repeat(12, 1fr); grid-template-rows: minmax(0, 1.38fr) minmax(0, 1fr);
    }
    .span-5 { grid-column: span 5; } .span-4 { grid-column: span 4; } .span-3 { grid-column: span 3; }
    .telemetry { display: contents; }

    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 10px 12px;
      box-shadow: var(--shadow); min-width: 0; min-height: 0; display: flex; flex-direction: column; overflow: hidden;
    }
    .card-head { display: flex; align-items: center; gap: 8px; margin-bottom: 7px; flex: none; }
    .card-head h2 { font-size: 12.5px; margin: 0; font-weight: 700; letter-spacing: 0.01em; white-space: nowrap; }
    .card-head .sub { color: var(--muted); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .card-head .right { margin-left: auto; display: flex; gap: 5px; align-items: center; flex-wrap: nowrap; }
    .label { font-size: 10px; font-weight: 700; letter-spacing: 0.08em; text-transform: uppercase; color: var(--faint); }

    /* Buttons */
    button { font: inherit; cursor: pointer; user-select: none; touch-action: none; }
    .btn {
      border: 1px solid var(--border2); background: var(--card2); color: var(--text); border-radius: 8px;
      padding: 6px 10px; font-weight: 600; font-size: 12px; transition: background .12s, border-color .12s, color .12s; white-space: nowrap;
    }
    .btn:hover { background: #222834; border-color: #3a4252; }
    .btn:active { transform: translateY(1px); }
    .btn.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
    .btn.primary:hover { background: var(--accent2); border-color: var(--accent2); }
    .btn.ghost { background: transparent; border-color: transparent; color: var(--muted); }
    .btn.ghost:hover { background: var(--card2); color: var(--text); }
    .btn.sm { padding: 4px 8px; font-size: 11px; }
    .btn.danger { background: var(--danger-soft); border-color: rgba(239,68,68,0.35); color: #fca5a5; }

    /* Camera */
    .cam {
      position: relative; border-radius: 10px; overflow: hidden; background: #07080a;
      border: 1px solid var(--border); flex: 1; min-height: 0;
    }
    .cam img { width: 100%; height: 100%; display: block; object-fit: contain; }
    .cam .empty { position: absolute; inset: 0; display: none; place-items: center; text-align: center; color: var(--muted); }
    .cam.nosignal .empty { display: grid; }
    .cam.nosignal img { visibility: hidden; }
    .cam .empty b { display: block; color: var(--text); font-size: 14px; margin-bottom: 3px; }
    .hud { position: absolute; left: 8px; right: 8px; display: flex; gap: 6px; flex-wrap: wrap; pointer-events: none; }
    .hud.top { top: 8px; } .hud.bottom { bottom: 8px; }
    .hud .tag {
      background: rgba(10,12,16,0.72); backdrop-filter: blur(6px); border: 1px solid rgba(255,255,255,0.08);
      color: var(--text); font-size: 11px; font-weight: 600; padding: 3px 8px; border-radius: 999px;
    }
    .hud .live::before { content: ""; display: inline-block; width: 6px; height: 6px; border-radius: 50%; background: var(--danger); margin-right: 5px; vertical-align: 1px; }
    .hud .spacer { margin-left: auto; }
    .det { display: flex; gap: 5px; flex-wrap: wrap; }

    /* Chips (hardware, detections, devices) */
    .chipset { display: flex; flex-wrap: wrap; gap: 5px; overflow-y: auto; min-height: 0; align-content: flex-start; flex: 1; }
    .hw {
      display: inline-flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 500;
      padding: 4px 9px; border-radius: 999px; border: 1px solid var(--border); background: var(--field); color: var(--muted);
    }
    .hw::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--faint); flex: none; }
    .hw.on { color: var(--text); } .hw.on::before { background: var(--ok); }
    .hw.off::before { background: var(--warn); }
    .det .hw { background: rgba(10,12,16,0.72); border-color: rgba(255,255,255,0.08); backdrop-filter: blur(6px); font-size: 11px; }
    .hw .mini { border: 1px solid var(--border2); background: var(--card2); color: var(--text); border-radius: 5px; padding: 1px 6px; font-size: 10px; font-weight: 600; }
    .hw .mini:hover { border-color: var(--accent); }

    /* Stats */
    .stats { display: grid; grid-template-columns: repeat(2, 1fr); gap: 6px; }
    .stats.fill { flex: 1; grid-auto-rows: 1fr; }
    .stats.cols-3 { grid-template-columns: repeat(3, 1fr); }
    .stat { background: var(--field); border: 1px solid var(--border); border-radius: 8px; padding: 6px 10px; min-width: 0; display: flex; flex-direction: column; justify-content: center; }
    .stat .k { font-size: 9.5px; font-weight: 700; letter-spacing: 0.07em; text-transform: uppercase; color: var(--faint); }
    .stat .v { font-size: 14.5px; font-weight: 700; margin-top: 2px; font-variant-numeric: tabular-nums; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .stats.fill .stat .v { font-size: 16px; }
    .stats.fill .stat .v.small { font-size: 13px; }
    .stat .v.small { font-size: 12px; }
    .stat .v[data-tone="warn"] { color: var(--warn); } .stat .v[data-tone="danger"] { color: var(--danger); }
    .bar { height: 3px; border-radius: 99px; background: #1d222c; margin-top: 4px; overflow: hidden; }
    .bar > i { display: block; height: 100%; background: var(--accent); width: 0%; border-radius: 99px; transition: width .2s ease; }

    /* Drive panel */
    .seg { display: grid; grid-template-columns: repeat(4, 1fr); gap: 4px; padding: 4px; background: var(--field); border: 1px solid var(--border); border-radius: 9px; flex: none; }
    .seg button {
      border: none; background: transparent; color: var(--muted); padding: 7px 4px; border-radius: 6px;
      font-size: 11.5px; font-weight: 600; transition: background .12s, color .12s; white-space: nowrap;
    }
    .seg button:hover { color: var(--text); background: var(--card2); }
    .seg button.active { background: var(--accent); color: #fff; box-shadow: 0 3px 10px rgba(76,141,255,0.3); }
    .pad { display: grid; grid-template-columns: repeat(3, 1fr); grid-template-rows: repeat(3, 1fr); gap: 6px; max-width: 248px; width: 100%; margin: 8px auto 6px; flex: 1; min-height: 110px; }
    .jog-btn {
      height: 100%; min-height: 34px; border: 1px solid var(--border2); background: var(--card2); color: var(--text);
      border-radius: 10px; font-size: 18px; line-height: 1; display: grid; place-items: center; gap: 0;
      transition: background .08s, border-color .08s, transform .08s;
    }
    .jog-btn small { font-size: 8.5px; color: var(--faint); font-weight: 700; letter-spacing: 0.05em; }
    .jog-btn:hover { border-color: #3a4252; }
    .jog-btn.pressed { background: var(--accent); border-color: var(--accent2); color: #fff; transform: scale(0.97); box-shadow: 0 4px 14px rgba(76,141,255,0.35); }
    .jog-btn.pressed small { color: rgba(255,255,255,0.8); }
    .jog-btn.stop { background: var(--danger-soft); border-color: rgba(239,68,68,0.4); color: #fca5a5; font-size: 11px; font-weight: 800; letter-spacing: 0.06em; }
    .jog-btn.stop:hover { background: rgba(239,68,68,0.22); }
    .hint { font-size: 10.5px; color: var(--muted); text-align: center; flex: none; }
    kbd { font-family: inherit; font-size: 9.5px; font-weight: 700; padding: 1px 4px; border-radius: 4px; border: 1px solid var(--border2); background: var(--card2); color: var(--text); }
    .row { display: flex; align-items: center; gap: 6px; flex-wrap: nowrap; flex: none; }
    .row + .row { margin-top: 6px; }
    .divider { height: 1px; background: var(--border); margin: 6px 0; flex: none; }

    input[type=range] { -webkit-appearance: none; appearance: none; flex: 1; min-width: 70px; height: 4px; border-radius: 99px; background: #1d222c; outline: none; }
    input[type=range]::-webkit-slider-thumb { -webkit-appearance: none; width: 14px; height: 14px; border-radius: 50%; background: #fff; border: 3px solid var(--accent); cursor: pointer; }
    input[type=range]::-moz-range-thumb { width: 10px; height: 10px; border-radius: 50%; background: #fff; border: 3px solid var(--accent); cursor: pointer; }
    input[type=range]::-moz-range-progress { background: var(--accent); height: 4px; border-radius: 99px; }
    .switch { display: inline-flex; align-items: center; gap: 7px; color: var(--muted); font-size: 11px; cursor: pointer; user-select: none; }
    .switch input { display: none; }
    .switch .track { width: 30px; height: 17px; border-radius: 99px; background: #232935; border: 1px solid var(--border2); position: relative; transition: background .15s; flex: none; }
    .switch .track::after { content: ""; position: absolute; top: 2px; left: 2px; width: 11px; height: 11px; border-radius: 50%; background: var(--muted); transition: transform .15s, background .15s; }
    .switch input:checked + .track { background: var(--warn-soft); border-color: rgba(245,165,36,0.5); }
    .switch input:checked + .track::after { transform: translateX(13px); background: var(--warn); }

    input[type=text], select {
      background: var(--field); color: var(--text); border: 1px solid var(--border2); border-radius: 8px;
      padding: 6px 9px; font: inherit; font-size: 12px; outline: none; transition: border-color .12s, box-shadow .12s; min-width: 0;
    }
    input[type=text]:focus, select:focus { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }
    input::placeholder { color: var(--faint); }
    select { cursor: pointer; }
    .grow { flex: 1; }

    /* Assistant */
    .chat-box {
      background: var(--field); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px;
      flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 6px; font-size: 12.5px; line-height: 1.38;
    }
    .chat-box:empty::before { content: "Ask the car anything. Replies appear here."; color: var(--faint); margin: auto; }
    .msg-u, .msg-a { max-width: 86%; padding: 6px 10px; border-radius: 11px; }
    .msg-u { align-self: flex-end; background: var(--accent); color: #fff; border-bottom-right-radius: 4px; }
    .msg-a { align-self: flex-start; background: var(--card2); border: 1px solid var(--border); border-bottom-left-radius: 4px; }
    .msg-u b, .msg-a b { display: block; font-size: 9.5px; letter-spacing: 0.06em; text-transform: uppercase; opacity: 0.7; margin-bottom: 1px; }
    .tools { display: grid; grid-template-columns: 1.35fr 1fr; gap: 6px; margin-top: 6px; flex: none; }
    .tool { background: var(--field); border: 1px solid var(--border); border-radius: 9px; padding: 7px 9px; display: flex; flex-direction: column; justify-content: space-between; }
    .tool .row { margin-top: 5px; }
    .tool-head { display: flex; align-items: center; gap: 6px; }
    .tool-head .pill { margin-left: auto; padding: 2px 7px; font-size: 10.5px; }

    /* Live car top view */
    .carview {
      position: relative; border-radius: 10px; overflow: hidden; border: 1px solid var(--border); background: #0d1016;
      flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center;
    }
    .carview svg { display: block; height: 100%; width: auto; max-width: 100%; }
    .svgtxt { fill: #c9d1e0; font-size: 10px; font-weight: 700; font-family: inherit; }
    #carBody { transform-origin: 130px 155px; transition: transform .35s ease; }
    .wheel rect { fill: #0a0c10; stroke: #3a4252; stroke-width: 1.2; }
    .wheel line { stroke: #2a303c; stroke-width: 1.5; }
    .wheel.front { transition: transform .25s ease; }
    #door { transition: transform .4s ease; }
    #tofBeam, #tofBeamFL, #tofBeamFR, #tofBeamRL, #tofBeamRR, #beamL, #beamR, #speedLines { transition: opacity .3s, fill .3s; }
    #hlL, #hlR, #tlL, #tlR { transition: fill .2s; }
    .scanner { animation: kittScan 1.6s ease-in-out infinite alternate; }
    @keyframes kittScan { from { transform: translateX(0); } to { transform: translateX(40px); } }
    .blink { animation: blink .5s steps(1) infinite; }
    @keyframes blink { 50% { fill: #3a2a10; } }
    .carview.alert #bodyShell { stroke: var(--danger); animation: alertPulse .6s ease-in-out infinite alternate; }
    @keyframes alertPulse { to { stroke-width: 4; } }
    .car-banner { position: absolute; left: 8px; right: 8px; bottom: 26px; display: none; text-align: center; padding: 4px 8px;
      border-radius: 999px; font-size: 10.5px; font-weight: 700; background: var(--danger-soft); border: 1px solid rgba(239,68,68,0.45); color: #fca5a5; }
    .carview.alert .car-banner { display: block; }
    .carstats { display: grid; grid-template-columns: repeat(3, 1fr); gap: 5px; margin-top: 6px; flex: none; }
    .carstats > div { background: var(--field); border: 1px solid var(--border); border-radius: 8px; padding: 4px 7px; }
    .carstats .k { display: block; font-size: 9px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--faint); }
    .carstats b { font-size: 12px; }
    .modules-lbl { font-size: 9.5px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase; color: var(--faint); margin: 6px 0 4px; flex: none; }

    /* Responsive fallback on small screens / phones */
    @media (max-width: 1024px) {
      html, body { height: auto; overflow-y: auto; }
      .topbar { position: sticky; top: 0; flex-wrap: wrap; }
      main { flex: none; grid-template-columns: 1fr; grid-template-rows: auto; padding: 10px; }
      .span-5, .span-4, .span-3 { grid-column: span 1; }
      .cam { aspect-ratio: 16 / 9; min-height: 200px; }
      .chat-box { height: 220px; flex: none; }
      .tools { grid-template-columns: 1fr; }
      .carview svg { width: 100%; height: auto; max-height: 260px; }
      .pad { flex: none; grid-template-rows: none; }
      .jog-btn { aspect-ratio: 1 / 1; height: auto; }
      .stats.fill { flex: none; grid-auto-rows: auto; }
    }

    ::-webkit-scrollbar { width: 8px; height: 8px; }
    ::-webkit-scrollbar-thumb { background: #2a303c; border-radius: 99px; border: 2px solid transparent; background-clip: padding-box; }
    ::-webkit-scrollbar-track { background: transparent; }
  </style>
</head>
<body>
  <header class="topbar">
    <div class="brand">
      <div class="logo">AI</div>
      <div><h1>AI Car</h1><small>Mission control</small></div>
    </div>
    <div class="chips">
      <span class="pill"><span class="dot" id="connDot"></span><span id="connText">Connecting...</span></span>
      <span class="pill"><span class="k">Mode</span><span id="modePill">--</span></span>
      <span class="pill" id="safetyWrap"><span class="k">Safety</span><span id="safetyPill">--</span></span>
      <span class="pill" id="thermalPill"><span class="k">Temp</span><span id="thermalVal" class="num">--</span></span>
      <span class="pill" id="batteryPill"><span class="k">Batt</span><span id="batteryVal" class="num">--</span></span>
      <button class="pill" id="powerPill" onclick="cyclePower()" style="cursor:pointer;" title="Click to switch power profile (Auto / Eco / Performance)"><span class="k">Power</span><span id="powerVal">Auto</span></button>
      <button class="pill" id="brainPill" onclick="toggleBrain()" style="cursor:pointer;" title="Switch AI speed: Smart (1.5B) / Fast (0.5B)"><span class="k">AI</span><span id="brainVal">Smart</span></button>
      <a class="pill" href="/wiring" target="_blank" style="text-decoration:none;" title="Open interactive hardware wiring diagram">Wiring</a>
    </div>
    <button class="estop-top" onclick="sendEstop()">E-STOP</button>
  </header>

  <main>
    <!-- Top Row: Camera (4) | Bee Assistant (5) | Drive (3) -->
    <section class="card span-4">
      <div class="card-head">
        <h2>Live camera</h2><span class="sub">YOLO vision</span>
        <div class="right">
          <button class="btn sm" onclick="postApi('/api/camera_transform', {rotate_step:90})">90°</button>
          <button class="btn sm" onclick="postApi('/api/camera_transform', {toggle_flip_h:true})">Mirror</button>
          <button class="btn sm" onclick="postApi('/api/snapshot', {})" title="Save snapshot photo on car">Snap</button>
        </div>
      </div>
      <div class="cam" id="camWrap">
        <img id="camImg" src="/stream.mjpg" alt="Live camera stream" />
        <div class="empty"><div><b>No camera signal</b>Check the USB camera connection.</div></div>
        <div class="hud top">
          <span class="tag live" id="camLive">LIVE</span>
          <span class="tag spacer" id="camRotPill">Rot: --</span>
        </div>
        <div class="hud bottom"><div class="det" id="detGrid"></div></div>
      </div>
    </section>

    <section class="card span-5">
      <div class="card-head">
        <h2>Bee assistant</h2>
        <div class="right">
          <span class="pill" id="timersPill" style="display:none;"></span>
          <span class="pill" id="chatModePill" style="display:none;cursor:pointer;" onclick="postApi('/api/chat',{text:'stop chatting'})" title="Click to return to Bee wake-word mode" data-tone="ok">Chat: On</span>
          <button class="btn sm" id="spkBtn" onclick="toggleLaptopSpeaker()" title="Play the car's voice on this laptop too">Laptop speaker: Off</button>
          <button class="btn sm" id="micBtn" onclick="toggleLaptopMic()" title="Talk to the car through this laptop's microphone">Laptop mic: Off</button>
        </div>
      </div>
      <div class="chat-box" id="chatBox"></div>
      <div class="row" style="margin-top:6px;">
        <input id="chatText" type="text" class="grow" placeholder="Ask Bee, &quot;play ...&quot;, &quot;practice English&quot;, &quot;follow me&quot;..." onkeydown="if(event.key==='Enter')sendChat()" />
        <button class="btn primary" onclick="sendChat()">Ask</button>
        <button class="btn" onclick="speakText()">Speak</button>
      </div>
      <div class="tools">
        <div class="tool">
          <div class="tool-head"><span class="label">Music</span><span class="pill" id="musicStatus">Idle</span></div>
          <div class="row">
            <input id="songText" type="text" class="grow" placeholder="Song..." onkeydown="if(event.key==='Enter')playSong()" />
            <button class="btn sm" onclick="playSong()">Play</button>
            <button class="btn sm ghost" id="musicPauseBtn" onclick="postApi('/api/music', {action:'toggle_pause'})" disabled>Pause</button>
            <button class="btn sm ghost" onclick="postApi('/api/music', {action:'stop'})">Stop</button>
          </div>
          <div class="row" style="margin-top:4px;gap:6px;">
            <span class="sub" style="min-width:22px;">Vol</span>
            <input id="musicVolSlider" type="range" min="0" max="100" value="80" class="grow" oninput="setMusicVolume(this.value, false)" onchange="setMusicVolume(this.value, true)" />
            <span class="sub" id="musicVolTxt" style="min-width:30px;text-align:right;">80%</span>
          </div>
          <div id="musicBarWrap" style="display:none;margin-top:4px;">
            <div class="row" style="gap:6px;align-items:center;">
              <audio id="webMusicAudio" controls preload="auto" style="flex:1;min-width:110px;height:28px;"></audio>
              <button id="playPcBtn" class="btn sm primary" style="display:none;" onclick="forcePlayPcMusic()">&#9654; PC</button>
            </div>
            <div id="musicHint" class="hint" style="display:none;margin-top:2px;text-align:left;color:#fbbf24;"></div>
          </div>
        </div>
        <div class="tool">
          <div class="tool-head"><span class="label">Teacher</span><span class="pill" id="tutorStatus">Off</span></div>
          <div class="row">
            <input id="tutorText" type="text" class="grow" placeholder="English, Python..." />
            <button class="btn sm" onclick="startTutor()">Start</button>
            <button class="btn sm ghost" onclick="postApi('/api/tutor', {topic:''})">End</button>
          </div>
          <div class="row" style="margin-top:4px;gap:5px;">
            <button class="btn sm ghost" style="padding:3px 7px;border:1px solid var(--border);" onclick="postApi('/api/tutor',{topic:'English speaking'})">English</button>
            <button class="btn sm ghost" style="padding:3px 7px;border:1px solid var(--border);" onclick="postApi('/api/tutor',{topic:'Python'})">Python</button>
            <button class="btn sm ghost" style="padding:3px 7px;border:1px solid var(--border);" onclick="postApi('/api/tutor',{topic:'General knowledge quiz'})">Quiz</button>
          </div>
        </div>
      </div>
    </section>

    <section class="card span-3">
      <div class="card-head"><h2>Drive</h2><span class="sub">Modes &amp; jog</span></div>
      <div class="seg">
        <button id="btnIdle" onclick="setMode('idle')">Idle</button>
        <button id="btnManual" onclick="setMode('manual')">Manual</button>
        <button id="btnAuto" onclick="setMode('autonomous')">Auto AI</button>
        <button id="btnFollow" onclick="setMode('follow')">Follow</button>
        <button id="btnCome" onclick="postApi('/api/come_to_me', {})" title="Trace your phone Bluetooth signal and come find you">Come</button>
        <button id="btnGps" onclick="setMode('gps_follow')">GPS</button>
        <button id="btnSentry" onclick="setMode('sentry')">Sentry</button>
        <button onclick="sendEstop()" style="color:#fca5a5;">Stop</button>
      </div>

      <div class="pad">
        <button class="jog-btn" data-t="1" data-s="-0.8">&#8598;</button>
        <button class="jog-btn" data-t="1" data-s="0">&#8593;<small>W</small></button>
        <button class="jog-btn" data-t="1" data-s="0.8">&#8599;</button>
        <button class="jog-btn" data-t="0" data-s="-1">&#8592;<small>A</small></button>
        <button class="jog-btn stop" onclick="sendEstop()">STOP</button>
        <button class="jog-btn" data-t="0" data-s="1">&#8594;<small>D</small></button>
        <button class="jog-btn" data-t="-1" data-s="-0.8">&#8601;</button>
        <button class="jog-btn" data-t="-1" data-s="0">&#8595;<small>S</small></button>
        <button class="jog-btn" data-t="-1" data-s="0.8">&#8600;</button>
      </div>
      <div class="hint"><kbd>WASD</kbd> drive · <kbd>Space</kbd> stop · <kbd>O</kbd> door</div>

      <div class="divider"></div>
      <div class="row">
        <span class="label">Speed</span>
        <input id="speedSlider" type="range" min="20" max="100" value="55" oninput="speedLbl.textContent=this.value+'%'" onchange="postApi('/api/speed', {percent: Number(this.value)})" />
        <b id="speedLbl" class="num" style="width:36px;text-align:right;font-size:12px;">55%</b>
      </div>
      <div class="row">
        <label class="switch"><input id="safetyBypass" type="checkbox" onchange="postApi('/api/safety', {bypass: this.checked})" /><span class="track"></span>Bypass ToF safety</label>
        <button class="btn sm" id="btnHl" onclick="cycleHeadlights()" style="margin-left:auto;">HL: Auto</button>
        <button class="btn sm" id="btnHz" onclick="toggleHazard()">Haz</button>
        <button class="btn sm" id="btnUg" onclick="toggleUnderglow()">Glow</button>
      </div>
      <div class="divider"></div>
      <div class="row">
        <button class="btn sm" onclick="postApi('/api/door', {action:'toggle'})">Door</button>
        <button class="btn sm" onclick="postApi('/api/jog', {throttle:0, steer:0, hold_ms:300})">Center</button>
        <button class="btn sm" onclick="postApi('/api/beep', {})">Beep</button>
        <select id="moodSel" class="grow" onchange="postApi('/api/mood', {mood:this.value})">
          <option value="happy">Happy</option>
          <option value="curious">Curious</option>
          <option value="alert">Alert</option>
          <option value="listening">Listening</option>
          <option value="speaking">Speaking</option>
          <option value="sleeping">Sleeping</option>
        </select>
      </div>
    </section>

    <!-- Bottom Row: Sensors (3) | System & Modules (3) | GPS (3) | Audi RS7 (3) -->
    <div class="telemetry">
      <section class="card span-3">
        <div class="card-head"><h2>Sensors</h2><span class="sub">Distance &amp; motion</span></div>
        <div class="stats fill">
          <div class="stat"><div class="k">Front</div><div class="v" id="frontMm">--</div><div class="bar"><i id="frontBar"></i></div></div>
          <div class="stat"><div class="k">Cliff</div><div class="v" id="cliffMm">--</div><div class="bar"><i id="cliffBar"></i></div></div>
          <div class="stat"><div class="k">Front L / R</div><div class="v small" id="frontLrMm">--</div></div>
          <div class="stat"><div class="k">Rear L / R</div><div class="v small" id="rearLrMm">--</div></div>
          <div class="stat"><div class="k">Throttle</div><div class="v" id="thrVal">--</div></div>
          <div class="stat"><div class="k">Steering</div><div class="v" id="strVal">--</div></div>
          <div class="stat"><div class="k">Door</div><div class="v" id="doorVal">--</div></div>
          <div class="stat"><div class="k">Face mood</div><div class="v" id="moodVal">--</div></div>
        </div>
      </section>

      <section class="card span-3">
        <div class="card-head"><h2>System &amp; hardware</h2><span class="sub">Orange Pi</span></div>
        <div class="stats cols-3">
          <div class="stat"><div class="k">CPU</div><div class="v" id="cpuPct">--</div><div class="bar"><i id="cpuBar"></i></div></div>
          <div class="stat"><div class="k">CPU / NPU</div><div class="v small" id="temps">--</div></div>
          <div class="stat"><div class="k">Memory</div><div class="v small" id="ramVal">--</div><div class="bar"><i id="ramBar"></i></div></div>
          <div class="stat"><div class="k">Disk</div><div class="v small" id="diskVal">--</div></div>
          <div class="stat"><div class="k">Wi-Fi</div><div class="v small" id="wifiVal">--</div></div>
          <div class="stat"><div class="k">Uptime</div><div class="v small" id="uptimeVal">--</div></div>
        </div>
        <div class="modules-lbl">Modules &amp; AI</div>
        <div class="chipset" id="hwGrid"></div>
        <div id="homeSection" style="margin-top:6px;">
          <div class="modules-lbl" style="margin-top:0;">Smart home</div>
          <div class="chipset" id="homeDevices"></div>
        </div>
      </section>

      <section class="card span-3">
        <div class="card-head"><h2>GPS homing</h2><span class="sub" id="phoneLink">Phone beacon</span></div>
        <div class="stats fill">
          <div class="stat"><div class="k">Car fix</div><div class="v small" id="carGps">--</div></div>
          <div class="stat"><div class="k">Phone target</div><div class="v small" id="phoneGps">--</div></div>
          <div class="stat"><div class="k">Distance</div><div class="v small" id="gpsDist">--</div></div>
          <div class="stat"><div class="k">Heading</div><div class="v small" id="gpsHdg">--</div></div>
        </div>
        <div class="row" style="margin-top:8px;">
          <input id="wpLat" type="text" placeholder="Latitude" class="grow" />
          <input id="wpLon" type="text" placeholder="Longitude" class="grow" />
          <button class="btn sm primary" onclick="setManualWaypoint()">Set</button>
        </div>
      </section>

      <section class="card span-3">
        <div class="card-head"><h2>1:18 Audi RS7</h2><span class="sub" id="carCaption">Top view</span></div>
        <div class="carview" id="carView">
        <svg viewBox="0 0 260 300" aria-label="Live top view of the car">
          <defs>
            <linearGradient id="bodyGrad" x1="0" x2="1">
              <stop offset="0" stop-color="#1d2a44"/><stop offset="0.5" stop-color="#2f4a7a"/><stop offset="1" stop-color="#1d2a44"/>
            </linearGradient>
            <linearGradient id="glassGrad" x1="0" y1="0" x2="0" y2="1">
              <stop offset="0" stop-color="#9cc3ff" stop-opacity="0.55"/><stop offset="1" stop-color="#2a3b5c" stop-opacity="0.9"/>
            </linearGradient>
            <radialGradient id="beamGrad" cx="0.5" cy="1" r="1">
              <stop offset="0" stop-color="#fff6c8" stop-opacity="0.55"/><stop offset="1" stop-color="#fff6c8" stop-opacity="0"/>
            </radialGradient>
          </defs>
          <rect x="0" y="0" width="260" height="300" fill="#0d1016"/>
          <rect x="22" y="0" width="216" height="300" fill="#151922"/>
          <line class="lane" x1="22" y1="0" x2="22" y2="300" stroke="#3a4252" stroke-width="2"/>
          <line class="lane" x1="238" y1="0" x2="238" y2="300" stroke="#3a4252" stroke-width="2"/>
          <line class="dash" x1="40" y1="-40" x2="40" y2="340" stroke="#5c6476" stroke-width="3" stroke-dasharray="18 16"/>
          <line class="dash" x1="220" y1="-40" x2="220" y2="340" stroke="#5c6476" stroke-width="3" stroke-dasharray="18 16"/>
          <g id="speedLines" opacity="0" stroke="#8ab4ff" stroke-width="2" stroke-linecap="round">
            <line class="streak" x1="58" y1="0" x2="58" y2="40"/><line class="streak" x1="66" y1="0" x2="66" y2="26"/>
            <line class="streak" x1="194" y1="0" x2="194" y2="36"/><line class="streak" x1="202" y1="0" x2="202" y2="22"/>
          </g>

          <g id="carBody">
            <polygon id="beamL" points="98,52 72,0 116,0" fill="url(#beamGrad)" opacity="0"/>
            <polygon id="beamR" points="162,52 144,0 188,0" fill="url(#beamGrad)" opacity="0"/>
            <polygon id="tofBeamFL" points="88,54 52,22 78,12" fill="#22c55e" opacity="0"/>
            <polygon id="tofBeam" points="130,44 106,6 154,6" fill="#22c55e" opacity="0.18"/>
            <polygon id="tofBeamFR" points="172,54 182,12 208,22" fill="#22c55e" opacity="0"/>
            <polygon id="tofBeamRL" points="90,256 56,282 78,292" fill="#22c55e" opacity="0"/>
            <polygon id="tofBeamRR" points="170,256 182,292 204,282" fill="#22c55e" opacity="0"/>
            <text id="tofLabel" x="130" y="14" text-anchor="middle" class="svgtxt">--</text>

            <!-- RS7 Wide Stance Wheels -->
            <g class="wheel front" id="wFL" style="transform-origin:73px 95px"><rect x="64" y="75" width="18" height="40" rx="5"/><line x1="66" y1="86" x2="80" y2="86"/><line x1="66" y1="95" x2="80" y2="95"/><line x1="66" y1="104" x2="80" y2="104"/></g>
            <g class="wheel front" id="wFR" style="transform-origin:187px 95px"><rect x="178" y="75" width="18" height="40" rx="5"/><line x1="180" y1="86" x2="194" y2="86"/><line x1="180" y1="95" x2="194" y2="95"/><line x1="180" y1="104" x2="194" y2="104"/></g>
            <g class="wheel"><rect x="64" y="199" width="18" height="40" rx="5"/></g>
            <g class="wheel"><rect x="178" y="199" width="18" height="40" rx="5"/></g>

            <!-- Twin RS Oval Exhausts & Rear Carbon Diffuser -->
            <ellipse cx="101" cy="266" rx="9" ry="4" fill="#181c24" stroke="#64748b" stroke-width="1.2"/>
            <ellipse cx="159" cy="266" rx="9" ry="4" fill="#181c24" stroke="#64748b" stroke-width="1.2"/>
            <path d="M96 263 L164 263 L158 267 L102 267 Z" fill="#0b0e14" stroke="#334155" stroke-width="0.8"/>

            <!-- Audi RS7 Sportback Widebody Shell -->
            <path id="bodyShell"
              d="M 102 45 C 118 41, 142 41, 158 45
                 C 171 48, 179 58, 181 74
                 L 183 84 C 185 95, 185 106, 181 114
                 L 180 182 C 185 194, 185 210, 181 224
                 C 179 246, 172 259, 158 263
                 C 142 266, 118 266, 102 263
                 C 88 259, 81 246, 79 224
                 C 75 210, 75 194, 80 182
                 L 79 114 C 75 106, 75 95, 77 84
                 L 79 74 C 81 58, 89 48, 102 45 Z"
              fill="url(#bodyGrad)" stroke="#5b9bff" stroke-width="1.6"/>

            <!-- RS7 Singleframe Honeycomb Nose & Front Splitter -->
            <path d="M 105 46 L 155 46 L 148 56 L 112 56 Z" fill="#070a10" stroke="#3b4a66" stroke-width="0.9"/>
            <path d="M 88 53 L 103 52 L 101 60 L 85 59 Z" fill="#090d14"/>
            <path d="M 172 53 L 157 52 L 159 60 L 175 59 Z" fill="#090d14"/>

            <!-- Hood Power Domes & Character Creases -->
            <path d="M 103 62 L 113 108 M 157 62 L 147 108" stroke="#7eb3ff" stroke-opacity="0.32" stroke-width="1.1" fill="none"/>
            <path d="M 122 60 L 124 106 M 138 60 L 136 106" stroke="#8ec2ff" stroke-opacity="0.22" stroke-width="0.9" fill="none"/>

            <!-- Audi Four Rings Badge (Nose) -->
            <g stroke="#cbd5e1" stroke-width="0.9" fill="none" opacity="0.85">
              <circle cx="122.5" cy="59" r="2.2"/><circle cx="127.5" cy="59" r="2.2"/>
              <circle cx="132.5" cy="59" r="2.2"/><circle cx="137.5" cy="59" r="2.2"/>
            </g>

            <!-- Sportback Windshield, Panoramic Roof & Sweeping Fastback Hatch -->
            <path d="M 94 110 C 118 103, 142 103, 166 110 L 157 142 C 138 139, 122 139, 103 142 Z" fill="url(#glassGrad)" stroke="#4f74a8" stroke-width="0.8"/>
            <path d="M 103 144 C 122 141, 138 141, 157 144 L 153 198 C 138 201, 122 201, 107 198 Z" fill="#101828" stroke="#2d4774" stroke-width="1"/>
            <path d="M 107 200 C 122 203, 138 203, 153 200 L 161 236 C 141 243, 119 243, 99 236 Z" fill="url(#glassGrad)" opacity="0.85"/>

            <!-- Carbon RS Side Mirrors -->
            <path d="M 80 116 L 70 120 L 72 126 L 81 124 Z" fill="#1e293b" stroke="#64748b" stroke-width="0.8"/>
            <path d="M 180 116 L 190 120 L 188 126 L 179 124 Z" fill="#1e293b" stroke="#64748b" stroke-width="0.8"/>

            <!-- KITT Scanner Bar Inside RS7 Singleframe Grille -->
            <rect x="108" y="48" width="44" height="4.5" rx="2.2" fill="#05070a"/>
            <rect id="scanner" class="scanner" x="108" y="48" width="12" height="4.5" rx="2.2" fill="#ff2a2a"/>

            <!-- Matrix LED Headlights & Turn Indicators -->
            <path id="hlL" d="M 86 64 L 106 58 L 104 65 L 87 69 Z" fill="#3a4252"/>
            <path id="hlR" d="M 174 64 L 154 58 L 156 65 L 173 69 Z" fill="#3a4252"/>
            <circle id="indFL" cx="84" cy="70" r="2.8" fill="#3a2a10"/><circle id="indFR" cx="176" cy="70" r="2.8" fill="#3a2a10"/>
            <circle id="indRL" cx="86" cy="249" r="2.8" fill="#3a2a10"/><circle id="indRR" cx="174" cy="249" r="2.8" fill="#3a2a10"/>

            <!-- Signature RS7 Full-Width Rear Light Bar + Taillights -->
            <rect id="tlBar" x="110" y="255" width="40" height="3" rx="1.5" fill="#7f1d1d"/>
            <path id="tlL" d="M 88 253 L 112 255 L 110 259 L 89 258 Z" fill="#5a1414"/>
            <path id="tlR" d="M 172 253 L 148 255 L 150 259 L 171 258 Z" fill="#5a1414"/>

            <!-- Animated Right-Side Sportback Door -->
            <g id="door" style="transform-origin:180px 144px"><rect x="178" y="144" width="4" height="42" rx="2" fill="#6ba1ff"/></g>
          </g>
          <text id="rearTofLabel" x="130" y="279" text-anchor="middle" class="svgtxt"></text>
          <text id="cliffLabel" x="130" y="294" text-anchor="middle" class="svgtxt">--</text>
        </svg>
        <div class="car-banner" id="carBanner"></div>
      </div>
        <div class="carstats">
          <div><span class="k">Speed</span><b id="cvSpeed" class="num">0%</b></div>
          <div><span class="k">Steering</span><b id="cvSteer" class="num">Straight</b></div>
          <div><span class="k">Gear</span><b id="cvGear">P</b></div>
        </div>
      </section>
    </div>
  </main>

  <script>
    let activeJog = null;
    let jogTimer = null;
    const keysDown = new Set();

    async function postApi(url, payload) {
      try {
        const r = await fetch(url, {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify(payload || {})
        });
        return await r.json();
      } catch (e) { return null; }
    }

    function setMode(mode) { postApi('/api/mode', {mode}); }
    let curPowerProfile = 'auto', curBrain = 'smart', curLights = {headlights: 'auto', hazard: false, underglow: 'off'};
    function cyclePower() {
      const order = ['auto', 'eco', 'performance'];
      const next = order[(order.indexOf(curPowerProfile) + 1) % order.length];
      postApi('/api/power', {profile: next});
    }
    function toggleBrain() {
      postApi('/api/ai_model', {size: curBrain === 'fast' ? 'smart' : 'fast'});
    }
    function cycleHeadlights() {
      const order = ['auto', 'low', 'high', 'off'];
      const next = order[(order.indexOf(curLights.headlights) + 1) % order.length];
      postApi('/api/lights', {headlights: next});
    }
    function toggleHazard() { postApi('/api/lights', {hazard: !curLights.hazard}); }
    function toggleUnderglow() { postApi('/api/lights', {underglow: curLights.underglow === 'on' ? 'off' : 'on'}); }
    function sendEstop() { stopJog(); postApi('/api/estop', {}); }
    function speakText() {
      const el = document.getElementById('chatText');
      if (!el.value.trim()) return;
      postApi('/api/speak', {text: el.value.trim()});
      el.value = '';
    }
    function sendChat() {
      const el = document.getElementById('chatText');
      if (!el.value.trim()) return;
      postApi('/api/chat', {text: el.value.trim()});
      el.value = '';
    }
    function playSong() {
      unlockWebAudio();
      const el = document.getElementById('songText');
      const query = el.value.trim() || 'relaxing lofi chill beats';
      postApi('/api/music', {action:'play', query});
    }
    function startTutor() {
      const el = document.getElementById('tutorText');
      postApi('/api/tutor', {topic: el.value.trim() || 'English speaking'});
    }
    function setManualWaypoint() {
      const lat = Number(document.getElementById('wpLat').value);
      const lon = Number(document.getElementById('wpLon').value);
      if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
      postApi('/api/target_gps', {lat, lon, accuracy_m: 1});
    }

    function sendJogStep() {
      if (!activeJog) return;
      const spd = Number(document.getElementById('speedSlider').value) / 100.0;
      const bypass = document.getElementById('safetyBypass').checked;
      postApi('/api/jog', {
        throttle: activeJog.t * spd,
        steer: activeJog.s,
        hold_ms: 350,
        bypass_safety: bypass
      });
    }

    function startJog(t, s, btn) {
      activeJog = {t, s};
      document.querySelectorAll('.jog-btn').forEach(b => b.classList.remove('pressed'));
      if (btn) btn.classList.add('pressed');
      sendJogStep();
      if (!jogTimer) jogTimer = setInterval(sendJogStep, 140);
    }

    function stopJog() {
      if (jogTimer) { clearInterval(jogTimer); jogTimer = null; }
      if (activeJog) {
        activeJog = null;
        document.querySelectorAll('.jog-btn').forEach(b => b.classList.remove('pressed'));
        postApi('/api/jog', {throttle: 0, steer: 0, hold_ms: 250});
      }
    }

    document.querySelectorAll('.jog-btn[data-t]').forEach(btn => {
      const t = Number(btn.dataset.t), s = Number(btn.dataset.s);
      btn.addEventListener('pointerdown', e => { e.preventDefault(); startJog(t, s, btn); });
      btn.addEventListener('pointerup', stopJog);
      btn.addEventListener('pointerleave', stopJog);
      btn.addEventListener('pointercancel', stopJog);
    });
    window.addEventListener('blur', stopJog);

    function updateKeyboardJog() {
      let t = 0, s = 0;
      if (keysDown.has('w') || keysDown.has('arrowup')) t += 1;
      if (keysDown.has('s') || keysDown.has('arrowdown')) t -= 1;
      if (keysDown.has('a') || keysDown.has('arrowleft')) s -= 1;
      if (keysDown.has('d') || keysDown.has('arrowright')) s += 1;
      const padS = s === 0 ? 0 : (t === 0 ? s : s * 0.8);
      const btn = document.querySelector(`.jog-btn[data-t="${t}"][data-s="${padS}"]`);
      if (t !== 0 || s !== 0) startJog(t, s, btn);
      else stopJog();
    }

    window.addEventListener('keydown', e => {
      if (document.activeElement && ['INPUT', 'SELECT'].includes(document.activeElement.tagName)) return;
      const k = e.key.toLowerCase();
      if (k === ' ') { e.preventDefault(); sendEstop(); return; }
      if (k === 'o' && !e.repeat) { postApi('/api/door', {action: 'toggle'}); return; }
      if (['w','a','s','d','arrowup','arrowdown','arrowleft','arrowright'].includes(k)) {
        e.preventDefault();
        if (!keysDown.has(k)) { keysDown.add(k); updateKeyboardJog(); }
      }
    });

    window.addEventListener('keyup', e => {
      const k = e.key.toLowerCase();
      if (keysDown.delete(k)) updateKeyboardJog();
    });

    function fmtUptime(s) {
      const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
      return d ? `${d}d ${h}h ${m}m` : `${h}h ${m}m`;
    }

    function esc(s) {
      return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    function setHtml(el, html) {
      if (el._html === html) return false;
      el._html = html;
      el.innerHTML = html;
      return true;
    }

    function tempTone(t) { return t == null ? '' : (t >= 85 ? 'danger' : (t >= 72 ? 'warn' : '')); }

    function safetyTone(reason) {
      const r = String(reason || '');
      if (/^(OK|IDLE|MANUAL_READY|MANUAL_IDLE|SENTRY:WATCH)$/.test(r) || r.includes('LOCKED') && r.endsWith('OK')) return 'ok';
      if (/(CLIFF|OBS|FAULT|WATCHDOG|ESTOP|BYPASS)/.test(r)) return 'danger';
      if (/SLOW|SEARCH|SENTRY:PERSON/.test(r)) return 'warn';
      return '';
    }

    const modeNames = {idle: 'Idle', manual: 'Manual', autonomous: 'Auto AI', follow: 'Follow', come_to_me: 'Come to me', gps_follow: 'To GPS', sentry: 'Sentry'};
    phoneLink.innerHTML = `Phone beacon <a href="https://${esc(location.hostname)}:8443/phone" target="_blank" style="color:var(--accent);text-decoration:none;">https://${esc(location.hostname)}:8443/phone</a>`;

    const camImg = document.getElementById('camImg');
    const camWrap = document.getElementById('camWrap');
    let camRetryTimer = null, wasDisconnected = false;
    function reconnectCam(delayMs = 0) {
      if (camRetryTimer) { clearTimeout(camRetryTimer); camRetryTimer = null; }
      const go = () => { camRetryTimer = null; camImg.src = '/stream.mjpg?t=' + Date.now(); };
      if (delayMs > 0) camRetryTimer = setTimeout(go, delayMs); else go();
    }
    camImg.addEventListener('error', () => {
      camWrap.classList.add('nosignal');
      reconnectCam(2000);
    });
    camImg.addEventListener('load', () => {
      camWrap.classList.remove('nosignal');
      if (camRetryTimer) { clearTimeout(camRetryTimer); camRetryTimer = null; }
    });
    document.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'visible') reconnectCam(50);
    });

    let refreshBusy = false, curUiVer = null;
    async function refresh() {
      if (refreshBusy) return;
      refreshBusy = true;
      try {
        const r = await fetch('/api/status', {cache: 'no-store'});
        const d = await r.json();
        if (d.ui_ver) {
          if (curUiVer && d.ui_ver !== curUiVer) { location.reload(); return; }
          curUiVer = d.ui_ver;
        }
        if (wasDisconnected) { wasDisconnected = false; reconnectCam(100); }
        document.getElementById('connDot').className = 'dot';
        document.getElementById('connText').textContent = 'Online';

        modePill.textContent = modeNames[d.mode] || d.mode || '--';
        safetyPill.textContent = d.reason || '--';
        safetyWrap.dataset.tone = safetyTone(d.reason);
        btnIdle.classList.toggle('active', d.mode === 'idle');
        btnManual.classList.toggle('active', d.mode === 'manual');
        btnAuto.classList.toggle('active', d.mode === 'autonomous');
        btnFollow.classList.toggle('active', d.mode === 'follow');
        btnCome.classList.toggle('active', d.mode === 'come_to_me');
        btnGps.classList.toggle('active', d.mode === 'gps_follow');
        btnSentry.classList.toggle('active', d.mode === 'sentry');

        const th = d.thermal || {};
        thermalVal.textContent = th.temp_c != null ? `${Math.round(th.temp_c)}°C${th.throttled ? ' · cooling' : ''}` : '--';
        thermalPill.dataset.tone = th.throttled ? 'danger' : (tempTone(th.temp_c) || 'ok');

        const bat = d.battery || {};
        if (bat.percent != null) {
          batteryVal.textContent = `${bat.percent}% · ${Number(bat.voltage_v).toFixed(1)}V`;
          batteryPill.dataset.tone = bat.percent <= 20 ? 'danger' : (bat.percent <= 40 ? 'warn' : 'ok');
        } else {
          batteryVal.textContent = '--';
          batteryPill.dataset.tone = '';
        }

        const pwr = d.power || {};
        curPowerProfile = pwr.profile || 'auto';
        const pLabel = curPowerProfile === 'performance' ? 'Perf' : (curPowerProfile === 'eco' ? 'Eco' : (pwr.eco ? 'Auto · Eco' : 'Auto'));
        powerVal.textContent = pLabel;
        powerPill.dataset.tone = pwr.eco ? 'ok' : (curPowerProfile === 'performance' ? 'warn' : '');
        curBrain = d.ai_model || 'smart';
        brainVal.textContent = curBrain === 'fast' ? 'Fast 0.5B' : 'Smart 1.5B';
        if (d.lights) {
          curLights = d.lights;
          btnHl.textContent = 'HL: ' + (curLights.headlights || 'auto').replace(/^./, c => c.toUpperCase());
          btnHz.classList.toggle('primary', !!curLights.hazard);
          btnUg.classList.toggle('primary', curLights.underglow === 'on');
        }
        if (d.drive_speed != null && document.activeElement !== speedSlider) {
          const pct = Math.round(Number(d.drive_speed) * 100);
          speedSlider.value = pct;
          speedLbl.textContent = pct + '%';
        }
        if (d.safety_bypass != null) {
          safetyBypass.checked = !!d.safety_bypass;
        }
        if (d.mood && document.activeElement !== moodSel && [...moodSel.options].some(o => o.value === d.mood)) {
          moodSel.value = d.mood;
        }

        const g = d.gps || {};
        carGps.textContent = g.car_lat != null ? `${g.car_lat.toFixed(5)}, ${g.car_lon.toFixed(5)} (${g.sats ?? 0} sat)` : (g.has_fix === false ? 'No fix' : '--');
        phoneGps.textContent = g.target_lat != null ? `${g.target_lat.toFixed(5)}, ${g.target_lon.toFixed(5)}` : 'Waiting';
        gpsDist.textContent = g.distance_m != null ? `${g.distance_m.toFixed(1)} m @ ${Math.round(g.bearing_deg ?? 0)}°` : '--';
        gpsHdg.textContent = g.heading_deg != null ? `${Math.round(g.heading_deg)}°` : '--';

        const h = d.health || {};
        cpuPct.textContent = (h.cpu_percent ?? '--') + '%';
        cpuBar.style.width = Math.min(100, h.cpu_percent || 0) + '%';
        temps.textContent = `${h.cpu_temp_c ?? '--'}° / ${h.npu_temp_c ?? '--'}°C`;
        temps.dataset.tone = tempTone(Math.max(h.cpu_temp_c || 0, h.npu_temp_c || 0));
        ramVal.textContent = h.mem_total_mb != null ? `${(h.mem_used_mb / 1024).toFixed(1)} / ${(h.mem_total_mb / 1024).toFixed(1)} GB` : '--';
        ramBar.style.width = Math.min(100, h.mem_percent || 0) + '%';
        diskVal.textContent = `${h.disk_used_gb ?? '--'} / ${h.disk_total_gb ?? '--'} GB`;
        const w = h.wifi || {};
        wifiVal.textContent = w.rssi_dbm != null ? `${w.rssi_dbm} dBm` : (w.state || '--');
        uptimeVal.textContent = h.uptime_s != null ? fmtUptime(h.uptime_s) : '--';

        const fmtMm = v => v != null ? v + ' mm' : '--';
        frontMm.textContent = d.front_mm != null ? d.front_mm + ' mm' : 'N/A';
        frontBar.style.width = d.front_mm != null ? Math.min(100, (d.front_mm / 1000) * 100) + '%' : '0%';
        cliffMm.textContent = d.cliff_mm != null ? d.cliff_mm + ' mm' : 'N/A';
        cliffBar.style.width = d.cliff_mm != null ? Math.min(100, (d.cliff_mm / 300) * 100) + '%' : '0%';
        frontLrMm.textContent = (d.front_left_mm != null || d.front_right_mm != null)
          ? `${fmtMm(d.front_left_mm)} / ${fmtMm(d.front_right_mm)}` : 'N/A';
        rearLrMm.textContent = (d.rear_left_mm != null || d.rear_right_mm != null)
          ? `${fmtMm(d.rear_left_mm)} / ${fmtMm(d.rear_right_mm)}` : 'N/A';
        thrVal.textContent = d.throttle != null ? Math.round(d.throttle * 100) + '%' : '0%';
        strVal.textContent = d.steer != null ? Math.round(d.steer * 100) + '%' : '0%';
        doorVal.textContent = d.door_open ? 'Open' : 'Closed';
        moodVal.textContent = d.mood ? d.mood.charAt(0).toUpperCase() + d.mood.slice(1).replace('_', ' ') : '--';

        updateCar(d);
        const hw = d.hardware || {};
        camLive.textContent = hw.Camera === false ? 'NO CAMERA' : 'LIVE';
        camLive.classList.toggle('live', hw.Camera !== false);
        setHtml(hwGrid, Object.entries(hw).map(([k, ok]) =>
          `<span class="hw ${ok ? 'on' : 'off'}">${esc(k)}</span>`
        ).join(''));

        const dets = d.detections || [];
        const yoloMs = d.yolo_ms != null ? `${d.yolo_ms} ms` : 'idle';
        setHtml(detGrid, `<span class="hw on">YOLO ${yoloMs}</span>` +
          dets.map(x => `<span class="hw on">${esc(x.label)} ${Math.round(x.conf * 100)}%</span>`).join(''));

        const chat = d.chat_log || [];
        if (setHtml(chatBox, chat.map(m =>
          `<div class="${m.role === 'user' ? 'msg-u' : 'msg-a'}"><b>${esc(m.who)}</b>${esc(m.text)}</div>`
        ).join(''))) chatBox.scrollTop = chatBox.scrollHeight;

        const mus = d.music || {};
        const qSuffix = mus.queue_len ? ` (+${mus.queue_len})` : '';
        musicStatus.textContent = mus.playing
          ? `${mus.paused ? 'Paused' : 'Playing'}: ${(mus.title || '').slice(0, 22)}${qSuffix}`
          : (mus.queue_len ? `Queued: ${mus.queue_len}` : 'Idle');
        musicStatus.dataset.tone = mus.playing ? (mus.paused ? '' : 'ok') : '';
        chatModePill.style.display = d.chat_mode ? '' : 'none';
        if (d.timers > 0) {
          timersPill.style.display = '';
          timersPill.textContent = `${d.timers} timer${d.timers > 1 ? 's' : ''}`;
          timersPill.dataset.tone = 'warn';
        } else {
          timersPill.style.display = 'none';
        }
        syncWebMusic(mus);
        camRotPill.textContent = `${d.camera_rotation ?? 0}°${d.camera_flip_h ? ' · mirrored' : ''}`;
        const tut = d.tutor || {};
        tutorStatus.textContent = tut.active ? tut.topic : 'Off';
        tutorStatus.dataset.tone = tut.active ? 'ok' : '';
        homeSection.style.display = d.smarthome === null ? 'none' : '';
        const devs = d.smarthome || [];
        setHtml(homeDevices, devs.length ? devs.map(dv =>
          `<span class="hw ${dv.state ? 'on' : 'off'}" data-name="${esc(dv.name)}">` +
          `<b>${esc(dv.name)}</b>` +
          `<button class="mini" onclick="postApi('/api/smarthome',{name:this.parentNode.dataset.name,on:true})">On</button>` +
          `<button class="mini" onclick="postApi('/api/smarthome',{name:this.parentNode.dataset.name,on:false})">Off</button>` +
          `</span>`
        ).join('') : '<span class="hint" style="text-align:left;">No smart home devices configured.</span>');
      } catch (e) {
        wasDisconnected = true;
        document.getElementById('connDot').className = 'dot off';
        document.getElementById('connText').textContent = 'Disconnected';
      } finally {
        refreshBusy = false;
      }
    }
    // Live car top view: road scrolls with throttle, front wheels follow steering, lights show state
    const carAnim = {thr: 0, steer: 0, road: 0, streak: 0, last: performance.now()};
    const dashEls = document.querySelectorAll('#carView .dash');
    const streakEls = document.querySelectorAll('#carView .streak');
    function carFrame(now) {
      const dt = Math.min(0.1, (now - carAnim.last) / 1000);
      carAnim.last = now;
      const speed = carAnim.thr * 520;  // px/s; negative = reversing
      carAnim.road = (carAnim.road + speed * dt) % 34;
      dashEls.forEach(el => el.style.strokeDashoffset = -carAnim.road);
      carAnim.streak = (carAnim.streak + speed * 1.6 * dt + 340) % 340;
      streakEls.forEach((el, i) => el.setAttribute('transform', `translate(0 ${(carAnim.streak + i * 85) % 340 - 40})`));
      requestAnimationFrame(carFrame);
    }
    requestAnimationFrame(carFrame);

    function updateCar(d) {
      const thr = Math.max(-1, Math.min(1, Number(d.throttle) || 0));
      const steer = Math.max(-1, Math.min(1, Number(d.steer) || 0));
      carAnim.thr = thr; carAnim.steer = steer;
      const moving = Math.abs(thr) > 0.03, active = d.mode && d.mode !== 'idle';
      const deg = steer * 32;
      wFL.style.transform = wFR.style.transform = `rotate(${deg}deg)`;
      carBody.style.transform = `rotate(${(moving ? steer * Math.sign(thr) * 7 : 0).toFixed(1)}deg)`;
      speedLines.setAttribute('opacity', Math.max(0, (Math.abs(thr) - 0.25) / 0.6).toFixed(2));

      const lt = d.lights || {};
      const hlOn = lt.hl_pwm > 0 || (active && lt.headlights !== 'off');
      const hlHigh = lt.headlights === 'high';
      const hzBlink = !!lt.hazard;
      const ugOn = lt.ug_pwm > 0 || lt.underglow === 'on';
      hlL.style.fill = hlR.style.fill = hlOn ? (hlHigh ? '#ffffff' : '#fff6c8') : '#3a4252';
      beamL.setAttribute('opacity', hlOn && thr >= 0 ? (hlHigh ? 0.85 : 0.55) : 0);
      beamR.setAttribute('opacity', hlOn && thr >= 0 ? (hlHigh ? 0.85 : 0.55) : 0);
      bodyShell.style.filter = ugOn ? 'drop-shadow(0 0 8px rgba(76,141,255,0.75))' : '';
      const braking = (active && !moving) || lt.tl_pwm >= 200;
      tlL.style.fill = tlR.style.fill = thr < -0.03 ? '#f4f6fb' : (braking ? '#ff3b3b' : '#5a1414');
      tlBar.style.fill = braking ? '#ff3b3b' : (active || hlOn ? '#dc2626' : '#5a1414');
      const blinkL = hzBlink || steer < -0.25, blinkR = hzBlink || steer > 0.25;
      indFL.classList.toggle('blink', blinkL); indRL.classList.toggle('blink', blinkL);
      indFR.classList.toggle('blink', blinkR); indRR.classList.toggle('blink', blinkR);
      [indFL, indRL].forEach(el => el.style.fill = blinkL ? '#f5a524' : '#3a2a10');
      [indFR, indRR].forEach(el => el.style.fill = blinkR ? '#f5a524' : '#3a2a10');
      door.style.transform = d.door_open ? 'rotate(-65deg)' : 'rotate(0deg)';
      scanner.style.animationDuration = moving ? '0.7s' : (active ? '1.1s' : '1.8s');

      const tofTone = v => v == null ? '#5c6476' : (v < 160 ? '#ef4444' : (v < 320 ? '#f5a524' : '#22c55e'));
      const paintCornerBeam = (el, v, ox, oy, dx, dy) => {
        if (!el) return;
        if (v == null) { el.setAttribute('opacity', 0); return; }
        const len = Math.max(14, Math.min(36, v / 1000 * 36));
        const px = -dy * 0.34, py = dx * 0.34;
        const tx = ox + dx * len, ty = oy + dy * len;
        el.setAttribute('points', `${ox},${oy} ${(tx - px * len).toFixed(1)},${(ty - py * len).toFixed(1)} ${(tx + px * len).toFixed(1)},${(ty + py * len).toFixed(1)}`);
        el.style.fill = tofTone(v);
        el.setAttribute('opacity', v < 320 ? 0.6 : 0.28);
      };

      const fc = d.front_center_mm != null ? d.front_center_mm : d.front_mm;
      const f = d.front_mm;
      const len = fc == null ? 30 : Math.max(16, Math.min(44, fc / 1000 * 44));
      tofBeam.setAttribute('points', `130,46 ${130 - len * 0.55},${46 - len} ${130 + len * 0.55},${46 - len}`);
      tofBeam.style.fill = tofTone(fc);
      tofBeam.setAttribute('opacity', fc != null ? (fc < 320 ? 0.6 : 0.3) : (f == null ? 0.15 : 0));
      paintCornerBeam(tofBeamFL, d.front_left_mm, 88, 54, -0.68, -0.73);
      paintCornerBeam(tofBeamFR, d.front_right_mm, 172, 54, 0.68, -0.73);
      paintCornerBeam(tofBeamRL, d.rear_left_mm, 90, 256, -0.62, 0.78);
      paintCornerBeam(tofBeamRR, d.rear_right_mm, 170, 256, 0.62, 0.78);

      tofLabel.textContent = f == null ? 'Front: no sensor' : `Front ${f} mm`;
      tofLabel.setAttribute('y', 46 - len - 4 < 10 ? 10 : 46 - len - 4);
      rearTofLabel.textContent = d.rear_mm == null ? '' : `Rear ${d.rear_mm} mm`;
      cliffLabel.textContent = d.cliff_mm == null ? 'Cliff: no sensor' : `Cliff ${d.cliff_mm} mm`;

      const reason = String(d.reason || '');
      const alert = /(REAR|CLIFF|OBS|FAULT|WATCHDOG|ESTOP)/.test(reason) && !/OK$/.test(reason);
      carView.classList.toggle('alert', alert);
      carBanner.textContent = alert ? reason.replace(/_/g, ' ') : '';

      cvSpeed.textContent = `${Math.round(Math.abs(thr) * 100)}%`;
      cvSteer.textContent = Math.abs(steer) < 0.08 ? 'Straight' : `${steer < 0 ? 'Left' : 'Right'} ${Math.round(Math.abs(deg))}°`;
      cvGear.textContent = thr > 0.03 ? 'Drive' : (thr < -0.03 ? 'Reverse' : (active ? 'Neutral' : 'Park'));
      carCaption.textContent = `${modeNames[d.mode] || d.mode || '--'}${d.door_open ? ' · door open' : ''}`;
    }

    // Laptop speaker: play every clip + web music stream when Laptop speaker is On
    let laptopSpeakerOn = localStorage.getItem('laptopSpeaker') === '1';
    let audioCtx = null, audioSeq = -1, audioLoopRunning = false;
    let webMusicGen = 0, webMusicAutoTriedGen = 0, webMusicUnlocked = false, webMusicBlocked = false;
    let ttsDuckCount = 0, targetMusicVol = 0.8, lastServerPaused = false;
    const SILENT_WAV = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';
    const musicBarWrap = document.getElementById('musicBarWrap');
    const webMusicEl = document.getElementById('webMusicAudio');
    const playPcBtn = document.getElementById('playPcBtn');
    const musicHintEl = document.getElementById('musicHint');
    const musicPauseBtn = document.getElementById('musicPauseBtn');
    const musicVolSlider = document.getElementById('musicVolSlider');
    const musicVolTxt = document.getElementById('musicVolTxt');

    function applyMusicVolume() {
      if (!webMusicEl) return;
      webMusicEl.volume = Math.max(0, Math.min(1, ttsDuckCount > 0 ? targetMusicVol * 0.2 : targetMusicVol));
    }

    function setMusicVolume(val, commit) {
      const v = Math.max(0, Math.min(100, Number(val)));
      targetMusicVol = v / 100;
      if (musicVolTxt) musicVolTxt.textContent = `${Math.round(v)}%`;
      applyMusicVolume();
      if (commit) postApi('/api/music', {action:'volume', level: Math.round(v)});
    }

    function forcePlayPcMusic() {
      if (!webMusicEl) return;
      webMusicUnlocked = true;
      webMusicEl.muted = false;
      webMusicEl.play().then(() => {
        webMusicBlocked = false;
        if (playPcBtn) playPcBtn.style.display = 'none';
        if (musicHintEl) musicHintEl.style.display = 'none';
      }).catch(err => {
        if (musicHintEl) {
          musicHintEl.textContent = 'Browser audio error: ' + (err && err.message ? err.message : 'blocked');
          musicHintEl.style.display = 'block';
        }
      });
    }

    function ensureAudioCtx() {
      if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
      if (audioCtx.state === 'suspended') audioCtx.resume();
      return audioCtx;
    }

    function unlockWebAudio() {
      if (laptopSpeakerOn) ensureAudioCtx();
      if (!webMusicEl) return;
      if (webMusicBlocked && webMusicEl.getAttribute('src') && webMusicEl.paused) {
        webMusicEl.play().then(() => {
          webMusicBlocked = false;
          if (musicHintEl) musicHintEl.style.display = 'none';
        }).catch(() => {});
        return;
      }
      if (!webMusicUnlocked && !webMusicEl.getAttribute('src')) {
        webMusicUnlocked = true;
        webMusicEl.src = SILENT_WAV;
        webMusicEl.muted = true;
        webMusicEl.play().then(() => {
          webMusicEl.pause();
          webMusicEl.muted = false;
          webMusicEl.removeAttribute('src');
        }).catch(() => {
          webMusicUnlocked = false;
          webMusicEl.muted = false;
          webMusicEl.removeAttribute('src');
        });
      }
    }

    function syncWebMusic(mus) {
      if (musicPauseBtn) {
        musicPauseBtn.disabled = !mus.playing;
        musicPauseBtn.textContent = mus.paused ? 'Resume' : 'Pause';
      }
      const volPct = Math.max(0, Math.min(100, Number(mus.volume ?? 80)));
      if (musicVolSlider && document.activeElement !== musicVolSlider) {
        musicVolSlider.value = String(volPct);
        if (musicVolTxt) musicVolTxt.textContent = `${volPct}%`;
        targetMusicVol = volPct / 100;
        applyMusicVolume();
      }
      if (!webMusicEl) return;
      const gen = Number(mus.generation || 0);
      const isPaused = Boolean(mus.paused);
      if (mus.playing && gen > 0) {
        if (musicBarWrap) musicBarWrap.style.display = 'block';
        if (webMusicGen !== gen) {
          webMusicGen = gen;
          webMusicAutoTriedGen = 0;
          webMusicBlocked = false;
          lastServerPaused = false;
          webMusicEl.muted = false;
          webMusicEl.src = '/music/stream?gen=' + gen;
          applyMusicVolume();
        }
        if (isPaused) {
          lastServerPaused = true;
          if (!webMusicEl.paused) webMusicEl.pause();
          if (playPcBtn) playPcBtn.style.display = 'none';
          if (musicHintEl) musicHintEl.style.display = 'none';
        } else {
          const justResumed = lastServerPaused;
          lastServerPaused = false;
          if (laptopSpeakerOn && (webMusicAutoTriedGen !== gen || justResumed)) {
            webMusicAutoTriedGen = gen;
            webMusicEl.play().then(() => {
              webMusicBlocked = false;
              if (playPcBtn) playPcBtn.style.display = 'none';
              if (musicHintEl) musicHintEl.style.display = 'none';
            }).catch(() => {
              webMusicBlocked = true;
              if (playPcBtn) playPcBtn.style.display = 'inline-flex';
              if (musicHintEl) {
                musicHintEl.textContent = 'Browser paused autoplay — click "Play on PC" (or tap anywhere).';
                musicHintEl.style.display = 'block';
              }
            });
          } else if (!laptopSpeakerOn && webMusicEl.paused) {
            if (playPcBtn) playPcBtn.style.display = 'inline-flex';
            if (musicHintEl) {
              musicHintEl.textContent = 'Click "Play on PC" (or enable "Laptop speaker" top-right) to hear here.';
              musicHintEl.style.display = 'block';
            }
          }
        }
      } else {
        if (webMusicGen !== 0 || !webMusicEl.paused || (musicBarWrap && musicBarWrap.style.display !== 'none')) {
          webMusicGen = 0;
          webMusicAutoTriedGen = 0;
          webMusicBlocked = false;
          lastServerPaused = false;
          webMusicEl.pause();
          webMusicEl.removeAttribute('src');
          webMusicEl.load();
          if (musicBarWrap) musicBarWrap.style.display = 'none';
          if (playPcBtn) playPcBtn.style.display = 'none';
          if (musicHintEl) musicHintEl.style.display = 'none';
        }
      }
    }
    if (webMusicEl) {
      webMusicEl.onplay = () => {
        webMusicUnlocked = true;
        webMusicBlocked = false;
        if (playPcBtn) playPcBtn.style.display = 'none';
        if (musicHintEl) musicHintEl.style.display = 'none';
      };
      webMusicEl.onerror = () => {
        if (webMusicGen > 0 && musicHintEl) {
          musicHintEl.textContent = 'Audio stream error in browser — try clicking Play again.';
          musicHintEl.style.display = 'block';
        }
      };
      webMusicEl.onended = () => {
        if (webMusicGen > 0) webMusicGen = 0;
      };
    }

    // Browsers keep audio paused until the user interacts with the page once
    ['pointerdown', 'keydown'].forEach(ev => document.addEventListener(ev, unlockWebAudio));
    function paintAudioButtons() {
      spkBtn.textContent = `Laptop speaker: ${laptopSpeakerOn ? 'On' : 'Off'}`;
      spkBtn.classList.toggle('primary', laptopSpeakerOn);
      micBtn.textContent = `Laptop mic: ${micStream ? 'On' : 'Off'}`;
      micBtn.classList.toggle('primary', !!micStream);
    }
    function toggleLaptopSpeaker() {
      laptopSpeakerOn = !laptopSpeakerOn;
      localStorage.setItem('laptopSpeaker', laptopSpeakerOn ? '1' : '0');
      unlockWebAudio();
      if (laptopSpeakerOn) {
        ensureAudioCtx();
        audioLoop();
        webMusicAutoTriedGen = 0;
        if (webMusicEl && webMusicGen > 0 && webMusicEl.paused) {
          webMusicAutoTriedGen = webMusicGen;
          webMusicEl.play().catch(() => {});
        }
      } else if (webMusicEl && !webMusicEl.paused) {
        webMusicEl.pause();
      }
      paintAudioButtons();
    }
    async function audioLoop() {
      if (audioLoopRunning) return;
      audioLoopRunning = true;
      audioSeq = -1;
      let curSpeechSrc = null, speechEndT = 0;
      while (laptopSpeakerOn) {
        try {
          const r = await fetch('/audio/next?after=' + audioSeq, {cache: 'no-store'});
          const s = Number(r.headers.get('X-Audio-Seq'));
          if (Number.isFinite(s)) audioSeq = s;
          if (r.status === 200 && laptopSpeakerOn) {
            const preempt = r.headers.get('X-Audio-Preempt') === '1';
            const ctx = ensureAudioCtx();
            const clip = await ctx.decodeAudioData(await r.arrayBuffer());
            if (preempt) {
              if (curSpeechSrc) { try { curSpeechSrc.stop(); } catch (_) {} curSpeechSrc = null; }
              speechEndT = ctx.currentTime;
            }
            const src = ctx.createBufferSource();
            src.buffer = clip;
            src.connect(ctx.destination);
            const startAt = Math.max(ctx.currentTime, speechEndT);
            speechEndT = startAt + clip.duration;
            curSpeechSrc = src;
            ttsDuckCount++;
            applyMusicVolume();
            src.onended = () => {
              if (curSpeechSrc === src) curSpeechSrc = null;
              ttsDuckCount = Math.max(0, ttsDuckCount - 1);
              applyMusicVolume();
            };
            src.start(startAt);
          } else if (r.status !== 200 && r.status !== 204) {
            await new Promise(res => setTimeout(res, 1000));
          }
        } catch (e) { await new Promise(res => setTimeout(res, 1000)); }
      }
      audioLoopRunning = false;
    }

    // Laptop mic: stream 16 kHz mono PCM to the car's speech recognizer
    let micStream = null, micCtx = null, micQueue = [], micSending = false, micErrAt = 0;
    async function toggleLaptopMic() {
      if (micStream) { stopLaptopMic(); return; }
      if (!window.isSecureContext || !navigator.mediaDevices) {
        const url = `https://${location.hostname}:8443/`;
        if (confirm(`Browsers only allow the microphone on the secure page.\\n\\nOpen ${url} now? The first time, accept the certificate warning (Advanced > Continue).`))
          location.href = url;
        return;
      }
      try {
        micStream = await navigator.mediaDevices.getUserMedia({
          audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}
        });
      } catch (e) {
        micStream = null;
        alert('Could not use the microphone: ' + e.message);
        return;
      }
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      try { micCtx = new AudioCtx({sampleRate: 16000}); }
      catch (e) { micCtx = new AudioCtx(); }
      if (micCtx.state === 'suspended') await micCtx.resume();
      const src = micCtx.createMediaStreamSource(micStream);
      const bufSize = micCtx.sampleRate <= 24000 ? 2048 : 4096;
      const node = micCtx.createScriptProcessor(bufSize, 1, 1);
      const ratio = micCtx.sampleRate / 16000;
      let micPhase = 0, prevSample = 0;
      node.onaudioprocess = ev => {
        const inp = ev.inputBuffer.getChannelData(0);
        let peak = 0;
        for (let i = 0; i < inp.length; i += 8) peak = Math.max(peak, Math.abs(inp[i]));
        const failing = Date.now() - micErrAt < 3000;
        micBtn.style.boxShadow = failing ? '0 0 0 3px rgba(239,68,68,.7)'
          : (peak > 0.05 ? '0 0 0 3px rgba(34,197,94,.55)' : '');
        micBtn.title = failing ? 'Mic audio is not reaching the car (slow Wi-Fi or car app restarting)' : '';
        let out;
        if (Math.abs(ratio - 1.0) < 0.01) {
          out = new Int16Array(inp.length);
          for (let i = 0; i < inp.length; i++) {
            out[i] = Math.max(-32768, Math.min(32767, Math.round(inp[i] * 32767)));
          }
        } else {
          // Fractional phase linear interpolation avoids sample drops and jitter on 44.1/48 kHz devices
          const samples = [];
          let pos = micPhase;
          while (pos < inp.length) {
            const i0 = Math.floor(pos), frac = pos - i0;
            const s0 = i0 < 0 ? prevSample : inp[i0];
            const s1 = (i0 + 1 < inp.length) ? inp[i0 + 1] : inp[inp.length - 1];
            const val = s0 + (s1 - s0) * frac;
            samples.push(Math.max(-32768, Math.min(32767, Math.round(val * 32767))));
            pos += ratio;
          }
          micPhase = pos - inp.length;
          prevSample = inp[inp.length - 1];
          out = Int16Array.from(samples);
        }
        if (out.length) micQueue.push(out);
        if (micQueue.length > 20) micQueue.shift();
        pumpMic();
      };
      src.connect(node);
      node.connect(micCtx.destination);  // ScriptProcessor only runs when connected; it outputs silence
      micStream.getTracks().forEach(t => t.addEventListener('ended', stopLaptopMic));
      paintAudioButtons();
    }
    function stopLaptopMic() {
      if (micStream) micStream.getTracks().forEach(t => t.stop());
      if (micCtx) micCtx.close();
      micStream = null; micCtx = null; micQueue = [];
      micBtn.style.boxShadow = '';
      paintAudioButtons();
    }
    async function pumpMic() {
      if (micSending) return;
      micSending = true;
      try {
        while (micQueue.length && micStream) {
          const parts = micQueue.splice(0);
          const body = new Int16Array(parts.reduce((s, p) => s + p.length, 0));
          let o = 0;
          for (const p of parts) { body.set(p, o); o += p.length; }
          const ctl = new AbortController();
          const timer = setTimeout(() => ctl.abort(), 4000);
          try {
            const r = await fetch('/audio/mic', {method: 'POST', headers: {'Content-Type': 'application/octet-stream'},
                                                 body: body.buffer, signal: ctl.signal});
            if (!r.ok) micErrAt = Date.now();
          } catch (e) {
            micErrAt = Date.now();
            micQueue = [];
          } finally { clearTimeout(timer); }
        }
      } finally { micSending = false; }
    }

    paintAudioButtons();
    if (laptopSpeakerOn) audioLoop();
    setInterval(refresh, 250);
    refresh();
  </script>
</body>
</html>
"""


_MANIFEST_JSON = json.dumps({
    "name": "Bee AI Car",
    "short_name": "Bee Car",
    "start_url": "/phone",
    "display": "standalone",
    "background_color": "#0b0d11",
    "theme_color": "#0b0d11",
    "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any maskable"}],
})

_ICON_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128">'
    '<rect width="128" height="128" rx="28" fill="#4c8dff"/>'
    '<text x="64" y="82" text-anchor="middle" font-family="sans-serif" font-weight="800" font-size="56" fill="#fff">B</text>'
    '</svg>'
)

_SW_JS = (
    "const C='bee-phone-v1';"
    "self.addEventListener('install',e=>{e.waitUntil(caches.open(C).then(c=>c.addAll(['/phone','/manifest.json','/icon.svg'])).catch(()=>{}));self.skipWaiting();});"
    "self.addEventListener('activate',e=>e.waitUntil(self.clients.claim()));"
    "self.addEventListener('fetch',e=>{const u=new URL(e.request.url);if(u.pathname==='/phone'||u.pathname==='/manifest.json'||u.pathname==='/icon.svg'){e.respondWith(fetch(e.request).then(r=>{const cp=r.clone();caches.open(C).then(c=>c.put(e.request,cp)).catch(()=>{});return r;}).catch(()=>caches.match(e.request)));}});"
)

_PHONE_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover" />
  <meta name="theme-color" content="#0b0d11" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <title>Bee · Companion App</title>
  <style>
    :root { --bg:#0b0d11; --card:#151920; --card2:#1a1f28; --field:#0b0d11; --border:#242a35; --text:#eef1f6; --muted:#8a93a6; --faint:#5c6476; --accent:#4c8dff; --ok:#22c55e; --warn:#f5a524; --danger:#ef4444; }
    * { box-sizing: border-box; }
    body { margin:0; font-family:"Inter","Segoe UI",system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--text); -webkit-font-smoothing:antialiased; }
    .wrap { max-width:480px; margin:0 auto; padding:16px 14px 36px; display:flex; flex-direction:column; gap:12px; }
    .brand { display:flex; align-items:center; gap:12px; }
    .logo { width:40px; height:40px; border-radius:12px; background:var(--accent); display:grid; place-items:center; font-weight:800; font-size:17px; color:#fff; flex:none; }
    h1 { font-size:18px; margin:0; } .brand small { color:var(--muted); font-size:12px; }
    .batt { margin-left:auto; font-size:12px; font-weight:700; padding:6px 10px; border-radius:999px; background:var(--card); border:1px solid var(--border); }
    .card { background:var(--card); border:1px solid var(--border); border-radius:16px; padding:14px; }
    .label { font-size:10px; font-weight:700; letter-spacing:.09em; text-transform:uppercase; color:var(--faint); }
    .val { font-variant-numeric:tabular-nums; font-size:15px; font-weight:700; margin-top:4px; }
    .sub { color:var(--muted); font-size:12.5px; margin-top:4px; line-height:1.4; }
    .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
    .grid4 { display:grid; grid-template-columns:repeat(4,1fr); gap:6px; }
    .tile { background:var(--field); border:1px solid var(--border); border-radius:11px; padding:10px; }
    .bar { height:6px; border-radius:99px; background:#1f2530; overflow:hidden; margin-top:8px; }
    .bar i { display:block; height:100%; width:0%; background:linear-gradient(90deg,var(--warn),var(--ok)); transition:width .35s; }
    button { border-radius:12px; border:1px solid var(--border); background:var(--card2); color:var(--text); font:inherit; font-size:14px; font-weight:600; padding:11px; cursor:pointer; }
    button:active { transform:translateY(1px); }
    button.on { background:var(--accent); border-color:var(--accent); color:#fff; }
    button.bt { width:100%; padding:14px; font-size:15px; font-weight:700; background:#163052; border-color:#2d65a8; color:#dbeafe; }
    button.bt.connected { background:#113322; border-color:#1f7a4c; color:#bbf7d0; }
    .hero { width:100%; padding:18px; font-size:17px; font-weight:800; letter-spacing:.02em; background:linear-gradient(135deg,#2563eb,#4c8dff); border:none; color:#fff; box-shadow:0 10px 26px rgba(76,141,255,.32); border-radius:15px; }
    .stop { width:100%; padding:15px; font-size:15px; font-weight:800; letter-spacing:.06em; background:var(--danger); border:none; color:#fff; border-radius:14px; box-shadow:0 8px 20px rgba(239,68,68,.28); }
    .row { display:flex; gap:8px; margin-top:8px; }
    input[type=text] { flex:1; min-width:0; background:var(--field); color:var(--text); border:1px solid var(--border); border-radius:11px; padding:10px 12px; font:inherit; font-size:14px; }
    .dev { display:flex; align-items:center; justify-content:space-between; gap:8px; padding:9px 10px; border-radius:10px; background:var(--field); border:1px solid var(--border); margin-top:6px; font-size:13px; }
    .dev.bound { border-color:var(--ok); }
    .dot { display:inline-block; width:8px; height:8px; border-radius:50%; background:var(--faint); margin-right:6px; vertical-align:1px; }
    .dot.on { background:var(--ok); box-shadow:0 0 0 3px rgba(34,197,94,.2); }
    .dot.warn { background:var(--warn); }
    .chat { max-height:150px; overflow-y:auto; display:flex; flex-direction:column; gap:6px; margin-top:8px; }
    .msg { padding:8px 10px; border-radius:11px; font-size:13px; line-height:1.35; background:var(--field); border:1px solid var(--border); }
    .msg.u { align-self:flex-end; background:#1d335c; border-color:#2c4d89; max-width:85%; }
    .sm { font-size:12px; padding:9px 6px; }
    details summary { cursor:pointer; color:var(--muted); font-size:12px; font-weight:600; list-style:none; }
  </style>
</head>
<body>
  <div class="wrap">
    <div class="brand">
      <div class="logo">B</div>
      <div><h1>Bee Companion</h1><small><span class="dot" id="connDot"></span><span id="connText">Not connected</span></small></div>
      <div class="batt" id="battPill">--%</div>
    </div>

    <button class="bt" id="btBtn" onclick="connectBle()">Connect to Bee (Bluetooth)</button>

    <button class="hero" onclick="callBeeToMe()">CALL BEE TO ME</button>
    <div class="grid2">
      <button onclick="sendCmd('mode',{mode:'follow'})">Follow Me</button>
      <button onclick="sendCmd('mode',{mode:'idle'})">Park / Idle</button>
    </div>

    <div class="card">
      <div class="label">Live Homing &amp; Signal</div>
      <div class="grid2" style="margin-top:8px;">
        <div class="tile"><div class="label">Status</div><div class="val" id="carMode">--</div></div>
        <div class="tile"><div class="label">Signal (BLE)</div><div class="val" id="rssiVal">--</div></div>
      </div>
      <div class="bar"><i id="rssiBar"></i></div>
      <div class="sub" id="homingSub">Power on Pi, tap <b>Connect to Bee (Bluetooth)</b>, pick <b>Bee-Car</b>, and you're connected.</div>
    </div>

    <div class="card">
      <div class="label">Car Lights</div>
      <div class="grid4" style="margin-top:8px;">
        <button class="sm" id="pHlAuto" onclick="sendCmd('lights',{headlights:'auto'})">Auto</button>
        <button class="sm" id="pHlLow" onclick="sendCmd('lights',{headlights:'low'})">Low</button>
        <button class="sm" id="pHlHigh" onclick="sendCmd('lights',{headlights:'high'})">High</button>
        <button class="sm" id="pHlOff" onclick="sendCmd('lights',{headlights:'off'})">Off</button>
      </div>
      <div class="grid2" style="margin-top:6px;">
        <button class="sm" id="pHz" onclick="sendCmd('lights',{hazard: !lastLights.hazard})">Hazard Flashers</button>
        <button class="sm" id="pUg" onclick="sendCmd('lights',{underglow: lastLights.underglow === 'on' ? 'off' : 'on'})">Underglow</button>
      </div>
    </div>

    <div class="card">
      <div class="label">Chat with Bee</div>
      <div class="chat" id="chatLog"></div>
      <div class="row">
        <input id="chatIn" type="text" placeholder="Ask Bee anything..." onkeydown="if(event.key==='Enter')sendChat()" />
        <button onclick="sendChat()" class="on">Send</button>
      </div>
    </div>

    <div class="card">
      <details>
        <summary>Advanced / GPS &amp; Classic Pairing</summary>
        <div class="sub" id="boundInfo" style="margin-top:8px;">Tap <b>Connect to Bee (Bluetooth)</b> above for 1-tap setup. Use these only if needed:</div>
        <div class="row">
          <button class="sm" onclick="enablePairing()" id="pairBtn" style="flex:1;">Pi Pairing On</button>
          <button class="sm" onclick="scanBle()" style="flex:1;">Scan BT</button>
          <button class="sm" onclick="startGps()" id="gpsBtn">GPS</button>
        </div>
        <div class="row">
          <input id="customName" type="text" placeholder="Phone BT name (e.g. S23 Ultra)" />
          <button class="sm" onclick="bindByName()">Save</button>
        </div>
        <div id="bleList"></div>
      </details>
    </div>

    <button class="stop" onclick="sendCmd('estop',{})">E-STOP CAR</button>
  </div>
  <script>
    const BEE_SVC = '7b3e0001-b3e0-4c6a-9a11-7b3e00010000';
    const BEE_CMD = '7b3e0002-b3e0-4c6a-9a11-7b3e00010000';
    const BEE_ST  = '7b3e0003-b3e0-4c6a-9a11-7b3e00010000';
    const enc = new TextEncoder(), dec = new TextDecoder();
    let bleDevice = null, bleCmd = null, bleConnected = false, wifiOk = false;
    let lastLat = null, lastLon = null, gpsWatch = null, lastReply = '';
    let lastLights = {headlights:'auto', hazard:false, underglow:'off'};

    function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }
    function updateConnBadge() {
      if (bleConnected) {
        connDot.className = 'dot on';
        connText.textContent = 'Bluetooth Connected (Bee-Car)';
        btBtn.textContent = 'Connected to Bee-Car';
        btBtn.classList.add('connected');
      } else if (wifiOk) {
        connDot.className = 'dot warn';
        connText.textContent = 'Wi-Fi Connected';
        btBtn.textContent = 'Connect to Bee (Bluetooth)';
        btBtn.classList.remove('connected');
      } else {
        connDot.className = 'dot';
        connText.textContent = 'Not connected';
        btBtn.textContent = 'Connect to Bee (Bluetooth)';
        btBtn.classList.remove('connected');
      }
    }
    async function connectBle() {
      if (!navigator.bluetooth) {
        homingSub.textContent = 'Open this page in Chrome on your S23 Ultra for 1-tap Bluetooth.';
        return;
      }
      try {
        btBtn.textContent = 'Searching for Bee-Car...';
        const dev = await navigator.bluetooth.requestDevice({
          filters: [{services: [BEE_SVC]}, {namePrefix: 'Bee'}],
          optionalServices: [BEE_SVC],
        });
        bleDevice = dev;
        dev.addEventListener('gattserverdisconnected', () => {
          bleConnected = false; bleCmd = null; updateConnBadge();
        });
        const server = await dev.gatt.connect();
        const svc = await server.getPrimaryService(BEE_SVC);
        bleCmd = await svc.getCharacteristic(BEE_CMD);
        const stChar = await svc.getCharacteristic(BEE_ST);
        await stChar.startNotifications();
        stChar.addEventListener('characteristicvaluechanged', e => {
          try { renderBleStatus(JSON.parse(dec.decode(e.target.value))); } catch (_) {}
        });
        try { renderBleStatus(JSON.parse(dec.decode(await stChar.readValue()))); } catch (_) {}
        bleConnected = true;
        updateConnBadge();
        homingSub.textContent = 'Connected directly to Bee-Car! Works even with Wi-Fi off.';
      } catch (e) {
        if (!String(e).includes('cancelled')) {
          homingSub.textContent = 'Bluetooth connect failed: ' + e.message;
        }
        updateConnBadge();
      }
    }
    async function sendCmd(action, payload) {
      const body = payload || {};
      if (bleConnected && bleCmd) {
        try {
          const pkt = enc.encode(JSON.stringify({a: action, ...body}));
          if (bleCmd.writeValueWithoutResponse) await bleCmd.writeValueWithoutResponse(pkt);
          else await bleCmd.writeValue(pkt);
          return {ok: true, via: 'ble'};
        } catch (e) {
          bleConnected = false; bleCmd = null; updateConnBadge();
        }
      }
      return fetch('/api/' + action, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)
      }).then(r => r.json()).catch(() => ({}));
    }
    const post = (url, body) => fetch(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body || {})}).then(r => r.json()).catch(() => ({}));

    function applyLights(lt) {
      if (!lt) return;
      lastLights = lt;
      pHlAuto.classList.toggle('on', lt.headlights === 'auto');
      pHlLow.classList.toggle('on', lt.headlights === 'low');
      pHlHigh.classList.toggle('on', lt.headlights === 'high');
      pHlOff.classList.toggle('on', lt.headlights === 'off');
      pHz.classList.toggle('on', !!lt.hazard);
      pUg.classList.toggle('on', lt.underglow === 'on');
    }
    function applyRssi(rssi) {
      rssiVal.textContent = rssi != null ? `${Math.round(rssi)} dBm` : '--';
      const pct = rssi != null ? Math.max(0, Math.min(100, (rssi + 95) / 55 * 100)) : 0;
      rssiBar.style.width = pct.toFixed(0) + '%';
    }
    function renderBleStatus(s) {
      battPill.textContent = s.b != null ? s.b + '%' : 'BLE';
      carMode.textContent = (s.m === 'come_to_me' ? s.hs : s.m) || '--';
      applyRssi(s.s);
      homingSub.textContent = s.r || 'Ready via Bluetooth.';
      applyLights({headlights: s.hl || 'auto', hazard: !!s.hz, underglow: s.ug ? 'on' : 'off'});
      if (s.reply && s.reply !== lastReply) {
        lastReply = s.reply;
        chatLog.innerHTML += `<div class="msg">${esc(s.reply)}</div>`;
        chatLog.scrollTop = chatLog.scrollHeight;
      }
    }
    function callBeeToMe() {
      const body = {};
      if (lastLat != null && lastLon != null) { body.lat = lastLat; body.lon = lastLon; }
      sendCmd('come_to_me', body);
    }
    function sendChat() {
      const text = chatIn.value.trim();
      if (!text) return;
      chatLog.innerHTML += `<div class="msg u">${esc(text)}</div>`;
      chatLog.scrollTop = chatLog.scrollHeight;
      sendCmd('chat', {text});
      chatIn.value = '';
    }
    function startGps() {
      if (!navigator.geolocation) return;
      if (gpsWatch !== null) navigator.geolocation.clearWatch(gpsWatch);
      gpsBtn.textContent = 'GPS...';
      gpsWatch = navigator.geolocation.watchPosition(pos => {
        const {latitude, longitude, accuracy} = pos.coords;
        lastLat = latitude; lastLon = longitude;
        gpsBtn.classList.add('on'); gpsBtn.textContent = 'GPS On';
        sendCmd('target_gps', {lat: latitude, lon: longitude, accuracy_m: accuracy});
      }, () => { gpsBtn.textContent = 'GPS Err'; }, {enableHighAccuracy:true, maximumAge:1500, timeout:10000});
    }
    async function enablePairing() {
      pairBtn.textContent = 'Pairing On (3m)'; pairBtn.classList.add('on');
      const res = await post('/api/ble_pair', {duration_s: 180});
      bleList.innerHTML = (res && res.ok)
        ? '<div class="sub">Pi is discoverable as <b>orangepizero3w</b> for 3 minutes.</div>'
        : '<div class="sub">Could not enable pairing over Wi-Fi.</div>';
    }
    async function scanBle() {
      bleList.innerHTML = '<div class="sub">Scanning Bluetooth...</div>';
      const poll = async () => {
        const res = await post('/api/ble_devices', {scan: true, duration_s: 10});
        const devs = res.devices || [];
        if (!devs.length) { bleList.innerHTML = '<div class="sub">Scanning...</div>'; return; }
        bleList.innerHTML = devs.map(d => {
          const tags = [d.paired ? 'Paired' : '', d.connected ? 'Connected' : '', d.rssi != null ? d.rssi + ' dBm' : ''].filter(Boolean).join(' · ');
          return `<div class="dev ${d.bound ? 'bound' : ''}"><div><b>${esc(d.name)}</b><div class="sub" style="margin:0;">${esc(tags)} · ${esc(d.mac)}</div></div>` +
            `<button class="sm ${d.bound ? 'on' : ''}" onclick="bindPhone('${esc(d.mac)}','${esc(d.name)}')">${d.bound ? 'Bound' : 'Use'}</button></div>`;
        }).join('');
      };
      await poll(); setTimeout(poll, 2200); setTimeout(poll, 4800);
    }
    async function bindPhone(mac, name) { await post('/api/ble_bind', {mac, name}); scanBle(); }
    async function bindByName() { const name = customName.value.trim(); if (!name) return; await post('/api/ble_bind', {name}); customName.value = ''; }

    // Background Wi-Fi status polling (automatically keeps UI live on home Wi-Fi when BLE isn't connected)
    setInterval(async () => {
      try {
        const d = await (await fetch('/api/status')).json();
        wifiOk = true; updateConnBadge();
        if (bleConnected) return;
        const hm = d.homing || {}, tgt = hm.target || {}, bat = d.battery || {};
        battPill.textContent = bat.percent != null ? bat.percent + '%' : 'Wi-Fi';
        carMode.textContent = (d.mode === 'come_to_me' ? hm.stage : d.mode) || '--';
        applyRssi(hm.rssi_dbm != null ? hm.rssi_dbm : tgt.rssi_dbm);
        const bound = tgt.name || tgt.mac;
        if (boundInfo) boundInfo.innerHTML = bound ? `<span class="dot on"></span>Bound to <b>${esc(bound)}</b>` : 'No phone bound yet.';
        homingSub.textContent = d.reason || 'Ready.';
        applyLights(d.lights);
        const msgs = (d.chat_log || []).slice(-5);
        chatLog.innerHTML = msgs.map(m => `<div class="msg ${m.role === 'user' ? 'u' : ''}">${esc(m.text)}</div>`).join('');
        chatLog.scrollTop = chatLog.scrollHeight;
      } catch (e) {
        wifiOk = false; updateConnBadge();
      }
    }, 1000);

    if ('serviceWorker' in navigator) {
      navigator.serviceWorker.register('/sw.js').catch(() => {});
    }
  </script>
</body>
</html>
"""


_MAX_POST_BYTES = 64 * 1024
_CERT_DIR = Path(__file__).resolve().parent.parent.parent / "config" / "certs"
_UI_VERSION = hashlib.sha1(_DASHBOARD_HTML.encode("utf-8")).hexdigest()[:12]


def _placeholder_frame(message: str = "Waiting for camera") -> np.ndarray:
    img = np.full((360, 640, 3), (17, 13, 11), dtype=np.uint8)
    font = cv2.FONT_HERSHEY_DUPLEX
    (tw, _), _ = cv2.getTextSize(message, font, 0.8, 1)
    cv2.circle(img, (320, 150), 7, (68, 68, 239), -1, cv2.LINE_AA)
    cv2.putText(img, message, ((640 - tw) // 2, 200), font, 0.8, (246, 241, 238), 1, cv2.LINE_AA)
    sub = "Check the USB camera connection"
    (sw, _), _ = cv2.getTextSize(sub, cv2.FONT_HERSHEY_SIMPLEX, 0.5, 1)
    cv2.putText(img, sub, ((640 - sw) // 2, 232), cv2.FONT_HERSHEY_SIMPLEX, 0.5, (166, 147, 138), 1, cv2.LINE_AA)
    return img


class _JpegBroadcaster:
    """Encodes each annotated frame once and fans it out to every MJPEG client.

    The encoder thread only runs while at least one client is connected.
    """

    def __init__(
        self,
        camera: Optional[CameraStream],
        fps: int,
        jpeg_quality: int,
        frame_annotator: Optional[Callable[[np.ndarray], np.ndarray]],
    ) -> None:
        self.camera = camera
        self._interval = 1.0 / max(1, fps)
        self._params = [int(cv2.IMWRITE_JPEG_QUALITY), jpeg_quality]
        self._annotator = frame_annotator
        self._cond = threading.Condition()
        self._jpeg: Optional[bytes] = None
        self._seq = 0
        self._clients = 0
        self._running = True
        self._thread: Optional[threading.Thread] = None
        self._placeholder: Optional[bytes] = None

    def _encode_placeholder(self) -> bytes:
        if self._placeholder is None:
            ok, jpg = cv2.imencode(".jpg", _placeholder_frame(), self._params)
            self._placeholder = jpg.tobytes() if ok else b""
        return self._placeholder

    def _loop(self) -> None:
        while True:
            with self._cond:
                if not self._running or self._clients == 0:
                    self._thread = None
                    return
            t0 = time.monotonic()
            frame = self.camera.get_frame() if self.camera is not None else None
            if frame is None:
                data = self._encode_placeholder()
            else:
                if self._annotator is not None:
                    try:
                        frame = self._annotator(frame)
                    except Exception as exc:
                        print(f"[WARN] Frame annotation failed: {exc}")
                ok, jpg = cv2.imencode(".jpg", frame, self._params)
                data = jpg.tobytes() if ok else None
            if data:
                with self._cond:
                    self._jpeg = data
                    self._seq += 1
                    self._cond.notify_all()
            elapsed = time.monotonic() - t0
            if elapsed < self._interval:
                time.sleep(self._interval - elapsed)

    def subscribe(self) -> None:
        with self._cond:
            self._clients += 1
            if self._thread is None and self._running:
                self._thread = threading.Thread(target=self._loop, name="mjpeg-encoder", daemon=True)
                self._thread.start()

    def unsubscribe(self) -> None:
        with self._cond:
            self._clients = max(0, self._clients - 1)

    def wait_next(self, last_seq: int, timeout: float = 2.0) -> tuple[int, Optional[bytes]]:
        with self._cond:
            self._cond.wait_for(lambda: self._seq != last_seq or not self._running, timeout=timeout)
            return self._seq, self._jpeg if self._running else None

    def stop(self) -> None:
        with self._cond:
            self._running = False
            self._cond.notify_all()


class _TLSHTTPServer(ThreadingHTTPServer):
    """HTTPS server that runs the TLS handshake in the per-request thread, so one stalled
    client can't block accept() for everyone (the laptop mic and dashboard share this server)."""

    def __init__(self, addr: tuple[str, int], handler: type, ctx: ssl.SSLContext) -> None:
        super().__init__(addr, handler)
        self.socket = ctx.wrap_socket(self.socket, server_side=True, do_handshake_on_connect=False)

    def finish_request(self, request, client_address) -> None:  # type: ignore[override]
        try:
            request.settimeout(10.0)
            request.do_handshake()
            request.settimeout(None)
        except (ssl.SSLError, OSError):
            return
        super().finish_request(request, client_address)


class CameraStreamServer:
    """Serves live MJPEG stream, system health/state JSON, and manual jog REST API."""

    def __init__(
        self,
        camera: Optional[CameraStream],
        host: str = "0.0.0.0",
        port: int = 8080,
        fps: int = 12,
        jpeg_quality: int = 60,
        status_provider: Optional[Callable[[], dict[str, Any]]] = None,
        frame_annotator: Optional[Callable[[np.ndarray], np.ndarray]] = None,
        command_handler: Optional[Callable[[str, dict[str, Any]], dict[str, Any]]] = None,
        audio_relay: Optional[AudioRelay] = None,
        mic_sink: Optional[Callable[[bytes], None]] = None,
        music_stream_provider: Optional[Callable[[Optional[int]], Optional[tuple[str, dict[str, str], str, int]]]] = None,
    ) -> None:
        self.camera = camera
        self.audio_relay = audio_relay
        self.mic_sink = mic_sink
        self.music_stream_provider = music_stream_provider
        self.host = host
        self.port = int(port)
        self.https_port = int(port) + 363  # 8080 -> 8443
        self.fps = max(1, int(fps))
        self.jpeg_quality = max(20, min(95, int(jpeg_quality)))
        self.status_provider = status_provider or (lambda: {})
        self.frame_annotator = frame_annotator
        self.command_handler = command_handler
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._https_server: Optional[ThreadingHTTPServer] = None
        self._https_thread: Optional[threading.Thread] = None
        self._broadcaster = _JpegBroadcaster(camera, self.fps, self.jpeg_quality, frame_annotator)

    @property
    def has_viewers(self) -> bool:
        return self._broadcaster._clients > 0

    def start(self) -> None:
        parent = self
        dashboard_body = _DASHBOARD_HTML.encode("utf-8")
        phone_body = _PHONE_HTML.encode("utf-8")
        manifest_body = _MANIFEST_JSON.encode("utf-8")
        icon_body = _ICON_SVG.encode("utf-8")
        sw_body = _SW_JS.encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _send_html(self, body: bytes) -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _stream_mjpeg(self) -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Age", "0")
                self.send_header("Cache-Control", "no-cache, private")
                self.send_header("Pragma", "no-cache")
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=FRAME")
                self.end_headers()
                try:
                    # Small send buffer + write timeout so dead sockets drop fast without stalling
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
                    self.connection.settimeout(5.0)
                except OSError:
                    pass
                bc = parent._broadcaster
                bc.subscribe()
                seq = -1
                try:
                    while True:
                        seq, data = bc.wait_next(seq)
                        if data is None:
                            if not bc._running:
                                break
                            continue
                        self.wfile.write(
                            b"--FRAME\r\nContent-Type: image/jpeg\r\n"
                            + f"Content-Length: {len(data)}\r\n\r\n".encode("ascii")
                            + data
                            + b"\r\n"
                        )
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
                    pass
                finally:
                    bc.unsubscribe()

            def _send_audio(self, query: str) -> None:
                relay = parent.audio_relay
                if relay is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                try:
                    after = int(params.get("after", "-1"))
                except ValueError:
                    after = -1
                seq, wav, preempt = (relay.seq, None, False) if after < 0 else relay.wait_next_clip(after)
                self.send_response(HTTPStatus.OK if wav else HTTPStatus.NO_CONTENT)
                self.send_header("X-Audio-Seq", str(seq))
                self.send_header("X-Audio-Preempt", "1" if preempt else "0")
                self.send_header("Cache-Control", "no-store")
                if wav:
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(wav)))
                self.end_headers()
                if wav:
                    self.wfile.write(wav)

            def _stream_music(self, query: str) -> None:
                provider = parent.music_stream_provider
                if provider is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                try:
                    gen = int(params["gen"]) if "gen" in params else None
                except ValueError:
                    gen = None
                info = provider(gen)
                if info is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                url, headers, content_type, active_gen = info
                req_hdrs = dict(headers)
                range_hdr = self.headers.get("Range")
                if range_hdr:
                    req_hdrs["Range"] = range_hdr
                req = urllib.request.Request(url, headers=req_hdrs)
                try:
                    resp = urllib.request.urlopen(req, timeout=15)
                except urllib.error.HTTPError as err:
                    self.send_error(err.code)
                    return
                except Exception:
                    self.send_error(HTTPStatus.BAD_GATEWAY)
                    return
                try:
                    self.send_response(resp.status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Accept-Ranges", resp.headers.get("Accept-Ranges", "bytes"))
                    for h in ("Content-Length", "Content-Range"):
                        val = resp.headers.get(h)
                        if val:
                            self.send_header(h, val)
                    self.end_headers()
                    while True:
                        if provider(active_gen) is None:
                            break
                        chunk = resp.read(32 * 1024)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError, OSError):
                    pass
                finally:
                    resp.close()

            def _receive_mic(self) -> None:
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if parent.mic_sink is None or length < 0 or length > _MAX_POST_BYTES:
                    self.send_error(HTTPStatus.BAD_REQUEST)
                    return
                pcm = self.rfile.read(length) if length > 0 else b""
                self.send_response(HTTPStatus.NO_CONTENT)
                self.end_headers()
                if pcm:
                    try:
                        parent.mic_sink(pcm)
                    except Exception as exc:
                        print(f"[WARN] Laptop mic processing failed: {exc}")

            def do_GET(self) -> None:  # noqa: N802
                path, _, query = self.path.partition("?")
                try:
                    if path in ("/", "/index.html"):
                        self._send_html(dashboard_body)
                    elif path == "/phone":
                        self._send_html(phone_body)
                    elif path == "/manifest.json":
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "application/manifest+json")
                        self.send_header("Content-Length", str(len(manifest_body)))
                        self.end_headers()
                        self.wfile.write(manifest_body)
                    elif path == "/icon.svg":
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "image/svg+xml")
                        self.send_header("Content-Length", str(len(icon_body)))
                        self.end_headers()
                        self.wfile.write(icon_body)
                    elif path == "/sw.js":
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "application/javascript; charset=utf-8")
                        self.send_header("Content-Length", str(len(sw_body)))
                        self.end_headers()
                        self.wfile.write(sw_body)
                    elif path == "/wiring":
                        w_file = Path(__file__).resolve().parent.parent.parent / "docs" / "wiring_diagram.html"
                        if w_file.exists():
                            self._send_html(w_file.read_bytes())
                        else:
                            self.send_error(HTTPStatus.NOT_FOUND)
                    elif path == "/api/status":
                        payload = dict(parent.status_provider())
                        payload["ui_ver"] = _UI_VERSION
                        self._send_json(payload)
                    elif path == "/stream.mjpg":
                        self._stream_mjpeg()
                    elif path == "/audio/next":
                        self._send_audio(query)
                    elif path == "/music/stream":
                        self._stream_music(query)
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    pass

            def do_POST(self) -> None:  # noqa: N802
                if self.path == "/audio/mic":
                    self._receive_mic()
                    return
                if parent.command_handler is None or not self.path.startswith("/api/"):
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    length = -1
                if length < 0 or length > _MAX_POST_BYTES:
                    self._send_json({"ok": False, "error": "bad content length"}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                    return
                raw = self.rfile.read(length) if length > 0 else b"{}"
                try:
                    data = json.loads(raw.decode("utf-8")) if raw else {}
                except (json.JSONDecodeError, UnicodeDecodeError):
                    self._send_json({"ok": False, "error": "invalid json"}, HTTPStatus.BAD_REQUEST)
                    return
                if not isinstance(data, dict):
                    self._send_json({"ok": False, "error": "json object expected"}, HTTPStatus.BAD_REQUEST)
                    return
                action = self.path.removeprefix("/api/").strip("/")
                try:
                    result = parent.command_handler(action, data)
                except (TypeError, ValueError, KeyError) as exc:
                    self._send_json({"ok": False, "error": f"bad request: {exc}"}, HTTPStatus.BAD_REQUEST)
                    return
                except Exception as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(result)

        ThreadingHTTPServer.allow_reuse_address = True
        self._server = ThreadingHTTPServer((self.host, self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

        # Optional self-signed HTTPS listener so smartphone browsers allow Geolocation API.
        # Stored outside /tmp so phones don't have to re-trust a new certificate after every reboot.
        cert = _CERT_DIR / "car_cert.pem"
        key = _CERT_DIR / "car_key.pem"
        if shutil.which("openssl"):
            if not (cert.exists() and key.exists()):
                _CERT_DIR.mkdir(parents=True, exist_ok=True)
                subprocess.run(
                    [
                        "openssl", "req", "-x509", "-newkey", "rsa:2048",
                        "-keyout", str(key), "-out", str(cert),
                        "-days", "365", "-nodes", "-subj", "/CN=orangepizero3w",
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            if cert.exists() and key.exists():
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
                self._https_server = _TLSHTTPServer((self.host, self.https_port), Handler, ctx)
                self._https_thread = threading.Thread(target=self._https_server.serve_forever, daemon=True)
                self._https_thread.start()

    def stop(self) -> None:
        self._broadcaster.stop()
        for srv, thr in ((self._server, self._thread), (self._https_server, self._https_thread)):
            if srv is not None:
                srv.shutdown()
                srv.server_close()
            if thr is not None:
                thr.join(timeout=1.5)
        self._server = None
        self._thread = None
        self._https_server = None
        self._https_thread = None
