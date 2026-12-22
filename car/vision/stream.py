"""Live Wi-Fi MJPEG video streamer, telemetry dashboard, manual jog & AI chat API."""

from __future__ import annotations

import hashlib
import json
import re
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


_APK_CACHE: dict[str, Any] = {"key": None, "val": None}


def _read_apk_info() -> Optional[dict[str, Any]]:
    """Read versionCode/versionName from android_app/AndroidManifest.xml (cached by mtime)."""
    root = Path(__file__).resolve().parent.parent.parent / "android_app"
    manifest = root / "AndroidManifest.xml"
    apk = root / "BeeCar.apk"
    if not (manifest.exists() and apk.exists()):
        return None
    key = (manifest.stat().st_mtime_ns, apk.stat().st_mtime_ns, apk.stat().st_size)
    if _APK_CACHE["key"] == key:
        return _APK_CACHE["val"]
    txt = manifest.read_text(encoding="utf-8", errors="ignore")
    mc = re.search(r'android:versionCode="(\d+)"', txt)
    mn = re.search(r'android:versionName="([^"]+)"', txt)
    val = {
        "code": int(mc.group(1)) if mc else 0,
        "name": mn.group(1) if mn else "1.0",
        "size": apk.stat().st_size,
    }
    _APK_CACHE["key"] = key
    _APK_CACHE["val"] = val
    return val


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
      const query = el.value.trim();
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
    phoneLink.innerHTML = `Phone <a href="https://${esc(location.hostname)}:8443/phone" target="_blank" style="color:var(--accent);text-decoration:none;">Web</a> · <a href="http://${esc(location.hostname)}:8080/apk" style="color:var(--accent);text-decoration:none;">APK</a>`;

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
      if (refreshBusy || document.hidden) return;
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

    // Laptop speaker: default ON — play every clip + web music stream unless user turns it off
    let laptopSpeakerOn = localStorage.getItem('laptopSpeaker') !== '0';
    let laptopMicWanted = localStorage.getItem('laptopMic') !== '0';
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
      if (laptopMicWanted && !micStream && window.isSecureContext && navigator.mediaDevices) {
        startLaptopMic(true);
      }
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

    function tryPlayWebMusic(gen, attempt = 0) {
      if (!webMusicEl || webMusicGen !== gen || lastServerPaused || !laptopSpeakerOn) return;
      webMusicEl.play().then(() => {
        webMusicBlocked = false;
        if (playPcBtn) playPcBtn.style.display = 'none';
        if (musicHintEl) musicHintEl.style.display = 'none';
      }).catch(err => {
        if (err && err.name === 'NotAllowedError') {
          webMusicBlocked = true;
          if (playPcBtn) playPcBtn.style.display = 'inline-flex';
          if (musicHintEl) {
            musicHintEl.textContent = 'Click anywhere or tap play to enable browser audio.';
            musicHintEl.style.display = 'block';
          }
          return;
        }
        if (attempt < 3 && webMusicGen === gen && !lastServerPaused) {
          setTimeout(() => tryPlayWebMusic(gen, attempt + 1), 250 * (attempt + 1));
        } else if (webMusicGen === gen) {
          if (playPcBtn) playPcBtn.style.display = 'inline-flex';
          if (musicHintEl) {
            musicHintEl.textContent = 'Audio interrupted — tap "Play on PC".';
            musicHintEl.style.display = 'block';
          }
        }
      });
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
            tryPlayWebMusic(gen, 0);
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
          // Pause without stripping src/calling load() so browser autoplay unlock persists across tracks.
          webMusicEl.pause();
          if (musicBarWrap) musicBarWrap.style.display = 'none';
          if (playPcBtn) playPcBtn.style.display = 'none';
          if (musicHintEl) musicHintEl.style.display = 'none';
        }
      }
    }
    if (webMusicEl) {
      webMusicEl.addEventListener('canplay', () => {
        if (webMusicGen > 0 && webMusicEl.paused && !lastServerPaused && laptopSpeakerOn && !webMusicBlocked) {
          tryPlayWebMusic(webMusicGen, 1);
        }
      });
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

    // Laptop mic: default ON — stream 16 kHz mono PCM to the car's speech recognizer
    let micStream = null, micCtx = null, micQueue = [], micSending = false, micErrAt = 0, micStarting = false;
    async function startLaptopMic(silent = false) {
      if (micStream || micStarting) return;
      if (!window.isSecureContext || !navigator.mediaDevices) {
        if (!silent) {
          const url = `https://${location.hostname}:8443/`;
          if (confirm(`Browsers only allow the microphone on the secure page.\\n\\nOpen ${url} now? The first time, accept the certificate warning (Advanced > Continue).`))
            location.href = url;
        }
        return;
      }
      micStarting = true;
      try {
        micStream = await navigator.mediaDevices.getUserMedia({
          audio: {channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true}
        });
      } catch (e) {
        micStream = null;
        micStarting = false;
        if (!silent) alert('Could not use the microphone: ' + e.message);
        return;
      }
      micStarting = false;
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
    async function toggleLaptopMic() {
      unlockWebAudio();
      if (micStream) {
        laptopMicWanted = false;
        localStorage.setItem('laptopMic', '0');
        stopLaptopMic();
        return;
      }
      laptopMicWanted = true;
      localStorage.setItem('laptopMic', '1');
      await startLaptopMic(false);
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
    if (laptopMicWanted && window.isSecureContext && navigator.mediaDevices) startLaptopMic(true);
    setInterval(refresh, 400);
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
  <meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no,viewport-fit=cover" />
  <meta name="theme-color" content="#0b0d11" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="mobile-web-app-capable" content="yes" />
  <link rel="manifest" href="/manifest.json" />
  <link rel="icon" href="/icon.svg" type="image/svg+xml" />
  <title>Bee Car · Mission Control</title>
  <style>
    :root {
      --bg:#0b0d11; --surface:#11141a; --card:#151920; --card2:#1b2029; --field:#0c0f14;
      --border:#232934; --border2:#2f3746; --text:#eef1f6; --muted:#9099ac; --faint:#5e677a;
      --accent:#4c8dff; --accent2:#6ca2ff; --accent-soft:rgba(76,141,255,.16);
      --ok:#22c55e; --ok-soft:rgba(34,197,94,.16);
      --warn:#f5a524; --warn-soft:rgba(245,165,36,.16);
      --danger:#ef4444; --danger-soft:rgba(239,68,68,.16);
    }
    * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
    html, body {
      margin:0; padding:0; height:100%; height:100dvh; overflow:hidden;
      background:var(--bg); color:var(--text);
      font-family:"Inter","Segoe UI",system-ui,-apple-system,sans-serif;
      font-size:13.5px; -webkit-font-smoothing:antialiased;
    }
    .app { display:flex; flex-direction:column; height:100%; height:100dvh; width:100%; max-width:520px; margin:0 auto; overflow:hidden; }

    /* Sticky Top Header */
    .topbar {
      flex:none; background:var(--surface); border-bottom:1px solid var(--border);
      padding:max(5px,env(safe-area-inset-top)) 8px 5px;
      display:flex; flex-direction:column; gap:4px; z-index:20;
    }
    .tb-row { display:flex; align-items:center; gap:6px; min-width:0; }
    .logo {
      width:26px; height:26px; border-radius:8px; background:linear-gradient(135deg,#2563eb,#4c8dff);
      display:grid; place-items:center; font-weight:800; font-size:13px; color:#fff; flex:none;
    }
    .brand { min-width:0; flex:1; }
    .brand b { display:block; font-size:13px; line-height:1.05; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .brand small { display:flex; align-items:center; gap:4px; font-size:9.5px; color:var(--muted); margin-top:1px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .dot { display:inline-block; width:6px; height:6px; border-radius:50%; background:var(--faint); flex:none; }
    .dot.ble { background:var(--ok); box-shadow:0 0 0 2px rgba(34,197,94,.22); }
    .dot.wifi { background:var(--accent); box-shadow:0 0 0 2px rgba(76,141,255,.22); }
    .dot.off { background:var(--danger); }
    .estop {
      flex:none; border:none; background:var(--danger); color:#fff;
      font:inherit; font-size:10.5px; font-weight:800; letter-spacing:.05em;
      padding:6px 10px; border-radius:8px; box-shadow:0 3px 10px rgba(239,68,68,.3);
    }
    .estop:active { transform:scale(.96); }
    .tb-chips { display:flex; align-items:center; gap:4px; overflow-x:auto; scrollbar-width:none; }
    .tb-chips::-webkit-scrollbar { display:none; }
    .chip {
      flex:none; display:inline-flex; align-items:center; gap:3px;
      padding:2px 7px; border-radius:999px; font-size:9.5px; font-weight:600;
      background:var(--card); border:1px solid var(--border); color:var(--text);
      font-variant-numeric:tabular-nums; white-space:nowrap;
    }
    button.chip { cursor:pointer; }
    .chip .k { color:var(--faint); font-weight:700; text-transform:uppercase; font-size:8.5px; letter-spacing:.03em; }
    .chip[data-tone="ok"], .chip.ok { border-color:rgba(34,197,94,.4); background:var(--ok-soft); color:#86efac; }
    .chip[data-tone="warn"] { border-color:rgba(245,165,36,.45); background:var(--warn-soft); color:#fcd34d; }
    .chip[data-tone="danger"] { border-color:rgba(239,68,68,.45); background:var(--danger-soft); color:#fca5a5; }
    .chip.bt-on { background:#103222; border-color:#1f7a4c; color:#86efac; }
    .inet-btn {
      flex:none; display:inline-flex; align-items:center; gap:4px;
      padding:5px 8px; border-radius:8px; font-size:10px; font-weight:800; letter-spacing:.02em;
      background:var(--field); border:1px solid var(--border2); color:var(--muted);
    }
    .inet-btn.on { background:#103222; border-color:#1f7a4c; color:#86efac; }
    .inet-btn.off { background:rgba(245,165,36,.12); border-color:rgba(245,165,36,.42); color:#fcd34d; }

    /* First-Screen Direct Car Wi-Fi Splash */
    .connect-splash {
      display:none; position:fixed; inset:0; z-index:200;
      background:radial-gradient(circle at 50% 30%, #162238 0%, #0b0d11 70%);
      flex-direction:column; align-items:center; justify-content:center;
      padding:24px; text-align:center; gap:14px;
    }
    .connect-splash.show { display:flex; }
    .splash-logo {
      width:74px; height:74px; border-radius:22px;
      background:linear-gradient(135deg,#2563eb,#4c8dff);
      display:grid; place-items:center; font-weight:900; font-size:38px; color:#fff;
      box-shadow:0 16px 40px rgba(76,141,255,.35);
    }
    .splash-title { margin:0; font-size:24px; font-weight:800; letter-spacing:-.02em; }
    .splash-sub { margin:0; font-size:12.5px; color:var(--muted); max-width:290px; line-height:1.45; }
    .splash-cta {
      width:100%; max-width:290px; padding:15px 18px; border:none; border-radius:14px;
      background:linear-gradient(135deg,#2563eb,#4c8dff); color:#fff;
      font-size:16px; font-weight:800; letter-spacing:.01em;
      box-shadow:0 10px 28px rgba(76,141,255,.38);
    }
    .splash-cta:disabled { opacity:.65; }
    .splash-status { font-size:12px; color:var(--muted); min-height:18px; max-width:300px; line-height:1.4; }
    .splash-status.err { color:#fca5a5; }
    .splash-status.ok { color:#86efac; }
    .splash-sec {
      width:100%; max-width:290px; padding:10px 14px; border-radius:10px;
      background:rgba(255,255,255,.04); border:1px solid var(--border2); color:var(--muted);
      font-size:12px; font-weight:600;
    }

    /* Zero-Scroll Single-Screen Tab Panes */
    .panes { flex:1; min-height:0; overflow:hidden; display:flex; flex-direction:column; padding:6px 7px; }
    .pane { display:none; flex:1; min-height:0; flex-direction:column; gap:6px; overflow:hidden; }
    .pane.active { display:flex; }

    /* Compact Cards & Controls */
    .card { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:8px; flex:none; min-height:0; }
    .card.grow-card { flex:1; min-height:0; display:flex; flex-direction:column; overflow:hidden; }
    .card-h { display:flex; align-items:center; gap:6px; margin-bottom:5px; flex:none; }
    .card-h h2 { margin:0; font-size:11.5px; font-weight:700; letter-spacing:.01em; }
    .card-h .sub { font-size:9.5px; color:var(--muted); }
    .card-h .r { margin-left:auto; display:flex; align-items:center; gap:4px; }
    .label { font-size:9px; font-weight:700; letter-spacing:.07em; text-transform:uppercase; color:var(--faint); }
    .muted { color:var(--muted); font-size:10.5px; line-height:1.25; }
    .ell { white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .num { font-variant-numeric:tabular-nums; }

    button, .btn {
      font:inherit; font-size:11.5px; font-weight:600; color:var(--text);
      background:var(--card2); border:1px solid var(--border2); border-radius:8px;
      padding:6px 8px; cursor:pointer; display:inline-flex; align-items:center; justify-content:center; gap:4px;
      text-decoration:none; white-space:nowrap;
    }
    button:active, .btn:active { transform:scale(.97); }
    button:disabled { opacity:.45; }
    .btn.sm, button.sm { padding:4px 7px; font-size:10.5px; border-radius:7px; }
    .btn.xs, button.xs { padding:3px 6px; font-size:10px; border-radius:6px; }
    button.primary, button.on, .btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
    button.ok-btn { background:#113322; border-color:#1f7a4c; color:#86efac; }
    button.danger { background:var(--danger-soft); border-color:rgba(239,68,68,.4); color:#fca5a5; }
    button.ghost { background:transparent; border-color:var(--border); color:var(--muted); }
    button.bt { background:#142d4c; border-color:#2a5f9e; color:#dbeafe; }
    button.bt.connected { background:#113322; border-color:#1f7a4c; color:#bbf7d0; }
    .hero {
      padding:8px 10px; font-size:12.5px; font-weight:800; letter-spacing:.02em;
      background:linear-gradient(135deg,#2563eb,#4c8dff); border:none; color:#fff;
      border-radius:9px; box-shadow:0 4px 12px rgba(76,141,255,.28);
    }

    .row { display:flex; align-items:center; gap:5px; min-width:0; flex:none; }
    .row + .row { margin-top:4px; }
    .seg-row { display:flex; align-items:center; gap:6px; min-width:0; }
    .seg-lbl { flex:none; width:38px; font-size:9px; font-weight:700; text-transform:uppercase; letter-spacing:.05em; color:var(--faint); }
    .seg-btns { flex:1; display:grid; gap:4px; min-width:0; }
    .seg-btns.c2 { grid-template-columns:repeat(2,1fr); }
    .seg-btns.c3 { grid-template-columns:repeat(3,1fr); }
    .grow { flex:1; min-width:0; }
    .g2 { display:grid; grid-template-columns:1fr 1fr; gap:4px; }
    .g3 { display:grid; grid-template-columns:repeat(3,1fr); gap:4px; }
    .g4 { display:grid; grid-template-columns:repeat(4,1fr); gap:4px; }
    .g6 { display:grid; grid-template-columns:repeat(6,1fr); gap:3px; }
    .modes-grid { display:grid; grid-template-columns:repeat(4,1fr); gap:4px; }
    .modes-grid button { padding:6px 2px; font-size:10.5px; background:var(--field); border-color:var(--border); color:var(--muted); }
    .modes-grid button.active { background:var(--accent); border-color:var(--accent); color:#fff; }

    input[type=text], select {
      background:var(--field); color:var(--text); border:1px solid var(--border2); border-radius:8px;
      padding:6px 8px; font:inherit; font-size:11.5px; outline:none; min-width:0; width:100%;
    }
    input[type=text]:focus, select:focus { border-color:var(--accent); }
    input[type=range] { -webkit-appearance:none; appearance:none; flex:1; min-width:45px; height:4px; border-radius:99px; background:#232935; outline:none; }
    input[type=range]::-webkit-slider-thumb { -webkit-appearance:none; width:15px; height:15px; border-radius:50%; background:#fff; border:2.5px solid var(--accent); }
    .switch { display:inline-flex; align-items:center; gap:5px; color:var(--muted); font-size:10px; cursor:pointer; user-select:none; }
    .switch input { display:none; }
    .switch .track { width:28px; height:16px; border-radius:99px; background:#232935; border:1px solid var(--border2); position:relative; flex:none; }
    .switch .track::after { content:""; position:absolute; top:2px; left:2px; width:10px; height:10px; border-radius:50%; background:var(--muted); transition:transform .15s,background .15s; }
    .switch input:checked + .track { background:var(--warn-soft); border-color:rgba(245,165,36,.5); }
    .switch input:checked + .track::after { transform:translateX(12px); background:var(--warn); }

    /* Bar & Telemetry Tiles */
    .bar { height:4px; border-radius:99px; background:#1f2530; overflow:hidden; margin-top:3px; }
    .bar > i { display:block; height:100%; width:0%; background:var(--accent); border-radius:99px; transition:width .25s; }
    .bar.rssi > i { background:linear-gradient(90deg,var(--warn),var(--ok)); }
    .stat { background:var(--field); border:1px solid var(--border); border-radius:8px; padding:5px 7px; min-width:0; }
    .stat .k { font-size:8px; font-weight:700; letter-spacing:.06em; text-transform:uppercase; color:var(--faint); }
    .stat .v { font-size:12px; font-weight:700; margin-top:1px; font-variant-numeric:tabular-nums; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .stat .v.sm { font-size:10.5px; }
    .stat .v[data-tone="warn"] { color:var(--warn); }
    .stat .v[data-tone="danger"] { color:var(--danger); }

    /* Camera (flex-fills remaining Drive tab height) */
    .cam {
      position:relative; flex:1; min-height:90px; width:100%;
      border-radius:9px; overflow:hidden; border:1px solid var(--border); background:#080a0e;
      display:flex; align-items:center; justify-content:center;
    }
    .cam img { width:100%; height:100%; object-fit:contain; display:block; }
    .cam.nosignal img { visibility:hidden; }
    .cam .empty { position:absolute; inset:0; display:none; place-items:center; text-align:center; color:var(--muted); font-size:11px; padding:8px; }
    .cam.nosignal .empty { display:grid; }
    .cam .hud { position:absolute; left:5px; right:5px; display:flex; align-items:center; gap:4px; pointer-events:none; }
    .cam .hud.top { top:5px; }
    .cam .hud.bot { bottom:5px; flex-wrap:wrap; }
    .tag { font-size:8.5px; font-weight:700; padding:2px 6px; border-radius:999px; background:rgba(11,13,17,.8); border:1px solid rgba(255,255,255,.12); color:#eef1f6; }
    .tag.live { color:#86efac; border-color:rgba(34,197,94,.45); }
    .tag.spacer { margin-left:auto; }
    .det { display:flex; flex-wrap:wrap; gap:3px; }

    /* Compact Drive Controls (Speed/ToF/Door/Mood) */
    .drive-ctrl { display:flex; flex-direction:column; gap:6px; }
    .drive-ctrl-row { display:flex; align-items:center; gap:7px; min-width:0; }

    /* Assistant Chat (fills remaining Bee tab height) */
    .chat-box {
      flex:1; min-height:0;
      background:var(--field); border:1px solid var(--border); border-radius:9px; padding:7px;
      overflow-y:auto; display:flex; flex-direction:column; gap:5px; font-size:12px; line-height:1.32;
    }
    .chat-box:empty::before { content:"Ask Bee anything. Replies appear here."; color:var(--faint); margin:auto; }
    .msg-u, .msg-a { max-width:88%; padding:5px 8px; border-radius:10px; word-wrap:break-word; }
    .msg-u { align-self:flex-end; background:var(--accent); color:#fff; border-bottom-right-radius:3px; }
    .msg-a { align-self:flex-start; background:var(--card2); border:1px solid var(--border); border-bottom-left-radius:3px; }
    .msg-u b, .msg-a b { display:block; font-size:8px; letter-spacing:.05em; text-transform:uppercase; opacity:.72; margin-bottom:1px; }

    /* Hardware Chips */
    .chipset { display:flex; flex-wrap:wrap; gap:4px; overflow-y:auto; align-content:flex-start; min-height:0; }
    .hw { font-size:9.5px; font-weight:600; padding:3px 7px; border-radius:999px; background:var(--field); border:1px solid var(--border); color:var(--muted); display:inline-flex; align-items:center; gap:4px; }
    .hw.on { border-color:rgba(34,197,94,.4); background:var(--ok-soft); color:#86efac; }
    .hw.off { border-color:rgba(239,68,68,.28); color:#fca5a5; opacity:.82; }
    .hw .mini { border:1px solid var(--border2); background:var(--card2); color:var(--text); border-radius:5px; padding:1px 5px; font-size:9px; }

    /* Car Tab Resizable Camera + Animation Split (default 1/3 + 2/3) */
    .car-split { flex:1; min-height:0; display:flex; flex-direction:column; gap:0; overflow:hidden; }
    .car-split-cam { flex:1 1 0; min-height:0; display:flex; flex-direction:column; overflow:hidden; }
    .car-split-anim { flex:2 1 0; min-height:0; display:flex; flex-direction:column; overflow:hidden; }
    .car-split-cam .cam { flex:1; min-height:0; }
    .car-split-anim .carview { flex:1; min-height:0; }
    .car-split-bar {
      flex:none; height:14px; display:flex; align-items:center; justify-content:center;
      cursor:ns-resize; touch-action:none; user-select:none; -webkit-user-select:none;
    }
    .car-split-bar::before {
      content:""; width:44px; height:4px; border-radius:99px;
      background:var(--border2); transition:background .15s, width .15s;
    }
    .car-split-bar.dragging::before { background:var(--accent2); width:64px; }

    /* Live RS7 SVG (fills 2/3 Car tab split) */
    .carview {
      position:relative; flex:1; min-height:0; border-radius:10px; overflow:hidden; border:1px solid var(--border); background:#0d1016;
      display:flex; align-items:center; justify-content:center;
    }
    .carview svg { height:100%; width:auto; max-width:100%; display:block; }
    .svgtxt { fill:#c9d1e0; font-size:10px; font-weight:700; font-family:inherit; }
    #carBody { transform-origin:130px 155px; transition:transform .35s ease; }
    .wheel rect { fill:#0a0c10; stroke:#3a4252; stroke-width:1.2; }
    .wheel line { stroke:#2a303c; stroke-width:1.5; }
    .wheel.front { transition:transform .25s ease; }
    #door,#doorFL,#doorFR,#doorRL,#doorRR { transition:transform .35s ease; }
    #tofBeam,#tofBeamFL,#tofBeamFR,#tofBeamRL,#tofBeamRR,#tofBeamRC,#beamL,#beamR,#speedLines { transition:opacity .22s,fill .22s,fill-opacity .22s,stroke .22s; }
    .tof-cone { transition:fill .22s,fill-opacity .22s,stroke .22s,stroke-opacity .22s; }
    .tof-dot { transition:fill .22s,stroke .22s; }
    .car-hit { cursor:pointer; }
    #hlL,#hlR,#tlL,#tlR { transition:fill .2s; }
    .scanner { animation:kittScan 1.6s ease-in-out infinite alternate; }
    @keyframes kittScan { from { transform:translateX(0); } to { transform:translateX(40px); } }
    .blink { animation:blink .5s steps(1) infinite; }
    @keyframes blink { 50% { fill:#3a2a10; } }
    .carview.alert #bodyShell { stroke:var(--danger); animation:alertPulse .6s ease-in-out infinite alternate; }
    @keyframes alertPulse { to { stroke-width:4; } }
    .car-banner {
      position:absolute; left:8px; right:8px; bottom:20px; z-index:7; pointer-events:none; display:none; text-align:center;
      padding:3px 7px; border-radius:999px; font-size:9.5px; font-weight:700;
      background:var(--danger-soft); border:1px solid rgba(239,68,68,.5); color:#fca5a5;
    }
    .carview.alert .car-banner { display:block; }

    /* Interactive Side Manual Controls & Synced Bottom Bar */
    .car-side {
      position:absolute; top:4px; bottom:4px; z-index:6;
      display:flex; flex-direction:column; justify-content:center; gap:3px;
      max-height:calc(100% - 8px);
    }
    .car-side.left { left:6px; }
    .car-side.right { right:6px; }
    .car-fab {
      flex:0 1 28px; min-height:16px; min-width:50px; padding:0 7px; border-radius:8px;
      font-size:9.5px; font-weight:800; letter-spacing:.02em;
      background:rgba(15,23,42,.74); border:1px solid rgba(148,163,184,.32); color:#e2e8f0;
      backdrop-filter:blur(4px); display:flex; align-items:center; justify-content:center; gap:3px;
      transition:transform .12s, background .15s, border-color .15s;
    }
    .car-fab:active { transform:scale(.93); }
    .car-fab.active { background:var(--accent); border-color:var(--accent2); color:#fff; box-shadow:0 2px 10px rgba(76,141,255,.35); }
    .car-fab.on { background:rgba(76,141,255,.38); border-color:#60a5fa; color:#fff; }
    .car-fab.horn {
      height:32px; background:rgba(245,158,11,.24);
      border-color:rgba(251,191,36,.72); color:#fde68a;
    }
    .car-fab.horn.on { background:rgba(245,158,11,.5); border-color:#fde68a; color:#fff; }
    .car-fab.danger {
      background:rgba(239,68,68,.24); border-color:rgba(248,113,113,.68); color:#fecaca;
    }
    .car-manual-bar {
      display:flex; align-items:center; gap:6px; margin-top:5px; flex:none; min-width:0;
    }

    /* Transparent Proportional Drag Joystick over Audi RS7 View */
    .carview { touch-action:none; user-select:none; -webkit-user-select:none; }
    .joy-overlay {
      position:absolute; inset:0; z-index:4; pointer-events:none;
      display:flex; align-items:center; justify-content:center;
      touch-action:none; user-select:none; -webkit-user-select:none;
    }
    .joy-overlay.dragging { cursor:grabbing; }
    .joy-ring {
      position:relative; width:152px; height:152px; border-radius:50%;
      background:rgba(15,23,42,.12); border:1.5px dashed rgba(148,163,184,.36);
      box-shadow:inset 0 0 24px rgba(76,141,255,.08);
      pointer-events:none; transition:border-color .15s, background .15s;
    }
    .joy-overlay.dragging .joy-ring {
      border-style:solid; border-color:rgba(76,141,255,.7); background:rgba(76,141,255,.09);
    }
    .joy-cross-h {
      position:absolute; left:14%; right:14%; top:50%; height:1px; margin-top:-0.5px;
      background:rgba(148,163,184,.18);
    }
    .joy-cross-v {
      position:absolute; top:14%; bottom:14%; left:50%; width:1px; margin-left:-0.5px;
      background:rgba(148,163,184,.18);
    }
    .joy-vec {
      position:absolute; left:50%; top:50%; height:2px; width:0;
      transform-origin:0 50%; background:rgba(96,165,250,.65); border-radius:2px; opacity:0;
    }
    .joy-knob {
      position:absolute; left:50%; top:50%; width:54px; height:54px; margin:-27px 0 0 -27px;
      border-radius:50%; pointer-events:auto; cursor:grab;
      background:radial-gradient(circle, rgba(96,165,250,.48) 0%, rgba(76,141,255,.20) 72%);
      border:2px solid rgba(147,197,253,.75);
      box-shadow:0 4px 16px rgba(0,0,0,.35);
      backdrop-filter:blur(2px); transition:transform .16s ease-out;
    }
    .joy-overlay.dragging .joy-knob {
      transition:none; border-color:#93c5fd; cursor:grabbing;
      background:radial-gradient(circle, rgba(96,165,250,.68) 0%, rgba(76,141,255,.30) 72%);
    }
    .joy-hud {
      position:absolute; top:6px; left:50%; transform:translateX(-50%); pointer-events:none;
      font-size:9px; font-weight:700; color:#cbd5e1; white-space:nowrap;
      background:rgba(11,13,17,.58); border:1px solid rgba(148,163,184,.24);
      border-radius:999px; padding:2px 8px;
    }

    /* Wi-Fi Picker Modal */
    .pick-modal {
      display:none; position:fixed; inset:0; z-index:100;
      background:rgba(5,7,11,.78); backdrop-filter:blur(4px);
      align-items:center; justify-content:center; padding:12px;
    }
    .pick-modal.open { display:flex; }
    .pick-card {
      width:100%; max-width:420px; max-height:78vh;
      display:flex; flex-direction:column; gap:8px;
      background:var(--surface); border:1px solid var(--border);
      border-radius:14px; padding:12px; box-shadow:0 18px 44px rgba(0,0,0,.55);
    }
    .pick-head { display:flex; align-items:center; gap:6px; }
    .pick-head h3 { margin:0; font-size:13.5px; font-weight:800; flex:1; }
    .pick-status { font-size:11px; color:var(--muted); min-height:15px; line-height:1.35; }
    .pick-status.err { color:#fca5a5; }
    .pick-status.ok { color:#86efac; }
    .pick-list { flex:1; min-height:0; overflow-y:auto; display:flex; flex-direction:column; gap:5px; }
    .pick-item {
      background:var(--field); border:1px solid var(--border); border-radius:10px;
      padding:8px 9px; display:flex; flex-direction:column; gap:6px;
    }
    .pick-item.active { border-color:var(--ok); }
    .pick-row { display:flex; align-items:center; justify-content:space-between; gap:8px; }
    .pick-meta { min-width:0; flex:1; }
    .pick-name { font-size:12px; font-weight:700; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
    .pick-sub { font-size:10px; color:var(--muted); margin-top:2px; display:flex; flex-wrap:wrap; gap:5px; align-items:center; }
    .pick-tag { padding:1px 5px; border-radius:99px; background:rgba(255,255,255,.07); font-size:9px; font-weight:700; }
    .pick-tag.ok { background:rgba(34,197,94,.18); color:#86efac; }
    .pick-tag.bt { background:rgba(59,130,246,.2); color:#93c5fd; }
    .pick-pw { display:flex; align-items:center; gap:5px; }
    .pick-pw input { flex:1; min-width:0; }

    /* Bottom 4-Tab Bar */
    .tabbar {
      flex:none; display:grid; grid-template-columns:repeat(4,1fr);
      background:var(--surface); border-top:1px solid var(--border);
      padding:4px 4px max(6px,env(safe-area-inset-bottom)); z-index:20;
    }
    .tab {
      position:relative; border:none; background:transparent; color:var(--faint); padding:4px 2px; border-radius:9px;
      display:flex; flex-direction:column; align-items:center; gap:1px; font-size:9.5px; font-weight:700;
    }
    .tab svg { width:18px; height:18px; stroke:currentColor; fill:none; stroke-width:1.9; stroke-linecap:round; stroke-linejoin:round; }
    .tab.active { color:var(--accent2); background:var(--accent-soft); }
    .tab-dot { display:none; position:absolute; top:3px; right:22%; width:7px; height:7px; border-radius:50%; background:var(--ok); box-shadow:0 0 0 2px var(--surface); }
    .tab-dot.show { display:block; }
  </style>
</head>
<body>
<!-- First-Screen Direct Car Wi-Fi Splash (shown only before connecting to Bee-Car-WiFi) -->
<div class="connect-splash" id="connectSplash">
  <div class="splash-logo">B</div>
  <h1 class="splash-title">Bee AI Car</h1>
  <p class="splash-sub">Direct Car Wi-Fi (<b>Bee-Car-WiFi</b>) for live camera, driving, voice AI &amp; Come to Me. Zero Bluetooth needed.</p>
  <button class="splash-cta" id="connectBeeBtn" onclick="connectToBee()">Connect to Bee</button>
  <div class="splash-status" id="splashStatus"></div>
  <button class="splash-sec" onclick="connectHomeWifi()">Use Home Wi-Fi instead</button>
</div>

<div class="app">
  <!-- Sticky Top Bar -->
  <header class="topbar">
    <div class="tb-row">
      <div class="logo">B</div>
      <div class="brand">
        <b>Bee AI Car</b>
        <small><span class="dot" id="connDot"></span><span id="connText">Connecting...</span> · <span id="modePill">--</span> · <span id="safetyPill">--</span></small>
      </div>
      <button class="inet-btn" id="inetWifiBtn" onclick="openWifiPicker()">Internet</button>
      <button class="estop" onclick="sendEstop()">E-STOP</button>
    </div>
    <div class="tb-chips">
      <span class="chip" id="thermalPill"><span class="k">Temp</span><span id="thermalVal">--</span></span>
      <span class="chip" id="batteryPill"><span class="k">Batt</span><span id="batteryVal">--</span></span>
      <button class="chip" id="powerPill" onclick="cyclePower()"><span class="k">Power</span><span id="powerVal">Auto</span></button>
      <span class="chip" id="rssiChip"><span class="k">Sig</span><span id="rssiTop">--</span></span>
    </div>
  </header>

  <!-- Zero-Scroll Single-Screen Tab Panes -->
  <div class="panes">
    <!-- TAB 1: CAR (1/3 Camera + 2/3 Audi RS7 Animation & Controls) -->
    <section class="pane active" id="tab-car">
      <div class="car-split" id="carSplit">
        <!-- Top 1/3: Live Camera -->
        <div class="card car-split-cam" id="carSplitCam" style="padding:4px;">
          <div class="cam nosignal" id="camWrap">
            <img id="camImg" alt="Live camera" />
            <div class="empty"><div><b>Waiting for camera...</b>Tap 90° or switch tabs if paused</div></div>
            <div class="hud top">
              <span class="tag live" id="camLive">WAIT</span>
              <span class="tag spacer" id="camRotPill">--°</span>
            </div>
            <div class="hud bot"><div class="det" id="detGrid"></div></div>
          </div>
        </div>

        <div class="car-split-bar" id="carSplitBar" role="separator" aria-label="Resize camera and car animation"></div>

        <!-- Bottom 2/3: Interactive Audi RS7 Animation + Joystick -->
        <div class="card car-split-anim" id="carSplitAnim" style="padding:6px 8px;">
          <div class="card-h" style="margin-bottom:4px;gap:5px;">
            <h2>1:18 Audi RS7</h2>
            <span class="chip" id="cvSpeed" style="padding:1px 6px;font-size:9px;">0%</span>
            <span class="chip" id="cvSteer" style="padding:1px 6px;font-size:9px;">Straight</span>
            <span class="chip" id="cvGear" style="padding:1px 6px;font-size:9px;">Park</span>
            <span class="sub r ell" id="carCaption">Top view</span>
          </div>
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
              <line x1="22" y1="0" x2="22" y2="300" stroke="#3a4252" stroke-width="2"/>
              <line x1="238" y1="0" x2="238" y2="300" stroke="#3a4252" stroke-width="2"/>
              <line class="dash" x1="40" y1="-40" x2="40" y2="340" stroke="#5c6476" stroke-width="3" stroke-dasharray="18 16"/>
              <line class="dash" x1="220" y1="-40" x2="220" y2="340" stroke="#5c6476" stroke-width="3" stroke-dasharray="18 16"/>
              <g id="speedLines" opacity="0" stroke="#8ab4ff" stroke-width="2" stroke-linecap="round">
                <line class="streak" x1="58" y1="0" x2="58" y2="40"/><line class="streak" x1="66" y1="0" x2="66" y2="26"/>
                <line class="streak" x1="194" y1="0" x2="194" y2="36"/><line class="streak" x1="202" y1="0" x2="202" y2="22"/>
              </g>
              <g id="carBody">
                <polygon id="beamL" points="98,52 72,0 116,0" fill="url(#beamGrad)" opacity="0"/>
                <polygon id="beamR" points="162,52 144,0 188,0" fill="url(#beamGrad)" opacity="0"/>
                <!-- 6 Always-Visible Transparent ToF Cones (4 corners + front center + rear center) -->
                <polygon id="tofBeamFL" class="tof-cone" points="85,56 44,26 68,12" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <polygon id="tofBeam"   class="tof-cone" points="130,44 108,6 152,6" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <polygon id="tofBeamFR" class="tof-cone" points="175,56 192,12 216,26" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <polygon id="tofBeamRL" class="tof-cone" points="86,254 46,276 66,294" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <polygon id="tofBeamRC" class="tof-cone" points="130,265 108,298 152,298" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <polygon id="tofBeamRR" class="tof-cone" points="174,254 194,294 214,276" fill="#22c55e" fill-opacity="0.20" stroke="#4ade80" stroke-opacity="0.45" stroke-width="1" stroke-dasharray="3 2"/>
                <text id="tofLabel" x="130" y="14" text-anchor="middle" class="svgtxt">--</text>
                <g class="wheel front" id="wFL" style="transform-origin:73px 95px"><rect x="64" y="75" width="18" height="40" rx="5"/><line x1="66" y1="86" x2="80" y2="86"/><line x1="66" y1="95" x2="80" y2="95"/><line x1="66" y1="104" x2="80" y2="104"/></g>
                <g class="wheel front" id="wFR" style="transform-origin:187px 95px"><rect x="178" y="75" width="18" height="40" rx="5"/><line x1="180" y1="86" x2="194" y2="86"/><line x1="180" y1="95" x2="194" y2="95"/><line x1="180" y1="104" x2="194" y2="104"/></g>
                <g class="wheel"><rect x="64" y="199" width="18" height="40" rx="5"/></g>
                <g class="wheel"><rect x="178" y="199" width="18" height="40" rx="5"/></g>
                <ellipse cx="101" cy="266" rx="9" ry="4" fill="#181c24" stroke="#64748b" stroke-width="1.2"/>
                <ellipse cx="159" cy="266" rx="9" ry="4" fill="#181c24" stroke="#64748b" stroke-width="1.2"/>
                <path d="M96 263 L164 263 L158 267 L102 267 Z" fill="#0b0e14" stroke="#334155" stroke-width="0.8"/>
                <path id="bodyShell" d="M 102 45 C 118 41, 142 41, 158 45 C 171 48, 179 58, 181 74 L 183 84 C 185 95, 185 106, 181 114 L 180 182 C 185 194, 185 210, 181 224 C 179 246, 172 259, 158 263 C 142 266, 118 266, 102 263 C 88 259, 81 246, 79 224 C 75 210, 75 194, 80 182 L 79 114 C 75 106, 75 95, 77 84 L 79 74 C 81 58, 89 48, 102 45 Z" fill="url(#bodyGrad)" stroke="#5b9bff" stroke-width="1.6"/>
                <path d="M 105 46 L 155 46 L 148 56 L 112 56 Z" fill="#070a10" stroke="#3b4a66" stroke-width="0.9"/>
                <path d="M 88 53 L 103 52 L 101 60 L 85 59 Z" fill="#090d14"/>
                <path d="M 172 53 L 157 52 L 159 60 L 175 59 Z" fill="#090d14"/>
                <path d="M 103 62 L 113 108 M 157 62 L 147 108" stroke="#7eb3ff" stroke-opacity="0.32" stroke-width="1.1" fill="none"/>
                <g stroke="#cbd5e1" stroke-width="0.9" fill="none" opacity="0.85">
                  <circle cx="122.5" cy="59" r="2.2"/><circle cx="127.5" cy="59" r="2.2"/>
                  <circle cx="132.5" cy="59" r="2.2"/><circle cx="137.5" cy="59" r="2.2"/>
                </g>
                <path d="M 94 110 C 118 103, 142 103, 166 110 L 157 142 C 138 139, 122 139, 103 142 Z" fill="url(#glassGrad)" stroke="#4f74a8" stroke-width="0.8"/>
                <path d="M 103 144 C 122 141, 138 141, 157 144 L 153 198 C 138 201, 122 201, 107 198 Z" fill="#101828" stroke="#2d4774" stroke-width="1"/>
                <path d="M 107 200 C 122 203, 138 203, 153 200 L 161 236 C 141 243, 119 243, 99 236 Z" fill="url(#glassGrad)" opacity="0.85"/>
                <path d="M 80 116 L 70 120 L 72 126 L 81 124 Z" fill="#1e293b" stroke="#64748b" stroke-width="0.8"/>
                <path d="M 180 116 L 190 120 L 188 126 L 179 124 Z" fill="#1e293b" stroke="#64748b" stroke-width="0.8"/>
                <rect x="108" y="48" width="44" height="4.5" rx="2.2" fill="#05070a"/>
                <rect id="scanner" class="scanner" x="108" y="48" width="12" height="4.5" rx="2.2" fill="#ff2a2a"/>
                <path id="hlL" d="M 86 64 L 106 58 L 104 65 L 87 69 Z" fill="#3a4252"/>
                <path id="hlR" d="M 174 64 L 154 58 L 156 65 L 173 69 Z" fill="#3a4252"/>
                <circle id="indFL" cx="84" cy="70" r="2.8" fill="#3a2a10"/><circle id="indFR" cx="176" cy="70" r="2.8" fill="#3a2a10"/>
                <circle id="indRL" cx="86" cy="249" r="2.8" fill="#3a2a10"/><circle id="indRR" cx="174" cy="249" r="2.8" fill="#3a2a10"/>
                <rect id="tlBar" x="110" y="255" width="40" height="3" rx="1.5" fill="#7f1d1d"/>
                <path id="tlL" d="M 88 253 L 112 255 L 110 259 L 89 258 Z" fill="#5a1414"/>
                <path id="tlR" d="M 172 253 L 148 255 L 150 259 L 171 258 Z" fill="#5a1414"/>
                <!-- 6 ToF Sensor Chips (4 corners + front center + rear center) -->
                <circle id="tofDotFC" class="tof-dot" cx="130" cy="44" r="3.4" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <circle id="tofDotFL" class="tof-dot" cx="85" cy="56" r="3.2" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <circle id="tofDotFR" class="tof-dot" cx="175" cy="56" r="3.2" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <circle id="tofDotRL" class="tof-dot" cx="86" cy="254" r="3.2" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <circle id="tofDotRR" class="tof-dot" cx="174" cy="254" r="3.2" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <circle id="tofDotRC" class="tof-dot" cx="130" cy="265" r="3.4" fill="#22d3ee" stroke="#070b12" stroke-width="1"/>
                <!-- 4 Individual Clickable Doors -->
                <g id="doorFL" class="car-hit" data-car-hit="door-fl" style="transform-origin:80px 124px">
                  <rect x="78" y="124" width="4" height="38" rx="2" fill="#6ba1ff"/>
                  <rect x="60" y="120" width="24" height="44" fill="transparent"/>
                </g>
                <g id="doorFR" class="car-hit" data-car-hit="door-fr" style="transform-origin:180px 124px">
                  <rect x="178" y="124" width="4" height="38" rx="2" fill="#6ba1ff"/>
                  <rect x="176" y="120" width="24" height="44" fill="transparent"/>
                </g>
                <g id="doorRL" class="car-hit" data-car-hit="door-rl" style="transform-origin:80px 168px">
                  <rect x="78" y="168" width="4" height="34" rx="2" fill="#6ba1ff"/>
                  <rect x="60" y="166" width="24" height="40" fill="transparent"/>
                </g>
                <g id="doorRR" class="car-hit" data-car-hit="door-rr" style="transform-origin:180px 168px">
                  <rect x="178" y="168" width="4" height="34" rx="2" fill="#6ba1ff"/>
                  <rect x="176" y="166" width="24" height="40" fill="transparent"/>
                </g>
                <!-- Generous Clickable Headlight & Taillight Tap Zones -->
                <rect class="car-hit" data-car-hit="headlights" x="78" y="50" width="34" height="26" rx="6" fill="transparent"/>
                <rect class="car-hit" data-car-hit="headlights" x="148" y="50" width="34" height="26" rx="6" fill="transparent"/>
                <rect class="car-hit" data-car-hit="taillights" x="82" y="244" width="96" height="24" rx="6" fill="transparent"/>
              </g>
              <text id="rearTofLabel" x="130" y="279" text-anchor="middle" class="svgtxt"></text>
              <text id="cliffLabel" x="130" y="294" text-anchor="middle" class="svgtxt">--</text>
            </svg>
            <div class="car-side left">
              <button type="button" class="car-fab" id="btnIdle" onclick="setMode('idle')">Idle</button>
              <button type="button" class="car-fab" id="btnManual" onclick="setMode('manual')">Manual</button>
              <button type="button" class="car-fab" id="btnAuto" onclick="setMode('autonomous')">Auto AI</button>
              <button type="button" class="car-fab" id="btnFollow" onclick="setMode('follow')">Follow</button>
              <button type="button" class="car-fab" id="btnCome" onclick="callBeeToMe()">Come</button>
              <button type="button" class="car-fab" id="btnGps" onclick="setMode('gps_follow')">GPS</button>
              <button type="button" class="car-fab" id="btnSentry" onclick="setMode('sentry')">Sentry</button>
            </div>
            <div class="car-side right">
              <button type="button" class="car-fab horn" id="carHornBtn" onclick="triggerHorn()">Horn</button>
              <button type="button" class="car-fab" id="carBypassBtn" onclick="toggleCarBypass()">Bypass</button>
              <button type="button" class="car-fab" id="carCtrBtn" onclick="sendCmd('jog',{throttle:0,steer:0,hold_ms:300})">Ctr</button>
              <button type="button" class="car-fab" id="carHazBtn" onclick="sendCmd('lights',{hazard:!lastLights.hazard})">Haz</button>
              <button type="button" class="car-fab" id="carGlowBtn" onclick="sendCmd('lights',{underglow:lastLights.underglow==='on'?'off':'on'})">Glow</button>
              <button type="button" class="car-fab danger" id="carStopBtn" onclick="sendEstop()">Stop</button>
            </div>
            <div class="joy-overlay" id="carJoy" aria-label="Proportional drive joystick">
              <div class="joy-ring" id="joyRing">
                <div class="joy-cross-h"></div>
                <div class="joy-cross-v"></div>
                <div class="joy-vec" id="joyVec"></div>
                <div class="joy-knob" id="joyKnob"></div>
              </div>
              <div class="joy-hud" id="joyHud">Drag to drive</div>
            </div>
            <div class="car-banner" id="carBanner"></div>
          </div>
          <div class="car-manual-bar" style="margin-top:4px;">
            <span class="label" style="flex:none;">Speed</span>
            <input id="carSpeedSlider" class="grow" type="range" min="20" max="100" value="55" oninput="syncSpeedControls(this.value,false)" onchange="syncSpeedControls(this.value,true)" />
            <b id="carSpeedLbl" class="num" style="flex:none;width:30px;text-align:right;font-size:10.5px;">55%</b>
            <select id="carMoodSel" onchange="syncMoodControls(this.value,true)" style="padding:3px 6px;font-size:10px;max-width:104px;">
              <option value="happy">Mood: Happy</option>
              <option value="curious">Mood: Curious</option>
              <option value="alert">Mood: Alert</option>
              <option value="listening">Mood: Listen</option>
              <option value="speaking">Mood: Speak</option>
              <option value="sleeping">Mood: Sleep</option>
            </select>
          </div>
        </div>
      </div>
    </section>

    <!-- TAB 2: BEE ASSISTANT -->
    <section class="pane" id="tab-bee">
      <div class="card grow-card">
        <div class="row">
          <button class="sm grow" id="spkBtn" onclick="togglePhoneSpeaker()">Speaker: Off</button>
          <button class="sm grow" id="micBtn" onclick="togglePhoneMic()">Mic: Off</button>
          <span class="chip" id="timersPill" style="display:none;"></span>
          <button class="chip ok" id="chatModePill" style="display:none;" onclick="sendCmd('chat',{text:'stop chatting'})">Chat: On</button>
        </div>
        <div class="muted ell" id="audioHint" style="margin:3px 0 5px;font-size:9.5px;">Bee-Car-WiFi: live camera, driving &amp; local AI · Add Home Wi-Fi for songs &amp; web.</div>
        <div class="chat-box" id="chatBox"></div>
        <div class="row" style="margin-top:5px;">
          <input id="chatText" type="text" class="grow" placeholder="Ask Bee anything..." onkeydown="if(event.key==='Enter')sendChat()" />
          <button class="primary sm" onclick="sendChat()">Ask</button>
          <button class="sm" onclick="speakText()">Speak</button>
        </div>
      </div>

      <div class="card">
        <div class="card-h"><h2>Music</h2><span class="r chip" id="musicStatus">Idle</span></div>
        <div class="row">
          <input id="songText" type="text" class="grow" placeholder="Song name..." onkeydown="if(event.key==='Enter')playSong()" />
          <button class="xs primary" onclick="playSong()">Play</button>
          <button class="xs" id="musicPauseBtn" onclick="sendCmd('music',{action:'toggle_pause'})" disabled>Pause</button>
          <button class="xs" onclick="sendCmd('music',{action:'stop'})">Stop</button>
        </div>
        <div class="row" style="margin-top:5px;">
          <span class="label" style="min-width:22px;">Vol</span>
          <input id="musicVolSlider" type="range" min="0" max="100" value="80" oninput="setMusicVolume(this.value,false)" onchange="setMusicVolume(this.value,true)" />
          <b id="musicVolTxt" class="num" style="min-width:30px;text-align:right;font-size:10.5px;">80%</b>
        </div>
        <div id="musicBarWrap" style="display:none;margin-top:4px;">
          <div class="row">
            <audio id="webMusicAudio" controls playsinline preload="auto" style="width:100%;height:28px;"></audio>
            <button id="playPhoneBtn" class="xs primary" style="display:none;" onclick="forcePlayMusic()">&#9654;</button>
          </div>
          <div id="musicHint" class="muted ell" style="display:none;margin-top:2px;color:#fcd34d;"></div>
        </div>
      </div>

      <div class="card">
        <div class="card-h"><h2>Teacher</h2><span class="r chip" id="tutorStatus">Off</span></div>
        <div class="row">
          <input id="tutorText" type="text" class="grow" placeholder="Topic..." />
          <button class="xs primary" onclick="startTutor()">Start</button>
          <button class="xs ghost" onclick="sendCmd('tutor',{topic:''})">End</button>
          <button class="xs" onclick="sendCmd('tutor',{topic:'English speaking'})">Eng</button>
          <button class="xs" onclick="sendCmd('tutor',{topic:'Python'})">Py</button>
          <button class="xs" onclick="sendCmd('tutor',{topic:'General knowledge quiz'})">Quiz</button>
        </div>
        <div id="homeSection" style="display:none;margin-top:5px;">
          <div class="chipset" id="homeDevices" style="max-height:52px;"></div>
        </div>
      </div>
    </section>

    <!-- TAB 3: CAR WI-FI & GPS HOMING -->
    <section class="pane" id="tab-gps">
      <div class="card">
        <div class="card-h">
          <h2>Car Wi-Fi &amp; Internet</h2>
          <span class="r chip ok" id="apStateChip">Bee-Car-WiFi</span>
        </div>
        <div class="g2">
          <div class="stat"><div class="k">Car Hotspot</div><div class="v sm num" id="apHostVal">10.42.0.1</div></div>
          <div class="stat"><div class="k">Direct Signal</div><div class="v sm num" id="rssiVal">--</div><div class="bar rssi"><i id="rssiBar"></i></div></div>
          <div class="stat"><div class="k">Internet Wi-Fi</div><div class="v sm" id="inetWifiInfo">Offline</div></div>
          <div class="stat"><div class="k">Homing Stage</div><div class="v sm" id="homingStageVal">IDLE</div></div>
        </div>
        <div class="muted ell" id="homingSub" style="margin-top:5px;">Come to Me tracks your phone signal directly over Bee-Car-WiFi.</div>
        <div class="g3" style="margin-top:6px;">
          <button class="sm primary" onclick="openWifiPicker()">Internet Wi-Fi</button>
          <button class="sm" id="gpsComeBtn" onclick="callBeeToMe()">Come to Me</button>
          <button class="sm" onclick="connectToBee()">Reconnect</button>
        </div>
      </div>

      <div class="card grow-card">
        <div class="card-h">
          <h2>GPS Homing &amp; Waypoint</h2>
          <div class="r">
            <span class="chip" id="gpsFixChip">No Fix</span>
            <button class="xs" id="gpsBtn" onclick="toggleGps()">Share GPS</button>
          </div>
        </div>
        <div class="g2">
          <div class="stat"><div class="k">Car Fix</div><div class="v sm num" id="carGps">--</div></div>
          <div class="stat"><div class="k">Target</div><div class="v sm num" id="phoneGps">--</div></div>
          <div class="stat"><div class="k">Distance</div><div class="v sm num" id="gpsDist">--</div></div>
          <div class="stat"><div class="k">Heading</div><div class="v sm num" id="gpsHdg">--</div></div>
        </div>
        <div class="label" style="margin-top:7px;">Manual Waypoint</div>
        <div class="row" style="margin-top:4px;">
          <input id="wpLat" type="text" class="grow" placeholder="Lat (e.g. 6.9271)" inputmode="decimal" />
          <input id="wpLon" type="text" class="grow" placeholder="Lon (e.g. 79.8612)" inputmode="decimal" />
        </div>
        <div class="g3" style="margin-top:5px;">
          <button class="sm primary" onclick="setManualWaypoint()">Set Target</button>
          <button class="sm" onclick="clearManualWaypoint()">Clear</button>
          <button class="sm ok-btn" id="gpsGoBtn" onclick="setMode('gps_follow')">Go to GPS</button>
        </div>
        <div class="muted ell" id="gpsMsg" style="margin-top:5px;">Share phone GPS or enter coordinates to drive outdoors.</div>
      </div>

      <div class="card" id="nativeHostCard" style="display:none;">
        <div class="card-h">
          <h2>Direct Pi Link</h2>
          <span class="sub r ell" id="nativeHostInfo"></span>
        </div>
        <div class="row">
          <input id="piHostIn" type="text" class="grow" placeholder="10.42.0.1 or orangepizero3w.local" />
          <button class="xs primary" onclick="setNativeHost()">Save</button>
          <button class="xs" onclick="rediscoverNativePi()">Home Wi-Fi</button>
        </div>
      </div>
    </section>

    <!-- TAB 4: SYSTEM -->
    <section class="pane" id="tab-sys">
      <div class="card">
        <div class="card-h"><h2>Orange Pi Health</h2><span class="r chip" id="uptimeChip">--</span></div>
        <div class="g3">
          <div class="stat"><div class="k">CPU</div><div class="v sm num" id="cpuPct">--</div><div class="bar"><i id="cpuBar"></i></div></div>
          <div class="stat"><div class="k">CPU / NPU</div><div class="v sm num" id="temps">--</div></div>
          <div class="stat"><div class="k">Memory</div><div class="v sm num" id="ramVal">--</div><div class="bar"><i id="ramBar"></i></div></div>
          <div class="stat"><div class="k">Disk</div><div class="v sm num" id="diskVal">--</div></div>
          <div class="stat"><div class="k">Home Wi-Fi</div><div class="v sm num" id="wifiVal">--</div></div>
          <div class="stat"><div class="k">Uptime</div><div class="v sm num" id="uptimeVal">--</div></div>
        </div>
      </div>

      <div class="card">
        <div class="card-h">
          <h2>Power &amp; AI Brain</h2>
          <div class="r">
            <a class="btn xs" href="/wiring">Wiring</a>
            <button class="xs danger" id="shutdownBtn" onclick="shutdownBee()">Shut down</button>
          </div>
        </div>
        <div class="seg-row">
          <span class="seg-lbl">Power</span>
          <div class="seg-btns c3">
            <button class="xs" id="pwrAuto" onclick="setPowerProfile('auto')">Auto</button>
            <button class="xs" id="pwrEco" onclick="setPowerProfile('eco')">Eco</button>
            <button class="xs" id="pwrPerf" onclick="setPowerProfile('performance')">Perf</button>
          </div>
        </div>
        <div class="seg-row" style="margin-top:5px;">
          <span class="seg-lbl">Brain</span>
          <div class="seg-btns c2">
            <button class="xs" id="aiSmart" onclick="setAiBrain('smart')">Smart (1.5B)</button>
            <button class="xs" id="aiFast" onclick="setAiBrain('fast')">Fast (0.5B)</button>
          </div>
        </div>
        <div class="muted ell" id="aiBrainStatus" style="margin-top:4px;display:none;"></div>
      </div>

      <div class="card" id="appUpdateCard">
        <div class="card-h">
          <h2>Software &amp; Updates</h2>
          <div class="r">
            <span class="chip" id="appVerChip">Web</span>
            <span class="chip" id="carSwChip">--</span>
          </div>
        </div>
        <div class="muted ell" id="updateStatus">Checking software status...</div>
        <div class="g3" style="margin-top:6px;">
          <button class="sm primary" id="updateAppBtn" style="display:none;" onclick="triggerAppUpdate()">Update App</button>
          <a class="btn sm primary" id="apkLink" href="/download/BeeCar.apk">Get APK</a>
          <button class="sm" id="otaCheckBtn" onclick="checkCarOta()">Check OTA</button>
          <button class="sm ok-btn" id="otaCarBtn" onclick="triggerCarOta()">Update Car</button>
        </div>
      </div>

      <div class="card grow-card">
        <div class="card-h"><h2>Hardware &amp; AI Modules</h2><span class="r chip" id="hwCountChip">--</span></div>
        <div class="chipset" id="hwGrid" style="flex:1;"></div>
      </div>
    </section>
  </div>

  <!-- Fixed 4-Tab Bottom Bar -->
  <nav class="tabbar">
    <button class="tab active" data-tab="tab-car" onclick="switchTab('tab-car')">
      <svg viewBox="0 0 24 24"><path d="M5 17h14M6 12l2-5h8l2 5M5 12h14a1 1 0 0 1 1 1v4H4v-4a1 1 0 0 1 1-1z"/><circle cx="7.5" cy="17" r="1.5"/><circle cx="16.5" cy="17" r="1.5"/></svg>
      <span>Car</span>
    </button>
    <button class="tab" data-tab="tab-bee" onclick="switchTab('tab-bee')">
      <svg viewBox="0 0 24 24"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
      <span>Bee</span>
    </button>
    <button class="tab" data-tab="tab-gps" onclick="switchTab('tab-gps')">
      <svg viewBox="0 0 24 24"><path d="M12 21s-7-6.2-7-11a7 7 0 0 1 14 0c0 4.8-7 11-7 11z"/><circle cx="12" cy="10" r="2.5"/></svg>
      <span>GPS/Net</span>
    </button>
    <button class="tab" data-tab="tab-sys" onclick="switchTab('tab-sys')">
      <span class="tab-dot" id="sysUpdateDot"></span>
      <svg viewBox="0 0 24 24"><rect x="4" y="4" width="16" height="16" rx="3"/><rect x="9" y="9" width="6" height="6"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M1 9h3M1 15h3M20 9h3M20 15h3"/></svg>
      <span>System</span>
    </button>
  </nav>
</div>

<!-- Car Internet-Only Wi-Fi Picker Modal -->
<div class="pick-modal" id="wifiModal" onclick="if(event.target===this)closeWifiPicker()">
  <div class="pick-card">
    <div class="pick-head">
      <h3>Car Internet Wi-Fi (Optional)</h3>
      <button class="xs danger" id="wifiDisconnBtn" style="display:none;" onclick="disconnectCarWifi()">Disconnect</button>
      <button class="xs" id="wifiRefreshBtn" onclick="refreshWifiPicker()">Refresh</button>
      <button class="xs" onclick="closeWifiPicker()" aria-label="Close">✕</button>
    </div>
    <div class="pick-status" id="wifiPickStatus">Your phone stays on Bee-Car-WiFi. Connect the car to Home Wi-Fi for songs &amp; web search.</div>
    <div class="pick-list" id="wifiPickList"></div>
  </div>
</div>

<script>
  const isHttp = location.protocol === 'http:' || location.protocol === 'https:';
  const hasNativeBle = () => !!(window.BeeNativeBle && window.BeeNativeBle.isAvailable && window.BeeNativeBle.isAvailable());
  const modeNames = {idle:'Idle', manual:'Manual', autonomous:'Auto AI', follow:'Follow', come_to_me:'Come', gps_follow:'GPS', sentry:'Sentry'};

  let activeTab = 'tab-car';
  let safetyBypassOn = false;
  let wifiOk = isHttp, inetConnected = false, inetSsid = '';
  let wifiFailStreak = 0;
  let lastLat = null, lastLon = null, gpsWatch = null;
  let lastLights = {headlights:'auto', hazard:false, underglow:'off'};
  let curPowerProfile = 'auto', curBrain = 'smart', curUiVer = null, wasDisconnected = false;

  const $ = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  function setHtml(el, html) { if (!el || el._html === html) return false; el._html = html; el.innerHTML = html; return true; }
  function tempTone(t) { return t == null ? '' : (t >= 85 ? 'danger' : (t >= 72 ? 'warn' : 'ok')); }
  function fmtUptime(s) { const d = Math.floor(s/86400), h = Math.floor((s%86400)/3600), m = Math.floor((s%3600)/60); return d ? `${d}d ${h}h ${m}m` : `${h}h ${m}m`; }
  function safetyTone(reason) {
    const r = String(reason || '');
    if (/^(OK|IDLE|MANUAL_READY|MANUAL_IDLE|SENTRY:WATCH)$/.test(r) || (r.includes('LOCKED') && r.endsWith('OK'))) return 'ok';
    if (/(CLIFF|OBS|FAULT|WATCHDOG|ESTOP|BYPASS)/.test(r)) return 'danger';
    if (/SLOW|SEARCH|SENTRY:PERSON/.test(r)) return 'warn';
    return '';
  }

  function apiBase() {
    if (isHttp) return '';
    const h = hasNativeBle() ? (window.BeeNativeBle.getPiHost() || '10.42.0.1') : '10.42.0.1';
    return `http://${h}:8080`;
  }

  // First-screen direct Car Wi-Fi splash control
  function setSplashState(state, msg) {
    const st = $('splashStatus'), btn = $('connectBeeBtn');
    if (st) {
      st.textContent = msg || '';
      st.className = 'splash-status' + (state === 'error' || state === 'disconnected' ? ' err' : (state === 'connected' ? ' ok' : ''));
    }
    if (btn) {
      btn.disabled = (state === 'connecting');
      btn.textContent = state === 'connecting' ? 'Connecting...' : 'Connect to Bee';
    }
  }
  function connectToBee() {
    if (hasNativeBle() && window.BeeNativeBle.connectToBee) {
      setSplashState('connecting', 'Joining Bee-Car-WiFi...');
      window.BeeNativeBle.connectToBee();
      return;
    }
    if (isHttp) {
      location.reload();
      return;
    }
    setSplashState('error', 'Connect your phone to Wi-Fi "Bee-Car-WiFi" (pass: beecar1234) and open http://10.42.0.1:8080/phone');
  }
  function connectHomeWifi() {
    if (hasNativeBle() && window.BeeNativeBle.connectHomeWifi) {
      setSplashState('connecting', 'Searching Home Wi-Fi for Orange Pi...');
      window.BeeNativeBle.connectHomeWifi();
      return;
    }
    if (hasNativeBle() && window.BeeNativeBle.rediscoverPi) {
      setSplashState('connecting', 'Searching Home Wi-Fi for Orange Pi...');
      window.BeeNativeBle.rediscoverPi();
    }
  }
  window.onNativeConnectState = (state, msg) => {
    setSplashState(state, msg);
    if (msg) setHomingSub(msg);
    updateConnBadge();
  };

  // Tabs & battery-friendly camera pause when leaving Car tab
  function switchTab(id) {
    activeTab = id;
    document.querySelectorAll('.pane').forEach(p => p.classList.toggle('active', p.id === id));
    document.querySelectorAll('.tab').forEach(b => b.classList.toggle('active', b.dataset.tab === id));
    if (id !== 'tab-car') { stopJog(); stopCam(); }
    else if (isHttp) reconnectCam(50);
  }

  const camImg = $('camImg'), camWrap = $('camWrap');
  let camRetryTimer = null, camWatchdog = null, camActive = false, camSnapMode = false;
  function clearCamTimers() {
    if (camRetryTimer) { clearTimeout(camRetryTimer); camRetryTimer = null; }
    if (camWatchdog) { clearTimeout(camWatchdog); camWatchdog = null; }
  }
  function stopCam() {
    camActive = false;
    clearCamTimers();
    camImg.removeAttribute('src');
    camWrap.classList.add('nosignal');
  }
  function startCam(delayMs = 0) {
    if (activeTab !== 'tab-car' || document.hidden || !isHttp) return;
    camActive = true;
    clearCamTimers();
    const go = () => {
      camRetryTimer = null;
      if (!camActive || activeTab !== 'tab-car' || document.hidden) return;
      if (camSnapMode) {
        camImg.src = '/snap.jpg?t=' + Date.now();
        camWatchdog = setTimeout(() => {
          camWatchdog = null;
          if (camActive && !document.hidden) startCam(300);
        }, 3500);
      } else {
        camImg.src = '/stream.mjpg?t=' + Date.now();
        camWatchdog = setTimeout(() => {
          camWatchdog = null;
          if (camActive && !document.hidden) {
            camSnapMode = true;
            startCam(50);
          }
        }, 4500);
      }
    };
    if (delayMs > 0) camRetryTimer = setTimeout(go, delayMs); else go();
  }
  function reconnectCam(delayMs = 0) {
    camSnapMode = false;
    startCam(delayMs);
  }
  camImg.addEventListener('error', () => {
    if (!camActive) return;
    clearCamTimers();
    camWrap.classList.add('nosignal');
    if (activeTab === 'tab-car' && !document.hidden) {
      if (!camSnapMode) {
        camSnapMode = true;
        startCam(600);
      } else {
        startCam(1500);
      }
    }
  });
  camImg.addEventListener('load', () => {
    if (!camActive) return;
    clearCamTimers();
    camWrap.classList.remove('nosignal');
    if (camSnapMode && activeTab === 'tab-car' && !document.hidden) {
      camRetryTimer = setTimeout(() => startCam(0), 180);
    }
  });
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) stopCam();
    else if (activeTab === 'tab-car' && isHttp) reconnectCam(80);
  });

  // Direct Car Wi-Fi Status & Internet Button
  function setHomingSub(msg) { const el = $('homingSub'); if (el) el.textContent = msg; }
  function updateConnBadge() {
    const dot = $('connDot'), txt = $('connText'), ib = $('inetWifiBtn');
    if (wifiOk) {
      dot.className = 'dot wifi';
      txt.textContent = (location.hostname === '10.42.0.1') ? 'Bee-Car-WiFi' : 'Wi-Fi';
    } else if (wifiFailStreak > 0 && wifiFailStreak < 3) {
      dot.className = 'dot';
      txt.textContent = 'Reconnecting...';
    } else {
      dot.className = 'dot off';
      txt.textContent = 'Offline';
    }
    if (ib) {
      if (inetConnected) {
        ib.className = 'inet-btn on';
        ib.textContent = 'Net On';
        ib.title = inetSsid ? `Internet via ${inetSsid}` : 'Internet connected';
      } else {
        ib.className = 'inet-btn off';
        ib.textContent = 'Internet';
        ib.title = 'Connect car to Home Wi-Fi for songs & web search';
      }
    }
    paintAudioButtons();
  }

  // ---------------- Car Internet-Only Wi-Fi Picker ----------------
  let wifiPollTimer = null, wifiPickNetworks = [], wifiPickCurrent = {}, wifiOpenPwSsid = null, wifiForcePwSsid = null;
  let wifiConnectTarget = '', wifiConnectStarted = 0;
  function stopWifiPoll() {
    if (wifiPollTimer) { clearInterval(wifiPollTimer); wifiPollTimer = null; }
  }
  function openWifiPicker() {
    const m = $('wifiModal');
    if (!m) return;
    stopWifiPoll();
    wifiOpenPwSsid = null;
    wifiForcePwSsid = null;
    m.classList.add('open');
    refreshWifiPicker();
  }
  function closeWifiPicker() {
    stopWifiPoll();
    const m = $('wifiModal');
    if (m) m.classList.remove('open');
  }
  function setWifiPickStatus(msg, tone) {
    const st = $('wifiPickStatus');
    if (!st) return;
    st.textContent = msg || '';
    st.className = 'pick-status' + (tone ? ' ' + tone : '');
  }
  async function disconnectCarWifi() {
    stopWifiPoll();
    setWifiPickStatus('Disconnecting car Internet Wi-Fi...', '');
    try {
      const r = await fetch(apiBase() + '/api/wifi_disconnect', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const data = await r.json();
      if (!data.ok) {
        setWifiPickStatus(data.error || 'Could not disconnect Wi-Fi.', 'err');
        return;
      }
      setWifiPickStatus('Disconnected Internet Wi-Fi. Still connected to Bee-Car-WiFi!', 'ok');
      setTimeout(refreshWifiPicker, 700);
    } catch (e) {
      setWifiPickStatus('Disconnect error: ' + (e.message || e), 'err');
    }
  }
  async function refreshWifiPicker() {
    stopWifiPoll();
    const list = $('wifiPickList'), dbtn = $('wifiDisconnBtn');
    if (!isHttp) {
      setWifiPickStatus('Tap Connect to Bee first, then add Home Wi-Fi for internet.', '');
      list.innerHTML = `<button class="sm primary" onclick="closeWifiPicker();connectToBee();">Connect to Bee</button>`;
      if (dbtn) dbtn.style.display = 'none';
      return;
    }
    setWifiPickStatus('Scanning Wi-Fi networks for car internet (phone stays on Bee-Car-WiFi)...', '');
    list.innerHTML = '<div class="muted" style="font-size:11px;padding:6px;">Scanning...</div>';
    try {
      const r = await fetch(apiBase() + '/api/wifi_scan', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const data = await r.json();
      if (!data.ok) {
        setWifiPickStatus(data.error || 'Wi-Fi scan failed.', 'err');
        list.innerHTML = '';
        return;
      }
      wifiPickNetworks = Array.isArray(data.networks) ? data.networks : [];
      wifiPickCurrent = data.wifi || {};
      const curSsid = wifiPickCurrent.ssid || '';
      if (dbtn) dbtn.style.display = curSsid ? 'inline-flex' : 'none';
      setWifiPickStatus(
        curSsid
          ? `Car internet: ${curSsid}. Your phone stays on Bee-Car-WiFi.`
          : 'Pick a Home Wi-Fi for songs & web search. Your phone stays on Bee-Car-WiFi.',
        curSsid ? 'ok' : ''
      );
      renderWifiPickList();
    } catch (e) {
      setWifiPickStatus('Could not scan Wi-Fi: ' + (e.message || e), 'err');
      list.innerHTML = '';
    }
  }
  function renderWifiPickList() {
    const list = $('wifiPickList');
    if (!list) return;
    if (!wifiPickNetworks.length) {
      list.innerHTML = '<div class="muted" style="font-size:11px;padding:6px;">No Wi-Fi networks found. Tap Refresh.</div>';
      return;
    }
    list.innerHTML = wifiPickNetworks.map(n => {
      const ssid = n.ssid || '';
      const sec = n.security || '';
      const sig = Number.isFinite(n.signal) ? n.signal : 0;
      const inUse = !!n.in_use;
      const saved = !!n.saved;
      const needsPw = !!sec && (!saved || wifiForcePwSsid === ssid);
      const pwOpen = wifiOpenPwSsid === ssid && needsPw;
      const tags = [];
      if (inUse) tags.push('<span class="pick-tag ok">Connected</span>');
      if (saved) tags.push('<span class="pick-tag bt">Saved</span>');
      tags.push(`<span>${sig}%</span>`);
      tags.push(`<span>${esc(sec || 'Open')}</span>`);
      let btn = '';
      if (inUse) {
        btn = `<span class="pick-tag ok">Internet On</span>`;
      } else {
        btn = `<button class="xs primary" data-ssid="${esc(ssid)}" data-sec="${esc(sec)}" data-saved="${saved ? '1' : '0'}" onclick="onWifiPickClick(this.dataset.ssid,this.dataset.sec,this.dataset.saved==='1')">Connect</button>`;
        if (saved && sec && wifiForcePwSsid !== ssid) {
          btn = `<div class="row" style="gap:4px;"><button class="xs" data-ssid="${esc(ssid)}" onclick="openWifiNewPw(this.dataset.ssid)">New pw</button>${btn}</div>`;
        }
      }
      const pwRow = pwOpen
        ? `<div class="pick-pw">` +
            `<input type="password" id="wifiPwInput" placeholder="Password for ${esc(ssid)}" autocomplete="off" />` +
            `<button class="xs" type="button" onclick="toggleWifiPwVis(this)">Show</button>` +
            `<button class="xs primary" type="button" data-ssid="${esc(ssid)}" onclick="joinWifiWithPw(this.dataset.ssid)">Join</button>` +
          `</div>`
        : '';
      return `<div class="pick-item ${inUse ? 'active' : ''}">` +
        `<div class="pick-row">` +
          `<div class="pick-meta"><div class="pick-name">${esc(ssid)}</div>` +
          `<div class="pick-sub">${tags.join('')}</div></div>` +
          btn +
        `</div>${pwRow}</div>`;
    }).join('');
    if (wifiOpenPwSsid) {
      const inp = $('wifiPwInput');
      if (inp) inp.focus();
    }
  }
  function openWifiNewPw(ssid) {
    wifiForcePwSsid = ssid;
    wifiOpenPwSsid = ssid;
    renderWifiPickList();
  }
  function toggleWifiPwVis(btn) {
    const inp = $('wifiPwInput');
    if (!inp) return;
    const show = inp.type === 'password';
    inp.type = show ? 'text' : 'password';
    btn.textContent = show ? 'Hide' : 'Show';
  }
  function onWifiPickClick(ssid, sec, saved) {
    if (!ssid) return;
    if (sec && (!saved || wifiForcePwSsid === ssid)) {
      wifiOpenPwSsid = ssid;
      renderWifiPickList();
      return;
    }
    submitWifiConnect(ssid, saved ? null : '');
  }
  function joinWifiWithPw(ssid) {
    const inp = $('wifiPwInput');
    const pw = inp ? inp.value : '';
    if (!pw) {
      setWifiPickStatus('Enter the Wi-Fi password first.', 'err');
      if (inp) inp.focus();
      return;
    }
    submitWifiConnect(ssid, pw);
  }
  window.onNativeWifiState = (state, msg) => {
    if (msg) setHomingSub(msg);
    setSplashState(state, msg);
    const wm = $('wifiModal');
    if (wm && wm.classList.contains('open')) {
      const tone = state === 'connected' ? 'ok' : ((state === 'unreachable' || state === 'error') ? 'err' : '');
      setWifiPickStatus(msg || '', tone);
      if (state === 'connected') closeWifiPicker();
    }
    updateConnBadge();
  };
  async function submitWifiConnect(ssid, password) {
    stopWifiPoll();
    wifiConnectTarget = ssid;
    wifiConnectStarted = Date.now();
    setWifiPickStatus(`Connecting car to ${ssid} for internet...`, '');
    try {
      const r = await fetch(apiBase() + '/api/wifi_connect', {
        method: 'POST',
        headers: {'Content-Type':'application/json'},
        body: JSON.stringify({ssid, password})
      });
      const data = await r.json();
      if (!data.ok) {
        setWifiPickStatus(data.error || 'Could not start Wi-Fi connection.', 'err');
        return;
      }
      wifiPollTimer = setInterval(pollWifiConnectStatus, 1200);
    } catch (e) {
      setWifiPickStatus('Failed to send Wi-Fi request: ' + (e.message || e), 'err');
    }
  }
  async function pollWifiConnectStatus() {
    if (Date.now() - wifiConnectStarted > 65000) {
      stopWifiPoll();
      setWifiPickStatus(`Timed out waiting for ${wifiConnectTarget}. Check the password and retry.`, 'err');
      return;
    }
    try {
      const r = await fetch(apiBase() + '/api/wifi_status', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const data = await r.json();
      if (!data.ok) return;
      const lr = data.last_result || {};
      if (lr.ssid && lr.ssid !== wifiConnectTarget) return;
      if (lr.time && lr.time < (wifiConnectStarted / 1000) - 5) return;
      if (lr.state === 'connected') {
        stopWifiPoll();
        // Keep the phone directly on Bee-Car-WiFi (10.42.0.1); car now uses wlan0 for internet!
        setWifiPickStatus(`Car connected to ${wifiConnectTarget} for internet!`, 'ok');
        refresh();
        setTimeout(closeWifiPicker, 800);
      } else if (lr.state === 'failed') {
        stopWifiPoll();
        setWifiPickStatus(lr.message || 'Wi-Fi connection failed.', 'err');
      }
    } catch (_) {
      setWifiPickStatus(`Connecting car to ${wifiConnectTarget}...`, '');
    }
  }

  async function sendCmd(action, payload) {
    const body = Object.assign({}, payload || {});
    if (isHttp) {
      const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 4500);
      try {
        const r = await fetch('/api/' + action, {
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal:ctl.signal
        });
        return await r.json();
      } catch (_) { return null; }
      finally { clearTimeout(timer); }
    }
    const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 4000);
    try {
      const r = await fetch(apiBase() + '/api/' + action, {
        method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body), signal:ctl.signal
      });
      return await r.json();
    } catch (_) { return null; }
    finally { clearTimeout(timer); }
  }
  const postApi = (url, body) => fetch(apiBase() + url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body||{})}).then(r=>r.json()).catch(()=>({}));

  function setMode(m) { sendCmd('mode', {mode: m}); }
  function cyclePower() { const o = ['auto','eco','performance']; setPowerProfile(o[(o.indexOf(curPowerProfile)+1)%o.length]); }
  function setPowerProfile(profile) {
    curPowerProfile = profile;
    if ($('pwrAuto')) $('pwrAuto').classList.toggle('on', profile === 'auto');
    if ($('pwrEco')) $('pwrEco').classList.toggle('on', profile === 'eco');
    if ($('pwrPerf')) $('pwrPerf').classList.toggle('on', profile === 'performance');
    sendCmd('power', {profile});
  }
  async function setAiBrain(size) {
    const st = $('aiBrainStatus');
    if (st) { st.style.display = 'block'; st.textContent = `Switching AI brain to ${size === 'fast' ? 'Fast (0.5B)' : 'Smart (1.5B)'}...`; }
    if ($('aiSmart')) $('aiSmart').disabled = true;
    if ($('aiFast')) $('aiFast').disabled = true;
    const res = await sendCmd('ai_model', {size});
    if (res && res.ok === false && st) {
      st.textContent = res.message || res.error || 'Could not switch AI brain.';
      if ($('aiSmart')) $('aiSmart').disabled = false;
      if ($('aiFast')) $('aiFast').disabled = false;
    }
  }
  function toggleBrain() { setAiBrain(curBrain === 'fast' ? 'smart' : 'fast'); }
  function sendEstop() { stopJog(); sendCmd('estop', {}); }
  function callBeeToMe() {
    const body = {};
    if (lastLat != null && lastLon != null) { body.lat = lastLat; body.lon = lastLon; }
    sendCmd('come_to_me', body);
  }
  function sendChat() {
    const el = $('chatText'), text = el.value.trim();
    if (!text) return;
    if (!wifiOk) {
      $('chatBox').innerHTML += `<div class="msg-u"><b>You</b>${esc(text)}</div>`;
      $('chatBox').scrollTop = $('chatBox').scrollHeight;
    }
    sendCmd('chat', {text});
    el.value = '';
  }
  function speakText() { const el = $('chatText'); if (!el.value.trim()) return; sendCmd('speak', {text:el.value.trim()}); el.value = ''; }
  function playSong() { unlockWebAudio(); const q = $('songText').value.trim(); sendCmd('music', {action:'play', query:q}); }
  function startTutor() { sendCmd('tutor', {topic: $('tutorText').value.trim() || 'English speaking'}); }
  function setGpsMsg(msg, isErr = false) {
    const el = $('gpsMsg');
    if (!el) return;
    el.textContent = msg;
    el.style.color = isErr ? '#fca5a5' : 'var(--muted)';
  }
  async function setManualWaypoint() {
    const latRaw = $('wpLat').value.trim(), lonRaw = $('wpLon').value.trim();
    const lat = Number(latRaw), lon = Number(lonRaw);
    if (!latRaw || !lonRaw || !Number.isFinite(lat) || !Number.isFinite(lon)) {
      setGpsMsg('Enter valid numeric Latitude & Longitude.', true);
      return;
    }
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) {
      setGpsMsg('Latitude must be -90..90 and Longitude -180..180.', true);
      return;
    }
    const res = await sendCmd('target_gps', {lat, lon, accuracy_m:1});
    if (res && res.ok) setGpsMsg(`Target saved: ${lat.toFixed(5)}, ${lon.toFixed(5)}`);
    else setGpsMsg((res && res.error) || 'Failed to save waypoint.', true);
  }
  async function clearManualWaypoint() {
    const res = await sendCmd('target_gps', {clear: true});
    if (res && res.ok) {
      $('wpLat').value = '';
      $('wpLon').value = '';
      lastLat = null; lastLon = null;
      setGpsMsg('Target waypoint cleared.');
    }
  }

  // Transparent Proportional Drag Joystick over Audi RS7 View
  let activeJog = null, jogTimer = null, joyPid = null;
  let lastJogSendT = 0, lastSentThr = 0, lastSentStr = 0;
  function sendJogStep(force = false) {
    if (!activeJog) return;
    const maxSpd = Number(($('carSpeedSlider') || $('speedSlider') || {value: 55}).value) / 100.0;
    const bypass = safetyBypassOn;
    const thr = Math.round(activeJog.t * maxSpd * 1000) / 1000;
    const str = Math.round(activeJog.s * 1000) / 1000;
    lastJogSendT = performance.now();
    lastSentThr = thr;
    lastSentStr = str;
    sendCmd('jog', {throttle: thr, steer: str, hold_ms: 380, bypass_safety: bypass});
  }
  function updateJoyFromPointer(e) {
    const ring = $('joyRing'), knob = $('joyKnob'), vec = $('joyVec'), hud = $('joyHud');
    if (!ring || !knob || !vec || !hud) return;
    const rect = ring.getBoundingClientRect();
    const maxR = Math.max(36, rect.width / 2 - 22);
    let dx = e.clientX - joyOriginX;
    let dy = e.clientY - joyOriginY;
    let dist = Math.hypot(dx, dy);
    if (dist > maxR) {
      dx = dx * maxR / dist;
      dy = dy * maxR / dist;
      dist = maxR;
    }
    knob.style.transform = `translate(${dx.toFixed(1)}px, ${dy.toFixed(1)}px)`;
    const angle = Math.atan2(dy, dx);
    vec.style.transform = `rotate(${angle.toFixed(3)}rad)`;
    vec.style.width = `${dist.toFixed(1)}px`;
    vec.style.opacity = dist > 4 ? '1' : '0';

    const mag = dist / maxR;
    let t = 0, s = 0;
    if (mag >= 0.08 && dist > 0) {
      const eff = (mag - 0.08) / 0.92;
      t = (-dy / dist) * eff;
      s = (dx / dist) * eff;
    }
    activeJog = {t, s};

    const maxSpdPct = Number(($('carSpeedSlider') || $('speedSlider') || {value: 55}).value);
    const maxSpd = maxSpdPct / 100.0;
    const thrPct = Math.round(Math.abs(t) * maxSpdPct);
    const strPct = Math.round(Math.abs(s) * 100);
    if (t === 0 && s === 0) {
      hud.textContent = 'HOLD';
    } else if (thrPct >= 2 && strPct >= 10) {
      hud.textContent = `${t > 0 ? 'FWD' : 'REV'} ${thrPct}% · ${s > 0 ? 'R' : 'L'} ${strPct}%`;
    } else if (thrPct >= 2) {
      hud.textContent = `${t > 0 ? 'FWD' : 'REV'} ${thrPct}%`;
    } else {
      hud.textContent = `STEER ${s > 0 ? 'R' : 'L'} ${strPct}%`;
    }

    carAnim.thr = t * maxSpd;
    carAnim.steer = s;
    $('wFL').style.transform = $('wFR').style.transform = `rotate(${(s * 32).toFixed(1)}deg)`;

    if (performance.now() - lastJogSendT >= 90 &&
        (Math.abs(t * maxSpd - lastSentThr) >= 0.04 || Math.abs(s - lastSentStr) >= 0.05)) {
      sendJogStep();
    }
  }
  // Interactive Car Doors, Lights, Horn & Synced Manual Controls
  const carDoors = {fl:false, fr:false, rl:false, rr:false};
  let lastDoorTapT = 0, lastServerDoor = false;
  let joyOriginX = 0, joyOriginY = 0, joyDragging = false;
  function applyCarDoors() {
    const map = [
      ['doorFL', carDoors.fl ? 58 : 0],
      ['doorFR', carDoors.fr ? -58 : 0],
      ['doorRL', carDoors.rl ? 52 : 0],
      ['doorRR', carDoors.rr ? -52 : 0],
    ];
    map.forEach(([id, deg]) => {
      const el = $(id);
      if (el) el.style.transform = `rotate(${deg}deg)`;
    });
  }
  function triggerHorn() {
    sendCmd('beep', {});
    const b = $('carHornBtn');
    if (!b) return;
    b.classList.add('on');
    setTimeout(() => b.classList.remove('on'), 220);
  }
  function syncSpeedControls(val, send) {
    const pct = Math.max(20, Math.min(100, Math.round(Number(val) || 55)));
    if ($('speedSlider')) $('speedSlider').value = pct;
    if ($('speedLbl')) $('speedLbl').textContent = pct + '%';
    if ($('carSpeedSlider')) $('carSpeedSlider').value = pct;
    if ($('carSpeedLbl')) $('carSpeedLbl').textContent = pct + '%';
    if (send) sendCmd('speed', {percent: pct});
  }
  function syncBypassControl(checked) {
    safetyBypassOn = !!checked;
    if ($('safetyBypass')) $('safetyBypass').checked = safetyBypassOn;
    if ($('carBypassBtn')) $('carBypassBtn').classList.toggle('on', safetyBypassOn);
  }
  function toggleCarBypass() {
    const next = !safetyBypassOn;
    syncBypassControl(next);
    sendCmd('safety', {bypass: next});
  }
  function syncMoodControls(val, send) {
    if ($('moodSel') && [...$('moodSel').options].some(o => o.value === val)) $('moodSel').value = val;
    if ($('carMoodSel') && [...$('carMoodSel').options].some(o => o.value === val)) $('carMoodSel').value = val;
    if (send) sendCmd('mood', {mood: val});
  }
  function handleCarTap(hit) {
    if (!hit) return;
    if (hit === 'headlights') {
      const hlIsOn = lastLights.headlights === 'low' || lastLights.headlights === 'high' ||
        (lastLights.headlights !== 'off' && Number(lastLights.hl_pwm) > 0);
      const next = hlIsOn ? 'off' : 'low';
      lastLights = {...lastLights, headlights: next, hl_pwm: next === 'off' ? 0 : 180};
      applyLights(lastLights);
      sendCmd('lights', {headlights: next});
      return;
    }
    if (hit === 'taillights') {
      const nextHz = !lastLights.hazard;
      lastLights = {...lastLights, hazard: nextHz};
      applyLights(lastLights);
      sendCmd('lights', {hazard: nextHz});
      return;
    }
    if (hit.startsWith('door-')) {
      const key = hit.slice(5);
      if (!(key in carDoors)) return;
      carDoors[key] = !carDoors[key];
      lastDoorTapT = Date.now();
      applyCarDoors();
      sendCmd('door', {action: carDoors[key] ? 'open' : 'close', door: key});
    }
  }
  function startJoyDrag(e) {
    const view = $('carView');
    if (view) view.classList.add('dragging');
    joyDragging = true;
    joyPid = e.pointerId;
    const joy = $('carJoy');
    if (joy) joy.classList.add('dragging');
    updateJoyFromPointer(e);
    sendJogStep(true);
    if (!jogTimer) jogTimer = setInterval(() => sendJogStep(true), 160);
  }
  function stopJog() {
    if (jogTimer) { clearInterval(jogTimer); jogTimer = null; }
    joyPid = null;
    joyDragging = false;
    const view = $('carView'), joy = $('carJoy'), knob = $('joyKnob'), vec = $('joyVec'), hud = $('joyHud');
    if (view) view.classList.remove('dragging');
    if (joy) joy.classList.remove('dragging');
    if (knob) knob.style.transform = '';
    if (vec) { vec.style.width = '0'; vec.style.opacity = '0'; }
    if (hud) hud.textContent = 'Drag to drive';
    if (activeJog) {
      activeJog = null;
      carAnim.thr = 0;
      carAnim.steer = 0;
      lastSentThr = 0;
      lastSentStr = 0;
      sendCmd('jog', {throttle: 0, steer: 0, hold_ms: 250});
    }
  }
  const carViewEl = $('carView');
  if (carViewEl) {
    carViewEl.addEventListener('pointerdown', e => {
      if (e.target && e.target.closest && e.target.closest('.car-side, .car-fab')) return;
      // Only dragging the central knob moves the car; outer ring touches do nothing.
      if (e.target && e.target.closest && e.target.closest('#joyKnob')) {
        e.preventDefault();
        try { carViewEl.setPointerCapture(e.pointerId); } catch (_) {}
        joyOriginX = e.clientX;
        joyOriginY = e.clientY;
        startJoyDrag(e);
        return;
      }
      const hitEl = e.target && e.target.closest ? e.target.closest('[data-car-hit]') : null;
      if (hitEl) {
        e.preventDefault();
        handleCarTap(hitEl.dataset.carHit);
      }
    });
    carViewEl.addEventListener('pointermove', e => {
      if (!joyDragging || joyPid !== e.pointerId) return;
      e.preventDefault();
      updateJoyFromPointer(e);
    });
    const endCarPtr = e => { if (joyPid === e.pointerId) stopJog(); };
    carViewEl.addEventListener('pointerup', endCarPtr);
    carViewEl.addEventListener('pointercancel', stopJog);
    carViewEl.addEventListener('lostpointercapture', stopJog);
  }
  window.addEventListener('blur', stopJog);

  // Draggable horizontal split bar between Camera & Audi RS7 Animation (default 1/3 + 2/3)
  function applyCarSplit(ratio) {
    const camPane = $('carSplitCam'), animPane = $('carSplitAnim');
    if (!camPane || !animPane) return;
    const r = Math.max(0.16, Math.min(0.84, Number(ratio) || (1 / 3)));
    camPane.style.flex = `${r.toFixed(4)} 1 0`;
    animPane.style.flex = `${(1 - r).toFixed(4)} 1 0`;
  }
  const carSplitBar = $('carSplitBar'), carSplitEl = $('carSplit');
  if (carSplitBar && carSplitEl) {
    let splitPid = null;
    applyCarSplit(1 / 3);
    const updateSplitFromPtr = e => {
      const rect = carSplitEl.getBoundingClientRect();
      const avail = rect.height - carSplitBar.offsetHeight;
      if (avail <= 0) return;
      const topH = e.clientY - rect.top - (carSplitBar.offsetHeight / 2);
      applyCarSplit(topH / avail);
    };
    const endSplit = e => {
      if (splitPid !== null && e.pointerId !== undefined && e.pointerId !== splitPid) return;
      splitPid = null;
      carSplitBar.classList.remove('dragging');
    };
    carSplitBar.addEventListener('pointerdown', e => {
      e.preventDefault();
      splitPid = e.pointerId;
      carSplitBar.classList.add('dragging');
      try { carSplitBar.setPointerCapture(e.pointerId); } catch (_) {}
      updateSplitFromPtr(e);
    });
    carSplitBar.addEventListener('pointermove', e => {
      if (splitPid === null || e.pointerId !== splitPid) return;
      e.preventDefault();
      updateSplitFromPtr(e);
    });
    carSplitBar.addEventListener('pointerup', endSplit);
    carSplitBar.addEventListener('pointercancel', endSplit);
    carSplitBar.addEventListener('lostpointercapture', endSplit);
    carSplitBar.addEventListener('dblclick', () => applyCarSplit(1 / 3));
  }

  // Lights & RSSI helpers
  function applyLights(lt) {
    if (!lt) return;
    lastLights = lt;
    if ($('pHlAuto')) $('pHlAuto').classList.toggle('on', lt.headlights === 'auto');
    if ($('pHlLow')) $('pHlLow').classList.toggle('on', lt.headlights === 'low');
    if ($('pHlHigh')) $('pHlHigh').classList.toggle('on', lt.headlights === 'high');
    if ($('pHlOff')) $('pHlOff').classList.toggle('on', lt.headlights === 'off');
    if ($('pHz')) $('pHz').classList.toggle('on', !!lt.hazard);
    if ($('pUg')) $('pUg').classList.toggle('on', lt.underglow === 'on');
    if ($('carHazBtn')) $('carHazBtn').classList.toggle('on', !!lt.hazard);
    if ($('carGlowBtn')) $('carGlowBtn').classList.toggle('on', lt.underglow === 'on');
  }
  function applyRssi(rssi) {
    const txt = rssi != null ? `${Math.round(rssi)} dBm` : '--';
    if ($('rssiVal')) $('rssiVal').textContent = txt;
    if ($('rssiTop')) $('rssiTop').textContent = rssi != null ? `${Math.round(rssi)}` : '--';
    const pct = rssi != null ? Math.max(0, Math.min(100, (rssi + 90) / 55 * 100)) : 0;
    if ($('rssiBar')) $('rssiBar').style.width = pct.toFixed(0) + '%';
  }

  // GPS Sharing
  let nativeGpsOn = false;
  window.onNativeGps = (lat, lon, acc) => {
    lastLat = Number(lat); lastLon = Number(lon);
    $('gpsBtn').classList.add('on'); $('gpsBtn').textContent = 'GPS On';
    sendCmd('target_gps', {lat: lastLat, lon: lastLon, accuracy_m: Number(acc) || 5});
  };
  function toggleGps() {
    if (hasNativeBle() && window.BeeNativeBle.startNativeGps) {
      if (nativeGpsOn) {
        nativeGpsOn = false;
        try { window.BeeNativeBle.stopNativeGps(); } catch (_) {}
        $('gpsBtn').classList.remove('on');
        $('gpsBtn').textContent = 'Share GPS';
        return;
      }
      nativeGpsOn = true;
      $('gpsBtn').textContent = 'GPS...';
      try { window.BeeNativeBle.startNativeGps(); } catch (_) { nativeGpsOn = false; $('gpsBtn').textContent = 'GPS Err'; }
      return;
    }
    if (gpsWatch !== null) {
      navigator.geolocation.clearWatch(gpsWatch);
      gpsWatch = null;
      $('gpsBtn').classList.remove('on');
      $('gpsBtn').textContent = 'Share GPS';
      return;
    }
    if (!navigator.geolocation) { $('gpsBtn').textContent = 'No GPS'; return; }
    $('gpsBtn').textContent = 'GPS...';
    gpsWatch = navigator.geolocation.watchPosition(pos => {
      const {latitude, longitude, accuracy} = pos.coords;
      lastLat = latitude; lastLon = longitude;
      $('gpsBtn').classList.add('on'); $('gpsBtn').textContent = 'GPS On';
      sendCmd('target_gps', {lat:latitude, lon:longitude, accuracy_m:accuracy});
    }, () => { $('gpsBtn').textContent = 'GPS Err'; }, {enableHighAccuracy:true, maximumAge:1500, timeout:10000});
  }

  // Live 1:18 Audi RS7 Top-View Animation
  const carAnim = {thr:0, steer:0, road:0, streak:0, last:performance.now()};
  const dashEls = document.querySelectorAll('#carView .dash');
  const streakEls = document.querySelectorAll('#carView .streak');
  function carFrame(now) {
    const dt = Math.min(0.1, (now - carAnim.last) / 1000);
    carAnim.last = now;
    if (activeTab === 'tab-car') {
      const speed = carAnim.thr * 520;
      carAnim.road = (carAnim.road + speed * dt) % 34;
      dashEls.forEach(el => el.style.strokeDashoffset = -carAnim.road);
      carAnim.streak = (carAnim.streak + speed * 1.6 * dt + 340) % 340;
      streakEls.forEach((el, i) => el.setAttribute('transform', `translate(0 ${(carAnim.streak + i * 85) % 340 - 40})`));
    }
    requestAnimationFrame(carFrame);
  }
  requestAnimationFrame(carFrame);

  function updateCar(d) {
    const thr = Math.max(-1, Math.min(1, Number(d.throttle) || 0));
    const steer = Math.max(-1, Math.min(1, Number(d.steer) || 0));
    carAnim.thr = thr; carAnim.steer = steer;
    const moving = Math.abs(thr) > 0.03, active = d.mode && d.mode !== 'idle';
    const deg = steer * 32;
    $('wFL').style.transform = $('wFR').style.transform = `rotate(${deg}deg)`;
    $('carBody').style.transform = `rotate(${(moving ? steer * Math.sign(thr) * 7 : 0).toFixed(1)}deg)`;
    $('speedLines').setAttribute('opacity', Math.max(0, (Math.abs(thr) - 0.25) / 0.6).toFixed(2));
    const lt = d.lights || {};
    const hlOn = lt.hl_pwm > 0 || (active && lt.headlights !== 'off');
    const hlHigh = lt.headlights === 'high';
    const hzBlink = !!lt.hazard;
    const ugOn = lt.ug_pwm > 0 || lt.underglow === 'on';
    $('hlL').style.fill = $('hlR').style.fill = hlOn ? (hlHigh ? '#ffffff' : '#fff6c8') : '#3a4252';
    $('beamL').setAttribute('opacity', hlOn && thr >= 0 ? (hlHigh ? 0.85 : 0.55) : 0);
    $('beamR').setAttribute('opacity', hlOn && thr >= 0 ? (hlHigh ? 0.85 : 0.55) : 0);
    $('bodyShell').style.filter = ugOn ? 'drop-shadow(0 0 8px rgba(76,141,255,0.75))' : '';
    const braking = (active && !moving) || lt.tl_pwm >= 200;
    $('tlL').style.fill = $('tlR').style.fill = thr < -0.03 ? '#f4f6fb' : (braking ? '#ff3b3b' : '#5a1414');
    $('tlBar').style.fill = braking ? '#ff3b3b' : (active || hlOn ? '#dc2626' : '#5a1414');
    const blinkL = hzBlink || steer < -0.25, blinkR = hzBlink || steer > 0.25;
    [$('indFL'), $('indRL')].forEach(el => { el.classList.toggle('blink', blinkL); el.style.fill = blinkL ? '#f5a524' : '#3a2a10'; });
    [$('indFR'), $('indRR')].forEach(el => { el.classList.toggle('blink', blinkR); el.style.fill = blinkR ? '#f5a524' : '#3a2a10'; });
    const serverDoor = !!d.door_open;
    if (serverDoor !== lastServerDoor && Date.now() - lastDoorTapT > 1500) {
      lastServerDoor = serverDoor;
      if (serverDoor) {
        carDoors.fr = true;
      } else {
        carDoors.fl = false; carDoors.fr = false; carDoors.rl = false; carDoors.rr = false;
      }
      applyCarDoors();
    }
    $('scanner').style.animationDuration = moving ? '0.7s' : (active ? '1.1s' : '1.8s');

    // Always show all 6 transparent ToF cones; recolor clear=green, slow=amber, stop=red
    const paintTofZone = (coneEl, dotEl, mm) => {
      if (!coneEl) return;
      let fill = '#22c55e', fop = '0.20', stroke = '#4ade80', sop = '0.45', dot = '#22d3ee';
      if (mm != null && mm < 160) {
        fill = '#ef4444'; fop = '0.56'; stroke = '#f87171'; sop = '0.95'; dot = '#ef4444';
      } else if (mm != null && mm < 320) {
        fill = '#f59e0b'; fop = '0.42'; stroke = '#fbbf24'; sop = '0.85'; dot = '#fbbf24';
      }
      coneEl.setAttribute('fill', fill);
      coneEl.setAttribute('fill-opacity', fop);
      coneEl.setAttribute('stroke', stroke);
      coneEl.setAttribute('stroke-opacity', sop);
      if (dotEl) dotEl.setAttribute('fill', dot);
    };
    const paintCenterTofZone = (coneEl, dotEl, mm, tilted) => {
      if (!tilted) { paintTofZone(coneEl, dotEl, mm); return; }
      if (!coneEl) return;
      let fill = '#22c55e', fop = '0.20', stroke = '#4ade80', sop = '0.45', dot = '#22d3ee';
      if (mm != null && (mm > 145 || mm < 45)) {
        fill = '#ef4444'; fop = '0.56'; stroke = '#f87171'; sop = '0.95'; dot = '#ef4444';
      } else if (mm != null && mm > 120) {
        fill = '#f59e0b'; fop = '0.42'; stroke = '#fbbf24'; sop = '0.85'; dot = '#fbbf24';
      }
      coneEl.setAttribute('fill', fill);
      coneEl.setAttribute('fill-opacity', fop);
      coneEl.setAttribute('stroke', stroke);
      coneEl.setAttribute('stroke-opacity', sop);
      if (dotEl) dotEl.setAttribute('fill', dot);
    };
    const tilted = !!d.tilted_centers;
    const fc = d.front_center_mm != null ? d.front_center_mm : d.front_mm;
    const rc = d.rear_center_mm != null ? d.rear_center_mm : d.rear_mm;
    paintCenterTofZone($('tofBeam'),   $('tofDotFC'), fc, tilted);
    paintTofZone($('tofBeamFL'), $('tofDotFL'), d.front_left_mm);
    paintTofZone($('tofBeamFR'), $('tofDotFR'), d.front_right_mm);
    paintTofZone($('tofBeamRL'), $('tofDotRL'), d.rear_left_mm);
    paintTofZone($('tofBeamRR'), $('tofDotRR'), d.rear_right_mm);
    paintCenterTofZone($('tofBeamRC'), $('tofDotRC'), rc, tilted);
    $('tofLabel').textContent = fc == null ? 'Front: clear' : (tilted ? `FC↓ ${fc} mm` : `Front ${fc} mm`);
    $('tofLabel').setAttribute('y', 14);
    $('rearTofLabel').textContent = rc == null ? '' : (tilted ? `RC↓ ${rc} mm` : `Rear ${rc} mm`);
    if (tilted) {
      const fDrop = fc != null && fc > 145, rDrop = rc != null && rc > 145;
      $('cliffLabel').textContent = (fDrop || rDrop) ? 'STAIRS DROP DETECTED!' : `Stairs OK (FC ${fc??'--'} · RC ${rc??'--'})`;
    } else {
      $('cliffLabel').textContent = d.cliff_mm == null ? 'Cliff: no sensor' : `Cliff ${d.cliff_mm} mm`;
    }
    const reason = String(d.reason || '');
    const alert = /(REAR|CLIFF|OBS|FAULT|WATCHDOG|ESTOP)/.test(reason) && !/OK$/.test(reason);
    $('carView').classList.toggle('alert', alert);
    $('carBanner').textContent = alert ? reason.replace(/_/g, ' ') : '';
    $('cvSpeed').textContent = `${Math.round(Math.abs(thr) * 100)}%`;
    $('cvSteer').textContent = Math.abs(steer) < 0.08 ? 'Straight' : `${steer < 0 ? 'L' : 'R'} ${Math.round(Math.abs(deg))}°`;
    $('cvGear').textContent = thr > 0.03 ? 'Drive' : (thr < -0.03 ? 'Reverse' : (active ? 'Neutral' : 'Park'));
    $('carCaption').textContent = `${modeNames[d.mode] || d.mode || '--'}${d.door_open ? ' · door open' : ''}`;
  }

  // Phone Speaker: default ON (TTS + Alerts + Music Ducking)
  let phoneSpeakerOn = localStorage.getItem('phoneSpeaker') !== '0';
  let phoneMicWanted = localStorage.getItem('phoneMic') !== '0';
  let audioCtx = null, audioSeq = -1, audioLoopRunning = false;
  let webMusicGen = 0, webMusicAutoTriedGen = 0, webMusicUnlocked = false, webMusicBlocked = false;
  let ttsDuckCount = 0, targetMusicVol = 0.8, lastServerPaused = false;
  const SILENT_WAV = 'data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA';
  const webMusicEl = $('webMusicAudio'), musicBarWrap = $('musicBarWrap'), playPhoneBtn = $('playPhoneBtn'), musicHintEl = $('musicHint');

  function applyMusicVolume() { webMusicEl.volume = Math.max(0, Math.min(1, ttsDuckCount > 0 ? targetMusicVol * 0.2 : targetMusicVol)); }
  function setMusicVolume(val, commit) {
    const v = Math.max(0, Math.min(100, Number(val)));
    targetMusicVol = v / 100; $('musicVolTxt').textContent = `${Math.round(v)}%`; applyMusicVolume();
    if (commit) sendCmd('music', {action:'volume', level:Math.round(v)});
  }
  function forcePlayMusic() {
    webMusicUnlocked = true; webMusicEl.muted = false;
    webMusicEl.play().then(() => { webMusicBlocked = false; playPhoneBtn.style.display = 'none'; musicHintEl.style.display = 'none'; })
      .catch(err => { musicHintEl.textContent = 'Audio error: ' + (err && err.message ? err.message : 'blocked'); musicHintEl.style.display = 'block'; });
  }
  function ensureAudioCtx() {
    if (!audioCtx) audioCtx = new (window.AudioContext || window.webkitAudioContext)();
    if (audioCtx.state === 'suspended') audioCtx.resume();
    return audioCtx;
  }
  function unlockWebAudio() {
    if (phoneSpeakerOn) ensureAudioCtx();
    if (phoneMicWanted && isHttp && !nativeMicOn && !micStream) startPhoneMicAuto();
    if (webMusicBlocked && webMusicEl.getAttribute('src') && webMusicEl.paused) {
      webMusicEl.play().then(() => { webMusicBlocked = false; musicHintEl.style.display = 'none'; }).catch(() => {});
      return;
    }
    if (!webMusicUnlocked && !webMusicEl.getAttribute('src')) {
      webMusicUnlocked = true; webMusicEl.src = SILENT_WAV; webMusicEl.muted = true;
      webMusicEl.play().then(() => { webMusicEl.pause(); webMusicEl.muted = false; webMusicEl.removeAttribute('src'); })
        .catch(() => { webMusicUnlocked = false; webMusicEl.muted = false; webMusicEl.removeAttribute('src'); });
    }
  }
  function tryPlayWebMusic(gen, attempt = 0) {
    if (webMusicGen !== gen || lastServerPaused || !phoneSpeakerOn) return;
    webMusicEl.play().then(() => {
      webMusicBlocked = false; playPhoneBtn.style.display = 'none'; musicHintEl.style.display = 'none';
    }).catch(err => {
      if (err && err.name === 'NotAllowedError') {
        webMusicBlocked = true; playPhoneBtn.style.display = 'inline-flex';
        musicHintEl.textContent = 'Tap anywhere or play to enable audio.';
        musicHintEl.style.display = 'block';
        return;
      }
      if (attempt < 3 && webMusicGen === gen && !lastServerPaused) {
        setTimeout(() => tryPlayWebMusic(gen, attempt + 1), 250 * (attempt + 1));
      } else if (webMusicGen === gen) {
        playPhoneBtn.style.display = 'inline-flex';
        musicHintEl.textContent = 'Audio interrupted — tap play.';
        musicHintEl.style.display = 'block';
      }
    });
  }
  function syncWebMusic(mus) {
    $('musicPauseBtn').disabled = !mus.playing;
    $('musicPauseBtn').textContent = mus.paused ? 'Resume' : 'Pause';
    const volPct = Math.max(0, Math.min(100, Number(mus.volume ?? 80)));
    if (document.activeElement !== $('musicVolSlider')) {
      $('musicVolSlider').value = String(volPct); $('musicVolTxt').textContent = `${volPct}%`; targetMusicVol = volPct / 100; applyMusicVolume();
    }
    const gen = Number(mus.generation || 0), isPaused = Boolean(mus.paused);
    if (mus.playing && gen > 0) {
      musicBarWrap.style.display = 'block';
      if (webMusicGen !== gen) {
        webMusicGen = gen; webMusicAutoTriedGen = 0; webMusicBlocked = false; lastServerPaused = false;
        webMusicEl.muted = false; webMusicEl.src = apiBase() + '/music/stream?gen=' + gen; applyMusicVolume();
      }
      if (isPaused) { lastServerPaused = true; if (!webMusicEl.paused) webMusicEl.pause(); playPhoneBtn.style.display = 'none'; musicHintEl.style.display = 'none'; }
      else {
        const justResumed = lastServerPaused; lastServerPaused = false;
        if (phoneSpeakerOn && (webMusicAutoTriedGen !== gen || justResumed)) {
          webMusicAutoTriedGen = gen;
          tryPlayWebMusic(gen, 0);
        } else if (!phoneSpeakerOn && webMusicEl.paused) {
          playPhoneBtn.style.display = 'inline-flex'; musicHintEl.textContent = 'Enable Speaker or tap play.'; musicHintEl.style.display = 'block';
        }
      }
    } else if (webMusicGen !== 0 || !webMusicEl.paused || musicBarWrap.style.display !== 'none') {
      webMusicGen = 0; webMusicAutoTriedGen = 0; webMusicBlocked = false; lastServerPaused = false;
      // Pause without clearing src/calling load() so unlocked audio persists across songs.
      webMusicEl.pause();
      musicBarWrap.style.display = 'none'; playPhoneBtn.style.display = 'none'; musicHintEl.style.display = 'none';
    }
  }
  webMusicEl.addEventListener('canplay', () => {
    if (webMusicGen > 0 && webMusicEl.paused && !lastServerPaused && phoneSpeakerOn && !webMusicBlocked) {
      tryPlayWebMusic(webMusicGen, 1);
    }
  });
  webMusicEl.onplay = () => { webMusicUnlocked = true; webMusicBlocked = false; playPhoneBtn.style.display = 'none'; musicHintEl.style.display = 'none'; };
  webMusicEl.onended = () => { if (webMusicGen > 0) webMusicGen = 0; };
  ['pointerdown','keydown'].forEach(ev => document.addEventListener(ev, unlockWebAudio));

  function paintAudioButtons() {
    const micOn = nativeMicOn || !!micStream;
    $('spkBtn').textContent = `Speaker: ${phoneSpeakerOn ? 'On' : 'Off'}`;
    $('spkBtn').classList.toggle('primary', phoneSpeakerOn);
    $('micBtn').textContent = `Mic: ${micOn ? 'On' : 'Off'}`;
    $('micBtn').classList.toggle('primary', micOn);
    if ($('audioHint') && !nativeMicMsg) {
      $('audioHint').textContent = inetConnected
        ? `Bee-Car-WiFi + Internet (${inetSsid || 'Home Wi-Fi'}): voice, songs & web ready.`
        : 'Bee-Car-WiFi (offline): voice, driving & local AI ready · Tap Internet for songs/web.';
    }
  }
  function togglePhoneSpeaker() {
    phoneSpeakerOn = !phoneSpeakerOn;
    localStorage.setItem('phoneSpeaker', phoneSpeakerOn ? '1' : '0');
    unlockWebAudio();
    if (phoneSpeakerOn) {
      ensureAudioCtx(); audioLoop(); webMusicAutoTriedGen = 0;
      if (webMusicGen > 0 && webMusicEl.paused) { webMusicAutoTriedGen = webMusicGen; webMusicEl.play().catch(() => {}); }
    } else {
      if (!webMusicEl.paused) webMusicEl.pause();
      if (hasNativeBle() && window.BeeNativeBle.stopSpeaking) {
        try { window.BeeNativeBle.stopSpeaking(); } catch (_) {}
      }
    }
    paintAudioButtons();
  }
  function syncNativeTtsMute() {
    if (hasNativeBle() && window.BeeNativeBle.setTtsPlaying) {
      try { window.BeeNativeBle.setTtsPlaying(ttsDuckCount > 0); } catch (_) {}
    }
  }
  async function audioLoop() {
    if (audioLoopRunning) return;
    audioLoopRunning = true; audioSeq = -1;
    let curSpeechSrc = null, speechEndT = 0;
    while (phoneSpeakerOn) {
      try {
        const r = await fetch(apiBase() + '/audio/next?after=' + audioSeq, {cache:'no-store'});
        const s = Number(r.headers.get('X-Audio-Seq'));
        if (Number.isFinite(s)) audioSeq = s;
        if (r.status === 200 && phoneSpeakerOn) {
          const preempt = r.headers.get('X-Audio-Preempt') === '1';
          const ctx = ensureAudioCtx();
          const clip = await ctx.decodeAudioData(await r.arrayBuffer());
          if (preempt) { if (curSpeechSrc) { try { curSpeechSrc.stop(); } catch (_) {} curSpeechSrc = null; } speechEndT = ctx.currentTime; }
          const src = ctx.createBufferSource();
          src.buffer = clip; src.connect(ctx.destination);
          const startAt = Math.max(ctx.currentTime, speechEndT);
          speechEndT = startAt + clip.duration; curSpeechSrc = src;
          ttsDuckCount++; applyMusicVolume(); syncNativeTtsMute();
          src.onended = () => { if (curSpeechSrc === src) curSpeechSrc = null; ttsDuckCount = Math.max(0, ttsDuckCount - 1); applyMusicVolume(); syncNativeTtsMute(); };
          src.start(startAt);
        } else if (r.status !== 200 && r.status !== 204) await new Promise(res => setTimeout(res, 1000));
      } catch (_) { await new Promise(res => setTimeout(res, 1000)); }
    }
    audioLoopRunning = false;
  }

  // Phone Mic (native APK: Wi-Fi PCM AudioRecord / BLE SpeechRecognizer; browser: getUserMedia)
  let micStream = null, micCtx = null, micQueue = [], micSending = false, micErrAt = 0;
  let nativeMicOn = false, nativeMicMsg = '';
  window.onNativeMicState = (active, peak, msg) => {
    nativeMicOn = !!active;
    nativeMicMsg = msg || '';
    if ($('audioHint') && nativeMicMsg) $('audioHint').textContent = nativeMicMsg;
    $('micBtn').style.boxShadow = (peak < 0)
      ? '0 0 0 2px rgba(239,68,68,.75)'
      : (active && peak > 0.05 ? '0 0 0 2px rgba(34,197,94,.65)' : '');
    paintAudioButtons();
  };
  window.onNativeVoiceText = text => {
    const t = String(text || '').trim();
    if (!t) return;
    $('chatBox').innerHTML += `<div class="msg-u"><b>You (Voice)</b>${esc(t)}</div>`;
    $('chatBox').scrollTop = $('chatBox').scrollHeight;
    sendCmd('chat', {text: t});
  };
  window.onNativeMicPermissionGranted = () => {
    if (phoneMicWanted && isHttp && !nativeMicOn) startPhoneMicAuto();
  };
  let phoneMicStarting = false;
  async function startPhoneBrowserMic(silent = false) {
    if (micStream || phoneMicStarting) return;
    if (!window.isSecureContext || !navigator.mediaDevices) {
      if (!silent) {
        const url = `https://${location.hostname}:8443/phone`;
        if (confirm(`Browser mic requires HTTPS.\n\nOpen ${url} now? (Or install BeeCar.apk for native mic & Bluetooth voice.)`))
          location.href = url;
      }
      return;
    }
    phoneMicStarting = true;
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: {channelCount:1, echoCancellation:true, noiseSuppression:true, autoGainControl:true}
      });
    } catch (e) {
      micStream = null;
      phoneMicStarting = false;
      if (!silent) alert('Mic error: ' + e.message);
      return;
    }
    phoneMicStarting = false;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    try { micCtx = new AudioCtx({sampleRate:16000}); } catch (_) { micCtx = new AudioCtx(); }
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
      $('micBtn').style.boxShadow = failing ? '0 0 0 2px rgba(239,68,68,.7)' : (peak > 0.05 ? '0 0 0 2px rgba(34,197,94,.6)' : '');
      let out;
      if (Math.abs(ratio - 1.0) < 0.01) {
        out = new Int16Array(inp.length);
        for (let i = 0; i < inp.length; i++) out[i] = Math.max(-32768, Math.min(32767, Math.round(inp[i] * 32767)));
      } else {
        const samples = []; let pos = micPhase;
        while (pos < inp.length) {
          const i0 = Math.floor(pos), frac = pos - i0;
          const s0 = i0 < 0 ? prevSample : inp[i0];
          const s1 = (i0 + 1 < inp.length) ? inp[i0 + 1] : inp[inp.length - 1];
          samples.push(Math.max(-32768, Math.min(32767, Math.round((s0 + (s1 - s0) * frac) * 32767))));
          pos += ratio;
        }
        micPhase = pos - inp.length; prevSample = inp[inp.length - 1];
        out = Int16Array.from(samples);
      }
      if (out.length) micQueue.push(out);
      if (micQueue.length > 20) micQueue.shift();
      pumpMic();
    };
    src.connect(node); node.connect(micCtx.destination);
    micStream.getTracks().forEach(t => t.addEventListener('ended', stopPhoneMic));
    paintAudioButtons();
  }
  function startPhoneMicAuto() {
    if (!phoneMicWanted || !isHttp || nativeMicOn || micStream) return;
    if (hasNativeBle() && window.BeeNativeBle.startWifiMic) {
      window.BeeNativeBle.startWifiMic();
      return;
    }
    if (window.isSecureContext && navigator.mediaDevices) {
      startPhoneBrowserMic(true);
    }
  }
  async function togglePhoneMic() {
    unlockWebAudio();
    if (hasNativeBle() && (window.BeeNativeBle.startWifiMic || window.BeeNativeBle.startBleVoice)) {
      if (nativeMicOn) {
        phoneMicWanted = false;
        localStorage.setItem('phoneMic', '0');
        try { window.BeeNativeBle.stopMic(); } catch (_) {}
        nativeMicOn = false; nativeMicMsg = '';
        $('micBtn').style.boxShadow = '';
        paintAudioButtons();
        return;
      }
      phoneMicWanted = true;
      localStorage.setItem('phoneMic', '1');
      if (wifiOk && isHttp && window.BeeNativeBle.startWifiMic) {
        window.BeeNativeBle.startWifiMic();
      } else if (window.BeeNativeBle.startBleVoice) {
        window.BeeNativeBle.startBleVoice();
      }
      return;
    }
    if (micStream) {
      phoneMicWanted = false;
      localStorage.setItem('phoneMic', '0');
      stopPhoneMic();
      return;
    }
    phoneMicWanted = true;
    localStorage.setItem('phoneMic', '1');
    await startPhoneBrowserMic(false);
  }
  function stopPhoneMic() {
    if (micStream) micStream.getTracks().forEach(t => t.stop());
    if (micCtx) micCtx.close();
    micStream = null; micCtx = null; micQueue = [];
    $('micBtn').style.boxShadow = '';
    paintAudioButtons();
  }
  async function pumpMic() {
    if (micSending) return;
    micSending = true;
    try {
      while (micQueue.length && micStream) {
        const parts = micQueue.splice(0);
        const body = new Int16Array(parts.reduce((s, p) => s + p.length, 0));
        let o = 0; for (const p of parts) { body.set(p, o); o += p.length; }
        const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 4000);
        try {
          const r = await fetch(apiBase() + '/audio/mic', {method:'POST', headers:{'Content-Type':'application/octet-stream'}, body:body.buffer, signal:ctl.signal});
          if (!r.ok) micErrAt = Date.now();
        } catch (_) { micErrAt = Date.now(); micQueue = []; }
        finally { clearTimeout(timer); }
      }
    } finally { micSending = false; }
  }

  // Native APK Host Settings, 1-Tap APK Updater & Cloud OTA Updater
  let appVerCode = 0, appVerName = '', updateBusy = false, statusStickyUntil = 0, shutdownBusy = false;
  function setUpdateMsg(msg, stickyMs = 0) {
    if ($('updateStatus')) $('updateStatus').textContent = msg;
    if (stickyMs > 0) statusStickyUntil = Date.now() + stickyMs;
  }
  if (hasNativeBle()) {
    $('nativeHostCard').style.display = 'block';
    $('apkLink').style.display = 'none';
    $('updateAppBtn').style.display = 'inline-flex';
    const curHost = window.BeeNativeBle.getPiHost() || '';
    $('piHostIn').value = curHost;
    $('nativeHostInfo').textContent = isHttp ? `Connected to ${location.hostname}` : `Car AP: Bee-Car-WiFi (10.42.0.1)`;
    if (window.BeeNativeBle.getAppVersionCode) {
      try {
        appVerCode = Number(window.BeeNativeBle.getAppVersionCode()) || 0;
        appVerName = String(window.BeeNativeBle.getAppVersionName() || '');
        $('appVerChip').textContent = appVerName ? `v${appVerName}` : 'APK';
        setUpdateMsg(`Installed v${appVerName || '?'} · ready for App & Car SW updates.`);
      } catch (_) {}
    } else {
      $('appVerChip').textContent = 'APK (old)';
      setUpdateMsg('Install v2.0 once to enable in-app updates.');
      $('updateAppBtn').style.display = 'none';
      $('apkLink').style.display = 'inline-flex';
    }
  } else {
    setUpdateMsg('Web UI active. Download BeeCar.apk for native Car Wi-Fi, mic & updates.');
  }
  window.onNativeUpdateState = (state, msg) => {
    updateBusy = (state === 'downloading');
    if (msg) setUpdateMsg(msg, updateBusy ? 0 : 10000);
    const btn = $('updateAppBtn');
    btn.disabled = updateBusy;
    if (state === 'ready') btn.textContent = 'Install Ready';
    else if (state === 'error' || state === 'permission') btn.textContent = 'Update App';
  };
  function triggerAppUpdate() {
    if (updateBusy || !hasNativeBle() || !window.BeeNativeBle.updateApp) return;
    $('updateAppBtn').disabled = true;
    setUpdateMsg('Starting app update...');
    window.BeeNativeBle.updateApp();
  }
  let otaPollTimer = null, otaBusy = false;
  function stopOtaPoll() {
    if (otaPollTimer) { clearInterval(otaPollTimer); otaPollTimer = null; }
  }
  async function checkCarOta() {
    if (otaBusy) return;
    if (!inetConnected) {
      setUpdateMsg('Connect car to Home Wi-Fi first (tap Internet above).', 8000);
      openWifiPicker();
      return;
    }
    const btn = $('otaCheckBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Checking...'; }
    setUpdateMsg('Checking GitHub for Car SW updates...', 15000);
    try {
      const r = await fetch(apiBase() + '/api/ota_check', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const d = await r.json();
      if (!d.ok) {
        setUpdateMsg(d.error || 'OTA check failed.', 12000);
      } else if (d.up_to_date) {
        setUpdateMsg(`Car SW is up to date (${d.current || 'latest'}).`, 12000);
      } else {
        setUpdateMsg(`${d.behind} update${d.behind===1?'':'s'} ready (${d.current} → ${d.remote}) — tap Update Car!`, 20000);
      }
    } catch (e) {
      setUpdateMsg('OTA check failed: ' + (e.message || e), 12000);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = 'Check OTA'; }
    }
  }
  async function triggerCarOta() {
    if (otaBusy) return;
    if (!inetConnected) {
      setUpdateMsg('Connect car to Home Wi-Fi first (tap Internet above).', 8000);
      openWifiPicker();
      return;
    }
    const btn = $('otaCarBtn');
    otaBusy = true;
    if (btn) { btn.disabled = true; btn.textContent = 'Updating...'; }
    setUpdateMsg('Checking GitHub for car updates...');
    try {
      const r = await fetch(apiBase() + '/api/ota_update', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const d = await r.json();
      if (!d.ok) {
        otaBusy = false;
        if (btn) { btn.disabled = false; btn.textContent = 'Update Car'; }
        setUpdateMsg(d.error || 'Could not start update.', 12000);
        return;
      }
      stopOtaPoll();
      otaPollTimer = setInterval(pollCarOtaStatus, 1500);
    } catch (e) {
      otaBusy = false;
      if (btn) { btn.disabled = false; btn.textContent = 'Update Car'; }
      setUpdateMsg('Update request failed: ' + (e.message || e), 12000);
    }
  }
  async function pollCarOtaStatus() {
    try {
      const r = await fetch(apiBase() + '/api/ota_status', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
      const d = await r.json();
      if (!d.ok) return;
      const o = d.ota || {};
      const st = o.state || 'idle';
      if (o.message) setUpdateMsg(o.message, 12000);
      if (st === 'done' || st === 'up_to_date' || st === 'failed') {
        stopOtaPoll();
        otaBusy = false;
        const btn = $('otaCarBtn');
        if (btn) { btn.disabled = false; btn.textContent = 'Update Car'; }
        if (st === 'done') setTimeout(() => location.reload(), 1200);
      }
    } catch (_) {
      setUpdateMsg('Restarting Bee with new software...');
    }
  }
  async function shutdownBee() {
    if (shutdownBusy) return;
    if (!confirm('Shut down Bee safely?\\nWait ~10 seconds before switching power OFF.')) return;
    shutdownBusy = true;
    const btn = $('shutdownBtn');
    if (btn) { btn.disabled = true; btn.textContent = 'Stopping...'; }
    setUpdateMsg('Shutting down Bee safely...', 30000);
    try {
      await fetch(apiBase() + '/api/pi_shutdown', {
        method: 'POST', headers: {'Content-Type':'application/json'}, body: '{}'
      });
    } catch (_) {}
  }
  function setNativeHost() {
    const h = $('piHostIn').value.trim();
    if (h && hasNativeBle()) window.BeeNativeBle.setPiHost(h);
  }
  function rediscoverNativePi() {
    if (hasNativeBle()) { $('nativeHostInfo').textContent = 'Scanning Wi-Fi for Orange Pi...'; window.BeeNativeBle.rediscoverPi(); }
  }

  // Unified HTTP Telemetry Poll over Direct Car Wi-Fi (or Home Wi-Fi)
  let refreshBusy = false;
  async function refresh() {
    if (refreshBusy || !isHttp || document.hidden) return;
    refreshBusy = true;
    const ctl = new AbortController(), timer = setTimeout(() => ctl.abort(), 3500);
    try {
      const r = await fetch('/api/status', {cache:'no-store', signal:ctl.signal});
      const d = await r.json();
      wifiFailStreak = 0;
      const iw = d.internet_wifi || {};
      inetConnected = !!iw.connected;
      inetSsid = iw.ssid || '';
      if ($('inetWifiInfo')) {
        $('inetWifiInfo').textContent = inetConnected ? (inetSsid || 'Connected') : 'Offline (optional)';
      }
      const ap = d.car_ap || {};
      if ($('apStateChip')) {
        $('apStateChip').textContent = ap.clients > 0 ? `Bee-Car-WiFi (${ap.clients})` : 'Bee-Car-WiFi';
      }
      if ($('apHostVal')) $('apHostVal').textContent = ap.ip || '10.42.0.1';
      if ($('carSwChip')) $('carSwChip').textContent = d.sw_ver ? `SW ${d.sw_ver}` : 'SW --';
      if (d.ui_ver) {
        if (curUiVer && d.ui_ver !== curUiVer) { location.reload(); return; }
        curUiVer = d.ui_ver;
      }
      if (d.apk && hasNativeBle() && window.BeeNativeBle.updateApp && !updateBusy && !otaBusy && !shutdownBusy) {
        const newer = Number(d.apk.code || 0) > appVerCode;
        $('sysUpdateDot').classList.toggle('show', newer);
        $('updateAppBtn').classList.toggle('ok-btn', newer);
        $('updateAppBtn').classList.toggle('primary', !newer);
        $('updateAppBtn').textContent = newer ? `Update v${d.apk.name}` : `App v${d.apk.name}`;
        $('appVerChip').dataset.tone = newer ? 'ok' : '';
        if (Date.now() > statusStickyUntil) {
          if (newer) setUpdateMsg(`New APK v${d.apk.name} available (you have v${appVerName}).`);
          else setUpdateMsg(`App v${appVerName || d.apk.name} · Car SW ${d.sw_ver || 'ready'}`);
        }
      }
      if (!wifiOk || wasDisconnected) {
        wifiOk = true; wasDisconnected = false;
        if (activeTab === 'tab-car' && !document.hidden) reconnectCam(100);
      } else if (activeTab === 'tab-car' && !document.hidden && !camActive) {
        reconnectCam(100);
      }
      updateConnBadge();

      $('modePill').textContent = modeNames[d.mode] || d.mode || '--';
      $('safetyPill').textContent = d.reason || '--';
      $('btnIdle').classList.toggle('active', d.mode === 'idle');
      $('btnManual').classList.toggle('active', d.mode === 'manual');
      $('btnAuto').classList.toggle('active', d.mode === 'autonomous');
      $('btnFollow').classList.toggle('active', d.mode === 'follow');
      $('btnCome').classList.toggle('active', d.mode === 'come_to_me');
      $('btnGps').classList.toggle('active', d.mode === 'gps_follow');
      $('btnSentry').classList.toggle('active', d.mode === 'sentry');

      const th = d.thermal || {};
      $('thermalVal').textContent = th.temp_c != null ? `${Math.round(th.temp_c)}°C` : '--';
      $('thermalPill').dataset.tone = th.throttled ? 'danger' : tempTone(th.temp_c);

      const bat = d.battery || {};
      $('batteryVal').textContent = bat.percent != null ? `${bat.percent}%` : '--';
      $('batteryPill').dataset.tone = bat.percent != null ? (bat.percent <= 20 ? 'danger' : (bat.percent <= 40 ? 'warn' : 'ok')) : '';

      const pwr = d.power || {};
      curPowerProfile = pwr.profile || 'auto';
      $('powerVal').textContent = curPowerProfile === 'performance' ? 'Perf' : (curPowerProfile === 'eco' ? 'Eco' : (pwr.eco ? 'Eco*' : 'Auto'));
      $('powerPill').dataset.tone = pwr.eco ? 'ok' : (curPowerProfile === 'performance' ? 'warn' : '');
      $('pwrAuto').classList.toggle('on', curPowerProfile === 'auto');
      $('pwrEco').classList.toggle('on', curPowerProfile === 'eco');
      $('pwrPerf').classList.toggle('on', curPowerProfile === 'performance');

      curBrain = d.ai_model || 'smart';
      const aiBusy = !!d.ai_reloading;
      $('aiSmart').classList.toggle('on', curBrain !== 'fast');
      $('aiFast').classList.toggle('on', curBrain === 'fast');
      $('aiSmart').disabled = aiBusy;
      $('aiFast').disabled = aiBusy;
      if ($('aiBrainStatus')) {
        if (aiBusy) {
          $('aiBrainStatus').style.display = 'block';
          $('aiBrainStatus').textContent = `Loading ${curBrain === 'fast' ? 'Fast (0.5B)' : 'Smart (1.5B)'} AI brain...`;
        } else {
          $('aiBrainStatus').style.display = 'none';
        }
      }

      const hm = d.homing || {};
      const sig = ap.rssi_dbm != null ? ap.rssi_dbm : hm.rssi_dbm;
      applyRssi(sig);
      if ($('homingStageVal')) $('homingStageVal').textContent = hm.stage || 'IDLE';
      if ($('gpsComeBtn')) $('gpsComeBtn').classList.toggle('active', d.mode === 'come_to_me');
      if ($('gpsGoBtn')) $('gpsGoBtn').classList.toggle('active', d.mode === 'gps_follow');
      setHomingSub(d.reason || 'Come to Me tracks your phone signal over Bee-Car-WiFi.');
      applyLights(d.lights);

      if (d.drive_speed != null && document.activeElement !== $('speedSlider') && document.activeElement !== $('carSpeedSlider')) {
        syncSpeedControls(Math.round(Number(d.drive_speed) * 100), false);
      }
      if (d.safety_bypass != null) syncBypassControl(!!d.safety_bypass);
      if (d.mood && document.activeElement !== $('moodSel') && document.activeElement !== $('carMoodSel')) {
        syncMoodControls(d.mood, false);
      }

      const hw = d.hardware || {};
      $('camLive').textContent = hw.Camera === false ? 'NO CAM' : 'LIVE';
      $('camRotPill').textContent = `${d.camera_rotation ?? 0}°${d.camera_flip_h ? ' · M' : ''}`;
      const dets = d.detections || [];
      setHtml($('detGrid'), `<span class="tag live">YOLO ${d.yolo_ms != null ? d.yolo_ms + ' ms' : 'idle'}</span>` +
        dets.map(x => `<span class="tag">${esc(x.label)} ${Math.round(x.conf * 100)}%</span>`).join(''));

      const fmtMm = v => v != null ? v + ' mm' : '--';
      if ($('frontMm')) $('frontMm').textContent = d.front_mm != null ? d.front_mm + ' mm' : 'N/A';
      if ($('frontBar')) $('frontBar').style.width = d.front_mm != null ? Math.min(100, d.front_mm / 1000 * 100) + '%' : '0%';
      if ($('cliffMm')) $('cliffMm').textContent = d.cliff_mm != null ? d.cliff_mm + ' mm' : 'N/A';
      if ($('cliffBar')) $('cliffBar').style.width = d.cliff_mm != null ? Math.min(100, d.cliff_mm / 300 * 100) + '%' : '0%';
      if ($('frontLrMm')) $('frontLrMm').textContent = (d.front_left_mm != null || d.front_right_mm != null) ? `${fmtMm(d.front_left_mm)} / ${fmtMm(d.front_right_mm)}` : 'N/A';
      if ($('rearLrMm')) $('rearLrMm').textContent = (d.rear_left_mm != null || d.rear_right_mm != null) ? `${fmtMm(d.rear_left_mm)} / ${fmtMm(d.rear_right_mm)}` : 'N/A';
      if ($('thrVal')) $('thrVal').textContent = d.throttle != null ? Math.round(d.throttle * 100) + '%' : '0%';
      if ($('strVal')) $('strVal').textContent = d.steer != null ? Math.round(d.steer * 100) + '%' : '0%';
      if ($('doorVal')) $('doorVal').textContent = d.door_open ? 'Open' : 'Closed';
      if ($('moodVal')) $('moodVal').textContent = d.mood ? d.mood.charAt(0).toUpperCase() + d.mood.slice(1).replace('_', ' ') : '--';
      updateCar(d);

      const g = d.gps || {};
      $('carGps').textContent = g.car_lat != null ? `${g.car_lat.toFixed(5)}, ${g.car_lon.toFixed(5)}` : (g.has_fix === false ? 'No fix' : '--');
      $('phoneGps').textContent = g.target_lat != null ? `${g.target_lat.toFixed(5)}, ${g.target_lon.toFixed(5)}` : 'None';
      $('gpsDist').textContent = g.distance_m != null ? `${g.distance_m.toFixed(1)} m @ ${Math.round(g.bearing_deg??0)}°` : '--';
      $('gpsHdg').textContent = g.heading_deg != null ? `${Math.round(g.heading_deg)}°` : '--';
      if ($('gpsFixChip')) {
        $('gpsFixChip').textContent = g.has_fix ? `Fix (${g.sats??0} sats)` : 'No Fix';
        $('gpsFixChip').dataset.tone = g.has_fix ? 'ok' : '';
      }

      const h = d.health || {};
      $('cpuPct').textContent = (h.cpu_percent ?? '--') + '%';
      $('cpuBar').style.width = Math.min(100, h.cpu_percent || 0) + '%';
      $('temps').textContent = `${h.cpu_temp_c ?? '--'}° / ${h.npu_temp_c ?? '--'}°C`;
      $('temps').dataset.tone = tempTone(Math.max(h.cpu_temp_c || 0, h.npu_temp_c || 0));
      $('ramVal').textContent = h.mem_total_mb != null ? `${(h.mem_used_mb/1024).toFixed(1)} / ${(h.mem_total_mb/1024).toFixed(1)} GB` : '--';
      $('ramBar').style.width = Math.min(100, h.mem_percent || 0) + '%';
      $('diskVal').textContent = `${h.disk_used_gb ?? '--'} / ${h.disk_total_gb ?? '--'} GB`;
      const w = h.wifi || {};
      $('wifiVal').textContent = w.rssi_dbm != null ? `${w.rssi_dbm} dBm` : (w.state || '--');
      const upTxt = h.uptime_s != null ? fmtUptime(h.uptime_s) : '--';
      $('uptimeVal').textContent = upTxt;
      if ($('uptimeChip')) $('uptimeChip').textContent = upTxt;
      const hwEntries = Object.entries(hw).sort((a, b) => Number(!!b[1]) - Number(!!a[1]));
      const hwOn = hwEntries.filter(([, ok]) => !!ok).length;
      if ($('hwCountChip')) {
        $('hwCountChip').textContent = `${hwOn}/${hwEntries.length} Online`;
        $('hwCountChip').dataset.tone = hwOn === hwEntries.length ? 'ok' : '';
      }
      setHtml($('hwGrid'), hwEntries.map(([k, ok]) => `<span class="hw ${ok ? 'on' : 'off'}">${esc(k)}</span>`).join(''));

      const chat = d.chat_log || [];
      if (setHtml($('chatBox'), chat.map(m => `<div class="${m.role==='user'?'msg-u':'msg-a'}"><b>${esc(m.who)}</b>${esc(m.text)}</div>`).join('')))
        $('chatBox').scrollTop = $('chatBox').scrollHeight;
      $('chatModePill').style.display = d.chat_mode ? '' : 'none';
      if (d.timers > 0) { $('timersPill').style.display = ''; $('timersPill').textContent = `${d.timers} timer${d.timers>1?'s':''}`; $('timersPill').dataset.tone = 'warn'; }
      else $('timersPill').style.display = 'none';

      const mus = d.music || {};
      $('musicStatus').textContent = mus.playing ? `${mus.paused?'Paused':'Playing'}: ${(mus.title||'').slice(0,18)}` : (mus.queue_len ? `Queued: ${mus.queue_len}` : (inetConnected ? 'Idle' : 'Add Wi-Fi'));
      $('musicStatus').dataset.tone = mus.playing ? (mus.paused ? '' : 'ok') : '';
      syncWebMusic(mus);

      const tut = d.tutor || {};
      $('tutorStatus').textContent = tut.active ? tut.topic : 'Off';
      $('tutorStatus').dataset.tone = tut.active ? 'ok' : '';

      const devs = d.smarthome;
      $('homeSection').style.display = devs === null || devs === undefined ? 'none' : '';
      if (Array.isArray(devs)) {
        setHtml($('homeDevices'), devs.length ? devs.map(dv =>
          `<span class="hw ${dv.state?'on':'off'}" data-name="${esc(dv.name)}"><b>${esc(dv.name)}</b>` +
          `<button class="mini" onclick="sendCmd('smarthome',{name:this.parentNode.dataset.name,on:true})">On</button>` +
          `<button class="mini" onclick="sendCmd('smarthome',{name:this.parentNode.dataset.name,on:false})">Off</button></span>`
        ).join('') : '<span class="muted">No smart home devices configured.</span>');
      }
    } catch (_) {
      wifiFailStreak++;
      if (wifiFailStreak >= 3) {
        wifiOk = false; wasDisconnected = true;
      }
      updateConnBadge();
    } finally {
      clearTimeout(timer);
      refreshBusy = false;
    }
  }

  paintAudioButtons();
  updateConnBadge();
  if (phoneSpeakerOn && isHttp) audioLoop();
  if (isHttp) {
    $('connectSplash').classList.remove('show');
    if (activeTab === 'tab-car' && !document.hidden) reconnectCam(0);
    setTimeout(startPhoneMicAuto, 350);
    refresh();
    setInterval(refresh, 750);
    if ('serviceWorker' in navigator && !hasNativeBle()) navigator.serviceWorker.register('/sw.js').catch(() => {});
  } else {
    $('connectSplash').classList.add('show');
    setSplashState('idle', 'Make sure Bee is powered on, then tap Connect to Bee.');
  }
</script>
</body>
</html>
"""


_MAX_POST_BYTES = 64 * 1024
_CERT_DIR = Path(__file__).resolve().parent.parent.parent / "config" / "certs"
_UI_VERSION = hashlib.sha1((_DASHBOARD_HTML + _PHONE_HTML).encode("utf-8")).hexdigest()[:12]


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
        self._jpeg_t: float = 0.0
        self._bt_jpeg: Optional[bytes] = None
        self._bt_jpeg_t: float = 0.0
        self._seq = 0
        self._clients = 0
        self._running = True
        self._thread: Optional[threading.Thread] = None
        self._placeholder: Optional[bytes] = None
        self._bt_placeholder: Optional[bytes] = None

    def _encode_placeholder(self, bt_compact: bool = False) -> bytes:
        if bt_compact:
            if self._bt_placeholder is None:
                img = _placeholder_frame()
                h, w = img.shape[:2]
                small = cv2.resize(img, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
                ok, jpg = cv2.imencode(".jpg", small, [int(cv2.IMWRITE_JPEG_QUALITY), 42])
                self._bt_placeholder = jpg.tobytes() if ok else b""
            return self._bt_placeholder
        if self._placeholder is None:
            ok, jpg = cv2.imencode(".jpg", _placeholder_frame(), self._params)
            self._placeholder = jpg.tobytes() if ok else b""
        return self._placeholder

    def get_snapshot(self, bt_compact: bool = False) -> Optional[bytes]:
        """Return a single JPEG frame (optionally downscaled for low-bandwidth Bluetooth RFCOMM)."""
        now = time.monotonic()
        with self._cond:
            if bt_compact and self._bt_jpeg is not None and (now - self._bt_jpeg_t) < 0.25:
                return self._bt_jpeg
            if (not bt_compact) and self._jpeg is not None and (now - self._jpeg_t) < 0.25:
                return self._jpeg
        frame = self.camera.get_frame() if self.camera is not None else None
        if frame is None:
            data = self._encode_placeholder(bt_compact=bt_compact)
        else:
            if self._annotator is not None:
                try:
                    frame = self._annotator(frame)
                except Exception as exc:
                    print(f"[WARN] Frame annotation failed: {exc}")
            if bt_compact:
                h, w = frame.shape[:2]
                if w > 320:
                    frame = cv2.resize(frame, (320, max(1, int(h * 320 / w))), interpolation=cv2.INTER_AREA)
                ok, jpg = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), 42])
            else:
                ok, jpg = cv2.imencode(".jpg", frame, self._params)
            data = jpg.tobytes() if ok else None
        if data:
            ts = time.monotonic()
            with self._cond:
                if bt_compact:
                    self._bt_jpeg = data
                    self._bt_jpeg_t = ts
                else:
                    self._jpeg = data
                    self._jpeg_t = ts
        return data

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
                    self._jpeg_t = time.monotonic()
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
        music_streamer: Optional[Callable[[Any, Optional[int]], None]] = None,
        bt_tunnel_active: Optional[Callable[[], bool]] = None,
        on_mic_bt: Optional[Callable[[bool], None]] = None,
    ) -> None:
        self.camera = camera
        self.audio_relay = audio_relay
        self.mic_sink = mic_sink
        self.music_stream_provider = music_stream_provider
        self.music_streamer = music_streamer
        self.bt_tunnel_active = bt_tunnel_active
        self.on_mic_bt = on_mic_bt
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

            def _send_snapshot(self, query: str = "") -> None:
                data = parent._broadcaster.get_snapshot(bt_compact=("bt=1" in query))
                if not data:
                    self.send_error(HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _stream_mjpeg(self, query: str = "") -> None:
                bt_mode = "bt=1" in query
                min_interval = 0.5 if bt_mode else 0.0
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
                last_sent = 0.0
                try:
                    while True:
                        seq, data = bc.wait_next(seq)
                        if data is None:
                            if not bc._running:
                                break
                            continue
                        if min_interval > 0.0:
                            now = time.monotonic()
                            if now - last_sent < min_interval:
                                continue
                            last_sent = now
                        if bt_mode:
                            compact = bc.get_snapshot(bt_compact=True)
                            if compact:
                                data = compact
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
                params = dict(p.split("=", 1) for p in query.split("&") if "=" in p)
                try:
                    gen = int(params["gen"]) if "gen" in params else None
                except ValueError:
                    gen = None
                if parent.music_streamer is not None:
                    parent.music_streamer(self, gen)
                    return
                provider = parent.music_stream_provider
                if provider is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                info = provider(gen)
                if info is None:
                    self.send_error(HTTPStatus.NOT_FOUND)
                    return
                url, headers, content_type, active_gen = info
                from car.audio.music import proxy_audio_stream
                proxy_audio_stream(
                    self,
                    url,
                    headers,
                    content_type,
                    is_active=lambda: provider(active_gen) is not None,
                    no_store=True,
                )

            def _is_bt_request(self) -> bool:
                try:
                    return (
                        self.client_address[0] == "127.0.0.1"
                        and parent.bt_tunnel_active is not None
                        and bool(parent.bt_tunnel_active())
                    )
                except Exception:
                    return False

            def _receive_mic(self) -> None:
                if parent.on_mic_bt is not None:
                    try:
                        parent.on_mic_bt(self._is_bt_request())
                    except Exception:
                        pass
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

            def _apk_page_html(self) -> bytes:
                apk_file = Path(__file__).resolve().parent.parent.parent / "android_app" / "BeeCar.apk"
                size_kb = f"{apk_file.stat().st_size / 1024:.1f} KB" if apk_file.exists() else "missing"
                host_hdr = (self.headers.get("Host") or "192.168.8.38").split(":")[0].strip() or "192.168.8.38"
                https_phone = f"https://{host_hdr}:{parent.https_port}/phone"
                html = (
                    '<!doctype html><html lang="en"><head><meta charset="utf-8" />'
                    '<meta name="viewport" content="width=device-width,initial-scale=1" />'
                    '<title>Download Bee Car App</title>'
                    '<style>body{margin:0;min-height:100dvh;display:grid;place-items:center;'
                    'background:#0b0d11;color:#eef1f6;font-family:system-ui,sans-serif;padding:20px;}'
                    '.card{max-width:360px;width:100%;background:#151920;border:1px solid #242a35;'
                    'border-radius:18px;padding:22px;text-align:center;}'
                    'a.btn{display:block;margin-top:16px;padding:15px;border-radius:12px;'
                    'background:#4c8dff;color:#fff;text-decoration:none;font-weight:800;font-size:16px;}'
                    'a.alt{display:block;margin-top:10px;padding:11px;border-radius:10px;'
                    'background:#1b2029;border:1px solid #2f3746;color:#cbd5e1;text-decoration:none;font-size:13px;}'
                    'p{color:#8a93a6;font-size:13px;line-height:1.45;margin:10px 0 0;}</style></head>'
                    f'<body><div class="card"><h2 style="margin:0;">Bee Car App</h2>'
                    f'<p>Native Android APK ({size_kb}). Auto-finds your Orange Pi and supports offline Bluetooth, speaker &amp; mic.</p>'
                    f'<a class="btn" href="/download/BeeCar.apk">Download BeeCar.apk ({size_kb})</a>'
                    f'<a class="alt" href="{https_phone}">Open Web App (HTTPS)</a>'
                    '<p>After downloading, tap the file and choose <b>Install</b>.</p></div></body></html>'
                )
                return html.encode("utf-8")

            def _send_apk_headers(self, size: int) -> None:
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/vnd.android.package-archive")
                self.send_header("Content-Disposition", 'attachment; filename="BeeCar.apk"')
                self.send_header("Accept-Ranges", "none")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(size))
                self.end_headers()

            def do_HEAD(self) -> None:  # noqa: N802
                path, _, _ = self.path.partition("?")
                pl = path.lower()
                try:
                    if pl in ("/download/beecar.apk", "/beecar.apk"):
                        apk_file = Path(__file__).resolve().parent.parent.parent / "android_app" / "BeeCar.apk"
                        if apk_file.exists():
                            self._send_apk_headers(apk_file.stat().st_size)
                        else:
                            self.send_error(HTTPStatus.NOT_FOUND)
                    elif pl in ("/", "/index.html", "/phone", "/apk"):
                        self.send_response(HTTPStatus.OK)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                        self.end_headers()
                    else:
                        self.send_error(HTTPStatus.NOT_FOUND)
                except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
                    pass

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
                    elif path.lower() == "/apk":
                        self._send_html(self._apk_page_html())
                    elif path.lower() in ("/download/beecar.apk", "/beecar.apk"):
                        apk_file = Path(__file__).resolve().parent.parent.parent / "android_app" / "BeeCar.apk"
                        if apk_file.exists():
                            data = apk_file.read_bytes()
                            self._send_apk_headers(len(data))
                            self.wfile.write(data)
                        else:
                            self.send_error(HTTPStatus.NOT_FOUND)
                    elif path == "/api/status":
                        payload = dict(parent.status_provider())
                        payload["ui_ver"] = _UI_VERSION
                        apk_info = _read_apk_info()
                        if apk_info is not None:
                            payload["apk"] = apk_info
                        self._send_json(payload)
                    elif path == "/snap.jpg":
                        self._send_snapshot(query)
                    elif path == "/stream.mjpg":
                        self._stream_mjpeg(query)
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
                if self._is_bt_request():
                    data.setdefault("via", "bt")
                if self.client_address:
                    data["_client_ip"] = str(self.client_address[0])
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
            need_cert = not (cert.exists() and key.exists())
            if not need_cert:
                chk = subprocess.run(
                    ["openssl", "x509", "-in", str(cert), "-noout", "-text"],
                    capture_output=True, text=True, check=False,
                )
                if "Subject Alternative Name" not in (chk.stdout or ""):
                    need_cert = True
            if need_cert:
                _CERT_DIR.mkdir(parents=True, exist_ok=True)
                local_ip = "192.168.8.38"
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                        s.connect(("8.8.8.8", 80))
                        local_ip = s.getsockname()[0]
                except OSError:
                    pass
                san = f"subjectAltName=DNS:orangepizero3w.local,DNS:orangepizero3w,IP:127.0.0.1,IP:{local_ip}"
                subprocess.run(
                    [
                        "openssl", "req", "-x509", "-newkey", "rsa:2048",
                        "-keyout", str(key), "-out", str(cert),
                        "-days", "365", "-nodes", "-subj", "/CN=orangepizero3w",
                        "-addext", san,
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
