"""Main AI autonomous toy car controller and Mission Control host."""

from __future__ import annotations

import os
os.environ.setdefault('OMP_WAIT_POLICY', 'PASSIVE')
os.environ.setdefault('KMP_BLOCKTIME', '0')

import argparse
import json
import queue
import re
import select
import signal
import subprocess
import sys
import termios
import threading
import time
import tty
import urllib.error
import urllib.request
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

from car.ai.assistant import AssistantRouter
from car.ai.llm_brain import AIResponse, LanLLMClient, LocalLLMBrain, fast_reply
from car.ai.memory import BeeMemory, TimerManager
from car.audio.music import MusicPlayer
from car.audio.relay import AudioRelay
from car.audio.stt import VoskListener, extract_wake_command
from car.audio.voice import VoiceIO
from car.config import CarSettings, detect_i2c_bus, detect_local_ip, detect_spidev
from car.display.face import FaceRenderer, ST7789Display
from car.hal.motor import DriveMotor
from car.hal.esp32_bridge import Esp32Bridge
from car.hal.servo import LinearServo
from car.health import HealthMonitor
from car.nav.ble_gatt import BeeBleGattServer
from car.nav.gps_nav import GpsNavigator
from car.nav.homing import BleRssiTracker, ComeToMeNavigator, WifiApRssiTracker
from car.safety import SafetyDecision, SafetySupervisor
from car.sensors.gps import GpsFix, NmeaGpsReader, QMC5883LCompass
from car.sensors.vl53l0x import DualVL53L0X, ToFReading
from car.smarthome.devices import SmartHomeController
from car.power import PowerManager
from car.thermal import ThermalGuard
from car.vision.camera import CameraStream, VisionEstimate, analyze_free_path
from car.vision.detector import VisionAIWorker, YoloDetector, compute_follow_control, draw_detections
from car.vision.stream import CameraStreamServer


def _chat_text(resp: AIResponse) -> str:
    acts = [a for a in (resp.action, *getattr(resp, "extra_actions", ())) if a and a != "none"]
    if not acts:
        return resp.reply
    return f"{resp.reply} [{' + '.join(a.replace('_', ' ') for a in acts)}]"


class AutonomousCar:
    """Coordinates sensors, actuators, ST7789 face, voice, YOLO vision, and LLM brain."""

    def __init__(
        self,
        settings: Optional[CarSettings] = None,
        enable_stream: bool = True,
        stream_port: int = 8080,
    ) -> None:
        self.settings = settings or CarSettings()
        self.safety = SafetySupervisor(self.settings)
        self.health = HealthMonitor()
        self.thermal = ThermalGuard(self.settings.thermal_hot_c, self.settings.thermal_resume_c)
        self.power = PowerManager(self.settings.idle_sleep_delay_s, self.settings.power_profile)  # type: ignore[arg-type]
        self.esp32: Optional[Esp32Bridge] = None
        self.motor: Optional[DriveMotor] = None
        self.steering: Optional[LinearServo] = None
        self.door: Optional[LinearServo] = None
        self.tof: Optional[DualVL53L0X] = None
        self.display: Optional[ST7789Display] = None
        self.face: Optional[FaceRenderer] = None
        self.camera: Optional[CameraStream] = None
        self.vision_worker: Optional[VisionAIWorker] = None
        self.gps: Optional[NmeaGpsReader] = None
        self.compass: Optional[QMC5883LCompass] = None
        self.gps_nav = GpsNavigator(
            arrival_radius_m=self.settings.gps_arrival_m,
        )
        self.ble_tracker = BleRssiTracker(
            config_path=self.settings.models_dir.parent / "config" / "phone_beacon.json"
        )
        self.wifi_ap_tracker = WifiApRssiTracker(iface="ap0")
        self.ble_gatt: Optional[BeeBleGattServer] = None
        self.homing_nav = ComeToMeNavigator(
            target_label=self.settings.follow_target_class,
            close_rssi_dbm=-42.0,
        )
        self.stt: Optional[VoskListener] = None
        self.llm: Optional[LocalLLMBrain] = None
        self.stream_server: Optional[CameraStreamServer] = None
        self._enable_stream = enable_stream
        self._stream_port = stream_port

        self._state_lock = threading.Lock()
        self._mode = "idle"
        self._drive_speed: float = 0.55
        self._safety_bypass: bool = False
        self._jog_throttle = 0.0
        self._jog_steer = 0.0
        self._jog_deadline = 0.0
        self._jog_bypass_safety = False
        self._voice_drive_thr = 0.0
        self._voice_drive_steer = 0.0
        self._voice_drive_until = 0.0
        self._manual_mood: Optional[str] = None
        self._door_open = False
        self._lights: dict[str, Any] = {"headlights": "auto", "hazard": False, "underglow": "off"}
        self._cam_luma: Optional[float] = None
        self._last_luma_t: float = 0.0
        self._ai_size: str = self.settings.llm_size
        self._ai_reloading = False
        self._sw_ver: str = self._read_sw_ver()
        self._target_lat: Optional[float] = None
        self._target_lon: Optional[float] = None
        self._chat_log: deque[dict[str, str]] = deque(maxlen=16)
        self._conv_log_path = self.settings.models_dir.parent / "logs" / "conversations.jsonl"
        self._conv_log_lock = threading.Lock()
        self._hw_flags_cache: dict[str, bool] = {}
        self._last_hw_flags_t = 0.0
        self._vis_frame: Optional[np.ndarray] = None
        self._vis_estimate: Optional[VisionEstimate] = None
        self._ai_queue: queue.Queue[tuple[str, str, float]] = queue.Queue(maxsize=3)
        self._ai_busy = False
        self._ai_thread: Optional[threading.Thread] = None
        self._llm_thread: Optional[threading.Thread] = None
        self._telemetry: dict[str, Any] = {
            "mode": "idle",
            "front_mm": None,
            "front_center_mm": None,
            "front_left_mm": None,
            "front_right_mm": None,
            "rear_left_mm": None,
            "rear_right_mm": None,
            "rear_mm": None,
            "cliff_mm": None,
            "throttle": 0.0,
            "steer": 0.0,
            "door_open": False,
            "reason": "IDLE",
            "mood": "happy",
            "health": {},
            "hardware": {},
            "detections": [],
            "yolo_ms": None,
            "chat_log": [],
            "gps": {},
            "timers": 0,
            "chat_mode": False,
            "memory_count": 0,
            "battery": {"voltage_v": None, "percent": None},
            "power": {"profile": self.settings.power_profile, "eco": False},
            "lights": {"headlights": "auto", "hazard": False, "underglow": "off", "hl_pwm": 0, "tl_pwm": 0, "ug_pwm": 0},
            "homing": {"stage": "IDLE", "rssi_dbm": None, "target": {}},
            "ai_model": self.settings.llm_size,
            "drive_speed": 0.55,
            "safety_bypass": False,
            "esp32": {"connected": False, "port": None, "safety": None},
        }

        self.voice = VoiceIO(
            card_name=self.settings.alsa_card_name,
            piper_bin=self.settings.piper_bin,
            piper_model=self.settings.piper_model,
            on_speaking=self._on_tts_speaking,
            style=self.settings.voice_style,
            outro=self.settings.kitt_outro,
        )
        self.audio_relay = AudioRelay()
        self.voice.add_output_listener(self.audio_relay.publish)
        self.music = MusicPlayer(card_name=self.settings.alsa_card_name, yt_dlp_bin=self.settings.yt_dlp_bin)
        self.smarthome: Optional[SmartHomeController] = (
            SmartHomeController(self.settings.smarthome_config_path) if self.settings.smarthome_enabled else None
        )
        self.lan_llm = self._init_lan_llm()
        self.memory = BeeMemory(self.settings.memory_path)
        self.timers = TimerManager()
        self.assistant = AssistantRouter(
            llm=None,
            music=self.music,
            smarthome=self.smarthome,
            style=self.settings.voice_style,
            lan_llm=self.lan_llm,
            memory=self.memory,
            timers=self.timers,
        )
        self._llm_busy = False
        self._yolo_paused = False
        self._wake_until: float = 0.0
        self._chat_mode = False
        self._chat_mode_until: float = 0.0
        self._chat_mode_ttl_s: float = 300.0
        self._snapshot_dir = self.settings.models_dir.parent / "snapshots"
        self._last_low_batt_alert_t: float = 0.0
        self._crit_batt_since: Optional[float] = None
        self._crit_shutdown_sent: bool = False
        self._last_thermal_alert_t: float = 0.0
        self._last_sentry_greet_t: float = 0.0
        self._last_mic_bt: bool = False
        self._running = True

    def _set_last_mic_bt(self, is_bt: bool) -> None:
        self._last_mic_bt = bool(is_bt)

    def _has_wifi(self) -> bool:
        try:
            snap = self.health.latest() if self.health is not None else {}
            w = snap.get("wifi") or {}
            return bool(w.get("ssid")) or (w.get("state") == "up" and w.get("rssi_dbm") is not None)
        except Exception:
            return False

    def _is_bt_only(self, via: str = "") -> bool:
        return not self._has_wifi()

    def _on_tts_speaking(self, speaking: bool) -> None:
        if self.stt is not None:
            self.stt.set_muted(speaking)
        if hasattr(self, "music") and self.music is not None:
            self.music.duck_for_tts(speaking)

    def _on_laptop_mic(self, pcm16: bytes) -> None:
        if self.stt is not None:
            bt_flag = self._last_mic_bt
            who = "Phone (BT mic)" if bt_flag else "Laptop mic"
            self.stt.feed_remote(
                pcm16,
                lambda txt, b=bt_flag, w=who: self._submit_ai_prompt(txt, who=w, bt_only=self._is_bt_only("bt" if b else "")),
            )

    def _init_lan_llm(self) -> Optional[LanLLMClient]:
        url = self.settings.lan_llm_url or ""
        model = self.settings.lan_llm_model
        timeout_s = 2.5
        cfg = self.settings.ai_config_path
        if cfg.exists():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                url = str(data.get("lan_llm_url", url) or "").strip()
                model = str(data.get("lan_llm_model", model) or model).strip()
                timeout_s = float(data.get("lan_timeout_s", timeout_s))
            except Exception:
                pass
        # Load ai.json LLM size override if persisted
        ai_cfg = self.settings.ai_config_path
        if ai_cfg.exists():
            try:
                ai_data = json.loads(ai_cfg.read_text(encoding="utf-8"))
                saved_sz = str(ai_data.get("llm_size", "")).lower().strip()
                if saved_sz in ("fast", "smart"):
                    self._ai_size = saved_sz
            except Exception:
                pass
        return LanLLMClient(url=url, model=model, style=self.settings.voice_style, timeout_s=timeout_s) if url else None

    def _start_direct_hardware(self, pins: Any) -> None:
        try:
            self.motor = DriveMotor(
                gpio_chip=pins.gpio_chip,
                pwm_chip=pins.pwm_chip,
                in1_pwm_ch=pins.motor_in1_pwm_ch,
                in2_pwm_ch=pins.motor_in2_pwm_ch,
                sleep_gpio=pins.motor_sleep_gpio,
                pwm_freq_hz=self.settings.motor_pwm_freq_hz,
                max_throttle=self.settings.max_throttle,
            )
        except Exception as exc:
            print(f"[WARN] Motor unavailable: {exc}")

        try:
            self.steering = LinearServo(
                pwm_chip=pins.pwm_chip,
                pwm_ch=pins.steering_pwm_ch,
                min_us=self.settings.steering_min_us,
                max_us=self.settings.steering_max_us,
                center_us=self.settings.steering_center_us,
                freq_hz=self.settings.servo_freq_hz,
            )
            self.door = LinearServo(
                pwm_chip=pins.pwm_chip,
                pwm_ch=pins.door_pwm_ch,
                min_us=self.settings.door_closed_us,
                max_us=self.settings.door_open_us,
                center_us=self.settings.door_closed_us,
                freq_hz=self.settings.servo_freq_hz,
            )
        except Exception as exc:
            print(f"[WARN] Servos unavailable: {exc}")

        try:
            i2c_bus = detect_i2c_bus()
            self.tof = DualVL53L0X(
                i2c_bus=i2c_bus,
                gpio_chip=pins.gpio_chip,
                front_xshut_gpio=pins.tof_front_xshut_gpio,
                cliff_xshut_gpio=pins.tof_cliff_xshut_gpio,
                front_addr=pins.tof_front_addr,
                cliff_addr=pins.tof_cliff_addr,
            )
        except Exception as exc:
            print(f"[WARN] VL53L0X ToF unavailable: {exc}")

        try:
            spi_bus, spi_cs = detect_spidev()
            self.display = ST7789Display(
                spi_bus=spi_bus,
                spi_cs=spi_cs,
                gpio_chip=pins.gpio_chip,
                dc_gpio=pins.display_dc_gpio,
                rst_gpio=pins.display_rst_gpio,
                blk_gpio=pins.display_blk_gpio,
                width=self.settings.display_width,
                height=self.settings.display_height,
                spi_hz=self.settings.display_spi_hz,
            )
            self.face = FaceRenderer(self.display)
            self.face.start()
        except Exception as exc:
            print(f"[WARN] ST7789 display unavailable: {exc}")
            self.face = FaceRenderer(None)

    def start(self) -> None:
        pins = self.settings.pins

        if self.settings.esp32_enabled:
            try:
                bridge = Esp32Bridge(self.settings.esp32_port, self.settings.esp32_baud)
                if bridge.connect():
                    self.esp32 = bridge
                    print(f"ESP32-D co-processor active on {bridge.port} (100 Hz safety, ST7789, battery ADC).")
            except Exception as exc:
                print(f"[WARN] ESP32-D probe failed: {exc}")

        if self.esp32 is None:
            self._start_direct_hardware(pins)
        else:
            self.face = FaceRenderer(None)

        try:
            cam = CameraStream(
                index=self.settings.camera_index,
                width=self.settings.camera_width,
                height=self.settings.camera_height,
                fps=self.settings.camera_fps,
                rotation_deg=self.settings.camera_rotation_deg,
                flip_h=self.settings.camera_flip_h,
                config_path=self.settings.camera_config_path,
            )
            if not cam.start():
                print("[WARN] USB camera not detected, will keep retrying")
            self.camera = cam
        except Exception as exc:
            print(f"[WARN] Camera unavailable: {exc}")

        # Start YOLO11n vision worker if model exists
        try:
            detector = YoloDetector(self.settings.yolo_model_path, conf_threshold=self.settings.yolo_conf)
            if detector.available and self.camera is not None:
                self.vision_worker = VisionAIWorker(detector, self.camera.get_frame, max_fps=10.0)
                self.vision_worker.start()
                print("YOLO11n vision AI active.")
        except Exception as exc:
            print(f"[WARN] YOLO unavailable: {exc}")

        # Start Vosk offline voice listener with instant fast-command bypass (~10 ms)
        def _is_instant_voice_cmd(raw: str) -> bool:
            cmd = extract_wake_command(raw)
            if cmd is None:
                with self._state_lock:
                    in_active = self._mode != "idle"
                if not in_active:
                    return False
                cmd = raw
            if not cmd:
                return True
            if self.assistant.try_fast_music_control(cmd) is not None:
                return True
            return fast_reply(cmd, self.settings.voice_style) is not None

        try:
            stt = VoskListener(
                self.settings.vosk_model_dir,
                on_transcript=lambda txt: self._submit_ai_prompt(txt, who="Mic"),
                card_name=self.settings.alsa_card_name,
                whisper_model_dir=self.settings.whisper_model_dir,
                fast_check=_is_instant_voice_cmd,
            )
            if stt.start():
                self.stt = stt
                mics = "car mic + laptop mic" if stt.local_mic else "laptop mic only (car mic not found)"
                wdir = self.settings.whisper_model_dir
                wname = wdir.name.removeprefix("whisper-") if wdir else self.settings.whisper_model
                engine = f"Whisper {wname}" if stt.whisper_active else "Vosk"
                print(f"Offline speech recognition active: {engine} ({mics}).")
        except Exception as exc:
            print(f"[WARN] Vosk STT unavailable: {exc}")

        # Start outdoor NMEA GPS + optional I2C compass if present
        try:
            gps = NmeaGpsReader(self.settings.gps_port, self.settings.gps_baudrate)
            if gps.start():
                self.gps = gps
                print(f"GPS receiver active on {gps.port}")
        except Exception as exc:
            print(f"[WARN] GPS unavailable: {exc}")

        try:
            comp = QMC5883LCompass(detect_i2c_bus(), self.settings.compass_declination_deg)
            if comp.available:
                self.compass = comp
                print("QMC5883L I2C compass active.")
        except Exception as exc:
            print(f"[WARN] Compass unavailable: {exc}")

        # Load local LLM and warm up Piper TTS in background so dashboard opens immediately
        self._llm_thread = threading.Thread(target=self._load_llm, name="llm-loader", daemon=True)
        self._llm_thread.start()
        if self.voice.piper_available:
            threading.Thread(target=self.voice.warm_up, name="piper-warmup", daemon=True).start()
        self._ai_thread = threading.Thread(target=self._ai_worker, name="ai-worker", daemon=True)
        self._ai_thread.start()

        # Start direct Car Wi-Fi AP RSSI tracker (zero-Bluetooth 'Come to Me').
        self.wifi_ap_tracker.start()

        # Bluetooth is disabled by default; set BEE_ENABLE_BT=1 only if legacy BLE/RFCOMM is needed.
        if os.environ.get("BEE_ENABLE_BT") == "1":
            try:
                gatt = BeeBleGattServer(
                    command_handler=self._handle_api_command,
                    status_provider=self._get_status,
                    on_phone_connected=lambda mac, name: self.ble_tracker.bind_target(mac=mac, name=name),
                    on_rssi=lambda mac, name, rssi: self.ble_tracker.ingest_sample(mac, name, rssi, connected=True),
                    local_name="Bee-Car",
                    http_port=self._stream_port,
                )
                if gatt.start():
                    self.ble_gatt = gatt
            except Exception as exc:
                print(f"[WARN] BLE GATT server unavailable: {exc}")

        self.health.start()

        if self._enable_stream:
            self.stream_server = CameraStreamServer(
                camera=self.camera,
                port=self._stream_port,
                status_provider=self._get_status,
                frame_annotator=self._annotate_frame,
                command_handler=self._handle_api_command,
                audio_relay=self.audio_relay,
                mic_sink=self._on_laptop_mic,
                music_stream_provider=self.music.get_stream_info,
                music_streamer=lambda h, g: self.music.serve_stream(h, g, no_store=True),
                bt_tunnel_active=lambda: bool(self.ble_gatt and self.ble_gatt._spp_session and self.ble_gatt._spp_session.active),
                on_mic_bt=self._set_last_mic_bt,
            )
            self.stream_server.start()
            ip = detect_local_ip()
            print(f"PC Control App ready: http://{ip}:{self._stream_port}/ (HTTPS https://{ip}:{self._stream_port + 363}/)")

    def _read_sw_ver(self) -> str:
        try:
            repo_root = self.settings.models_dir.parent
            return subprocess.check_output(
                ["git", "-c", f"safe.directory={repo_root}", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
            ).strip()
        except Exception:
            return ""

    def _model_path_for_size(self, size: str) -> Path:
        fast = self.settings.models_dir / "qwen2.5-0.5b-instruct-q4_k_m.gguf"
        if size == "fast" and fast.exists():
            return fast
        return self.settings.models_dir / "qwen2.5-1.5b-instruct-q4_k_m.gguf"

    def _switch_llm_size(self, size: str) -> tuple[bool, str]:
        target = "fast" if size == "fast" else "smart"
        if target == self._ai_size and self.llm is not None and not self._ai_reloading:
            return True, f"Already using {target} brain."
        if self._ai_reloading:
            return False, "Brain switch already in progress."
        self._ai_size = target
        try:
            cfg = self.settings.ai_config_path
            data = json.loads(cfg.read_text(encoding="utf-8")) if cfg.exists() else {}
            data["llm_size"] = target
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass
        threading.Thread(target=self._load_llm, kwargs={"announce": False, "size": target}, daemon=True).start()
        return True, f"Switching to {target} brain."

    def _load_llm(self, announce: bool = True, size: Optional[str] = None) -> None:
        self._pin_big_cores()
        self._ai_reloading = True
        try:
            chosen = size or self._ai_size
            model_path = self._model_path_for_size(chosen)
            old = self.llm
            brain = LocalLLMBrain(model_path, style=self.settings.voice_style)
            if brain.available:
                brain._warm_up()
                self.assistant.llm = brain
                self.llm = brain
                self._ai_size = chosen
                if old is not None and old is not brain:
                    old.close()
                print(f"Offline AI brain loaded & warmed ({model_path.name}).")
                ready = (
                    "All systems online. I'm ready."
                    if (announce and self.settings.voice_style == "kitt")
                    else ("I'm ready to talk!" if announce else f"Switched to {chosen} brain ({model_path.name}).")
                )
                with self._state_lock:
                    self._chat_log.append({"role": "assistant", "who": "Car", "text": ready})
                if announce and self.voice.available:
                    self.voice.speak(ready)
        except Exception as exc:
            print(f"[WARN] Local LLM failed to load: {exc}")
        finally:
            self._ai_reloading = False

    def _soc_temp_c(self) -> Optional[float]:
        """Hottest SoC zone (CPU or NPU die) from the background health monitor."""
        h = self.health.latest()
        temps = [t for t in (h.get("cpu_max_temp_c"), h.get("npu_temp_c")) if t is not None]
        return max(temps) if temps else None

    def _hardware_flags(self) -> dict[str, bool]:
        now = time.monotonic()
        if now - self._last_hw_flags_t < 1.0 and self._hw_flags_cache:
            return self._hw_flags_cache
        self._last_hw_flags_t = now
        esp = self.esp32.latest() if self.esp32 is not None else None
        esp_ok = self.esp32 is not None and self.esp32.connected
        h_snap = self.health.latest() if self.health is not None else {}
        w_info = h_snap.get("wifi") or {}
        has_inet = bool(w_info.get("ssid")) or (w_info.get("state") == "up" and w_info.get("rssi_dbm") is not None)
        self._hw_flags_cache = {
            "ESP32-D": esp_ok,
            "Camera": self.camera is not None and self.camera.connected,
            "Front ToF": (esp.front_present if esp_ok and esp is not None else (self.tof is not None and self.tof.front_present)),
            "Cliff ToF": (esp.cliff_present if esp_ok and esp is not None else (self.tof is not None and self.tof.cliff_present)),
            "Rear ToF": (esp.rear_present if esp_ok and esp is not None else (self.tof is not None and self.tof.rear_present)),
            "Motor": esp_ok or (self.motor is not None),
            "Steering": esp_ok or (self.steering is not None),
            "Door": esp_ok or (self.door is not None),
            "ST7789": esp_ok or (self.display is not None),
            "Audio": self.voice.available,
            "YOLO11n": self.vision_worker is not None,
            "Qwen2.5": self.llm is not None and self.llm.available,
            "Vosk STT": self.stt is not None,
            "Whisper STT": self.stt is not None and self.stt.whisper_active,
            "Piper TTS": self.voice.piper_available,
            "GPS": self.gps is not None,
            "Compass": self.compass is not None,
            "Car Wi-Fi AP": Path("/sys/class/net/ap0").exists(),
            "Internet Wi-Fi": has_inet,
        }
        return self._hw_flags_cache

    def _watchdog_stop(self) -> None:
        """Called from the safety watchdog thread when the control loop stalls."""
        if self.motor is not None and abs(self.motor.speed) > 0.0:
            print("[SAFETY] Control loop stalled - braking motor")
            self.motor.brake()

    def _free_path(self, frame: np.ndarray) -> VisionEstimate:
        # The camera returns the same array object until a new frame arrives, so reuse the result
        if frame is not self._vis_frame or self._vis_estimate is None:
            self._vis_frame = frame
            self._vis_estimate = analyze_free_path(frame)
        return self._vis_estimate

    def _get_status(self) -> dict[str, Any]:
        with self._state_lock:
            out = dict(self._telemetry)
        gatt = getattr(self, "ble_gatt", None)
        if gatt is not None and gatt.adapter_mac:
            out["bt_mac"] = gatt.adapter_mac
        return out

    def _perception_summary(self, refresh_vision: bool = False) -> str:
        t = self._get_status()
        vw = getattr(self, "vision_worker", None)
        seen_items: list[str] = []
        if vw is not None:
            raw_dets = vw.detect_now() if refresh_vision else vw.latest()[0]
            for d in raw_dets[:5]:
                x = float(getattr(d, "center_x_norm", 0.0) or 0.0)
                pos = "on the left" if x < -0.22 else ("on the right" if x > 0.22 else "in front")
                conf_pct = int(round(float(getattr(d, "confidence", 0.0)) * 100))
                tag = f"{d.label} ({conf_pct}%, {pos})"
                if tag not in seen_items:
                    seen_items.append(tag)
        else:
            for d in t.get("detections", [])[:5]:
                x = float(d.get("x", 0.0) or 0.0)
                pos = "on the left" if x < -0.22 else ("on the right" if x > 0.22 else "in front")
                tag = f"{d['label']} ({pos})"
                if tag not in seen_items:
                    seen_items.append(tag)
        th = t.get("thermal") or {}
        cam_ok = self.camera is not None and self.camera.connected
        if cam_ok:
            frame = self.camera.get_frame()  # type: ignore[union-attr]
            scene_bits: list[str] = []
            if frame is not None and frame.size > 0:
                luma = float(frame[::16, ::16].mean())
                light = "very dark" if luma < 35 else ("dimly lit" if luma < 85 else ("bright" if luma >= 165 else "well-lit"))
                scene_bits.append(light)
            if seen_items:
                scene_bits.append(f"clearly sees {', '.join(seen_items)}")
            else:
                vis = self._free_path(frame) if frame is not None and frame.size > 0 else None
                if vis is not None and vis.clear_score < 0.35:
                    scene_bits.append("close surface or clutter")
                scene_bits.append("no YOLO-recognized objects")
            cam_str = f"camera LIVE ({', '.join(scene_bits)})"
        else:
            cam_str = "camera offline"
        front = t.get("front_mm")
        rear = t.get("rear_mm")
        ahead = f"{front / 10:.0f}cm" if front else "unknown"
        rear_str = f", rear {rear / 10:.0f}cm" if rear else ""
        batt = t.get("battery") or {}
        batt_str = f", batt {batt['percent']}% ({batt['voltage_v']:.1f}V)" if batt.get("percent") is not None else ""
        temp_str = f", SoC {th['temp_c']:.0f}C" if th.get("temp_c") is not None else ""
        mus = t.get("music") or {}
        mus_str = ""
        if mus.get("playing"):
            mus_str = f", music {'paused' if mus.get('paused') else 'playing'}: {(mus.get('title') or 'track')[:28]}"
        t_cnt = self.timers.active_count()
        t_str = f", {t_cnt} timers" if t_cnt else ""
        now_str = datetime.now().strftime("%I:%M %p, %a %b %d").lstrip("0")
        esp = t.get("esp32") or {}
        esp_str = f"on {esp.get('port')}" if esp.get("connected") else "offline"
        spd_pct = int(round(getattr(self, "_drive_speed", 0.55) * 100))
        pwr_prof = getattr(getattr(self, "power", None), "profile", "auto")
        saf_str = "bypassed" if getattr(self, "_safety_bypass", False) else "active"
        lt = getattr(self, "_lights", {"headlights": "auto", "hazard": False, "underglow": "off"})
        lt_str = f"lights hl={lt['headlights']}, haz={'on' if lt['hazard'] else 'off'}, under={lt['underglow']}"
        ap_str = ""
        ap_tr = getattr(self, "wifi_ap_tracker", None)
        if ap_tr is not None:
            ti = ap_tr.target_info()
            if ti.get("clients") or ti.get("mac"):
                rssi = ti.get("rssi_dbm")
                ap_str = f"; phone direct Wi-Fi {f'{rssi}dBm' if rssi is not None else 'connected'}"
        return (
            f"time {now_str}; {cam_str}; front {ahead}{rear_str}; "
            f"door {'open' if t['door_open'] else 'closed'}; mode {t['mode']}; "
            f"speed {spd_pct}%; power {pwr_prof}; safety {saf_str}; {lt_str}"
            f"{batt_str}{temp_str}{mus_str}{t_str}{ap_str}; ESP32-D {esp_str}"
        )

    def _save_snapshot(self) -> Optional[str]:
        frame = self.camera.get_frame() if self.camera is not None else None
        if frame is None:
            return None
        try:
            self._snapshot_dir.mkdir(parents=True, exist_ok=True)
            out = self._snapshot_dir / f"snap_{datetime.now().strftime('%Y%m%d_%H%M%S')}.jpg"
            cv2.imwrite(str(out), frame)
            return out.name
        except Exception as exc:
            print(f"[WARN] Snapshot failed: {exc}")
            return None

    def _announce_event(
        self,
        who: str,
        text: str,
        beep_hz: Optional[float] = None,
        priority: bool = False,
    ) -> None:
        self.power.note_activity()
        with self._state_lock:
            self._chat_log.append({"role": "assistant", "who": who, "text": text})
        if self.voice.available:
            if priority:
                threading.Thread(
                    target=self.voice.speak_priority,
                    args=(text,),
                    kwargs={"alert_sound": True},
                    daemon=True,
                ).start()
                return
            if beep_hz is not None:
                self.voice.beep_async(beep_hz, 0.14)
            threading.Thread(target=self.voice.speak, args=(text,), daemon=True).start()

    _VOICE_SOURCES = frozenset({"Mic", "Laptop mic", "Phone mic", "Phone (BT mic)"})
    _PROMPT_MAX_AGE_S = 15.0
    _WAKE_WINDOW_S = 15.0

    def _submit_ai_prompt(self, text: str, who: str = "User", bt_only: bool = False) -> None:
        clean = text.strip()
        if not clean:
            return
        raw_text = clean
        explicit_wake = False
        with self._state_lock:
            cur_mode = self._mode
        if who in self._VOICE_SOURCES:
            cmd = extract_wake_command(clean)
            if cmd is not None:
                explicit_wake = True
                print(f"[VOICE] {who}: {raw_text!r} -> {cmd!r}", flush=True)
            now_t = time.monotonic()
            chat_active = self._chat_mode and (now_t <= self._chat_mode_until)
            if self._chat_mode and not chat_active:
                self._chat_mode = False
            music_active = bool(self.music.is_playing and not self.music.status().get("paused", False))
            if cmd is None:
                if music_active:
                    if (self._llm_busy or self._ai_busy) and re.search(
                        r"\b(?:stop talking|be quiet|shut up|quiet)\b", clean, re.I
                    ):
                        self.voice.stop_speaking()
                        return
                    if self.assistant.try_fast_music_control(clean, car_mode=cur_mode) is not None:
                        cmd = clean
                    else:
                        return
                elif now_t <= self._wake_until:
                    self._wake_until = 0.0
                    cmd = clean
                elif chat_active:
                    self._chat_mode_until = now_t + self._chat_mode_ttl_s
                    cmd = clean
                elif (self._llm_busy or self._ai_busy) and re.search(
                    r"\b(?:stop talking|be quiet|shut up|quiet)\b", clean, re.I
                ):
                    self.voice.stop_speaking()
                    return
                elif cur_mode != "idle":
                    # In active modes, accept direct car/driving/setting/music commands without repeating "Bee"
                    if (
                        self.assistant.try_fast_music_control(clean, car_mode=cur_mode) is not None
                        or fast_reply(clean, self.settings.voice_style) is not None
                    ):
                        cmd = clean
                    else:
                        return
                else:
                    return
            else:
                self._wake_until = 0.0
                if chat_active:
                    self._chat_mode_until = now_t + self._chat_mode_ttl_s
            if not cmd:
                self.voice.stop_speaking()
                self.power.note_activity()
                self._wake_until = now_t + self._WAKE_WINDOW_S
                with self._state_lock:
                    self._chat_log.append({"role": "user", "who": who, "text": raw_text})
                    self._chat_log.append({"role": "assistant", "who": "Car", "text": "Yes, I'm listening."})
                if not self._ai_busy and self.voice.available:
                    threading.Thread(target=self.voice.speak, args=("Yes, I'm listening.",), daemon=True).start()
                return
            clean = cmd
        # Interrupt active TTS cleanly on accepted voice/text command
        self.voice.stop_speaking()
        self.power.note_activity()
        fast_mus = self.assistant.try_fast_music_control(clean, car_mode=cur_mode)
        if fast_mus is not None:
            with self._state_lock:
                self._chat_log.append({"role": "user", "who": who, "text": raw_text})
                self._chat_log.append({"role": "assistant", "who": "Car (music)", "text": _chat_text(fast_mus)})
            self._log_conversation(who, clean, "music", fast_mus.reply, fast_mus.action)
            if not self._ai_busy and self.voice.available:
                threading.Thread(target=self.voice.speak, args=(fast_mus.reply,), daemon=True).start()
            return
        fast = fast_reply(clean, self.settings.voice_style)
        if fast is not None and (self._ai_busy or self.llm is None):
            # Safety/drive commands work immediately from voice or chat while the assistant is busy or starting
            with self._state_lock:
                self._chat_log.append({"role": "user", "who": who, "text": raw_text})
                self._chat_log.append({"role": "assistant", "who": "Car (fast)", "text": _chat_text(fast)})
            self._log_conversation(who, clean, "fast", fast.reply, fast.action)
            self._apply_ai_action(fast.action, fast.mood, fast.extra_actions)
            if not self._ai_busy and self.voice.available:
                threading.Thread(target=self.voice.speak, args=(fast.reply,), daemon=True).start()
            return
        if who in self._VOICE_SOURCES:
            # Drop un-addressed chatter when busy; always queue an explicit "Hi Bee" command if queue has room
            if not self._ai_queue.empty() or (self._ai_busy and not explicit_wake):
                why = "busy answering, say it again after"
                with self._state_lock:
                    self._chat_log.append({"role": "user", "who": who, "text": f"{raw_text}  (ignored: {why})"})
                return
        with self._state_lock:
            self._chat_log.append({"role": "user", "who": who, "text": raw_text})
        while True:
            try:
                self._ai_queue.put_nowait((clean, who, time.monotonic(), bt_only))
                break
            except queue.Full:
                # LLM is backlogged: drop the oldest pending prompt rather than piling up threads
                try:
                    self._ai_queue.get_nowait()
                except queue.Empty:
                    pass

    @staticmethod
    def _pin_big_cores() -> None:
        try:
            avail = os.sched_getaffinity(0)
            # Use cores 2..7 for 4-6 thread LLM prefill/decode; leave cores 0..1 free for 25 Hz driving/safety/HTTP/BLE
            fast = {c for c in (2, 3, 4, 5, 6, 7) if c in avail}
            if fast:
                os.sched_setaffinity(0, fast)
        except OSError:
            pass

    def _ai_worker(self) -> None:
        self._pin_big_cores()
        while self._running:
            try:
                item = self._ai_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if len(item) == 4:
                text, who, queued_t, bt_only = item
            else:
                text, who, queued_t = item
                bt_only = False
            if time.monotonic() - queued_t > self._PROMPT_MAX_AGE_S:
                continue
            self._ai_busy = True
            try:
                self._answer_prompt(text, who, bt_only=bt_only)
            finally:
                self._ai_busy = False

    def _log_conversation(self, who: str, user_text: str, source: str, reply: str, action: str = "none") -> None:
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "who": who,
            "user": user_text,
            "source": source,
            "reply": reply,
            "action": action,
        }
        with self._conv_log_lock:
            try:
                self._conv_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self._conv_log_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            except OSError as exc:
                print(f'[WARN] Conversation log failed: {exc}')

    def _emit_search_note(self, text: str) -> None:
        clean = text.strip()
        if not clean:
            return
        with self._state_lock:
            self._chat_log.append({"role": "assistant", "who": "Car (web)", "text": clean})
        if self.voice.available:
            started = threading.Event()
            def _say() -> None:
                started.set()
                self.voice.speak(clean)
            threading.Thread(target=_say, daemon=True).start()
            started.wait(timeout=0.1)

    def _answer_prompt(self, text: str, who: str = "User", bt_only: bool = False) -> None:
        need_vision = bool(re.search(r"\b(?:see|seeing|look|describe|camera|view|object|person|people|front|around)\b", text, re.I))
        try:
            resp = self.assistant.handle(
                text,
                self._perception_summary(refresh_vision=need_vision),
                on_status=self._emit_search_note,
                offline_only=bt_only,
            )
        except Exception as exc:
            print(f"[WARN] Assistant failed: {exc}")
            with self._state_lock:
                self._chat_log.append({"role": "assistant", "who": "Car (error)", "text": f"Sorry, that failed: {exc}"})
            return
        tag = f"Car ({resp.source})"
        if resp.stream is not None:
            self._speak_streaming_reply(resp, tag, who, text)
            return
        self._apply_ai_action(resp.action, resp.mood, resp.extra_actions)
        self._log_conversation(who, text, resp.source, resp.reply, resp.action)
        with self._state_lock:
            self._chat_log.append({"role": "assistant", "who": tag, "text": _chat_text(resp)})
        if self.voice.available:
            self.voice.speak(resp.reply)
        # Keep listening for natural multi-turn friend follow-ups unless music is actively playing (avoids lyrics bleed)
        if who in self._VOICE_SOURCES:
            if self.music.is_playing and not self.music.status().get("paused", False):
                self._wake_until = 0.0
            else:
                self._wake_until = time.monotonic() + self._WAKE_WINDOW_S

    def _speak_streaming_reply(self, resp: AIResponse, tag: str, who: str = "User", user_text: str = "") -> None:
        """Show and speak each sentence as the LLM produces it, then run the requested action."""
        assert resp.stream is not None
        entry = {"role": "assistant", "who": tag, "text": "..."}
        with self._state_lock:
            self._chat_log.append(entry)
        def show_partial(text: str) -> None:
            if text:
                with self._state_lock:
                    entry["text"] = text

        resp.stream.on_partial = show_partial

        def sentences():
            yield from resp.stream

        self._llm_busy = True
        try:
            if self.voice.available:
                self.voice.speak_stream(sentences())
            else:
                for _ in sentences():
                    pass
        except Exception as exc:
            print(f"[WARN] Streaming reply failed: {exc}")
        finally:
            self._llm_busy = False
        resp.reply = resp.stream.text or "Sorry, I don't have an answer for that."
        resp.action = resp.stream.action
        self._log_conversation(who, user_text, resp.source, resp.reply, resp.action)
        with self._state_lock:
            entry["text"] = _chat_text(resp)
        self._apply_ai_action(resp.action, resp.mood, resp.extra_actions)
        if who in self._VOICE_SOURCES:
            if self.music.is_playing and not self.music.status().get("paused", False):
                self._wake_until = 0.0
            else:
                self._wake_until = time.monotonic() + self._WAKE_WINDOW_S

    def _start_voice_drive(self, thr_sign: float, steer: float, duration_s: float) -> None:
        with self._state_lock:
            if self._mode in ("idle", "sentry"):
                self._mode = "manual"
            self._jog_deadline = 0.0
            self._voice_drive_thr = thr_sign
            self._voice_drive_steer = max(-1.0, min(1.0, steer))
            self._voice_drive_until = time.monotonic() + duration_s

    def _steer_with_camera_and_tof(
        self,
        dets: list,
        tof: ToFReading,
        base_steer: float = 0.0,
        allow_free_path: bool = True,
    ) -> tuple[float, float]:
        """Fuse camera free-path + YOLO obstacle boxes + ToF corner clearance into safe steering."""
        vis_steer = 0.0
        vis_clear = 0.9 if (self.camera is None or not self.camera.connected) else 1.0
        if allow_free_path and self.camera is not None:
            frame = self.camera.get_frame()
            if frame is not None:
                vis = self._free_path(frame)
                vis_steer = vis.steer_hint
                vis_clear = vis.clear_score

        large_center = [d for d in dets if d.area_ratio > 0.14 and abs(d.center_x_norm) < 0.35]
        if large_center:
            vis_clear = min(vis_clear, 0.45)
            if abs(vis_steer) < 0.45:
                vis_steer = -0.85 if large_center[0].center_x_norm >= 0 else 0.85

        tof_steer = tof.steer_hint(self.settings.obstacle_slow_mm + 80)
        if abs(base_steer) >= 0.25:
            if tof_steer is not None and abs(tof_steer) >= 0.65:
                steer = 0.55 * base_steer + 0.45 * tof_steer
            else:
                steer = base_steer
        elif tof_steer is not None:
            steer = 0.72 * tof_steer + 0.28 * vis_steer
        else:
            steer = vis_steer
        return max(-1.0, min(1.0, steer)), vis_clear

    def _apply_ai_action(self, action: str, mood: Optional[str], extra_actions: tuple[str, ...] = ()) -> None:
        actions: list[str] = []
        for a in (action, *extra_actions):
            if a and a != "none" and a not in actions:
                actions.append(a)
        for act in actions:
            if act in ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "sentry"):
                self._handle_api_command("mode", {"mode": act})
            elif act == "lights_on":
                self._handle_api_command("lights", {"all": "on"})
            elif act == "lights_off":
                self._handle_api_command("lights", {"all": "off"})
            elif act == "headlights_on":
                self._handle_api_command("lights", {"headlights": "low"})
            elif act == "headlights_off":
                self._handle_api_command("lights", {"headlights": "off"})
            elif act == "headlights_high":
                self._handle_api_command("lights", {"headlights": "high"})
            elif act == "headlights_low":
                self._handle_api_command("lights", {"headlights": "low"})
            elif act == "headlights_auto":
                self._handle_api_command("lights", {"headlights": "auto"})
            elif act == "hazard_on":
                self._handle_api_command("lights", {"hazard": True})
            elif act == "hazard_off":
                self._handle_api_command("lights", {"hazard": False})
            elif act == "underglow_on":
                self._handle_api_command("lights", {"underglow": "on"})
            elif act == "underglow_off":
                self._handle_api_command("lights", {"underglow": "off"})
            elif act == "brain_fast":
                self._switch_llm_size("fast")
            elif act == "brain_smart":
                self._switch_llm_size("smart")
            elif act == "open_door":
                self._handle_api_command("door", {"action": "open"})
            elif act == "close_door":
                self._handle_api_command("door", {"action": "close"})
            elif act == "toggle_door":
                self._handle_api_command("door", {"action": "toggle"})
            elif act == "turn_left":
                self._start_voice_drive(1.0, -0.85, 0.95)
            elif act == "turn_right":
                self._start_voice_drive(1.0, 0.85, 0.95)
            elif act == "forward":
                self._start_voice_drive(1.0, 0.0, 1.6)
            elif act == "backward":
                self._start_voice_drive(-0.8, 0.0, 1.3)
            elif act == "steer_center":
                with self._state_lock:
                    self._voice_drive_until = 0.0
                    self._jog_steer = 0.0
                    self._jog_throttle = 0.0
                    self._jog_deadline = 0.0
                if self.steering is not None:
                    self.steering.set_normalized(0.0)
            elif act == "speed_up":
                self._handle_api_command("speed", {"delta": 0.15})
            elif act == "speed_down":
                self._handle_api_command("speed", {"delta": -0.15})
            elif act.startswith("speed:") and act[6:].isdigit():
                self._handle_api_command("speed", {"percent": int(act[6:])})
            elif act == "auto_power":
                self._handle_api_command("power", {"profile": "auto"})
            elif act == "eco_mode":
                self._handle_api_command("power", {"profile": "eco"})
            elif act == "perf_mode":
                self._handle_api_command("power", {"profile": "performance"})
            elif act == "safety_on":
                self._handle_api_command("safety", {"bypass": False})
            elif act == "safety_off":
                self._handle_api_command("safety", {"bypass": True})
            elif act == "rotate_camera":
                self._handle_api_command("camera_transform", {"rotate_step": 90})
            elif act == "flip_camera":
                self._handle_api_command("camera_transform", {"toggle_flip_h": True})
            elif act.startswith("mood:"):
                self._handle_api_command("mood", {"mood": act.split(":", 1)[1]})
            elif act == "beep":
                self._handle_api_command("beep", {})
            elif act == "chat_on":
                with self._state_lock:
                    self._chat_mode = True
                    self._chat_mode_until = time.monotonic() + self._chat_mode_ttl_s
            elif act == "chat_off":
                with self._state_lock:
                    self._chat_mode = False
                    self._chat_mode_until = 0.0
            elif act == "snapshot":
                self._save_snapshot()
            elif act == "music_pause":
                self.music.pause()
            elif act == "music_resume":
                self.music.resume()
            elif act == "music_stop":
                self.music.stop()
            elif act == "music_next":
                nxt = self.music.pop_queued() or self.assistant.pick_random_song()
                threading.Thread(target=self.music.play, args=(nxt,), daemon=True).start()
            elif act == "music_vol_up":
                self.music.adjust_volume(15)
            elif act == "music_vol_down":
                self.music.adjust_volume(-15)
            elif act in ("light_on", "light_off", "fan_on", "fan_off") and self.smarthome is not None:
                dev = "light" if act.startswith("light") else "fan"
                self.smarthome.set_power(dev, act.endswith("_on"))
        if mood:
            self._handle_api_command("mood", {"mood": mood})

    def _call_agent(self, method: str, path: str, body: Optional[dict[str, Any]] = None, timeout: float = 20.0) -> tuple[int, dict[str, Any]]:
        token_path = Path(__file__).resolve().parent.parent / "config" / "agent_token"
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            return 503, {"ok": False, "error": f"Agent token unavailable: {exc}"}
        if not token:
            return 503, {"ok": False, "error": "Agent token is empty"}
        headers = {"X-Car-Token": token}
        raw_body = None
        if body is not None:
            raw_body = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            f"http://127.0.0.1:8765{path}",
            data=raw_body,
            headers=headers,
            method=method.upper(),
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8") or "{}")
                return resp.status, data if isinstance(data, dict) else {"data": data}
        except urllib.error.HTTPError as exc:
            try:
                err = json.loads(exc.read().decode("utf-8") or "{}")
            except Exception:
                err = {"error": str(exc.reason)}
            msg = err.get("error") if isinstance(err, dict) else str(exc.reason)
            return exc.code, {"ok": False, "error": str(msg or exc.reason)}
        except Exception as exc:
            return 502, {"ok": False, "error": f"Pi Wi-Fi agent unreachable: {exc}"}

    def _trigger_safe_shutdown(self, message: str = "Goodnight! Shutting down safely.") -> dict[str, Any]:
        with self._state_lock:
            self._mode = "idle"
            self._safety_bypass = False
            self._jog_throttle = 0.0
            self._jog_steer = 0.0
            self._jog_deadline = 0.0
            self._voice_drive_until = 0.0
        if self.esp32 is not None:
            self.esp32.estop()
        if self.motor is not None:
            self.motor.brake()
        if self.steering is not None:
            self.steering.set_normalized(0.0)
        self._announce_event("Car", message, priority=True)

        def _do_poweroff() -> None:
            time.sleep(2.5)
            self._call_agent("POST", "/pi/shutdown", body={}, timeout=8.0)

        threading.Thread(target=_do_poweroff, name="safe-shutdown", daemon=True).start()
        return {"ok": True, "status": "shutting_down", "message": message}

    def _handle_api_command(self, action: str, data: dict[str, Any]) -> dict[str, Any]:
        if action == "mode":
            mode = str(data.get("mode", "idle")).lower()
            if mode not in ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "sentry"):
                return {"ok": False, "error": "invalid mode"}
            with self._state_lock:
                self._mode = mode
                self._jog_throttle = 0.0
                self._jog_deadline = 0.0
                self._voice_drive_until = 0.0
                self._manual_mood = None
            if mode == "come_to_me":
                self.homing_nav.reset()
                self.wifi_ap_tracker.set_active(True)
            else:
                self.wifi_ap_tracker.set_active(False)
            if mode == "idle" and self.motor is not None:
                self.motor.coast()
            return {"ok": True, "mode": mode}

        if action == "come_to_me":
            if data.get("_client_ip"):
                self.wifi_ap_tracker.bind_from_ip(str(data["_client_ip"]))
            if data.get("mac") or data.get("ip"):
                self.wifi_ap_tracker.bind_target(mac=data.get("mac"), ip=data.get("ip"))
            if "lat" in data and "lon" in data:
                try:
                    with self._state_lock:
                        self._target_lat = float(data["lat"])
                        self._target_lon = float(data["lon"])
                except (TypeError, ValueError):
                    pass
            self.power.note_activity()
            res = self._handle_api_command("mode", {"mode": "come_to_me"})
            self._announce_event("Car", "On my way! Tracing your Wi-Fi signal and watching for obstacles.", beep_hz=880.0)
            return {**res, "target": self.wifi_ap_tracker.target_info()}

        if action == "ble_devices":
            if data.get("scan", True):
                self.ble_tracker.trigger_scan(duration_s=float(data.get("duration_s", 10.0)))
            return {"ok": True, "devices": self.ble_tracker.list_devices(), "target": self.ble_tracker.target_info()}

        if action == "ble_pair":
            res = self.ble_tracker.enable_pairing(duration_s=float(data.get("duration_s", 180.0)))
            return res

        if action == "ble_bind":
            info = self.ble_tracker.bind_target(mac=data.get("mac"), name=data.get("name"))
            return {"ok": True, "target": info}

        if action == "lights":
            with self._state_lock:
                if data.get("all") == "on":
                    self._lights["headlights"] = "low"
                    self._lights["underglow"] = "on"
                elif data.get("all") == "off":
                    self._lights["headlights"] = "off"
                    self._lights["hazard"] = False
                    self._lights["underglow"] = "off"
                if "headlights" in data:
                    hl = str(data["headlights"]).lower()
                    if hl in ("off", "low", "high", "auto"):
                        self._lights["headlights"] = hl
                if "hazard" in data:
                    self._lights["hazard"] = bool(data["hazard"])
                if "underglow" in data:
                    ug = data["underglow"]
                    self._lights["underglow"] = "on" if (ug is True or str(ug).lower() == "on") else "off"
                out = dict(self._lights)
            return {"ok": True, "lights": out}

        if action == "ai_model":
            sz = str(data.get("size", "smart")).lower()
            ok, msg = self._switch_llm_size(sz)
            return {"ok": ok, "size": self._ai_size, "message": msg}

        if action == "estop":
            self.power.note_activity()
            with self._state_lock:
                self._mode = "idle"
                self._safety_bypass = False
                self._jog_throttle = 0.0
                self._jog_steer = 0.0
                self._jog_deadline = 0.0
                self._voice_drive_until = 0.0
            if self.esp32 is not None:
                self.esp32.estop()
            if self.motor is not None:
                self.motor.brake()
            if self.steering is not None:
                self.steering.set_normalized(0.0)
            return {"ok": True, "mode": "idle"}

        if action == "speed":
            with self._state_lock:
                spd = self._drive_speed
                if "delta" in data:
                    spd = spd + float(data["delta"])
                elif "percent" in data:
                    spd = float(data["percent"]) / 100.0
                elif "speed" in data:
                    spd = float(data["speed"])
                self._drive_speed = round(max(0.20, min(1.0, spd)), 2)
                new_spd = self._drive_speed
            return {"ok": True, "drive_speed": new_spd}

        if action == "safety":
            bypass = bool(data.get("bypass", False))
            with self._state_lock:
                self._safety_bypass = bypass
                self._jog_bypass_safety = bypass
            return {"ok": True, "safety_bypass": bypass}

        if action == "power":
            try:
                prof = self.power.set_profile(str(data.get("profile", "auto")))
                return {"ok": True, "profile": prof}
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}

        if action == "jog":
            thr = max(-1.0, min(1.0, float(data.get("throttle", 0.0))))
            steer = max(-1.0, min(1.0, float(data.get("steer", 0.0))))
            hold_ms = max(50, min(1000, int(data.get("hold_ms", 350))))
            bypass = bool(data.get("bypass_safety", False))
            with self._state_lock:
                self._mode = "manual"
                self._jog_throttle = thr
                self._jog_steer = steer
                self._jog_deadline = time.monotonic() + (hold_ms / 1000.0)
                self._jog_bypass_safety = bypass
            return {"ok": True}

        if action == "door":
            act = str(data.get("action", "toggle")).lower()
            with self._state_lock:
                if act == "open":
                    self._door_open = True
                elif act == "close":
                    self._door_open = False
                else:
                    self._door_open = not self._door_open
                is_open = self._door_open
            if self.door is not None:
                self.door.set_fraction(1.0 if is_open else 0.0)
            return {"ok": True, "door_open": is_open}

        if action == "mood":
            mood = str(data.get("mood", "happy"))
            with self._state_lock:
                self._manual_mood = mood
            return {"ok": True, "mood": mood}

        if action == "beep":
            self.voice.beep_async(880.0, 0.14)
            return {"ok": True}

        if action == "speak":
            text = str(data.get("text", "")).strip()
            if text:
                threading.Thread(target=self.voice.speak, args=(text,), daemon=True).start()
            return {"ok": True}

        if action == "chat":
            text = str(data.get("text", "")).strip()
            via = str(data.get("via", "")).lower()
            if text:
                who = "Phone (BT)" if via == "bt" else "PC"
                self._submit_ai_prompt(text, who=who, bt_only=self._is_bt_only(via))
            return {"ok": True}

        if action == "target_gps":
            if data.get("clear"):
                with self._state_lock:
                    self._target_lat = None
                    self._target_lon = None
                return {"ok": True, "cleared": True}
            try:
                lat = float(data["lat"])
                lon = float(data["lon"])
            except (KeyError, TypeError, ValueError):
                return {"ok": False, "error": "lat/lon required"}
            if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
                return {"ok": False, "error": "Coordinates out of range (-90..90, -180..180)"}
            with self._state_lock:
                self._target_lat = lat
                self._target_lon = lon
            return {"ok": True, "target_lat": lat, "target_lon": lon}

        if action == "music":
            act = str(data.get("action", "stop")).lower()
            via = str(data.get("via", "")).lower()
            if act == "play":
                query = str(data.get("query", "")).strip()
                if self._is_bt_only(via):
                    reply = self.assistant._wifi_needed_reply("music", query).reply
                    with self._state_lock:
                        self._chat_log.append({"role": "assistant", "who": "Car (bluetooth)", "text": reply})
                    if self.voice.available:
                        threading.Thread(target=self.voice.speak, args=(reply,), daemon=True).start()
                    return {"ok": False, "wifi_required": True, "message": reply}
                if not query:
                    query = self.assistant.pick_random_song()
                threading.Thread(target=self.music.play, args=(query,), daemon=True).start()
                return {"ok": True, "status": "starting"}
            if act == "pause":
                ok, msg = self.music.pause()
                return {"ok": ok, "status": "paused", "message": msg, "music": self.music.status()}
            if act == "resume":
                ok, msg = self.music.resume()
                return {"ok": ok, "status": "playing", "message": msg, "music": self.music.status()}
            if act == "toggle_pause":
                st = self.music.status()
                ok, msg = self.music.resume() if st.get("paused") else self.music.pause()
                return {"ok": ok, "message": msg, "music": self.music.status()}
            if act == "volume":
                if "delta" in data:
                    vol = self.music.adjust_volume(int(data["delta"]))
                else:
                    vol = self.music.set_volume(int(data.get("level", 80)))
                return {"ok": True, "volume": vol, "music": self.music.status()}
            self.music.stop()
            return {"ok": True, "status": "stopped", "music": self.music.status()}

        if action == "smarthome":
            if self.smarthome is None:
                return {"ok": False, "error": "smart home is disabled"}
            via = str(data.get("via", "")).lower()
            if self._is_bt_only(via):
                reply = self.assistant._wifi_needed_reply("smarthome").reply
                with self._state_lock:
                    self._chat_log.append({"role": "assistant", "who": "Car (bluetooth)", "text": reply})
                if self.voice.available:
                    threading.Thread(target=self.voice.speak, args=(reply,), daemon=True).start()
                return {"ok": False, "wifi_required": True, "message": reply}
            name = str(data.get("name", ""))
            on = bool(data.get("on", True))
            ok, msg = self.smarthome.set_power(name, on)
            return {"ok": ok, "message": msg}

        if action == "tutor":
            topic = str(data.get("topic", "")).strip()
            if topic:
                self._submit_ai_prompt(f"let's practice {topic}", who="PC")
            else:
                self._submit_ai_prompt("stop practice", who="PC")
            return {"ok": True}

        if action == "snapshot":
            name = self._save_snapshot()
            if name is None:
                return {"ok": False, "error": "camera offline"}
            return {"ok": True, "file": name}

        if action == "camera_transform":
            if self.camera is None:
                return {"ok": False, "error": "camera offline"}
            if data.get("rotate_step"):
                rot = (self.camera.rotation_deg + int(data["rotate_step"])) % 360
            else:
                rot = data.get("rotation_deg")
            flip = not self.camera.flip_h if data.get("toggle_flip_h") else data.get("flip_h")
            new_rot, new_flip = self.camera.set_transform(rotation_deg=rot, flip_h=flip)
            return {"ok": True, "rotation_deg": new_rot, "flip_h": new_flip}

        if action == "wifi_scan":
            sc, scan = self._call_agent("GET", "/wifi/scan", timeout=35.0)
            if sc >= 400:
                return {"ok": False, "error": scan.get("error", "Wi-Fi scan failed")}
            _, st = self._call_agent("GET", "/status", timeout=8.0)
            return {
                "ok": True,
                "networks": scan.get("networks", []),
                "wifi": st.get("wifi") or {},
                "last_result": st.get("wifi_last_result") or {},
            }

        if action == "wifi_connect":
            ssid = str(data.get("ssid", "")).strip()
            if not ssid or len(ssid) > 32:
                return {"ok": False, "error": "Invalid Wi-Fi network name"}
            password = data.get("password")
            if password is not None:
                password = str(password)
                if len(password) > 63:
                    return {"ok": False, "error": "Invalid Wi-Fi password"}
            sc, res = self._call_agent(
                "POST",
                "/wifi/connect",
                body={"ssid": ssid, "password": password},
                timeout=15.0,
            )
            if sc >= 400:
                return {"ok": False, "error": res.get("error", "Wi-Fi connect failed")}
            return {"ok": True, "ssid": ssid, "state": "connecting"}

        if action == "wifi_status":
            sc, st = self._call_agent("GET", "/status", timeout=8.0)
            if sc >= 400:
                return {"ok": False, "error": st.get("error", "Wi-Fi status failed")}
            return {
                "ok": True,
                "wifi": st.get("wifi") or {},
                "ap": st.get("ap") or {},
                "last_result": st.get("wifi_last_result") or {},
            }

        if action == "wifi_disconnect":
            sc, res = self._call_agent("POST", "/wifi/disconnect", body={}, timeout=20.0)
            if sc >= 400:
                return {"ok": False, "error": res.get("error", "Wi-Fi disconnect failed")}
            return {"ok": True, "wifi": res.get("wifi") or {}}

        if action == "pi_shutdown":
            return self._trigger_safe_shutdown("Goodnight! Shutting down safely.")

        if action == "ota_check":
            sc, res = self._call_agent("POST", "/ota/check", body={}, timeout=30.0)
            if sc >= 400:
                return {"ok": False, "error": res.get("error", "Update check failed")}
            return res

        if action == "ota_update":
            sc, res = self._call_agent("POST", "/ota/update", body={}, timeout=10.0)
            if sc >= 400:
                return {"ok": False, "error": res.get("error", "Could not start car update")}
            return res

        if action == "ota_status":
            sc, res = self._call_agent("GET", "/ota/status", timeout=8.0)
            if sc >= 400:
                return {"ok": False, "error": res.get("error", "Could not read update status")}
            return {"ok": True, "ota": res}

        return {"ok": False, "error": f"unknown action: {action}"}

    def _annotate_frame(self, frame: np.ndarray) -> np.ndarray:
        frame = frame.copy()  # camera frames are shared and read-only
        if self.vision_worker is not None:
            dets, _ = self.vision_worker.latest()
            frame = draw_detections(frame, dets)
        with self._state_lock:
            t = self._telemetry
            hud = (
                f"{str(t.get('mode', 'idle')).upper()} | F:{t.get('front_mm')}mm C:{t.get('cliff_mm')}mm | "
                f"thr:{float(t.get('throttle', 0.0)):.2f} str:{float(t.get('steer', 0.0)):.2f} | {t.get('reason', '')}"
            )
        cv2.rectangle(frame, (0, 0), (frame.shape[1], 28), (16, 20, 28), -1)
        cv2.putText(frame, hud, (8, 20), cv2.FONT_HERSHEY_SIMPLEX, 0.50, (90, 220, 255), 1, cv2.LINE_AA)
        return frame

    def _read_tof(self) -> ToFReading:
        if self.esp32 is not None and self.esp32.connected:
            return self.esp32.read_tof()
        if self.tof is not None:
            return self.tof.read()
        return ToFReading(front_mm=None, cliff_mm=None, timestamp=time.monotonic())

    def run_control_loop(self, initial_mode: str = "idle") -> None:
        with self._state_lock:
            self._mode = initial_mode
        print(f"Control loop running (initial mode: {initial_mode}). Ctrl+C to stop.")
        if self.voice.available:
            self.voice.play_tone(784, 0.10)
            self.voice.play_tone(1046, 0.12)

        period = 1.0 / self.settings.safety_poll_hz
        recover_until = 0.0
        recover_steer = 0.7
        last_front_stuck_mm: Optional[int] = None
        stuck_since = time.monotonic()
        last_auto_next_t = 0.0
        no_gps = GpsFix(False, None, None, 0.0, None, 0, 0.0)
        self.safety.heartbeat()
        self.safety.start_watchdog(self._watchdog_stop)

        while self._running:
            t0 = time.monotonic()
            self.safety.heartbeat()
            tof = self._read_tof()

            hot = self._soc_temp_c()
            if self.thermal.update(hot) and self.vision_worker is not None:
                state = "HOT: pausing YOLO" if self.thermal.throttled else "cool: resuming YOLO"
                print(f"[THERMAL] {state} (SoC {hot:.1f} C)")

            # Check due reminders/timers and advance queued songs
            for label in self.timers.pop_due():
                msg = f"Time's up! {label}." if label != "Timer" else "Time's up! Your timer finished."
                self._announce_event("Car (timer)", msg, priority=True)
            if t0 - last_auto_next_t >= 0.8:
                last_auto_next_t = t0
                played = self.music.poll_auto_next()
                if played is not None:
                    _ok, _title = played
                    if _ok:
                        with self._state_lock:
                            self._chat_log.append({"role": "assistant", "who": "Car (music)", "text": f"Playing next queued song: {_title}."})

            in_eco = self.power.update(
                self._mode,
                ai_busy=(self._ai_busy or self._llm_busy),
                has_motion=(t0 <= self._jog_deadline),
            )
            has_view = bool(self.stream_server and self.stream_server.has_viewers)
            is_idle = (self._mode == "idle") and (t0 > self._jog_deadline)
            if self.camera is not None:
                if is_idle and not has_view:
                    self.camera.set_low_power(True, sleep_s=0.25)   # ~4 FPS standby (instant wake for voice vision)
                elif is_idle and has_view:
                    self.camera.set_low_power(True, sleep_s=0.05)   # ~16-20 FPS smooth parked view
                else:
                    self.camera.set_low_power(in_eco, sleep_s=(0.12 if has_view else 0.35))
            if self.vision_worker is not None:
                cam_off = (self.camera is None) or (not self.camera.connected)
                want_pause = (
                    cam_off
                    or self.thermal.throttled
                    or (is_idle and not has_view)
                    or (in_eco and self._mode == "idle" and self.power.profile == "eco")
                )
                if not want_pause:
                    if is_idle and self.power.profile != "performance":
                        self.vision_worker.set_target_fps(3.0)  # Smooth parked boxes, ~65% lower idle CPU
                    else:
                        self.vision_worker.set_low_power(in_eco)
                if want_pause != self._yolo_paused:
                    self.vision_worker.set_paused(want_pause)
                    self._yolo_paused = want_pause

            dets, yolo_ms = self.vision_worker.latest() if self.vision_worker is not None else ([], None)
            gps_fix = self.gps.read() if self.gps is not None else no_gps

            with self._state_lock:
                mode = self._mode
                drive_speed = self._drive_speed
                safety_bypass = self._safety_bypass
                jog_thr = self._jog_throttle
                jog_str = self._jog_steer
                jog_active = t0 <= self._jog_deadline
                jog_bypass = self._jog_bypass_safety or safety_bypass
                v_thr = self._voice_drive_thr
                v_steer = self._voice_drive_steer
                v_active = t0 <= self._voice_drive_until
                manual_mood = self._manual_mood
                door_open = self._door_open
                target_lat = self._target_lat
                target_lon = self._target_lon
                chat_copy = list(self._chat_log)

            compass_deg = self.compass.read_heading_deg() if self.compass is not None else None

            gps_info: dict[str, Any] = {
                "has_fix": gps_fix.has_fix,
                "car_lat": gps_fix.lat,
                "car_lon": gps_fix.lon,
                "sats": gps_fix.satellites,
                "target_lat": target_lat,
                "target_lon": target_lon,
                "distance_m": None,
                "bearing_deg": None,
                "heading_deg": compass_deg,
            }

            gaze_x: Optional[float] = None
            homing_stage = "IDLE"
            homing_rssi: Optional[float] = None
            if v_active and mode in ("manual", "autonomous", "follow", "come_to_me", "gps_follow"):
                # Voice/assistant directional driving uses camera + ToFs while respecting active safety limits
                raw_thr = max(-0.55, min(1.0, v_thr)) * drive_speed
                if raw_thr > 0.02:
                    steer, vis_clear = self._steer_with_camera_and_tof(dets, tof, base_steer=v_steer, allow_free_path=True)
                    req_thr = raw_thr * (0.65 + 0.35 * vis_clear)
                else:
                    steer = v_steer
                    req_thr = raw_thr
                if safety_bypass:
                    applied_thr = req_thr
                    reason = "VOICE_BYPASS"
                    mood = manual_mood or "curious"
                else:
                    decision = self.safety.evaluate(req_thr, tof)
                    applied_thr = decision.safe_throttle
                    if mode == "autonomous" and (decision.cliff_detected or decision.obstacle_blocked):
                        # Yield immediately back to autonomous recovery if voice path hits an obstacle or cliff
                        with self._state_lock:
                            self._voice_drive_until = 0.0
                        if self.motor is not None:
                            self.motor.brake()
                        self.voice.beep_async(330 if decision.cliff_detected else 520, 0.12)
                        recover_steer = -0.8 if steer >= 0 else 0.8
                        recover_until = t0 + 0.55
                    reason = f"VOICE_GUIDED {decision.reason}".strip()
                    mood = manual_mood or decision.mood
                if self.steering is not None:
                    self.steering.set_normalized(steer)
                if self.motor is not None:
                    self.motor.set_speed(applied_thr)

            elif mode == "manual":
                req_thr = jog_thr if jog_active else 0.0
                steer = jog_str if jog_active else 0.0
                if jog_bypass:
                    applied_thr = req_thr
                    reason = "MANUAL_BYPASS" if jog_active else "MANUAL_IDLE"
                    mood = manual_mood or "curious"
                else:
                    decision = self.safety.evaluate(req_thr, tof)
                    applied_thr = decision.safe_throttle
                    reason = decision.reason if jog_active or decision.reason != "OK" else "MANUAL_READY"
                    mood = manual_mood or decision.mood
                if self.steering is not None:
                    self.steering.set_normalized(steer)
                if self.motor is not None:
                    self.motor.set_speed(applied_thr)

            elif mode == "follow":
                req_thr, steer, found = compute_follow_control(dets, self.settings.follow_target_class)
                req_thr = min(self.settings.max_throttle, req_thr * (drive_speed / 0.55)) if req_thr > 0 else req_thr
                tof_steer = tof.steer_hint(self.settings.obstacle_slow_mm + 60)
                if found and tof_steer is not None and req_thr > 0.05:
                    steer = max(-1.0, min(1.0, 0.45 * steer + 0.55 * tof_steer))
                if safety_bypass:
                    applied_thr = req_thr
                    reason = f"FOLLOW:{'LOCKED' if found else 'SEARCH'} BYPASS"
                else:
                    decision = self.safety.evaluate(req_thr, tof)
                    applied_thr = decision.safe_throttle
                    reason = f"FOLLOW:{'LOCKED' if found else 'SEARCH'} {decision.reason}"
                if self.steering is not None:
                    self.steering.set_normalized(steer)
                if self.motor is not None:
                    self.motor.set_speed(applied_thr)
                mood = "curious" if found else "listening"

            elif mode == "come_to_me":
                vis_steer, vis_clear = self._steer_with_camera_and_tof(dets, tof, allow_free_path=True)
                homing_rssi = self.wifi_ap_tracker.latest_rssi(max_age_s=6.0)
                if t0 < recover_until:
                    req_thr = -0.45
                    steer = recover_steer
                    homing_stage = "RECOVER"
                else:
                    hcmd = self.homing_nav.step(
                        now=t0,
                        dets=dets,
                        tof=tof,
                        vis_steer=vis_steer,
                        vis_clear=vis_clear,
                        drive_speed=drive_speed,
                        rssi_dbm=homing_rssi,
                        gps_nav=self.gps_nav,
                        gps_fix=gps_fix,
                        target_lat=target_lat,
                        target_lon=target_lon,
                        compass_deg=compass_deg,
                    )
                    homing_stage = hcmd.stage
                    if hcmd.arrived:
                        if self.motor is not None:
                            self.motor.brake()
                        self.wifi_ap_tracker.set_active(False)
                        with self._state_lock:
                            self._mode = "idle"
                        self._announce_event("Car", "I'm here! Need anything?", beep_hz=1046.0)
                        applied_thr = 0.0
                        steer = 0.0
                        reason = "HOMING:ARRIVED"
                        mood = "happy"
                    else:
                        req_thr = hcmd.throttle
                        steer = hcmd.steer
                if homing_stage != "ARRIVED":
                    decision = self.safety.evaluate(req_thr, tof) if not safety_bypass else SafetyDecision(req_thr, "BYPASS", False, False, "curious")
                    if t0 < recover_until and decision.obstacle_blocked:
                        recover_until = t0
                        applied_thr = 0.0
                    elif (decision.cliff_detected or decision.obstacle_blocked) and t0 >= recover_until:
                        if self.motor is not None:
                            self.motor.brake()
                        self.voice.beep_async(330 if decision.cliff_detected else 520, 0.12)
                        if tof.front_left_mm is not None and tof.front_right_mm is not None:
                            recover_steer = -0.85 if tof.front_left_mm < tof.front_right_mm else 0.85
                        else:
                            recover_steer = -0.8 if vis_steer >= 0 else 0.8
                        recover_until = t0 + 0.55
                        applied_thr = 0.0
                    else:
                        if self.steering is not None:
                            self.steering.set_normalized(steer)
                        if self.motor is not None:
                            self.motor.set_speed(decision.safe_throttle)
                        applied_thr = decision.safe_throttle
                    reason = f"HOMING:{homing_stage} {decision.reason}".strip()
                    mood = "curious" if homing_stage in ("APPROACH", "WARMER", "SCAN_PERSON") else decision.mood

            elif mode == "gps_follow":
                # Check ToF front corners + camera/YOLO for centered obstacles
                vision_avoid: Optional[float] = tof.steer_hint(self.settings.obstacle_slow_mm + 80)
                large_center = [d for d in dets if d.area_ratio > 0.14 and abs(d.center_x_norm) < 0.35]
                if vision_avoid is None and large_center:
                    vision_avoid = -0.85 if large_center[0].center_x_norm >= 0 else 0.85
                elif vision_avoid is None and self.camera is not None:
                    frame = self.camera.get_frame()
                    if frame is not None:
                        vis = self._free_path(frame)
                        if vis.clear_score < 0.45:
                            vision_avoid = vis.steer_hint

                nav = self.gps_nav.step(gps_fix, target_lat, target_lon, compass_deg, vision_avoid)
                gps_info["distance_m"] = nav.distance_m
                gps_info["bearing_deg"] = nav.target_bearing_deg
                gps_info["heading_deg"] = nav.car_heading_deg

                if t0 < recover_until:
                    req_thr = -0.45
                    steer = recover_steer
                else:
                    req_thr = nav.throttle
                    steer = nav.steer

                decision = self.safety.evaluate(req_thr, tof)
                if (decision.cliff_detected or decision.obstacle_blocked) and t0 >= recover_until:
                    if self.motor is not None:
                        self.motor.brake()
                    self.voice.beep_async(330 if decision.cliff_detected else 520, 0.12)
                    avoid_dir = vision_avoid if vision_avoid is not None else 0.8
                    recover_steer = -avoid_dir
                    recover_until = t0 + 0.55
                    applied_thr = 0.0
                else:
                    if self.steering is not None:
                        self.steering.set_normalized(steer)
                    if self.motor is not None:
                        self.motor.set_speed(decision.safe_throttle)
                    applied_thr = decision.safe_throttle
                reason = f"{nav.status} {decision.reason}".strip()
                mood = "happy" if nav.status == "GPS_ARRIVED" else ("curious" if vision_avoid is None else "alert")

            elif mode == "autonomous":
                vision_steer, vision_clear = self._steer_with_camera_and_tof(dets, tof, allow_free_path=True)

                if t0 < recover_until:
                    req_thr = -0.45
                    steer = recover_steer
                else:
                    req_thr = drive_speed * (0.55 + 0.45 * vision_clear)
                    steer = vision_steer

                decision = self.safety.evaluate(req_thr, tof) if not safety_bypass else SafetyDecision(req_thr, "BYPASS", False, False, "curious")
                if t0 < recover_until and decision.obstacle_blocked:
                    # Rear wall encountered while backing out: immediately finish reverse and drive forward away
                    recover_until = t0
                    applied_thr = 0.0
                elif (decision.cliff_detected or decision.obstacle_blocked) and t0 >= recover_until:
                    if self.motor is not None:
                        self.motor.brake()
                    self.voice.beep_async(330 if decision.cliff_detected else 520, 0.12)
                    if tof.front_left_mm is not None and tof.front_right_mm is not None:
                        recover_steer = -0.85 if tof.front_left_mm < tof.front_right_mm else 0.85
                    else:
                        recover_steer = -0.8 if vision_steer >= 0 else 0.8
                    recover_until = t0 + 0.55
                    applied_thr = 0.0
                else:
                    if self.steering is not None:
                        self.steering.set_normalized(steer)
                    if self.motor is not None:
                        self.motor.set_speed(decision.safe_throttle)
                    applied_thr = decision.safe_throttle
                reason = decision.reason
                mood = decision.mood

            elif mode == "sentry":
                steer = 0.0
                applied_thr = 0.0
                if self.motor is not None:
                    self.motor.coast()
                decision = self.safety.evaluate(0.0, tof)
                people = [d for d in dets if d.label == "person" and d.confidence >= 0.45]
                if people:
                    target = max(people, key=lambda d: d.area_ratio)
                    gaze_x = max(-1.0, min(1.0, float(target.center_x_norm)))
                    reason = "SENTRY:PERSON"
                    mood = "alert"
                    if t0 - self._last_sentry_greet_t >= 60.0:
                        self._last_sentry_greet_t = t0
                        self._save_snapshot()
                        self._announce_event("Car (sentry)", "Hello! I spotted someone nearby.", priority=True)
                else:
                    gaze_x = 0.0
                    reason = "SENTRY:WATCH"
                    mood = manual_mood or "listening"

            else:
                steer = 0.0
                applied_thr = 0.0
                if self.motor is not None:
                    self.motor.coast()
                decision = self.safety.evaluate(0.0, tof)
                reason = decision.reason if decision.reason != "OK" else "IDLE"
                mood = manual_mood or ("sleeping" if reason == "IDLE" else decision.mood)

            # Anti-stuck recovery for autonomous/gps_follow when forward throttle stalls near an object
            if mode in ("autonomous", "gps_follow") and applied_thr > 0.18 and t0 >= recover_until:
                if tof.min_front_mm is not None and tof.min_front_mm < 900:
                    if last_front_stuck_mm is not None and abs(tof.min_front_mm - last_front_stuck_mm) <= 10:
                        if t0 - stuck_since >= 1.8:
                            recover_steer = -0.85 if (tof.front_left_mm or 999) < (tof.front_right_mm or 999) else 0.85
                            recover_until = t0 + 0.65
                            stuck_since = t0
                    else:
                        last_front_stuck_mm = tof.min_front_mm
                        stuck_since = t0
                else:
                    last_front_stuck_mm = None
                    stuck_since = t0
            else:
                last_front_stuck_mm = None
                stuck_since = t0

            if gaze_x is None:
                gaze_x = steer

            # Compute effective car lighting (sample camera luma only when auto headlights active, <=2 Hz)
            with self._state_lock:
                lt_state = dict(self._lights)
            hl_mode = lt_state["headlights"]
            if (
                hl_mode == "auto"
                and self.camera is not None
                and self.camera.connected
                and not in_eco
                and (t0 - self._last_luma_t) >= 0.5
            ):
                self._last_luma_t = t0
                _fr = self.camera.get_frame()
                if _fr is not None and _fr.size > 0:
                    self._cam_luma = float(_fr[::24, ::24].mean())
            if hl_mode == "high":
                hl_pwm = 255
            elif hl_mode == "low":
                hl_pwm = 140
            elif hl_mode == "auto":
                hl_pwm = 140 if (self._cam_luma is not None and self._cam_luma < 75.0) else 0
            else:
                hl_pwm = 0
            braking = (applied_thr < -0.04) or ("OBS:" in reason) or ("CLIFF:" in reason) or ("REAR_OBS:" in reason)
            tl_pwm = 255 if braking else (95 if hl_pwm > 0 else 0)
            ug_pwm = 0 if (in_eco or lt_state["underglow"] != "on") else 220
            hz_on = bool(lt_state["hazard"])

            if self.esp32 is not None:
                blk = 55 if in_eco else (235 if mood in ("speaking", "alert", "cliff_panic") else 200)
                esp_req_thr = (jog_thr if (mode == "manual" and jog_active and jog_bypass) else applied_thr)
                self.esp32.send_control(
                    throttle=esp_req_thr,
                    steer=steer,
                    door_open=door_open,
                    mood=mood,
                    gaze_x=gaze_x,
                    bypass_safety=(mode == "manual" and jog_bypass),
                    backlight=blk,
                    eco=in_eco,
                    headlight_pwm=hl_pwm,
                    taillight_pwm=tl_pwm,
                    underglow_pwm=ug_pwm,
                    hazard=hz_on,
                )
            elif in_eco and mode == "idle":
                if self.steering is not None:
                    self.steering.release()
                if self.door is not None:
                    self.door.release()

            if self.face is not None and self.display is not None:
                eff_f = tof.min_front_mm
                f_str = "--" if eff_f is None else f"{eff_f}mm"
                c_str = "--" if tof.cliff_mm is None else f"{tof.cliff_mm}mm"
                self.face.render(
                    mood=mood,
                    gaze_x=gaze_x,
                    status_text=f"F:{f_str} C:{c_str} {reason}",
                )

            esp_t = self.esp32.latest() if (self.esp32 is not None and self.esp32.connected) else None
            batt_pct = esp_t.batt_pct if esp_t is not None else None
            batt_v = esp_t.batt_v if esp_t is not None else None
            if batt_pct is not None and batt_pct <= 5 and batt_v is not None and batt_v >= 4.5:
                if self._crit_batt_since is None:
                    self._crit_batt_since = t0
                elif (t0 - self._crit_batt_since) >= 8.0 and not self._crit_shutdown_sent:
                    self._crit_shutdown_sent = True
                    self._trigger_safe_shutdown(
                        f"Battery critical at {batt_pct} percent. Goodnight, shutting down safely!"
                    )
            else:
                self._crit_batt_since = None
            if batt_pct is not None and batt_pct <= 18 and t0 - self._last_low_batt_alert_t >= 180.0:
                self._last_low_batt_alert_t = t0
                self._announce_event("Car (alert)", f"Heads up, battery is low at {batt_pct} percent.", priority=True)
            if hot is not None and hot >= 78.0 and t0 - self._last_thermal_alert_t >= 180.0:
                self._last_thermal_alert_t = t0
                self._announce_event(
                    "Car (alert)",
                    f"I'm running hot at {hot:.0f} degrees Celsius, slowing vision down to cool.",
                    priority=True,
                )

            h_latest = self.health.latest()
            w_latest = h_latest.get("wifi") or {}
            has_inet = bool(w_latest.get("ssid")) or (w_latest.get("state") == "up" and w_latest.get("rssi_dbm") is not None)
            ap_clients = self.wifi_ap_tracker.connected_clients()
            ap_rssi = self.wifi_ap_tracker.latest_rssi(max_age_s=10.0)
            with self._state_lock:
                self._telemetry = {
                    "mode": mode,
                    "front_mm": tof.min_front_mm,
                    "front_center_mm": tof.front_mm,
                    "front_left_mm": tof.front_left_mm,
                    "front_right_mm": tof.front_right_mm,
                    "rear_left_mm": tof.rear_left_mm,
                    "rear_right_mm": tof.rear_right_mm,
                    "rear_center_mm": tof.rear_center_mm,
                    "rear_mm": tof.min_rear_mm,
                    "cliff_mm": tof.cliff_mm,
                    "tilted_centers": tof.tilted_centers,
                    "throttle": applied_thr,
                    "steer": steer,
                    "door_open": door_open,
                    "reason": reason,
                    "mood": mood,
                    "health": h_latest,
                    "hardware": self._hardware_flags(),
                    "detections": [
                        {"label": d.label, "conf": round(d.confidence, 2), "x": round(d.center_x_norm, 2)}
                        for d in dets[:6]
                    ],
                    "yolo_ms": yolo_ms,
                    "chat_log": chat_copy,
                    "gps": gps_info,
                    "music": self.music.status(),
                    "timers": self.timers.active_count(),
                    "chat_mode": self._chat_mode and (t0 <= self._chat_mode_until),
                    "memory_count": len(self.memory.list_facts()),
                    "tutor": {"active": self.assistant.tutor_active, "topic": self.assistant.tutor_topic},
                    "smarthome": self.smarthome.list_devices() if self.smarthome is not None else None,
                    "camera_rotation": self.camera.rotation_deg if self.camera else 0,
                    "camera_flip_h": self.camera.flip_h if self.camera else False,
                    "thermal": {"temp_c": self.thermal.last_temp, "throttled": self.thermal.throttled},
                    "battery": {
                        "voltage_v": esp_t.batt_v if esp_t is not None else None,
                        "percent": esp_t.batt_pct if esp_t is not None else None,
                    },
                    "power": {"profile": self.power.profile, "eco": in_eco},
                    "lights": {
                        "headlights": hl_mode,
                        "hazard": hz_on,
                        "underglow": lt_state["underglow"],
                        "hl_pwm": hl_pwm,
                        "tl_pwm": tl_pwm,
                        "ug_pwm": ug_pwm,
                    },
                    "homing": {
                        "stage": homing_stage,
                        "rssi_dbm": round(homing_rssi, 1) if homing_rssi is not None else None,
                        "source": "car_wifi",
                        "target": self.wifi_ap_tracker.target_info(),
                    },
                    "internet_wifi": {
                        "connected": has_inet,
                        "ssid": w_latest.get("ssid"),
                        "rssi_dbm": w_latest.get("rssi_dbm"),
                    },
                    "car_ap": {
                        "ssid": "Bee-Car-WiFi",
                        "ip": "10.42.0.1",
                        "clients": len(ap_clients),
                        "rssi_dbm": round(ap_rssi, 1) if ap_rssi is not None else None,
                    },
                    "ai_model": self._ai_size,
                    "ai_reloading": self._ai_reloading,
                    "sw_ver": self._sw_ver,
                    "drive_speed": drive_speed,
                    "safety_bypass": safety_bypass,
                    "esp32": {
                        "connected": esp_t is not None,
                        "port": self.esp32.port if self.esp32 is not None else None,
                        "safety": esp_t.safety_reason if esp_t is not None else None,
                    },
                }

            target_period = (0.25 if in_eco else 0.10) if mode == "idle" else period
            elapsed = time.monotonic() - t0
            if elapsed < target_period:
                time.sleep(target_period - elapsed)

    def run_face_demo(self) -> None:
        moods = ["happy", "curious", "listening", "speaking", "alert", "cliff_panic", "sleeping"]
        idx = 0
        while self._running:
            mood = moods[idx % len(moods)]
            if self.face is not None:
                self.face.render(mood=mood, gaze_x=(-0.5 if idx % 2 else 0.5), status_text=f"DEMO: {mood.upper()}")
            if self.voice.available and mood == "happy":
                self.voice.play_tone(880, 0.1)
            with self._state_lock:
                self._telemetry["mode"] = "face-demo"
                self._telemetry["mood"] = mood
                self._telemetry["health"] = self.health.latest()
                self._telemetry["hardware"] = self._hardware_flags()
            idx += 1
            time.sleep(1.2)

    def run_teleop(self) -> None:
        print("Teleop: [w]=fwd [s]=rev [a]=left [d]=right [c]=center [o]=door [space]=stop [q]=quit")
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        throttle = 0.0
        steer = 0.0
        self.safety.heartbeat()
        self.safety.start_watchdog(self._watchdog_stop)
        try:
            tty.setcbreak(fd)
            while self._running:
                self.safety.heartbeat()
                tof = self._read_tof()
                if sys.stdin in select.select([sys.stdin], [], [], 0.05)[0]:
                    ch = sys.stdin.read(1).lower()
                    if ch == "q":
                        break
                    elif ch == "w":
                        throttle = 0.55
                    elif ch == "s":
                        throttle = -0.50
                    elif ch == " ":
                        throttle = 0.0
                    elif ch == "a":
                        steer = max(-1.0, steer - 0.35)
                    elif ch == "d":
                        steer = min(1.0, steer + 0.35)
                    elif ch == "c":
                        steer = 0.0
                    elif ch == "o":
                        self._handle_api_command("door", {"action": "toggle"})

                decision = self.safety.evaluate(throttle, tof)
                if self.steering is not None:
                    self.steering.set_normalized(steer)
                if self.motor is not None:
                    self.motor.set_speed(decision.safe_throttle)
                if self.face is not None:
                    self.face.render(mood=decision.mood, gaze_x=steer, status_text=f"TELEOP {decision.reason}")
                with self._state_lock:
                    self._telemetry["mode"] = "teleop"
                    self._telemetry["front_mm"] = tof.min_front_mm
                    self._telemetry["front_center_mm"] = tof.front_mm
                    self._telemetry["front_left_mm"] = tof.front_left_mm
                    self._telemetry["front_right_mm"] = tof.front_right_mm
                    self._telemetry["rear_left_mm"] = tof.rear_left_mm
                    self._telemetry["rear_right_mm"] = tof.rear_right_mm
                    self._telemetry["rear_mm"] = tof.min_rear_mm
                    self._telemetry["cliff_mm"] = tof.cliff_mm
                    self._telemetry["throttle"] = decision.safe_throttle
                    self._telemetry["steer"] = steer
                    self._telemetry["door_open"] = self._door_open
                    self._telemetry["reason"] = decision.reason
                    self._telemetry["mood"] = decision.mood
                    self._telemetry["health"] = self.health.latest()
                    self._telemetry["hardware"] = self._hardware_flags()
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old)

    def stop(self) -> None:
        self._running = False
        if self._llm_thread is not None:
            self._llm_thread.join(timeout=2.0)
            self._llm_thread = None
        if self._ai_thread is not None:
            self._ai_thread.join(timeout=2.0)
            self._ai_thread = None
        self.safety.stop_watchdog()
        if self.esp32 is not None:
            self.esp32.close()
        if self.motor is not None:
            self.motor.coast()
        self.music.stop()
        self.health.stop()
        if self.stt is not None:
            self.stt.stop()
        if self.gps is not None:
            self.gps.close()
        if self.compass is not None:
            self.compass.close()
        if self.ble_gatt is not None:
            self.ble_gatt.stop()
        self.wifi_ap_tracker.stop()
        self.ble_tracker.stop()
        if self.vision_worker is not None:
            self.vision_worker.stop()
        if self.stream_server is not None:
            self.stream_server.stop()
        if self.motor is not None:
            self.motor.close()
        if self.steering is not None:
            self.steering.set_normalized(0.0)
            self.steering.close()
        if self.door is not None:
            self.door.set_fraction(0.0)
            self.door.close()
        if self.tof is not None:
            self.tof.close()
        if self.camera is not None:
            self.camera.close()
        if self.face is not None:
            self.face.stop()
        if self.display is not None:
            self.display.close()
        if self.llm is not None:
            self.llm.close()
        self.voice.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Orange Pi Zero 3W AI Autonomous Toy Car")
    parser.add_argument(
        "--mode",
        choices=["idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "face-demo", "teleop"],
        default="idle",
    )
    parser.add_argument("--no-stream", action="store_true", help="Disable PC Control Web App")
    parser.add_argument("--stream-port", type=int, default=8080, help="HTTP port for PC Control Web App")
    args = parser.parse_args()

    car = AutonomousCar(enable_stream=not args.no_stream, stream_port=args.stream_port)

    def _handle_sig(_signum: int, _frame: object) -> None:
        car._running = False

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    try:
        car.start()
        if args.mode in ("idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow"):
            car.run_control_loop(initial_mode=args.mode)
        elif args.mode == "face-demo":
            car.run_face_demo()
        else:
            car.run_teleop()
    finally:
        car.stop()


if __name__ == "__main__":
    main()
