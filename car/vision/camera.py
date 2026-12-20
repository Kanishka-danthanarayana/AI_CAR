"""Threaded 1080P USB camera stream and lightweight open-path visual navigation."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import cv2
import numpy as np


_ROTATE_CODES = {
    90: cv2.ROTATE_90_CLOCKWISE,
    180: cv2.ROTATE_180,
    270: cv2.ROTATE_90_COUNTERCLOCKWISE,
}


@dataclass
class VisionEstimate:
    steer_hint: float  # -1.0 (steer left) .. +1.0 (steer right)
    clear_score: float  # 0.0 (blocked) .. 1.0 (open floor)
    left_clutter: float
    center_clutter: float
    right_clutter: float


class CameraStream:
    """Continuously grabs the latest frame from a USB UVC camera without buffer lag."""

    def __init__(
        self,
        index: int = 0,
        width: int = 640,
        height: int = 480,
        fps: int = 30,
        rotation_deg: int = 0,
        flip_h: bool = False,
        config_path: Optional[str | Path] = None,
    ) -> None:
        self.index = index
        self.width = width
        self.height = height
        self.fps = fps
        self.rotation_deg = rotation_deg % 360
        self.flip_h = flip_h
        self.config_path = Path(config_path) if config_path else None
        self._load_config()
        self._cap: Optional[cv2.VideoCapture] = None
        self._lock = threading.Lock()
        self._latest_frame: Optional[np.ndarray] = None
        self._latest_t = 0.0
        self._seq = 0
        self._cached_seq = -1
        self._cached_frame: Optional[np.ndarray] = None
        self._running = False
        self._low_power = False
        self._low_power_sleep_s = 0.12
        self._thread: Optional[threading.Thread] = None

    def _load_config(self) -> None:
        if self.config_path and self.config_path.exists():
            try:
                data = json.loads(self.config_path.read_text(encoding="utf-8"))
                self.rotation_deg = int(data.get("rotation_deg", self.rotation_deg)) % 360
                self.flip_h = bool(data.get("flip_h", self.flip_h))
            except Exception:
                pass

    def set_transform(self, rotation_deg: Optional[int] = None, flip_h: Optional[bool] = None) -> tuple[int, bool]:
        with self._lock:
            if rotation_deg is not None:
                self.rotation_deg = int(rotation_deg) % 360
            if flip_h is not None:
                self.flip_h = bool(flip_h)
            rot, fh = self.rotation_deg, self.flip_h
            self._cached_seq = -1
        if self.config_path:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            self.config_path.write_text(json.dumps({"rotation_deg": rot, "flip_h": fh}, indent=2), encoding="utf-8")
        return rot, fh

    def _apply_transform(self, frame: np.ndarray) -> np.ndarray:
        code = _ROTATE_CODES.get(self.rotation_deg)
        if code is not None:
            frame = cv2.rotate(frame, code)
        if self.flip_h:
            frame = cv2.flip(frame, 1)
        return frame

    @property
    def connected(self) -> bool:
        return self._cap is not None

    def set_low_power(self, enabled: bool, sleep_s: float = 0.12) -> None:
        """Slow down camera polling in eco/idle mode to save CPU and USB power."""
        self._low_power = bool(enabled)
        self._low_power_sleep_s = max(0.05, float(sleep_s))

    def _open(self) -> bool:
        if not Path(f"/dev/video{self.index}").exists():
            return False
        cap = cv2.VideoCapture(self.index, cv2.CAP_V4L2)
        if not cap.isOpened():
            cap.release()
            return False
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
        cap.set(cv2.CAP_PROP_FPS, self.fps)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self._cap = cap
        return True

    def _release(self) -> None:
        if self._cap is not None:
            self._cap.release()
            self._cap = None

    def start(self) -> bool:
        """Start capturing; returns whether the camera opened now. Keeps retrying in the background if not."""
        opened = self._open()
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return opened

    def _loop(self) -> None:
        failures = 0
        while self._running:
            if self._cap is None:
                if self._open():
                    print("[INFO] USB camera connected")
                    failures = 0
                else:
                    time.sleep(2.0)
                continue
            ok, frame = self._cap.read()
            if ok and frame is not None:
                failures = 0
                with self._lock:
                    self._latest_frame = frame
                    self._latest_t = time.monotonic()
                    self._seq += 1
                if self._low_power:
                    time.sleep(self._low_power_sleep_s)
            else:
                failures += 1
                if failures >= 100:
                    print("[WARN] USB camera stopped delivering frames, reconnecting")
                    self._release()
                    failures = 0
                time.sleep(0.01)

    def get_frame(self, max_age_s: float = 1.0) -> Optional[np.ndarray]:
        """Return the newest transformed frame, or None if the camera stopped delivering.

        The returned array is shared between callers and marked read-only; copy it before drawing.
        """
        with self._lock:
            if self._latest_frame is None or time.monotonic() - self._latest_t > max_age_s:
                return None
            if self._cached_seq == self._seq and self._cached_frame is not None:
                return self._cached_frame
            raw, seq = self._latest_frame, self._seq
        frame = self._apply_transform(raw)
        frame.flags.writeable = False
        with self._lock:
            if seq >= self._cached_seq:
                self._cached_frame, self._cached_seq = frame, seq
        return frame

    def close(self) -> None:
        self._running = False
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._release()


def analyze_free_path(frame: np.ndarray) -> VisionEstimate:
    """Estimate clearest steering direction from edge/texture clutter in lower ROI."""
    h, w = frame.shape[:2]
    roi = frame[int(h * 0.45) : int(h * 0.92), :]
    gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
    blurred = cv2.GaussianBlur(gray, (5, 5), 0)
    edges = cv2.Canny(blurred, 55, 140)

    third = w // 3
    left = float(np.mean(edges[:, :third]) / 255.0)
    center = float(np.mean(edges[:, third : 2 * third]) / 255.0)
    right = float(np.mean(edges[:, 2 * third :]) / 255.0)

    # Lower edge density means smoother/clearer floor; steer away from higher clutter
    steer_raw = (left - right) * 2.5
    steer_hint = max(-1.0, min(1.0, steer_raw))
    clear_score = max(0.0, min(1.0, 1.0 - center * 3.5))
    return VisionEstimate(
        steer_hint=steer_hint,
        clear_score=clear_score,
        left_clutter=left,
        center_clutter=center,
        right_clutter=right,
    )
