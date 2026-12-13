"""Dual VL53L0X Time-of-Flight driver using XSHUT GPIO sequencing and smbus2."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Optional

import adafruit_vl53l0x
from smbus2 import SMBus, i2c_msg

from car.hal.gpio import DigitalOut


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


class DualVL53L0X:
    """Manages Front (obstacle) and Cliff (drop-off) VL53L0X sensors on one I2C bus.

    Both sensors run in continuous ranging mode and a background thread collects
    samples, so `read()` never blocks the control loop on I2C conversions.
    """

    OUT_OF_RANGE_MM = 8000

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
    ) -> None:
        self._i2c = SMBusI2CAdapter(i2c_bus)
        self._front_xshut = DigitalOut(gpio_chip, front_xshut_gpio, initial=0, consumer="tof-front-xshut")
        self._cliff_xshut = DigitalOut(gpio_chip, cliff_xshut_gpio, initial=0, consumer="tof-cliff-xshut")
        self._front: Optional[adafruit_vl53l0x.VL53L0X] = None
        self._cliff: Optional[adafruit_vl53l0x.VL53L0X] = None
        self._stale_after_s = stale_after_s
        self._lock = threading.Lock()
        self._front_mm: Optional[int] = None
        self._cliff_mm: Optional[int] = None
        self._front_t = 0.0
        self._cliff_t = 0.0
        self._running = False
        self._thread: Optional[threading.Thread] = None
        self._init_sensors(front_addr, cliff_addr, timing_budget_us)
        self._start_thread()

    @property
    def front_present(self) -> bool:
        return self._front is not None

    @property
    def cliff_present(self) -> bool:
        return self._cliff is not None

    def _init_one(self, xshut: DigitalOut, addr: int, timing_budget_us: int) -> Optional[adafruit_vl53l0x.VL53L0X]:
        xshut.high()
        time.sleep(0.02)
        try:
            sensor = adafruit_vl53l0x.VL53L0X(self._i2c, address=0x29, io_timeout_s=0.2)
            sensor.set_address(addr)
            sensor.measurement_timing_budget = timing_budget_us
            sensor.start_continuous()
            return sensor
        except (OSError, RuntimeError, ValueError):
            # adafruit_bus_device raises ValueError when nothing ACKs at 0x29.
            # Hold a failed sensor in reset so it can't answer at 0x29 for the next one.
            xshut.low()
            return None

    def _init_sensors(self, front_addr: int, cliff_addr: int, timing_budget_us: int) -> None:
        # Hold both sensors in reset first so they don't collide at 0x29
        self._front_xshut.low()
        self._cliff_xshut.low()
        time.sleep(0.02)
        self._front = self._init_one(self._front_xshut, front_addr, timing_budget_us)
        self._cliff = self._init_one(self._cliff_xshut, cliff_addr, timing_budget_us)

    def _start_thread(self) -> None:
        if self._front is None and self._cliff is None:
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
        # VL53L0X reports ~8190 when nothing is in range
        return cls.OUT_OF_RANGE_MM if val >= cls.OUT_OF_RANGE_MM else max(0, val)

    def _loop(self) -> None:
        while self._running:
            front = self._poll(self._front)
            cliff = self._poll(self._cliff)
            now = time.monotonic()
            if front is not None or cliff is not None:
                with self._lock:
                    if front is not None:
                        self._front_mm, self._front_t = front, now
                    if cliff is not None:
                        self._cliff_mm, self._cliff_t = cliff, now
            time.sleep(0.004)

    def read(self) -> ToFReading:
        now = time.monotonic()
        with self._lock:
            front = self._front_mm if now - self._front_t <= self._stale_after_s else None
            cliff = self._cliff_mm if now - self._cliff_t <= self._stale_after_s else None
        return ToFReading(
            front_mm=front,
            cliff_mm=cliff,
            timestamp=now,
            front_expected=self._front is not None,
            cliff_expected=self._cliff is not None,
        )

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        for sensor in (self._front, self._cliff):
            if sensor is not None:
                try:
                    sensor.stop_continuous()
                except (OSError, RuntimeError):
                    pass
        self._front_xshut.low()
        self._cliff_xshut.low()
        self._front_xshut.close()
        self._cliff_xshut.close()
        self._i2c.close()
