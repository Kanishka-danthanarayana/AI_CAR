"""NMEA 0183 serial GPS receiver and optional I2C QMC5883L magnetometer."""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import serial
from smbus2 import SMBus


@dataclass(frozen=True)
class GpsFix:
    has_fix: bool
    lat: Optional[float]
    lon: Optional[float]
    speed_mps: float
    course_deg: Optional[float]
    satellites: int
    timestamp: float


def _nmea_checksum_ok(line: str) -> bool:
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, csum_str = line[1:].partition("*")
    try:
        expected = int(csum_str[:2], 16)
    except ValueError:
        return False
    calc = 0
    for ch in body:
        calc ^= ord(ch)
    return calc == expected


def _parse_lat_lon(val: str, hemi: str) -> Optional[float]:
    if not val or "." not in val or hemi not in ("N", "S", "E", "W"):
        return None
    dot = val.index(".")
    deg_len = dot - 2
    if deg_len <= 0:
        return None
    deg = float(val[:deg_len])
    minutes = float(val[deg_len:])
    dec = deg + minutes / 60.0
    if hemi in ("S", "W"):
        dec = -dec
    return dec


def detect_gps_port(preferred: Optional[str] = None) -> Optional[str]:
    if preferred and Path(preferred).exists():
        return preferred
    candidates = (
        sorted(str(p) for p in Path("/dev").glob("ttyACM*"))
        + sorted(str(p) for p in Path("/dev").glob("ttyUSB*"))
        + [p for p in ("/dev/ttyAS7", "/dev/ttyS7") if Path(p).exists()]
    )
    return candidates[0] if candidates else None


class NmeaGpsReader:
    """Reads NMEA RMC/GGA sentences in a background thread from UART or USB GPS."""

    def __init__(self, port: Optional[str] = None, baudrate: int = 9600) -> None:
        self.port = detect_gps_port(port)
        self.baudrate = baudrate
        self._lock = threading.Lock()
        self._fix = GpsFix(False, None, None, 0.0, None, 0, 0.0)
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._ser: Optional[serial.Serial] = None

    @property
    def available(self) -> bool:
        return self.port is not None

    def start(self) -> bool:
        if self.port is None or self._running:
            return False
        try:
            self._ser = serial.Serial(self.port, self.baudrate, timeout=1.0)
        except Exception:
            self._ser = None
            return False
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return True

    def _loop(self) -> None:
        assert self._ser is not None
        while self._running:
            try:
                raw = self._ser.readline().decode("ascii", errors="ignore").strip()
                if not raw or not _nmea_checksum_ok(raw):
                    continue
                self._handle_sentence(raw.split("*")[0])
            except Exception:
                time.sleep(0.2)

    def _handle_sentence(self, body: str) -> None:
        parts = body.split(",")
        tag = parts[0].lstrip("$")
        kind = tag[2:] if len(tag) >= 5 else ""
        now = time.monotonic()

        with self._lock:
            cur = self._fix
            if kind == "RMC" and len(parts) >= 9:
                active = parts[2] == "A"
                lat = _parse_lat_lon(parts[3], parts[4])
                lon = _parse_lat_lon(parts[5], parts[6])
                speed = float(parts[7]) * 0.514444 if parts[7] else cur.speed_mps
                course = float(parts[8]) if parts[8] else cur.course_deg
                self._fix = GpsFix(
                    has_fix=active and lat is not None and lon is not None,
                    lat=lat if lat is not None else cur.lat,
                    lon=lon if lon is not None else cur.lon,
                    speed_mps=speed,
                    course_deg=course,
                    satellites=cur.satellites,
                    timestamp=now,
                )
            elif kind == "GGA" and len(parts) >= 8:
                quality = int(parts[6]) if parts[6].isdigit() else 0
                sats = int(parts[7]) if parts[7].isdigit() else cur.satellites
                lat = _parse_lat_lon(parts[2], parts[3])
                lon = _parse_lat_lon(parts[4], parts[5])
                self._fix = GpsFix(
                    has_fix=quality > 0 and lat is not None and lon is not None,
                    lat=lat if lat is not None else cur.lat,
                    lon=lon if lon is not None else cur.lon,
                    speed_mps=cur.speed_mps,
                    course_deg=cur.course_deg,
                    satellites=sats,
                    timestamp=now,
                )

    def read(self) -> GpsFix:
        with self._lock:
            return self._fix

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._ser is not None:
            self._ser.close()
            self._ser = None


class QMC5883LCompass:
    """Optional I2C QMC5883L compass on 0x0D sharing I2C0 with VL53L0X sensors."""

    ADDR = 0x0D

    def __init__(self, i2c_bus: int, declination_deg: float = 0.0) -> None:
        self.declination_deg = declination_deg
        self._bus: Optional[SMBus] = None
        try:
            bus = SMBus(i2c_bus)
            # Set continuous mode, 50Hz, 2G, OSR=512
            bus.write_byte_data(self.ADDR, 0x0B, 0x01)
            bus.write_byte_data(self.ADDR, 0x09, 0x05)
            self._bus = bus
        except OSError:
            self._bus = None

    @property
    def available(self) -> bool:
        return self._bus is not None

    def read_heading_deg(self) -> Optional[float]:
        if self._bus is None:
            return None
        try:
            data = self._bus.read_i2c_block_data(self.ADDR, 0x00, 6)
            x = int.from_bytes(bytes(data[0:2]), "little", signed=True)
            y = int.from_bytes(bytes(data[2:4]), "little", signed=True)
            heading = (math.degrees(math.atan2(y, x)) + self.declination_deg) % 360.0
            return heading
        except OSError:
            return None

    def close(self) -> None:
        if self._bus is not None:
            self._bus.close()
            self._bus = None
