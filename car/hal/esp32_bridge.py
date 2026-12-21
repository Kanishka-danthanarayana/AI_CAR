"""High-speed UART/USB serial bridge to the ESP32-D real-time co-processor."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import serial

from car.sensors.vl53l0x import ToFReading


@dataclass(frozen=True)
class Esp32Telemetry:
    front_mm: Optional[int]
    cliff_mm: Optional[int]
    front_present: bool
    cliff_present: bool
    batt_v: Optional[float]
    batt_pct: Optional[int]
    safety_reason: str
    actual_throttle: float
    timestamp: float
    front_left_mm: Optional[int] = None
    front_right_mm: Optional[int] = None
    rear_left_mm: Optional[int] = None
    rear_right_mm: Optional[int] = None
    rear_present: bool = False
    rear_center_mm: Optional[int] = None
    rear_center_present: bool = False
    tilted_centers: bool = False


def detect_esp32_ports(preferred: Optional[str] = None) -> list[str]:
    """Return candidate serial device paths ordered by preference."""
    seen: list[str] = []
    if preferred and Path(preferred).exists():
        seen.append(preferred)
    for pat in ("/dev/ttyAS7", "/dev/ttyS7"):
        if Path(pat).exists() and pat not in seen:
            seen.append(pat)
    for glob_pat in ("ttyUSB*", "ttyACM*"):
        for p in sorted(Path("/dev").glob(glob_pat)):
            s = str(p)
            if s not in seen:
                seen.append(s)
    return seen


class Esp32Bridge:
    """Streams commands to ESP32-D at up to 50 Hz and ingests 40 Hz real-time telemetry."""

    def __init__(self, port: Optional[str] = None, baudrate: int = 921600) -> None:
        self.preferred_port = port
        self.baudrate = baudrate
        self.port: Optional[str] = None
        self._ser: Optional[serial.Serial] = None
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._latest = Esp32Telemetry(
            front_mm=None,
            cliff_mm=None,
            front_present=False,
            cliff_present=False,
            batt_v=None,
            batt_pct=None,
            safety_reason="DISCONNECTED",
            actual_throttle=0.0,
            timestamp=0.0,
        )
        self._last_send_t = 0.0
        self._last_payload = ""

    @property
    def connected(self) -> bool:
        return (
            self._ser is not None
            and self._latest.timestamp > 0.0
            and (time.monotonic() - self._latest.timestamp) < 1.5
        )

    def connect(self, probe_timeout_s: float = 0.9) -> bool:
        """Probe candidate UART/USB ports and attach if a live ESP32-D responds."""
        for candidate in detect_esp32_ports(self.preferred_port):
            try:
                ser = serial.Serial(candidate, self.baudrate, timeout=0.15)
            except Exception:
                continue
            deadline = time.monotonic() + probe_timeout_s
            matched = False
            while time.monotonic() < deadline:
                try:
                    raw = ser.readline().decode("ascii", errors="ignore").strip()
                except Exception:
                    break
                if raw.startswith("{") and self._parse_line(raw):
                    matched = True
                    break
            if matched:
                self._ser = ser
                self.port = candidate
                self._running = True
                self._thread = threading.Thread(target=self._reader_loop, name="esp32-rx", daemon=True)
                self._thread.start()
                return True
            try:
                ser.close()
            except Exception:
                pass
        return False

    @staticmethod
    def _opt_mm(val: object) -> Optional[int]:
        return int(val) if isinstance(val, (int, float)) and val >= 0 else None

    def _parse_line(self, line: str) -> bool:
        try:
            data = json.loads(line)
        except ValueError:
            return False
        if not isinstance(data, dict) or "st" not in data:
            return False
        fc_val = self._opt_mm(data.get("fc"))
        f_val = fc_val if fc_val is not None else self._opt_mm(data.get("f"))
        telem = Esp32Telemetry(
            front_mm=f_val,
            cliff_mm=self._opt_mm(data.get("c")),
            front_present=bool(data.get("fo", 0)),
            cliff_present=bool(data.get("co", 0)),
            batt_v=float(data["bv"]) if data.get("bv") is not None else None,
            batt_pct=int(data["bp"]) if data.get("bp") is not None else None,
            safety_reason=str(data.get("st", "OK")),
            actual_throttle=float(data.get("thr", 0.0)),
            timestamp=time.monotonic(),
            front_left_mm=self._opt_mm(data.get("fl")),
            front_right_mm=self._opt_mm(data.get("fr")),
            rear_left_mm=self._opt_mm(data.get("rl")),
            rear_right_mm=self._opt_mm(data.get("rr")),
            rear_present=bool(data.get("ro", 0)),
            rear_center_mm=self._opt_mm(data.get("rc")),
            rear_center_present=bool(data.get("rco", 0)),
            tilted_centers=bool(data.get("tc", "rc" in data)),
        )
        with self._lock:
            self._latest = telem
        return True

    def _reader_loop(self) -> None:
        while self._running and self._ser is not None:
            try:
                raw = self._ser.readline().decode("ascii", errors="ignore").strip()
                if raw.startswith("{"):
                    self._parse_line(raw)
            except Exception:
                time.sleep(0.05)

    def latest(self) -> Esp32Telemetry:
        with self._lock:
            return self._latest

    def read_tof(self) -> ToFReading:
        t = self.latest()
        return ToFReading(
            front_mm=t.front_mm,
            cliff_mm=t.cliff_mm,
            timestamp=t.timestamp,
            front_expected=t.front_present,
            cliff_expected=t.cliff_present,
            front_left_mm=t.front_left_mm,
            front_right_mm=t.front_right_mm,
            rear_left_mm=t.rear_left_mm,
            rear_right_mm=t.rear_right_mm,
            rear_expected=t.rear_present,
            rear_center_mm=t.rear_center_mm,
            rear_center_expected=t.rear_center_present,
            tilted_centers=t.tilted_centers,
        )

    def send_control(
        self,
        *,
        throttle: float,
        steer: float,
        door_open: bool,
        mood: str,
        gaze_x: float = 0.0,
        bypass_safety: bool = False,
        backlight: int = 200,
        eco: bool = False,
        estop: bool = False,
        headlight_pwm: int = 0,
        taillight_pwm: int = 0,
        underglow_pwm: int = 0,
        hazard: bool = False,
    ) -> None:
        if self._ser is None:
            return
        payload = json.dumps(
            {
                "t": round(float(throttle), 3),
                "s": round(float(steer), 3),
                "d": 1 if door_open else 0,
                "m": mood,
                "g": round(float(gaze_x), 2),
                "b": 1 if bypass_safety else 0,
                "l": int(max(0, min(255, backlight))),
                "p": "eco" if eco else "act",
                "hl": int(max(0, min(255, headlight_pwm))),
                "tl": int(max(0, min(255, taillight_pwm))),
                "ug": int(max(0, min(255, underglow_pwm))),
                "hz": 1 if hazard else 0,
                **({"estop": True} if estop else {}),
            },
            separators=(",", ":"),
        )
        now = time.monotonic()
        # Send immediately on state change, or at >=10 Hz as watchdog heartbeat
        if not estop and payload == self._last_payload and (now - self._last_send_t) < 0.10:
            return
        with self._write_lock:
            try:
                self._ser.write((payload + "\n").encode("ascii"))
                self._last_payload = payload
                self._last_send_t = now
            except Exception:
                pass

    def estop(self) -> None:
        self.send_control(
            throttle=0.0,
            steer=0.0,
            door_open=False,
            mood="alert",
            estop=True,
        )

    def close(self) -> None:
        self._running = False
        if self._ser is not None:
            try:
                self.send_control(
                    throttle=0.0,
                    steer=0.0,
                    door_open=False,
                    mood="sleeping",
                    backlight=40,
                    eco=True,
                )
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        if self._ser is not None:
            try:
                self._ser.close()
            except Exception:
                pass
            self._ser = None
