"""GS-1502 micro linear servo controller (50 Hz hardware PWM)."""

from __future__ import annotations

from car.hal.pwm import HardwarePWM


class LinearServo:
    """Controls a GS-1502 linear servo using calibrated microsecond pulses."""

    def __init__(
        self,
        pwm_chip: int,
        pwm_ch: int,
        min_us: int = 1050,
        max_us: int = 1950,
        center_us: int = 1500,
        freq_hz: int = 50,
    ) -> None:
        self.min_us = int(min_us)
        self.max_us = int(max_us)
        self.center_us = int(center_us)
        self._pwm = HardwarePWM(pwm_chip, pwm_ch, frequency_hz=freq_hz)
        self.set_pulse_us(self.center_us)

    def set_pulse_us(self, pulse_us: float) -> None:
        clamped = max(self.min_us, min(self.max_us, float(pulse_us)))
        self._pwm.set_pulse_us(clamped)

    def set_normalized(self, value: float) -> None:
        """Map [-1.0, +1.0] around center_us (e.g., steering left/right)."""
        v = max(-1.0, min(1.0, float(value)))
        if v >= 0:
            pulse = self.center_us + v * (self.max_us - self.center_us)
        else:
            pulse = self.center_us + v * (self.center_us - self.min_us)
        self.set_pulse_us(pulse)

    def set_fraction(self, fraction: float) -> None:
        """Map [0.0, 1.0] between min_us and max_us (e.g., door closed/open)."""
        f = max(0.0, min(1.0, float(fraction)))
        self.set_pulse_us(self.min_us + f * (self.max_us - self.min_us))

    def release(self) -> None:
        """Stop PWM pulses so servo stops drawing holding current."""
        self._pwm.set_duty_ns(0)

    def close(self) -> None:
        self._pwm.close()
