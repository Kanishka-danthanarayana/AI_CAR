"""Linux sysfs hardware PWM driver for Allwinner sunxi-pwm."""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Optional


class HardwarePWM:
    """Controls a single sysfs PWM channel under `/sys/class/pwm/pwmchip<chip>`."""

    def __init__(self, chip: int, channel: int, frequency_hz: int = 50) -> None:
        self.chip = int(chip)
        self.channel = int(channel)
        self.chip_dir = Path(f"/sys/class/pwm/pwmchip{self.chip}")
        self.pwm_dir = self.chip_dir / f"pwm{self.channel}"
        self._period_ns = int(1_000_000_000 / frequency_hz)
        self._exported = False
        self._duty_ns: Optional[int] = None
        self._enabled: Optional[bool] = None
        self._setup()

    def _wait_writable(self, timeout_s: float = 2.0) -> None:
        deadline = time.monotonic() + timeout_s
        required = (
            self.pwm_dir / "period",
            self.pwm_dir / "duty_cycle",
            self.pwm_dir / "enable",
        )
        while time.monotonic() < deadline:
            if all(p.exists() and os.access(p, os.W_OK) for p in required):
                return
            time.sleep(0.02)
        raise PermissionError(f"PWM sysfs files not writable: {self.pwm_dir}")

    def _setup(self) -> None:
        if not self.chip_dir.exists():
            raise FileNotFoundError(f"PWM chip not found: {self.chip_dir}")
        if not self.pwm_dir.exists():
            (self.chip_dir / "export").write_text(str(self.channel))
        self._wait_writable()
        self._exported = True

        # Disable before changing period if already enabled
        self.disable()
        # Reset duty_cycle to 0 before updating period to avoid EINVAL
        duty_path = self.pwm_dir / "duty_cycle"
        if duty_path.read_text().strip() != "0":
            duty_path.write_text("0")
        (self.pwm_dir / "period").write_text(str(self._period_ns))
        duty_path.write_text("0")
        self._duty_ns = 0
        self.enable()

    def enable(self) -> None:
        if self._enabled is True:
            return
        enable_path = self.pwm_dir / "enable"
        if enable_path.exists():
            enable_path.write_text("1")
            self._enabled = True

    def disable(self) -> None:
        self._enabled = False
        enable_path = self.pwm_dir / "enable"
        if enable_path.exists():
            try:
                enable_path.write_text("0")
            except OSError:
                pass

    def set_duty_ns(self, duty_ns: int) -> None:
        clamped = max(0, min(self._period_ns, int(duty_ns)))
        if clamped == self._duty_ns:
            return
        (self.pwm_dir / "duty_cycle").write_text(str(clamped))
        self._duty_ns = clamped

    def set_duty_ratio(self, ratio: float) -> None:
        ratio = max(0.0, min(1.0, float(ratio)))
        self.set_duty_ns(int(round(ratio * self._period_ns)))

    def set_pulse_us(self, pulse_us: float) -> None:
        self.set_duty_ns(int(round(float(pulse_us) * 1000.0)))

    def close(self) -> None:
        if self._exported:
            try:
                self.set_duty_ns(0)
                self.disable()
                (self.chip_dir / "unexport").write_text(str(self.channel))
            except OSError:
                pass
            self._exported = False

    def __enter__(self) -> "HardwarePWM":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
