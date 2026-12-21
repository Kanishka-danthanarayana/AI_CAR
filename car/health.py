"""Orange Pi Zero 3W system health telemetry (CPU, NPU, RAM, Disk, Wi-Fi, Uptime)."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional


_IW_BIN = (
    shutil.which("iw")
    or ("/usr/sbin/iw" if Path("/usr/sbin/iw").exists() else None)
    or ("/sbin/iw" if Path("/sbin/iw").exists() else None)
)


class HealthMonitor:
    """Collects lightweight OS and thermal telemetry from Linux sysfs/procfs."""

    def __init__(self) -> None:
        self._prev_total = 0
        self._prev_idle = 0
        self._lock = threading.Lock()
        self._latest: dict[str, Any] = {}
        self._wifi_cache_t: float = 0.0
        self._wifi_cache: dict[str, Any] = {"iface": "wlan0", "state": "unknown", "rssi_dbm": None, "ssid": None}
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self, interval_s: float = 2.5) -> None:
        """Refresh `latest()` in a background thread so callers never block on sysfs/subprocess."""
        if self._running:
            return
        self._running = True
        self._refresh()

        def _loop() -> None:
            while self._running:
                time.sleep(interval_s)
                self._refresh()

        self._thread = threading.Thread(target=_loop, name="health-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _refresh(self) -> None:
        snap = self.snapshot()
        with self._lock:
            self._latest = snap

    def latest(self) -> dict[str, Any]:
        with self._lock:
            if not self._latest and not self._running:
                self._latest = self.snapshot()
            return self._latest

    def read_cpu_percent(self) -> float:
        try:
            line = Path("/proc/stat").read_text().splitlines()[0]
            parts = [int(x) for x in line.split()[1:8]]
            idle = parts[3] + parts[4]
            total = sum(parts)
            d_total = total - self._prev_total
            d_idle = idle - self._prev_idle
            self._prev_total = total
            self._prev_idle = idle
            if d_total <= 0:
                return 0.0
            return round(100.0 * (d_total - d_idle) / d_total, 1)
        except Exception:
            return 0.0

    @staticmethod
    def read_thermals_c() -> dict[str, float]:
        temps: dict[str, float] = {}
        for zone in sorted(Path("/sys/class/thermal").glob("thermal_zone*")):
            try:
                ztype = (zone / "type").read_text().strip()
                raw = int((zone / "temp").read_text().strip())
                temps[ztype] = round(raw / 1000.0, 1)
            except Exception:
                continue
        return temps

    @staticmethod
    def read_memory() -> tuple[int, int, float]:
        try:
            info: dict[str, int] = {}
            for line in Path("/proc/meminfo").read_text().splitlines():
                key, val = line.split(":", 1)
                info[key] = int(val.strip().split()[0])
            total_mb = info.get("MemTotal", 0) // 1024
            avail_mb = info.get("MemAvailable", 0) // 1024
            used_mb = max(0, total_mb - avail_mb)
            pct = round(100.0 * used_mb / total_mb, 1) if total_mb else 0.0
            return used_mb, total_mb, pct
        except Exception:
            return 0, 0, 0.0

    @staticmethod
    def read_disk_gb() -> tuple[float, float]:
        try:
            st = os.statvfs("/")
            total = (st.f_blocks * st.f_frsize) / (1024**3)
            free = (st.f_bavail * st.f_frsize) / (1024**3)
            return round(total - free, 1), round(total, 1)
        except Exception:
            return 0.0, 0.0

    @staticmethod
    def read_uptime_s() -> int:
        try:
            return int(float(Path("/proc/uptime").read_text().split()[0]))
        except Exception:
            return 0

    @staticmethod
    def read_wifi(iface: str = "wlan0") -> dict[str, Any]:
        state_path = Path(f"/sys/class/net/{iface}/operstate")
        oper = state_path.read_text().strip() if state_path.exists() else "unknown"
        rssi: Optional[int] = None
        ssid: Optional[str] = None
        if _IW_BIN:
            try:
                out = subprocess.check_output([_IW_BIN, "dev", iface, "link"], text=True, timeout=0.5)
                m_sig = re.search(r"signal:\s*(-?\d+)\s*dBm", out)
                m_ssid = re.search(r"SSID:\s*(.+)", out)
                if m_sig:
                    rssi = int(m_sig.group(1))
                if m_ssid:
                    ssid = m_ssid.group(1).strip()
            except Exception:
                pass
        return {"iface": iface, "state": oper, "rssi_dbm": rssi, "ssid": ssid}

    def snapshot(self) -> dict[str, Any]:
        temps = self.read_thermals_c()
        mem_used, mem_total, mem_pct = self.read_memory()
        disk_used, disk_total = self.read_disk_gb()
        cpu_temp = temps.get("cpub_thermal_zone") or temps.get("cpul_thermal_zone") or (
            next(iter(temps.values()), None)
        )
        cpu_zones = [temps[z] for z in ("cpul_thermal_zone", "cpub_thermal_zone") if z in temps]
        now = time.monotonic()
        if now - self._wifi_cache_t >= 6.0 or self._wifi_cache_t == 0.0:
            self._wifi_cache = self.read_wifi()
            self._wifi_cache_t = now
        return {
            "cpu_percent": self.read_cpu_percent(),
            "cpu_temp_c": cpu_temp,
            "cpu_max_temp_c": max(cpu_zones) if cpu_zones else cpu_temp,
            "npu_temp_c": temps.get("npu_thermal_zone"),
            "mem_used_mb": mem_used,
            "mem_total_mb": mem_total,
            "mem_percent": mem_pct,
            "disk_used_gb": disk_used,
            "disk_total_gb": disk_total,
            "uptime_s": self.read_uptime_s(),
            "wifi": self._wifi_cache,
        }
