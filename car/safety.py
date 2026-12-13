"""Real-time safety supervisor for cliff drop-off, front obstacles, and watchdog."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from car.config import CarSettings
from car.sensors.vl53l0x import ToFReading


@dataclass
class SafetyDecision:
    safe_throttle: float
    reason: str
    cliff_detected: bool
    obstacle_blocked: bool
    mood: str


class SafetySupervisor:
    """Enforces hard motion limits from dual VL53L0X ToF readings and loop watchdog."""

    def __init__(self, settings: CarSettings) -> None:
        self.settings = settings
        self._last_heartbeat = time.monotonic()
        self._watchdog_thread: Optional[threading.Thread] = None
        self._watchdog_running = False

    def heartbeat(self) -> None:
        self._last_heartbeat = time.monotonic()

    def heartbeat_age(self) -> float:
        return time.monotonic() - self._last_heartbeat

    def start_watchdog(self, on_trip: Callable[[], None]) -> None:
        """Call `on_trip` once whenever the control loop stops sending heartbeats."""
        if self._watchdog_running:
            return
        self._watchdog_running = True

        def _loop() -> None:
            tripped = False
            timeout = self.settings.watchdog_timeout_s
            while self._watchdog_running:
                stale = self.heartbeat_age() > timeout
                if stale and not tripped:
                    try:
                        on_trip()
                    except Exception as exc:
                        print(f"[WARN] Watchdog stop failed: {exc}")
                tripped = stale
                time.sleep(timeout / 4.0)

        self._watchdog_thread = threading.Thread(target=_loop, name="safety-watchdog", daemon=True)
        self._watchdog_thread.start()

    def stop_watchdog(self) -> None:
        self._watchdog_running = False
        if self._watchdog_thread is not None:
            self._watchdog_thread.join(timeout=1.0)
            self._watchdog_thread = None

    def evaluate(self, requested_throttle: float, tof: ToFReading) -> SafetyDecision:
        if self.heartbeat_age() > self.settings.watchdog_timeout_s:
            return SafetyDecision(0.0, "WATCHDOG", False, False, "sleeping")

        if tof.cliff_expected and tof.cliff_mm is None:
            return SafetyDecision(min(0.0, requested_throttle), "TOF_FAULT:CLIFF", False, False, "alert")

        cliff = tof.cliff_mm is not None and tof.cliff_mm > self.settings.cliff_drop_mm
        if cliff:
            # Block any forward movement over a drop-off; permit gentle reverse recovery
            safe = min(0.0, requested_throttle)
            return SafetyDecision(safe, f"CLIFF:{tof.cliff_mm}mm", True, False, "cliff_panic")

        if tof.front_expected and tof.front_mm is None:
            return SafetyDecision(min(0.0, requested_throttle), "TOF_FAULT:FRONT", False, False, "alert")

        if tof.front_mm is not None and tof.front_mm < self.settings.obstacle_stop_mm:
            safe = min(0.0, requested_throttle)
            return SafetyDecision(safe, f"OBS:{tof.front_mm}mm", False, True, "alert")

        if (
            requested_throttle > 0
            and tof.front_mm is not None
            and tof.front_mm < self.settings.obstacle_slow_mm
        ):
            span = max(1, self.settings.obstacle_slow_mm - self.settings.obstacle_stop_mm)
            scale = max(0.30, (tof.front_mm - self.settings.obstacle_stop_mm) / span)
            return SafetyDecision(requested_throttle * scale, f"SLOW:{tof.front_mm}mm", False, False, "curious")

        return SafetyDecision(requested_throttle, "OK", False, False, "happy")
