"""Internet audio/music streaming player using yt-dlp + mpv over ALSA."""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from typing import Any, Optional

from car.config import detect_alsa_card


class MusicPlayer:
    """Searches and streams songs from the internet to the MAX98357A speaker."""

    def __init__(self, card_name: str = "sndi2s0", yt_dlp_bin: str = "yt-dlp") -> None:
        self.alsa_device = detect_alsa_card(card_name)
        self.yt_dlp_bin = yt_dlp_bin
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._generation = 0
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._title: Optional[str] = None
        self._volume: int = 80

    @property
    def available(self) -> bool:
        return bool(shutil.which("mpv") and (shutil.which(self.yt_dlp_bin) or shutil.which("yt-dlp")))

    @property
    def is_playing(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def status(self) -> dict[str, Any]:
        playing = self.is_playing
        with self._lock:
            return {
                "playing": playing,
                "title": self._title if playing else None,
                "volume": self._volume,
            }

    def play(self, query: str) -> tuple[bool, str]:
        """Resolve top audio match via yt-dlp and stream via mpv."""
        clean = query.strip()
        if not clean:
            return False, "Please tell me which song to play."
        if not shutil.which("mpv"):
            return False, "mpv player is not installed."

        self.stop()
        with self._lock:
            self._generation += 1
            generation = self._generation
        yt_bin = self.yt_dlp_bin if shutil.which(self.yt_dlp_bin) else "yt-dlp"
        target = clean if clean.startswith(("http://", "https://")) else f"ytsearch1:{clean}"

        # Only one yt-dlp lookup at a time; a newer request or stop() supersedes this one
        with self._play_lock:
            if generation != self._generation:
                return False, "Superseded by a newer request."
            try:
                info_raw = subprocess.check_output(
                    [yt_bin, "--no-playlist", "-f", "bestaudio/best", "-j", target],
                    text=True,
                    timeout=20,
                    stderr=subprocess.DEVNULL,
                ).splitlines()[0]
                info = json.loads(info_raw)
                title = str(info.get("title") or clean)
                stream_url = str(info.get("url") or "")
                if not stream_url:
                    return False, f"Could not find audio stream for {clean}."
            except Exception as exc:
                return False, f"Failed to find '{clean}': {exc}"

            cmd = ["mpv", "--no-video", "--really-quiet", f"--volume={self._volume}"]
            if self.alsa_device:
                # The I2S card is clock-locked to the always-on 16 kHz mic, so play at that rate
                cmd += [f"--audio-device=alsa/{self.alsa_device}", "--audio-samplerate=16000", "--audio-channels=stereo"]
            cmd.append(stream_url)

            with self._lock:
                if generation != self._generation:
                    return False, "Superseded by a newer request."
                self._title = title
                self._proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True, title

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            proc = self._proc
            self._proc = None
            self._title = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()
