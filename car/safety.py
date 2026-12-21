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
    """Enforces hard motion limits from multi-VL53L0X ToF readings and loop watchdog."""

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

        if tof.tilted_centers:
            if requested_throttle >= -0.02:
                if tof.front_mm is not None:
                    if tof.front_mm > self.settings.center_drop_mm:
                        return SafetyDecision(0.0, f"FRONT_CLIFF:{tof.front_mm}mm", True, False, "cliff_panic")
                    if tof.front_mm < self.settings.center_obs_mm:
                        return SafetyDecision(0.0, f"OBS:{tof.front_mm}mm", False, True, "alert")
                front_mm = tof.min_front_mm
                if tof.front_expected and front_mm is None and tof.front_mm is None:
                    return SafetyDecision(0.0, "TOF_FAULT:FRONT", False, False, "alert")
                if front_mm is not None and front_mm < self.settings.obstacle_stop_mm:
                    return SafetyDecision(0.0, f"OBS:{front_mm}mm", False, True, "alert")
                if (
                    requested_throttle > 0.02
                    and front_mm is not None
                    and front_mm < self.settings.obstacle_slow_mm
                ):
                    span = max(1, self.settings.obstacle_slow_mm - self.settings.obstacle_stop_mm)
                    scale = max(0.30, (front_mm - self.settings.obstacle_stop_mm) / span)
                    return SafetyDecision(requested_throttle * scale, f"SLOW:{front_mm}mm", False, False, "curious")
            else:
                if tof.rear_center_mm is not None:
                    if tof.rear_center_mm > self.settings.center_drop_mm:
                        return SafetyDecision(0.0, f"REAR_CLIFF:{tof.rear_center_mm}mm", True, False, "cliff_panic")
                    if tof.rear_center_mm < self.settings.center_obs_mm:
                        return SafetyDecision(0.0, f"REAR_OBS:{tof.rear_center_mm}mm", False, True, "alert")
                rear_mm = tof.min_rear_mm
                if tof.rear_expected and rear_mm is None and tof.rear_center_mm is None:
                    return SafetyDecision(0.0, "TOF_FAULT:REAR", False, False, "alert")
                if rear_mm is not None and rear_mm < self.settings.obstacle_stop_mm:
                    return SafetyDecision(0.0, f"REAR_OBS:{rear_mm}mm", False, True, "alert")
                if rear_mm is not None and rear_mm < self.settings.obstacle_slow_mm:
                    span = max(1, self.settings.obstacle_slow_mm - self.settings.obstacle_stop_mm)
                    scale = max(0.35, (rear_mm - self.settings.obstacle_stop_mm) / span)
                    return SafetyDecision(requested_throttle * scale, f"REAR_SLOW:{rear_mm}mm", False, False, "curious")
            return SafetyDecision(requested_throttle, "OK", False, False, "happy")

        if requested_throttle >= -0.02:
            if tof.cliff_expected and tof.cliff_mm is None:
                return SafetyDecision(0.0, "TOF_FAULT:CLIFF", False, False, "alert")

            cliff = tof.cliff_mm is not None and tof.cliff_mm > self.settings.cliff_drop_mm
            if cliff:
                return SafetyDecision(0.0, f"CLIFF:{tof.cliff_mm}mm", True, False, "cliff_panic")

            front_mm = tof.min_front_mm
            if tof.front_expected and front_mm is None:
                return SafetyDecision(0.0, "TOF_FAULT:FRONT", False, False, "alert")

            if front_mm is not None and front_mm < self.settings.obstacle_stop_mm:
                return SafetyDecision(0.0, f"OBS:{front_mm}mm", False, True, "alert")

            if (
                requested_throttle > 0.02
                and front_mm is not None
                and front_mm < self.settings.obstacle_slow_mm
            ):
                span = max(1, self.settings.obstacle_slow_mm - self.settings.obstacle_stop_mm)
                scale = max(0.30, (front_mm - self.settings.obstacle_stop_mm) / span)
                return SafetyDecision(requested_throttle * scale, f"SLOW:{front_mm}mm", False, False, "curious")
        else:
            rear_mm = tof.min_rear_mm
            if tof.rear_expected and rear_mm is None:
                return SafetyDecision(0.0, "TOF_FAULT:REAR", False, False, "alert")
            if rear_mm is not None and rear_mm < self.settings.obstacle_stop_mm:
                return SafetyDecision(0.0, f"REAR_OBS:{rear_mm}mm", False, True, "alert")
            if rear_mm is not None and rear_mm < self.settings.obstacle_slow_mm:
                span = max(1, self.settings.obstacle_slow_mm - self.settings.obstacle_stop_mm)
                scale = max(0.35, (rear_mm - self.settings.obstacle_stop_mm) / span)
                return SafetyDecision(requested_throttle * scale, f"REAR_SLOW:{rear_mm}mm", False, False, "curious")

        return SafetyDecision(requested_throttle, "OK", False, False, "happy")
