"""Indoor/outdoor 'Come to Me' homing engine fusing BLE RSSI gradient, YOLO person lock, GPS, and ToF safety."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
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


_MFR_NAMES = {
    117: "Samsung",
    76: "Apple",
    6: "Microsoft",
    224: "Google",
    89: "Nordic",
    73: "Broadcom",
}
_HEX_MAC_ALIAS_RE = re.compile(r"^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$")
_HCITOOL_RSSI_RE = re.compile(r"RSSI\s+return\s+value:\s*(-?\d+)")
_IW_STATION_RE = re.compile(r"^Station\s+([0-9A-Fa-f:]{17})\b")
_IW_INACTIVE_RE = re.compile(r"inactive\s+time:\s*(\d+)\s*ms")
_IW_SIGNAL_RE = re.compile(r"^\s*signal:\s*(-?\d+)")
_IW_SIGNAL_AVG_RE = re.compile(r"^\s*signal\s+avg:\s*(-?\d+)")


def parse_iw_station_dump(output: str) -> list[dict[str, Any]]:
    """Parse `iw dev <ap_if> station dump` into `[{mac, rssi, inactive_ms}]`."""
    stations: list[dict[str, Any]] = []
    cur: Optional[dict[str, Any]] = None
    sig_avg: Optional[int] = None

    def _flush() -> None:
        nonlocal cur, sig_avg
        if cur is not None:
            if cur["rssi"] is None and sig_avg is not None:
                cur["rssi"] = sig_avg
            stations.append(cur)
        cur = None
        sig_avg = None

    for line in (output or "").splitlines():
        m_st = _IW_STATION_RE.match(line.strip())
        if m_st:
            _flush()
            cur = {"mac": m_st.group(1).upper(), "rssi": None, "inactive_ms": None}
            continue
        if cur is None:
            continue
        m_in = _IW_INACTIVE_RE.search(line)
        if m_in:
            cur["inactive_ms"] = int(m_in.group(1))
            continue
        m_sig = _IW_SIGNAL_RE.match(line)
        if m_sig:
            cur["rssi"] = int(m_sig.group(1))
            continue
        m_avg = _IW_SIGNAL_AVG_RE.match(line)
        if m_avg:
            sig_avg = int(m_avg.group(1))
    _flush()
    return stations


def mac_for_ip_arp(ip: str, arp_path: str | Path = "/proc/net/arp") -> Optional[str]:
    """Look up an IPv4 address in `/proc/net/arp` and return its uppercase MAC, if valid."""
    target = (ip or "").strip()
    if not target or target.startswith("127."):
        return None
    path = Path(arp_path)
    if not path.exists():
        return None
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for line in lines[1:]:
        parts = line.split()
        if len(parts) >= 4 and parts[0] == target:
            mac = parts[3].strip().upper()
            if mac and mac != "00:00:00:00:00:00" and len(mac) == 17:
                return mac
    return None


def _parse_hcitool_rssi(output: str) -> Optional[int]:
    m = _HCITOOL_RSSI_RE.search(output or "")
    return int(m.group(1)) if m else None


def _friendly_bt_name(mac: str, name: str, mfr_ids: tuple[int, ...] = ()) -> tuple[str, str]:
    """Return `(display_name, vendor)` avoiding bare hex MAC strings when possible."""
    vendor = next((_MFR_NAMES[int(mid)] for mid in mfr_ids if int(mid) in _MFR_NAMES), "")
    clean = (name or "").strip()
    if clean and not _HEX_MAC_ALIAS_RE.match(clean):
        return clean, vendor
    short = mac[-5:] if len(mac) >= 5 else mac
    if vendor:
        return f"{vendor} BLE ({short})", vendor
    return f"Unknown ({short})", ""


@dataclass(frozen=True)
class HomingCommand:
    throttle: float
    steer: float
    stage: str           # APPROACH | ARRIVED | WARMER | TURN_BACK | SCAN_PERSON | GPS_GO | SEARCH | EXPLORE
    rssi_dbm: Optional[float] = None
    delta_db: Optional[float] = None
    target_found: bool = False
    arrived: bool = False


class WifiApRssiTracker:
    """Direct Wi-Fi hotspot (`ap0`) RSSI tracker for zero-Bluetooth 'Come to Me' homing.

    Polls `iw dev <iface> station dump` in a lightweight daemon thread:
    - Fast (0.35 s) when `set_active(True)` during `come_to_me` mode
    - Slow (2.0 s) when parked/idle so UI can display live direct signal strength.
    """

    def __init__(self, iface: str = "ap0", iw_bin: Optional[str] = None) -> None:
        self.iface = iface
        self._iw_bin = (
            iw_bin
            or ("/usr/sbin/iw" if Path("/usr/sbin/iw").exists() else None)
            or ("/sbin/iw" if Path("/sbin/iw").exists() else None)
            or shutil.which("iw")
        )
        self._lock = threading.Lock()
        self._target_mac: Optional[str] = None
        self._target_ip: Optional[str] = None
        self._stations: list[dict[str, Any]] = []
        self._rssi_ema: Optional[float] = None
        self._rssi_last_t: float = 0.0
        self._active = False
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="wifi-ap-rssi", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None

    def set_active(self, active: bool) -> None:
        with self._lock:
            was_active = self._active
            self._active = bool(active)
            if active and not was_active:
                # Reset stale EMA baseline so homing starts cleanly from fresh direct readings.
                if (time.monotonic() - self._rssi_last_t) > 4.0:
                    self._rssi_ema = None
                    self._rssi_last_t = 0.0

    def bind_target(self, mac: Optional[str] = None, ip: Optional[str] = None) -> dict[str, Any]:
        clean_mac = (mac or "").strip().upper() or None
        clean_ip = (ip or "").strip() or None
        with self._lock:
            if clean_mac is not None:
                self._target_mac = clean_mac
            if clean_ip is not None:
                self._target_ip = clean_ip
        return self.target_info()

    def bind_from_ip(self, ip: Optional[str], arp_path: str | Path = "/proc/net/arp") -> Optional[str]:
        clean_ip = (ip or "").strip()
        if not clean_ip or clean_ip.startswith("127."):
            return None
        mac = mac_for_ip_arp(clean_ip, arp_path=arp_path)
        with self._lock:
            self._target_ip = clean_ip
            if mac is not None:
                self._target_mac = mac
        return mac

    def ingest_stations(self, stations: list[dict[str, Any]], *, now: Optional[float] = None) -> Optional[float]:
        ts = time.monotonic() if now is None else now
        clean = [s for s in (stations or []) if s.get("mac")]
        with self._lock:
            self._stations = clean
            chosen: Optional[dict[str, Any]] = None
            if self._target_mac:
                for st in clean:
                    if st["mac"] == self._target_mac and st.get("rssi") is not None:
                        chosen = st
                        break
            if chosen is None:
                with_rssi = [st for st in clean if st.get("rssi") is not None]
                if with_rssi:
                    active_ones = [
                        st for st in with_rssi
                        if st.get("inactive_ms") is not None and int(st["inactive_ms"]) < 10000
                    ]
                    pool = active_ones if active_ones else with_rssi
                    chosen = max(pool, key=lambda st: int(st["rssi"]))
            if chosen is not None and chosen.get("rssi") is not None:
                val = float(chosen["rssi"])
                if self._rssi_ema is None or (ts - self._rssi_last_t) > 8.0:
                    self._rssi_ema = val
                else:
                    self._rssi_ema = self._rssi_ema * 0.60 + val * 0.40
                self._rssi_last_t = ts
                if not self._target_mac:
                    self._target_mac = str(chosen["mac"]).upper()
            return self._rssi_ema

    def latest_rssi(self, max_age_s: float = 6.0) -> Optional[float]:
        with self._lock:
            if self._rssi_ema is None or (time.monotonic() - self._rssi_last_t) > max_age_s:
                return None
            return self._rssi_ema

    def connected_clients(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(st) for st in self._stations]

    def target_info(self) -> dict[str, Any]:
        with self._lock:
            fresh = self._rssi_ema is not None and (time.monotonic() - self._rssi_last_t) < 6.0
            return {
                "iface": self.iface,
                "mac": self._target_mac,
                "ip": self._target_ip,
                "rssi_dbm": round(self._rssi_ema, 1) if self._rssi_ema is not None else None,
                "fresh": fresh,
                "clients": len(self._stations),
                "active": self._active,
                "source": "car_wifi",
            }

    def _poll_once(self) -> None:
        if not self._iw_bin or not Path(f"/sys/class/net/{self.iface}").exists():
            with self._lock:
                self._stations = []
            return
        try:
            res = subprocess.run(
                [self._iw_bin, "dev", self.iface, "station", "dump"],
                capture_output=True, text=True, timeout=1.5,
            )
            if res.returncode == 0:
                self.ingest_stations(parse_iw_station_dump(res.stdout))
        except Exception:
            pass

    def _loop(self) -> None:
        while self._running:
            self._poll_once()
            with self._lock:
                delay = 0.35 if self._active else 2.0
            deadline = time.monotonic() + delay
            while self._running and time.monotonic() < deadline:
                time.sleep(0.05)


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
        self._pair_until = 0.0
        self._pair_proc: Optional[subprocess.Popen[str]] = None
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

    def enable_pairing(self, duration_s: float = 180.0) -> dict[str, Any]:
        """Make orangepizero3w discoverable/pairable and auto-accept pairing for `duration_s`."""
        secs = max(30, min(300, int(duration_s)))
        ok = False
        err = ""
        if dbus is not None:
            try:
                bus = dbus.SystemBus()
                props = dbus.Interface(bus.get_object("org.bluez", self.adapter_path), "org.freedesktop.DBus.Properties")
                props.Set("org.bluez.Adapter1", "Powered", dbus.Boolean(True))
                props.Set("org.bluez.Adapter1", "Pairable", dbus.Boolean(True))
                props.Set("org.bluez.Adapter1", "DiscoverableTimeout", dbus.UInt32(secs))
                props.Set("org.bluez.Adapter1", "Discoverable", dbus.Boolean(True))
                ok = True
            except Exception as exc:
                err = str(exc)
        if not ok and shutil.which("bluetoothctl"):
            try:
                res = subprocess.run(
                    ["bluetoothctl"],
                    input=f"power on\npairable on\ndiscoverable-timeout {secs}\ndiscoverable on\nquit\n",
                    text=True, capture_output=True, timeout=6.0,
                )
                ok = res.returncode == 0
                if not ok:
                    err = (res.stderr or res.stdout).strip()
            except Exception as exc:
                err = str(exc)
        if shutil.which("bluetoothctl"):
            with self._lock:
                self._pair_until = time.monotonic() + secs
                old = self._pair_proc
                if old is not None and old.poll() is None:
                    try:
                        old.terminate()
                    except OSError:
                        pass
                try:
                    # Keep a headless NoInputNoOutput agent alive during the pairing window
                    self._pair_proc = subprocess.Popen(
                        ["bluetoothctl"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        text=True,
                    )
                    assert self._pair_proc.stdin is not None
                    self._pair_proc.stdin.write("agent NoInputNoOutput\ndefault-agent\n")
                    self._pair_proc.stdin.flush()
                except Exception:
                    self._pair_proc = None
        return {"ok": ok, "duration_s": secs, "error": err or None}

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

    def ingest_sample(
        self,
        mac: str,
        name: str,
        rssi: Optional[int],
        *,
        now: Optional[float] = None,
        paired: bool = False,
        connected: bool = False,
        mfr_ids: tuple[int, ...] = (),
    ) -> None:
        """Record a Bluetooth device reading (also callable directly in unit tests)."""
        ts = time.monotonic() if now is None else now
        m = mac.strip().upper()
        if not m or m == "00:00:00:00:00:00":
            return
        display, vendor = _friendly_bt_name(m, name, mfr_ids)
        raw_named = bool(name.strip()) and not _HEX_MAC_ALIAS_RE.match(name.strip())
        with self._lock:
            prev = self._devices.get(m)
            if prev:
                if not raw_named and prev.get("named"):
                    display = prev["name"]
                    raw_named = True
                if not vendor and prev.get("vendor"):
                    vendor = prev["vendor"]
                eff_rssi = int(rssi) if rssi is not None else prev.get("rssi")
            else:
                eff_rssi = int(rssi) if rssi is not None else None
            self._devices[m] = {
                "mac": m,
                "name": display,
                "named": raw_named,
                "vendor": vendor,
                "rssi": eff_rssi,
                "paired": bool(paired or (prev and prev.get("paired"))),
                "connected": bool(connected),
                "last_seen": ts,
            }
            if rssi is not None and self._matches_target(m, display):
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

    def list_devices(self, max_age_s: float = 30.0) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            items = [
                {
                    "mac": d["mac"],
                    "name": d["name"],
                    "vendor": d.get("vendor", ""),
                    "rssi": d["rssi"],
                    "paired": bool(d.get("paired")),
                    "connected": bool(d.get("connected")),
                    "named": bool(d.get("named")),
                    "bound": self._matches_target(d["mac"], d["name"]),
                }
                for d in self._devices.values()
                if d.get("paired") or d.get("connected") or (now - d["last_seen"]) <= max_age_s
            ]
        items.sort(
            key=lambda d: (
                not d["bound"],
                not d["paired"],
                not d["named"],
                -(d["rssi"] if d["rssi"] is not None else -999),
            )
        )
        return items

    def _poll_classic_rssi(self, mac: str) -> Optional[int]:
        if not shutil.which("hcitool"):
            return None
        try:
            res = subprocess.run(["hcitool", "rssi", mac], capture_output=True, text=True, timeout=1.5)
            return _parse_hcitool_rssi(res.stdout) if res.returncode == 0 else None
        except Exception:
            return None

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
            with self._lock:
                if self._pair_proc is not None and time.monotonic() > self._pair_until:
                    try:
                        self._pair_proc.terminate()
                    except OSError:
                        pass
                    self._pair_proc = None

            want = self._want_scan()
            if want and not self._discovering:
                try:
                    # "auto" discovers Classic BT names (e.g. "Galaxy S23 Ultra") as well as LE beacons
                    adapter.SetDiscoveryFilter({"Transport": "auto", "DuplicateData": True})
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
                    for path, ifaces in objs.items():
                        dev = ifaces.get("org.bluez.Device1")
                        if not dev:
                            continue
                        mac = str(dev.get("Address") or "")
                        if not mac or mac == "00:00:00:00:00:00":
                            continue
                        name = str(dev.get("Name") or dev.get("Alias") or "")
                        paired = bool(dev.get("Paired", False))
                        connected = bool(dev.get("Connected", False))
                        has_rssi = "RSSI" in dev
                        if paired and not bool(dev.get("Trusted", False)):
                            try:
                                dprops = dbus.Interface(bus.get_object("org.bluez", path), "org.freedesktop.DBus.Properties")
                                dprops.Set("org.bluez.Device1", "Trusted", dbus.Boolean(True))
                            except Exception:
                                pass
                        if not has_rssi and not paired and not connected:
                            continue
                        mfr_raw = dev.get("ManufacturerData") or {}
                        mfr_ids = tuple(int(k) for k in mfr_raw.keys())
                        rssi: Optional[int] = int(dev["RSSI"]) if has_rssi else None
                        if rssi is None and connected:
                            rssi = self._poll_classic_rssi(mac)
                        self.ingest_sample(
                            mac, name, rssi, now=now, paired=paired, connected=connected, mfr_ids=mfr_ids
                        )
                except Exception:
                    pass
                time.sleep(0.45)
            else:
                time.sleep(0.5)

    def stop(self) -> None:
        self._running = False
        with self._lock:
            self._active = False
            self._scan_until = 0.0
            if self._pair_proc is not None:
                try:
                    self._pair_proc.terminate()
                except OSError:
                    pass
                self._pair_proc = None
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
