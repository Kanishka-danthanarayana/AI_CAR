"""Dynamic power-saving manager for Orange Pi Zero 3W + ESP32-D."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Literal, Optional

PowerProfile = Literal["auto", "eco", "performance"]


class PowerManager:
    """Coordinates idle sleep, camera/YOLO throttling, backlight dimming, and CPU governor."""

    def __init__(self, idle_delay_s: float = 12.0, profile: PowerProfile = "auto") -> None:
        self.idle_delay_s = float(idle_delay_s)
        self.profile: PowerProfile = profile
        self._last_activity_t = time.monotonic()
        self._in_eco = False
        self._last_gov: Optional[str] = None

    def note_activity(self) -> None:
        self._last_activity_t = time.monotonic()

    def set_profile(self, profile: str) -> PowerProfile:
        p = profile.lower().strip()
        if p not in ("auto", "eco", "performance"):
            raise ValueError(f"invalid power profile: {profile}")
        self.profile = p  # type: ignore[assignment]
        if p == "performance":
            self._last_activity_t = time.monotonic()
        return self.profile

    @property
    def is_eco(self) -> bool:
        return self._in_eco

    def update(self, mode: str, ai_busy: bool, has_motion: bool) -> bool:
        """Return True if the system should enter low-power eco sleep right now."""
        now = time.monotonic()
        if mode != "idle" or ai_busy or has_motion:
            self._last_activity_t = now

        if self.profile == "eco":
            target_eco = True
        elif self.profile == "performance":
            target_eco = False
        else:
            target_eco = (mode == "idle") and not ai_busy and ((now - self._last_activity_t) >= self.idle_delay_s)

        if target_eco != self._in_eco:
            self._in_eco = target_eco
            self._apply_cpu_governor("powersave" if target_eco else "ondemand")
        return self._in_eco

    def _apply_cpu_governor(self, governor: str) -> None:
        if governor == self._last_gov:
            return
        self._last_gov = governor
        gov_files = sorted(Path("/sys/devices/system/cpu").glob("cpu*/cpufreq/scaling_governor"))
        for gf in gov_files:
            try:
                gf.write_text(governor)
            except OSError:
                break  # non-root cannot write cpufreq unless udev/sudo grants it
