"""Multi-VL53L0X Time-of-Flight driver (TCA9548A 0x70 6-channel mux or Dual XSHUT 0x30/0x31)."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import adafruit_vl53l0x
from smbus2 import SMBus, i2c_msg

from car.hal.gpio import DigitalOut


def _min_mm(*values: Optional[int]) -> Optional[int]:
    valid = [v for v in values if v is not None]
    return min(valid) if valid else None


class SMBusI2CAdapter:
    """Implements CircuitPython busio.I2C methods directly on Linux smbus2."""

    def __init__(self, bus_number: int) -> None:
        self._bus = SMBus(bus_number)
        self._lock = threading.Lock()

    def try_lock(self) -> bool:
        return self._lock.acquire(blocking=True)

    def unlock(self) -> None:
        if self._lock.locked():
            self._lock.release()

    def probe(self, address: int) -> bool:
        try:
            self._bus.i2c_rdwr(i2c_msg.write(address, b""))
            return True
        except OSError:
            return False

    def write_byte(self, address: int, value: int) -> None:
        self._bus.i2c_rdwr(i2c_msg.write(address, bytes([value & 0xFF])))

    def writeto(self, address: int, buffer: bytes | bytearray, *, start: int = 0, end: Optional[int] = None) -> None:
        payload = bytes(memoryview(buffer)[start:end])
        msg = i2c_msg.write(address, payload)
        self._bus.i2c_rdwr(msg)

    def readfrom_into(self, address: int, buffer: bytearray, *, start: int = 0, end: Optional[int] = None) -> None:
        view = memoryview(buffer)[start:end]
        msg = i2c_msg.read(address, len(view))
        self._bus.i2c_rdwr(msg)
        view[:] = bytes(msg)

    def writeto_then_readfrom(
        self,
        address: int,
        out_buffer: bytes | bytearray,
        in_buffer: bytearray,
        *,
        out_start: int = 0,
        out_end: Optional[int] = None,
        in_start: int = 0,
        in_end: Optional[int] = None,
    ) -> None:
        out_bytes = bytes(memoryview(out_buffer)[out_start:out_end])
        in_view = memoryview(in_buffer)[in_start:in_end]
        wr = i2c_msg.write(address, out_bytes)
        rd = i2c_msg.read(address, len(in_view))
        self._bus.i2c_rdwr(wr, rd)
        in_view[:] = bytes(rd)

    def close(self) -> None:
        self._bus.close()


@dataclass
class ToFReading:
    front_mm: Optional[int]
    cliff_mm: Optional[int]
    timestamp: float
    # True when the sensor was detected at startup; a None reading then means a runtime fault.
    front_expected: bool = False
    cliff_expected: bool = False
    front_left_mm: Optional[int] = None
    front_right_mm: Optional[int] = None
    rear_left_mm: Optional[int] = None
    rear_right_mm: Optional[int] = None
    rear_expected: bool = False
    rear_center_mm: Optional[int] = None
    rear_center_expected: bool = False
    tilted_centers: bool = False

    @property
    def min_front_mm(self) -> Optional[int]:
        """Closest level front obstacle (excludes tilted-down Front-Center when tilted_centers=True)."""
        if self.tilted_centers:
            return _min_mm(self.front_left_mm, self.front_right_mm)
        return _min_mm(self.front_mm, self.front_left_mm, self.front_right_mm)

    @property
    def min_rear_mm(self) -> Optional[int]:
        """Closest level rear obstacle (excludes tilted-down Rear-Center when tilted_centers=True)."""
        if self.tilted_centers:
            return _min_mm(self.rear_left_mm, self.rear_right_mm)
        return _min_mm(self.rear_left_mm, self.rear_right_mm)

    def steer_hint(self, threshold_mm: int = 380) -> Optional[float]:
        """Return steering bias (-1 left .. +1 right) away from a closer front corner."""
        fl, fr = self.front_left_mm, self.front_right_mm
        l_close = fl is not None and fl < threshold_mm
        r_close = fr is not None and fr < threshold_mm
        if not l_close and not r_close:
            return None
        l_val = fl if fl is not None else threshold_mm
        r_val = fr if fr is not None else threshold_mm
        if abs(l_val - r_val) < 35:
            return None
        urgency = max(0.45, min(0.90, 1.0 - min(l_val, r_val) / max(1, threshold_mm)))
        # Positive steer turns right away from left obstacle; negative turns left away from right obstacle
        return urgency if l_val < r_val else -urgency


class DualVL53L0X:
    """Manages up to 6 VL53L0X sensors via TCA9548A (0x70) or legacy Dual XSHUT (0x30/0x31).

    Mux channels:
      CH0: Front-Center (tilted down), CH1: Rear-Center (tilted down),
      CH2: Front-Left, CH3: Front-Right, CH4: Rear-Left, CH5: Rear-Right.
    """

    OUT_OF_RANGE_MM = 8000
    MUX_ADDR = 0x70
    SLOT_NAMES = ("front", "rear_center", "front_left", "front_right", "rear_left", "rear_right")

    def __init__(
        self,
        i2c_bus: int,
        gpio_chip: str,
        front_xshut_gpio: int,
        cliff_xshut_gpio: int,
        front_addr: int = 0x30,
        cliff_addr: int = 0x31,
        timing_budget_us: int = 25000,
        stale_after_s: float = 0.25,
        mux_addr: int = MUX_ADDR,
    ) -> None:
        self._i2c = SMBusI2CAdapter(i2c_bus)
        self._mux_addr = mux_addr
        self._use_mux = self._i2c.probe(mux_addr)
        self._front_xshut = DigitalOut(gpio_chip, front_xshut_gpio, initial=1 if self._use_mux else 0, consumer="tof-front-xshut")
        self._cliff_xshut = DigitalOut(gpio_chip, cliff_xshut_gpio, initial=1 if self._use_mux else 0, consumer="tof-cliff-xshut")
        self._sensors: list[Optional[adafruit_vl53l0x.VL53L0X]] = [None] * len(self.SLOT_NAMES)
        self._stale_after_s = stale_after_s
        self._lock = threading.Lock()
        self._vals_mm: list[Optional[int]] = [None] * len(self.SLOT_NAMES)
        self._vals_t: list[float] = [0.0] * len(self.SLOT_NAMES)
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._init_sensors(front_addr, cliff_addr, timing_budget_us)
        self._start_thread()

    @property
    def front_present(self) -> bool:
        return any(self._sensors[i] is not None for i in (0, 2, 3))

    @property
    def cliff_present(self) -> bool:
        return self._sensors[1] is not None

    @property
    def rear_present(self) -> bool:
        return any(self._sensors[i] is not None for i in (4, 5))

    def _select_mux(self, channel: Optional[int]) -> None:
        if not self._use_mux:
            return
        mask = (1 << channel) if channel is not None else 0
        try:
            self._i2c.write_byte(self._mux_addr, mask)
        except OSError:
            pass

    def _init_direct_slot(self, xshut: DigitalOut, addr: int, timing_budget_us: int) -> Optional[adafruit_vl53l0x.VL53L0X]:
        xshut.high()
        time.sleep(0.02)
        try:
            sensor = adafruit_vl53l0x.VL53L0X(self._i2c, address=0x29, io_timeout_s=0.2)
            sensor.set_address(addr)
            sensor.measurement_timing_budget = timing_budget_us
            sensor.start_continuous()
            return sensor
        except (OSError, RuntimeError, ValueError):
            xshut.low()
            return None

    def _init_mux_slot(self, ch: int, timing_budget_us: int) -> Optional[adafruit_vl53l0x.VL53L0X]:
        self._select_mux(ch)
        time.sleep(0.005)
        try:
            sensor = adafruit_vl53l0x.VL53L0X(self._i2c, address=0x29, io_timeout_s=0.2)
            sensor.measurement_timing_budget = timing_budget_us
            sensor.start_continuous()
            return sensor
        except (OSError, RuntimeError, ValueError):
            return None

    def _init_sensors(self, front_addr: int, cliff_addr: int, timing_budget_us: int) -> None:
        if self._use_mux:
            self._front_xshut.high()
            self._cliff_xshut.high()
            time.sleep(0.02)
            for ch in range(len(self.SLOT_NAMES)):
                self._sensors[ch] = self._init_mux_slot(ch, timing_budget_us)
            self._select_mux(None)
            return
        # Hold both sensors in reset first so they don't collide at 0x29
        self._front_xshut.low()
        self._cliff_xshut.low()
        time.sleep(0.02)
        self._sensors[0] = self._init_direct_slot(self._front_xshut, front_addr, timing_budget_us)
        self._sensors[1] = self._init_direct_slot(self._cliff_xshut, cliff_addr, timing_budget_us)

    def _start_thread(self) -> None:
        if not any(s is not None for s in self._sensors):
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="tof-reader", daemon=True)
        self._thread.start()

    @classmethod
    def _poll(cls, sensor: Optional[adafruit_vl53l0x.VL53L0X]) -> Optional[int]:
        """Return a new range sample if one is ready, else None (never blocks on conversion)."""
        if sensor is None:
            return None
        try:
            if not sensor.data_ready:
                return None
            val = int(sensor.read_range())
        except (OSError, RuntimeError):
            return None
        return cls.OUT_OF_RANGE_MM if val >= cls.OUT_OF_RANGE_MM else max(0, val)

    def _loop(self) -> None:
        while self._running:
            updates: list[tuple[int, int]] = []
            for idx, sensor in enumerate(self._sensors):
                if sensor is None:
                    continue
                if self._use_mux:
                    self._select_mux(idx)
                val = self._poll(sensor)
                if val is not None:
                    updates.append((idx, val))
            if self._use_mux:
                self._select_mux(None)
            if updates:
                now = time.monotonic()
                with self._lock:
                    for idx, val in updates:
                        self._vals_mm[idx] = val
                        self._vals_t[idx] = now
            time.sleep(0.004)

    def read(self) -> ToFReading:
        now = time.monotonic()
        with self._lock:
            vals = [
                self._vals_mm[i] if now - self._vals_t[i] <= self._stale_after_s else None
                for i in range(len(self.SLOT_NAMES))
            ]
        return ToFReading(
            front_mm=vals[0],
            cliff_mm=vals[0] if self._use_mux else vals[1],
            timestamp=now,
            front_expected=self.front_present,
            cliff_expected=self.cliff_present,
            front_left_mm=vals[2],
            front_right_mm=vals[3],
            rear_left_mm=vals[4],
            rear_right_mm=vals[5],
            rear_expected=self.rear_present,
            rear_center_mm=vals[1] if self._use_mux else None,
            rear_center_expected=self.cliff_present if self._use_mux else False,
            tilted_centers=self._use_mux,
        )

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        for idx, sensor in enumerate(self._sensors):
            if sensor is not None:
                if self._use_mux:
                    self._select_mux(idx)
                try:
                    sensor.stop_continuous()
                except (OSError, RuntimeError):
                    pass
        if self._use_mux:
            self._select_mux(None)
        self._front_xshut.low()
        self._cliff_xshut.low()
        self._front_xshut.close()
        self._cliff_xshut.close()
        self._i2c.close()


MultiVL53L0X = DualVL53L0X
