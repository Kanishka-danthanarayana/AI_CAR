"""Hysteresis thermal guard that sheds sustained load when the SoC runs hot.

The Orange Pi Zero 3W is passively cooled and its CPU frequency throttling only starts at
90 C (the fan trip is not usable without root and a PWM5 pin overlay), so the app sheds its
own heaviest continuous load (YOLO inference) before the SoC gets there.
"""

from __future__ import annotations

from typing import Optional


class ThermalGuard:
    def __init__(self, hot_c: float = 80.0, resume_c: float = 72.0) -> None:
        if resume_c >= hot_c:
            raise ValueError("resume_c must be below hot_c for hysteresis")
        self.hot_c = float(hot_c)
        self.resume_c = float(resume_c)
        self._throttled = False
        self._last_temp: Optional[float] = None

    @property
    def throttled(self) -> bool:
        return self._throttled

    @property
    def last_temp(self) -> Optional[float]:
        return self._last_temp

    def update(self, temp_c: Optional[float]) -> bool:
        """Feed the hottest SoC reading. Returns True when the throttle state changed."""
        if temp_c is None:
            return False
        self._last_temp = float(temp_c)
        if not self._throttled and temp_c >= self.hot_c:
            self._throttled = True
            return True
        if self._throttled and temp_c <= self.resume_c:
            self._throttled = False
            return True
        return False
