"""1.3-inch ST7789 240x240 IPS SPI driver and animated robot face renderer."""

from __future__ import annotations

import threading
import time
from typing import Optional

import numpy as np
import spidev
from PIL import Image, ImageDraw

from car.hal.gpio import DigitalOut


_MADCTL_ROTATIONS = {
    0: 0x00,
    90: 0x60,
    180: 0xC0,
    270: 0xA0,
}

_MOOD_PALETTES = {
    "happy": ((12, 18, 28), (0, 230, 195)),
    "curious": ((14, 16, 30), (90, 190, 255)),
    "alert": ((35, 16, 12), (255, 165, 30)),
    "cliff_panic": ((45, 8, 12), (255, 65, 65)),
    "listening": ((10, 24, 34), (80, 255, 150)),
    "speaking": ((16, 18, 36), (160, 140, 255)),
    "sleeping": ((8, 10, 16), (90, 110, 140)),
}


class ST7789Display:
    """Fast spidev + numpy RGB565 driver for a 240x240 ST7789 IPS module."""

    def __init__(
        self,
        spi_bus: int,
        spi_cs: int,
        gpio_chip: str,
        dc_gpio: int,
        rst_gpio: int,
        blk_gpio: Optional[int] = None,
        width: int = 240,
        height: int = 240,
        spi_hz: int = 40_000_000,
        rotation: int = 0,
    ) -> None:
        self.width = width
        self.height = height
        self._dc = DigitalOut(gpio_chip, dc_gpio, initial=0, consumer="st7789-dc")
        self._rst = DigitalOut(gpio_chip, rst_gpio, initial=1, consumer="st7789-rst")
        self._blk = DigitalOut(gpio_chip, blk_gpio, initial=1, consumer="st7789-blk") if blk_gpio is not None else None

        self._spi = spidev.SpiDev()
        self._spi.open(spi_bus, spi_cs)
        self._spi.max_speed_hz = spi_hz
        self._spi.mode = 0

        self._init_panel(rotation)

    def _cmd(self, cmd: int, data: bytes = b"") -> None:
        self._dc.low()
        self._spi.writebytes([cmd])
        if data:
            self._dc.high()
            self._write_chunked(data)

    def _write_chunked(self, data: bytes, chunk_size: int = 4096) -> None:
        view = memoryview(data)
        for idx in range(0, len(view), chunk_size):
            self._spi.writebytes2(view[idx : idx + chunk_size])

    def _init_panel(self, rotation: int) -> None:
        self._rst.high()
        time.sleep(0.01)
        self._rst.low()
        time.sleep(0.02)
        self._rst.high()
        time.sleep(0.12)

        self._cmd(0x01)  # SWRESET
        time.sleep(0.15)
        self._cmd(0x11)  # SLPOUT
        time.sleep(0.12)
        self._cmd(0x3A, b"\x55")  # COLMOD: 16-bit RGB565
        madctl = _MADCTL_ROTATIONS.get(rotation % 360, 0x00)
        self._cmd(0x36, bytes([madctl]))
        self._cmd(0x21)  # INVON (required on ST7789 IPS)
        self._cmd(0x13)  # NORON
        self._cmd(0x29)  # DISPON
        time.sleep(0.02)

    def set_backlight(self, on: bool) -> None:
        if self._blk is not None:
            self._blk.write(1 if on else 0)

    def show_image(self, image: Image.Image) -> None:
        if image.size != (self.width, self.height):
            image = image.resize((self.width, self.height))
        arr = np.asarray(image.convert("RGB"), dtype=np.uint16)
        rgb565 = ((arr[:, :, 0] & 0xF8) << 8) | ((arr[:, :, 1] & 0xFC) << 3) | (arr[:, :, 2] >> 3)
        payload = rgb565.astype(">u2").tobytes()

        x1 = self.width - 1
        y1 = self.height - 1
        self._cmd(0x2A, bytes([0, 0, (x1 >> 8) & 0xFF, x1 & 0xFF]))
        self._cmd(0x2B, bytes([0, 0, (y1 >> 8) & 0xFF, y1 & 0xFF]))
        self._cmd(0x2C, payload)

    def close(self) -> None:
        self.set_backlight(False)
        self._spi.close()
        self._dc.close()
        self._rst.close()
        if self._blk is not None:
            self._blk.close()


class FaceRenderer:
    """Draws expressive digital robot eyes, mouth, and sensor HUD on ST7789.

    After `start()`, `render()` only records the requested face and a background
    thread pushes frames to the panel, skipping SPI transfers when nothing changed.
    """

    BLINK_PERIOD_S = 3.2
    BLINK_LEN_S = 0.15

    def __init__(self, display: Optional[ST7789Display], max_fps: float = 15.0) -> None:
        self.display = display
        self._interval = 1.0 / max(1.0, max_fps)
        self._cond = threading.Condition()
        self._pending: Optional[tuple[str, float, str]] = None
        self._last_key: Optional[tuple] = None
        self._running = False
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self.display is None or self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, name="face-renderer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        with self._cond:
            self._running = False
            self._cond.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None

    def _loop(self) -> None:
        while True:
            with self._cond:
                if not self._running:
                    return
                if self._pending is None:
                    self._cond.wait(timeout=self._interval)
                    if not self._running:
                        return
                params = self._pending
            if params is not None:
                t0 = time.monotonic()
                try:
                    self._draw(*params)
                except Exception as exc:
                    print(f"[WARN] Display update failed: {exc}")
                elapsed = time.monotonic() - t0
                if elapsed < self._interval:
                    time.sleep(self._interval - elapsed)

    def render(
        self,
        mood: str = "happy",
        gaze_x: float = 0.0,
        status_text: str = "READY",
    ) -> Optional[Image.Image]:
        if self._running:
            with self._cond:
                self._pending = (mood, gaze_x, status_text)
                self._cond.notify()
            return None
        if self.display is None:
            return None
        return self._draw(mood, gaze_x, status_text, force=True)

    def _draw(self, mood: str, gaze_x: float, status_text: str, force: bool = False) -> Optional[Image.Image]:
        now = time.monotonic()
        dx = int(max(-1.0, min(1.0, gaze_x)) * 16)
        blink = (now % self.BLINK_PERIOD_S) < self.BLINK_LEN_S or mood == "sleeping"
        mouth_phase = int(now * 8) % 3 if mood == "speaking" else 0
        text = status_text[:34]
        key = (mood, dx, blink, mouth_phase, text)
        if not force and key == self._last_key:
            return None
        self._last_key = key

        bg, fg = _MOOD_PALETTES.get(mood, _MOOD_PALETTES["happy"])
        img = Image.new("RGB", (240, 240), bg)
        draw = ImageDraw.Draw(img)

        left_cx, right_cx, eye_cy = 72 + dx, 168 + dx, 96
        for cx in (left_cx, right_cx):
            if blink:
                draw.rounded_rectangle([cx - 28, eye_cy - 5, cx + 28, eye_cy + 5], radius=4, fill=fg)
            elif mood == "cliff_panic":
                draw.ellipse([cx - 30, eye_cy - 32, cx + 30, eye_cy + 32], outline=fg, width=6)
                draw.ellipse([cx - 8, eye_cy - 8, cx + 8, eye_cy + 8], fill=fg)
            elif mood == "alert":
                draw.rounded_rectangle([cx - 28, eye_cy - 22, cx + 28, eye_cy + 26], radius=12, fill=fg)
                draw.polygon([(cx - 32, eye_cy - 30), (cx + 32, eye_cy - 14), (cx + 32, eye_cy - 36)], fill=bg)
            else:
                draw.rounded_rectangle([cx - 26, eye_cy - 30, cx + 26, eye_cy + 30], radius=16, fill=fg)
                draw.ellipse([cx - 8 + dx // 3, eye_cy - 12, cx + 8 + dx // 3, eye_cy + 4], fill=(255, 255, 255))

        # Mouth
        if mood == "happy":
            draw.arc([84, 134, 156, 178], start=15, end=165, fill=fg, width=6)
        elif mood == "speaking":
            h = 8 + mouth_phase * 6
            draw.rounded_rectangle([94, 154 - h, 146, 154 + h], radius=8, fill=fg)
        elif mood in ("alert", "cliff_panic"):
            draw.arc([88, 154, 152, 192], start=195, end=345, fill=fg, width=6)
        elif mood == "listening":
            draw.ellipse([108, 146, 132, 170], outline=fg, width=5)
        else:
            draw.line([96, 160, 144, 160], fill=fg, width=5)

        # Bottom telemetry bar
        draw.rectangle([0, 206, 240, 240], fill=(18, 24, 34))
        draw.text((10, 216), text, fill=(210, 225, 240))

        if self.display is not None:
            self.display.show_image(img)
        return img
