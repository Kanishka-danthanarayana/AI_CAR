"""Fans out every WAV clip played on the car speaker to dashboard browsers (laptop speakers)."""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Optional


class AudioRelay:
    """Keeps the last few clips so long-polling browsers can play them in sync with the car."""

    _MAX_AGE_S = 4.0

    def __init__(self, max_clips: int = 8) -> None:
        self._cond = threading.Condition()
        self._clips: deque[tuple[int, float, bytes, bool]] = deque(maxlen=max_clips)
        self._seq = 0

    @property
    def seq(self) -> int:
        with self._cond:
            return self._seq

    def publish(self, wav: bytes, preempt: bool = False) -> None:
        with self._cond:
            self._seq += 1
            self._clips.append((self._seq, time.monotonic(), wav, bool(preempt)))
            self._cond.notify_all()

    def wait_next_clip(self, after: int, timeout: float = 20.0) -> tuple[int, Optional[bytes], bool]:
        """Return `(seq, wav_or_none, preempt)` newer than `after`, skipping clips too old to sync."""
        with self._cond:
            self._cond.wait_for(lambda: self._seq > after, timeout=timeout)
            now = time.monotonic()
            for seq, t, wav, preempt in self._clips:
                if seq > after and now - t < self._MAX_AGE_S:
                    return seq, wav, preempt
            return self._seq, None, False

    def wait_next(self, after: int, timeout: float = 20.0) -> tuple[int, Optional[bytes]]:
        """Return the first clip newer than `after`, skipping clips too old to still be in sync."""
        seq, wav, _preempt = self.wait_next_clip(after, timeout=timeout)
        return seq, wav
