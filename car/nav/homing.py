"""Indoor/outdoor 'Come to Me' homing engine fusing BLE RSSI gradient, YOLO person lock, GPS, and ToF safety."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from car.nav.gps_nav import GpsNavigator
from car.sensors.gps import GpsFix
from car.sensors.vl53l0x import ToFReading

try:
    import dbus
except ImportError:
    dbus = None  # type: ignore[assignment]


@dataclass(frozen=True)
class HomingCommand:
    throttle: float
    steer: float
    stage: str           # APPROACH | ARRIVED | WARMER | TURN_BACK | SCAN_PERSON | GPS_GO | SEARCH | EXPLORE
    rssi_dbm: Optional[float] = None
    delta_db: Optional[float] = None
    target_found: bool = False
    arrived: bool = False


class BleRssiTracker:
    """On-demand BlueZ D-Bus BLE RSSI scanner for locating a bound phone (e.g. Samsung S23 Ultra).

    Only scans when `set_active(True)` (during `come_to_me` mode) or during a temporary UI scan,
    keeping Bluetooth idle battery draw at zero while parked.
    """

    def __init__(self, config_path: str | Path, adapter_path: str = "/org/bluez/hci0") -> None:
        self.config_path = Path(config_path)
        self.adapter_path = adapter_path
        self._lock = threading.Lock()
        self._target_mac: Optional[str] = None
        self._target_name: str = ""
        self._devices: dict[str, dict[str, Any]] = {}
        self._rssi_ema: Optional[float] = None
        self._rssi_last_t: float = 0.0
        self._active = False
        self._scan_until = 0.0
        self._discovering = False
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._load_config()

    def _load_config(self) -> None:
        if not self.config_path.exists():
            return
        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))
            mac = str(data.get("mac") or "").strip().upper()
            name = str(data.get("name") or "").strip()
            self._target_mac = mac or None
            self._target_name = name
        except Exception:
            pass

    def bind_target(self, mac: Optional[str] = None, name: Optional[str] = None) -> dict[str, Any]:
        clean_mac = (mac or "").strip().upper() or None
        clean_name = (name or "").strip()
        with self._lock:
            self._target_mac = clean_mac
            self._target_name = clean_name
            self._rssi_ema = None
            self._rssi_last_t = 0.0
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(
                json.dumps({"mac": clean_mac or "", "name": clean_name}, indent=2),
                encoding="utf-8",
            )
        except OSError:
            pass
        return self.target_info()

    def target_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "mac": self._target_mac,
                "name": self._target_name,
                "rssi_dbm": round(self._rssi_ema, 1) if self._rssi_ema is not None else None,
                "fresh": self._rssi_ema is not None and (time.monotonic() - self._rssi_last_t) < 6.0,
                "scanning": self._discovering,
            }

    def set_active(self, active: bool) -> None:
        with self._lock:
            self._active = bool(active)
            if active:
                self._ensure_thread()
                self._rssi_ema = None
                self._rssi_last_t = 0.0

    def trigger_scan(self, duration_s: float = 10.0) -> None:
        with self._lock:
            self._scan_until = max(self._scan_until, time.monotonic() + max(2.0, duration_s))
            self._ensure_thread()

    def _ensure_thread(self) -> None:
        if dbus is None or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="ble-rssi", daemon=True)
        self._thread.start()

    def _want_scan(self) -> bool:
        with self._lock:
            return self._active or (time.monotonic() < self._scan_until)

    def _matches_target(self, mac: str, name: str) -> bool:
        if self._target_mac and mac == self._target_mac:
            return True
        if self._target_name and name and self._target_name.lower() in name.lower():
            return True
        return False

    def ingest_sample(self, mac: str, name: str, rssi: int, now: Optional[float] = None) -> None:
        """Record a BLE advertisement/RSSI reading (also callable directly in unit tests)."""
        ts = time.monotonic() if now is None else now
        m = mac.strip().upper()
        n = name.strip()
        with self._lock:
            prev = self._devices.get(m)
            best_name = n or (prev["name"] if prev else "")
            self._devices[m] = {"mac": m, "name": best_name, "rssi": int(rssi), "last_seen": ts}
            if self._matches_target(m, best_name):
                val = float(rssi)
                if self._rssi_ema is None or (ts - self._rssi_last_t) > 8.0:
                    self._rssi_ema = val
                else:
                    self._rssi_ema = self._rssi_ema * 0.65 + val * 0.35
                self._rssi_last_t = ts

    def latest_rssi(self, max_age_s: float = 6.0) -> Optional[float]:
        with self._lock:
            if self._rssi_ema is None or (time.monotonic() - self._rssi_last_t) > max_age_s:
                return None
            return self._rssi_ema

    def list_devices(self, max_age_s: float = 20.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            items = [
                {
                    "mac": d["mac"],
                    "name": d["name"] or "(Unnamed device)",
                    "rssi": d["rssi"],
                    "bound": self._matches_target(d["mac"], d["name"]),
                }
                for d in self._devices.values()
                if (now - d["last_seen"]) <= max_age_s
            ]
        items.sort(key=lambda d: (not d["bound"], -d["rssi"]))
        return items

    def _loop(self) -> None:
        if dbus is None:
            return
        try:
            bus = dbus.SystemBus()
            adapter = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.bluez.Adapter1")
            om = dbus.Interface(bus.get_object("org.bluez", "/"), "org.freedesktop.DBus.ObjectManager")
        except Exception as exc:
            print(f"[WARN] BlueZ D-Bus unavailable: {exc}")
            self._running = False
            return

        while self._running:
            want = self._want_scan()
            if want and not self._discovering:
                try:
                    adapter.SetDiscoveryFilter({"Transport": "le", "DuplicateData": True})
                    adapter.StartDiscovery()
                    self._discovering = True
                except Exception as exc:
                    if "InProgress" in str(exc):
                        self._discovering = True
                    else:
                        time.sleep(1.5)
                        continue
            elif not want and self._discovering:
                try:
                    adapter.StopDiscovery()
                except Exception:
                    pass
                self._discovering = False

            if self._discovering:
                try:
                    objs = om.GetManagedObjects()
                    now = time.monotonic()
                    for _path, ifaces in objs.items():
                        dev = ifaces.get("org.bluez.Device1")
                        if not dev or "RSSI" not in dev:
                            continue
                        mac = str(dev.get("Address") or "")
                        name = str(dev.get("Name") or dev.get("Alias") or "")
                        rssi = int(dev["RSSI"])
                        if mac:
                            self.ingest_sample(mac, name, rssi, now=now)
                except Exception:
                    pass
                time.sleep(0.4)
            else:
                time.sleep(0.5)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            self._active = False
            self._scan_until = 0.0
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None


class ComeToMeNavigator:
    """State machine that brings Bee from one room to the user safely.

    Priority order:
      1. Visual person lock (YOLO11n): approach & stop cleanly right in front of the user.
      2. BLE RSSI gradient homing (warmer/colder): steer through open paths/doorways toward
         stronger phone signal, turning around if signal drops, and scanning in-place when close.
      3. Outdoor GPS assist (when both car and phone have valid GPS fixes > 3 m apart).
      4. Safe doorway exploration + periodic person scan when no beacon signal is visible yet.
    """

    def __init__(
        self,
        *,
        target_label: str = "person",
        close_rssi_dbm: float = -54.0,
        warmer_delta_db: float = 2.0,
        colder_delta_db: float = -3.0,
        baseline_window_s: float = 3.5,
        colder_hold_s: float = 2.5,
        turn_back_s: float = 1.4,
        arrive_area_ratio: float = 0.34,
        arrive_front_mm: int = 480,
    ) -> None:
        self.target_label = target_label
        self.close_rssi_dbm = close_rssi_dbm
        self.warmer_delta_db = warmer_delta_db
        self.colder_delta_db = colder_delta_db
        self.baseline_window_s = baseline_window_s
        self.colder_hold_s = colder_hold_s
        self.turn_back_s = turn_back_s
        self.arrive_area_ratio = arrive_area_ratio
        self.arrive_front_mm = arrive_front_mm
        self.reset()

    def reset(self) -> None:
        self._baseline_rssi: Optional[float] = None
        self._baseline_t: float = 0.0
        self._colder_since: Optional[float] = None
        self._turn_until: float = 0.0
        self._turn_dir: float = 0.85
        self._scan_phase_t: float = 0.0
        self._last_steer: float = 0.0

    def _next_turn_dir(self, tof: ToFReading, vis_steer: float) -> float:
        fl, fr = tof.front_left_mm, tof.front_right_mm
        if fl is not None and fr is not None and abs(fl - fr) > 40:
            return 0.85 if fl < fr else -0.85
        if abs(vis_steer) >= 0.25:
            return 0.85 if vis_steer > 0 else -0.85
        self._turn_dir = -self._turn_dir
        return self._turn_dir

    def step(
        self,
        *,
        now: float,
        dets: list,
        tof: ToFReading,
        vis_steer: float = 0.0,
        vis_clear: float = 1.0,
        drive_speed: float = 0.55,
        rssi_dbm: Optional[float] = None,
        gps_nav: Optional[GpsNavigator] = None,
        gps_fix: Optional[GpsFix] = None,
        target_lat: Optional[float] = None,
        target_lon: Optional[float] = None,
        compass_deg: Optional[float] = None,
    ) -> HomingCommand:
        tof_steer = tof.steer_hint(400)
        safe_steer = tof_steer if tof_steer is not None else vis_steer
        delta: Optional[float] = None

        # 1. Visual lock on person: highest precision approach & safe stop
        matches = [
            d for d in dets
            if getattr(d, "label", "") == self.target_label and float(getattr(d, "confidence", 0.0)) >= 0.36
        ]
        if matches:
            best = max(matches, key=lambda d: float(getattr(d, "area_ratio", 0.0)))
            cx = float(best.center_x_norm)
            area = float(best.area_ratio)
            min_f = tof.min_front_mm
            if area >= self.arrive_area_ratio or (abs(cx) < 0.35 and min_f is not None and min_f <= self.arrive_front_mm):
                return HomingCommand(0.0, 0.0, "ARRIVED", rssi_dbm=rssi_dbm, target_found=True, arrived=True)
            steer = max(-1.0, min(1.0, cx * 1.15))
            if tof_steer is not None:
                steer = max(-1.0, min(1.0, 0.45 * steer + 0.55 * tof_steer))
            base = 0.34 if area >= 0.16 else min(0.65, max(0.38, drive_speed * 0.92))
            self._last_steer = steer
            return HomingCommand(base, steer, "APPROACH", rssi_dbm=rssi_dbm, target_found=True)

        # 2. Ongoing turnaround arc after getting colder
        if now < self._turn_until:
            steer = tof_steer if tof_steer is not None else self._turn_dir
            return HomingCommand(min(0.42, drive_speed * 0.72), steer, "TURN_BACK", rssi_dbm=rssi_dbm)

        # 3. BLE signal gradient homing (indoors across rooms)
        if rssi_dbm is not None:
            if rssi_dbm >= self.close_rssi_dbm:
                # Same room as user — sweep slowly to spot person visually with YOLO
                if self._scan_phase_t <= 0.0:
                    self._scan_phase_t = now
                phase = int((now - self._scan_phase_t) / 1.8) % 2
                scan_steer = (0.78 if phase == 0 else -0.78) if tof_steer is None else tof_steer
                return HomingCommand(0.28, scan_steer, "SCAN_PERSON", rssi_dbm=rssi_dbm)

            if self._baseline_rssi is None:
                self._baseline_rssi = rssi_dbm
                self._baseline_t = now
                self._colder_since = None
            else:
                delta = rssi_dbm - self._baseline_rssi
                if delta >= self.warmer_delta_db:
                    self._colder_since = None
                    if (now - self._baseline_t) >= self.baseline_window_s:
                        self._baseline_rssi = rssi_dbm
                        self._baseline_t = now
                    thr = min(0.62, max(0.36, drive_speed * (0.65 + 0.35 * vis_clear)))
                    self._last_steer = safe_steer
                    return HomingCommand(thr, safe_steer, "WARMER", rssi_dbm=rssi_dbm, delta_db=round(delta, 1))
                if delta <= self.colder_delta_db:
                    if self._colder_since is None:
                        self._colder_since = now
                    elif (now - self._colder_since) >= self.colder_hold_s:
                        self._colder_since = None
                        self._baseline_rssi = rssi_dbm
                        self._baseline_t = now
                        self._turn_dir = self._next_turn_dir(tof, vis_steer)
                        self._turn_until = now + self.turn_back_s
                        return HomingCommand(
                            min(0.42, drive_speed * 0.72),
                            self._turn_dir,
                            "TURN_BACK",
                            rssi_dbm=rssi_dbm,
                            delta_db=round(delta, 1),
                        )
                else:
                    self._colder_since = None
                    if (now - self._baseline_t) >= self.baseline_window_s:
                        self._baseline_rssi = rssi_dbm
                        self._baseline_t = now
            thr = min(0.58, max(0.34, drive_speed * (0.55 + 0.45 * vis_clear)))
            return HomingCommand(thr, safe_steer, "SEARCH", rssi_dbm=rssi_dbm, delta_db=(round(delta, 1) if delta is not None else None))

        # 4. Outdoor GPS assist if both car and phone have valid GPS fixes
        if gps_nav is not None and gps_fix is not None and gps_fix.has_fix and target_lat is not None and target_lon is not None:
            gcmd = gps_nav.step(gps_fix, target_lat, target_lon, compass_deg, tof_steer)
            if gcmd.distance_m is not None and gcmd.distance_m <= 2.8:
                return HomingCommand(0.0, 0.0, "ARRIVED", target_found=False, arrived=True)
            if gcmd.throttle > 0.0:
                return HomingCommand(gcmd.throttle, gcmd.steer, "GPS_GO")

        # 5. No-signal fallback: cruise open paths/doorways and periodically scan until YOLO spots the user
        if self._scan_phase_t <= 0.0:
            self._scan_phase_t = now
        cycle = (now - self._scan_phase_t) % 9.0
        if cycle >= 7.0:
            return HomingCommand(0.28, (0.78 if tof_steer is None else tof_steer), "SCAN_PERSON")
        thr = min(0.55, max(0.32, drive_speed * (0.55 + 0.45 * vis_clear)))
        return HomingCommand(thr, safe_steer, "EXPLORE")
