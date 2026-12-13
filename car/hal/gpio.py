"""libgpiod output wrapper supporting both libgpiod v1 (Debian 12) and v2 APIs."""

from __future__ import annotations

import gpiod


class DigitalOut:
    """Controls a single GPIO output line via Linux character-device libgpiod."""

    def __init__(self, chip_path: str, offset: int, initial: int = 0, consumer: str = "aicar") -> None:
        self.chip_path = chip_path
        self.offset = int(offset)
        self._v2_request = None
        self._v1_chip = None
        self._v1_line = None
        self._value = 1 if initial else 0

        if hasattr(gpiod, "request_lines") and hasattr(gpiod, "LineSettings"):
            # libgpiod v2 API
            direction = gpiod.line.Direction.OUTPUT
            val = gpiod.line.Value.ACTIVE if self._value else gpiod.line.Value.INACTIVE
            settings = gpiod.LineSettings(direction=direction, output_value=val)
            self._v2_request = gpiod.request_lines(
                chip_path,
                consumer=consumer,
                config={self.offset: settings},
            )
        else:
            # libgpiod v1 API (Debian 12 python3-libgpiod 1.6.x)
            self._v1_chip = gpiod.Chip(chip_path)
            self._v1_line = self._v1_chip.get_line(self.offset)
            self._v1_line.request(
                consumer=consumer,
                type=gpiod.LINE_REQ_DIR_OUT,
                default_vals=[self._value],
            )

    def write(self, value: int | bool) -> None:
        val = 1 if value else 0
        if val == self._value:
            return
        self._value = val
        if self._v2_request is not None:
            v2_val = gpiod.line.Value.ACTIVE if val else gpiod.line.Value.INACTIVE
            self._v2_request.set_value(self.offset, v2_val)
        elif self._v1_line is not None:
            self._v1_line.set_value(val)

    def high(self) -> None:
        self.write(1)

    def low(self) -> None:
        self.write(0)

    def close(self) -> None:
        if self._v2_request is not None:
            self._v2_request.release()
            self._v2_request = None
        if self._v1_line is not None:
            self._v1_line.release()
            self._v1_line = None
        if self._v1_chip is not None:
            self._v1_chip.close()
            self._v1_chip = None

    def __enter__(self) -> "DigitalOut":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
