"""DRV8833 dual H-bridge drive motor controller for the 614 coreless gear motor."""

from __future__ import annotations

import threading

from car.hal.gpio import DigitalOut
from car.hal.pwm import HardwarePWM


class DriveMotor:
    """Drives one DC motor via DRV8833 IN1/IN2 PWM and nSLEEP (EEP) enable pin."""

    def __init__(
        self,
        gpio_chip: str,
        pwm_chip: int,
        in1_pwm_ch: int,
        in2_pwm_ch: int,
        sleep_gpio: int,
        pwm_freq_hz: int = 20000,
        max_throttle: float = 0.75,
    ) -> None:
        self.max_throttle = max(0.1, min(1.0, float(max_throttle)))
        self._lock = threading.RLock()
        self._sleep = DigitalOut(gpio_chip, sleep_gpio, initial=0, consumer="drv8833-sleep")
        self._in1 = HardwarePWM(pwm_chip, in1_pwm_ch, frequency_hz=pwm_freq_hz)
        self._in2 = HardwarePWM(pwm_chip, in2_pwm_ch, frequency_hz=pwm_freq_hz)
        self._speed = 0.0

    def enable(self) -> None:
        self._sleep.high()

    def disable(self) -> None:
        with self._lock:
            self.coast()
            self._sleep.low()

    def set_speed(self, speed: float) -> None:
        """Set signed motor throttle in [-1.0, +1.0]."""
        speed = max(-1.0, min(1.0, float(speed)))
        with self._lock:
            if abs(speed) < 0.01:
                self.coast()
                return
            self._speed = speed
            self.enable()
            duty = abs(speed) * self.max_throttle
            if speed > 0:
                self._in2.set_duty_ratio(0.0)
                self._in1.set_duty_ratio(duty)
            else:
                self._in1.set_duty_ratio(0.0)
                self._in2.set_duty_ratio(duty)

    def coast(self) -> None:
        with self._lock:
            self._speed = 0.0
            self._in1.set_duty_ratio(0.0)
            self._in2.set_duty_ratio(0.0)

    def brake(self) -> None:
        """Active slow-decay short brake across motor terminals."""
        with self._lock:
            self._speed = 0.0
            self.enable()
            self._in1.set_duty_ratio(1.0)
            self._in2.set_duty_ratio(1.0)

    @property
    def speed(self) -> float:
        return self._speed

    def close(self) -> None:
        with self._lock:
            self.disable()
            self._in1.close()
            self._in2.close()
            self._sleep.close()
