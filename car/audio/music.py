"""Internet audio/music streaming player using yt-dlp + mpv over ALSA."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
from collections import deque
from typing import Any, Optional

from car.config import detect_alsa_card


_IPC_SOCK = os.path.join(tempfile.gettempdir(), "bumble_mpv.sock")


_CONTENT_TYPES = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "webm": "audio/webm",
    "opus": "audio/ogg",
    "ogg": "audio/ogg",
    "mp3": "audio/mpeg",
    "wav": "audio/wav",
}


class MusicPlayer:
    """Searches and streams songs from the internet to the car speaker and web dashboard."""

    def __init__(self, card_name: str = "sndi2s0", yt_dlp_bin: str = "yt-dlp") -> None:
        self.alsa_device = detect_alsa_card(card_name)
        self.yt_dlp_bin = yt_dlp_bin
        self._lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._generation = 0
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._title: Optional[str] = None
        self._stream_url: Optional[str] = None
        self._stream_headers: dict[str, str] = {}
        self._content_type: str = "audio/mp4"
        self._volume: int = 80
        self._paused: bool = False
        self._tts_ducked: bool = False
        self._paused_pos_s: float = 0.0
        self._queue: deque[str] = deque(maxlen=25)
        self._auto_next_busy: bool = False

    @property
    def available(self) -> bool:
        return bool(shutil.which(self.yt_dlp_bin) or shutil.which("yt-dlp"))

    @property
    def is_playing(self) -> bool:
        with self._lock:
            if self._stream_url is None:
                return False
            if self._paused or self._tts_ducked:
                return True
            if self._proc is None:
                return not shutil.which("mpv")
            return self._proc.poll() is None

    def status(self) -> dict[str, Any]:
        playing = self.is_playing
        with self._lock:
            return {
                "playing": playing,
                "paused": bool(playing and self._paused),
                "title": self._title if playing else None,
                "generation": self._generation if playing else 0,
                "volume": self._volume,
                "queue_len": len(self._queue),
            }

    @property
    def current_title(self) -> Optional[str]:
        with self._lock:
            return self._title if self._stream_url else None

    def enqueue(self, query: str) -> int:
        clean = query.strip()
        if not clean:
            return len(self._queue)
        with self._lock:
            self._queue.append(clean)
            return len(self._queue)

    def pop_queued(self) -> Optional[str]:
        with self._lock:
            return self._queue.popleft() if self._queue else None

    def list_queue(self) -> list[str]:
        with self._lock:
            return list(self._queue)

    def clear_queue(self) -> None:
        with self._lock:
            self._queue.clear()

    def poll_auto_next(self) -> Optional[tuple[bool, str]]:
        """Advance to the next queued song when the current mpv track finishes naturally."""
        with self._lock:
            if (
                self._stream_url is None
                or self._paused
                or self._tts_ducked
                or self._auto_next_busy
                or not self._queue
                or self._proc is None
            ):
                return None
            rc = self._proc.poll()
            if rc is None:
                return None
            next_q = self._queue.popleft()
            self._auto_next_busy = True
        try:
            return self.play(next_q)
        finally:
            with self._lock:
                self._auto_next_busy = False

    def get_stream_info(self, generation: Optional[int] = None) -> Optional[tuple[str, dict[str, str], str, int]]:
        """Return `(url, headers, content_type, generation)` for the active web stream."""
        with self._lock:
            if not self._stream_url:
                return None
            if generation is not None and generation != self._generation:
                return None
            return self._stream_url, dict(self._stream_headers), self._content_type, self._generation

    @staticmethod
    def _ipc_cmd(payload: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not os.path.exists(_IPC_SOCK):
            return None
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(0.35)
                sock.connect(_IPC_SOCK)
                sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
                raw = sock.recv(1024).decode("utf-8", errors="ignore").splitlines()[0]
                return json.loads(raw)
        except Exception:
            return None

    def _spawn_mpv(self, stream_url: str, volume: int, start_s: float = 0.0) -> Optional[subprocess.Popen[bytes]]:
        if not shutil.which("mpv"):
            return None
        try:
            os.unlink(_IPC_SOCK)
        except OSError:
            pass
        cmd = [
            "mpv",
            "--no-video",
            "--really-quiet",
            f"--volume={volume}",
            f"--input-ipc-server={_IPC_SOCK}",
        ]
        if start_s > 0.2:
            cmd.append(f"--start={start_s:.2f}")
        if self.alsa_device:
            # The I2S card is clock-locked to the always-on 16 kHz mic, so play at that rate
            cmd += [f"--audio-device=alsa/{self.alsa_device}", "--audio-samplerate=16000", "--audio-channels=stereo"]
        cmd.append(stream_url)
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def _kill_proc(proc: Optional[subprocess.Popen[bytes]]) -> None:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=1.5)
            except subprocess.TimeoutExpired:
                proc.kill()

    def _capture_pos_and_detach_mpv_locked(self) -> Optional[subprocess.Popen[bytes]]:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            res = self._ipc_cmd({"command": ["get_property", "playback-time"]})
            if isinstance(res, dict) and isinstance(res.get("data"), (int, float)):
                self._paused_pos_s = max(0.0, float(res["data"]))
        self._proc = None
        return proc

    def set_volume(self, volume: int) -> int:
        val = max(0, min(100, int(volume)))
        with self._lock:
            self._volume = val
            running = self._proc is not None and self._proc.poll() is None
        if running:
            self._ipc_cmd({"command": ["set_property", "volume", val]})
        return val

    def adjust_volume(self, delta: int) -> int:
        with self._lock:
            target = self._volume + int(delta)
        return self.set_volume(target)

    def pause(self) -> tuple[bool, str]:
        if not self.is_playing:
            return False, "Nothing is playing right now."
        with self._lock:
            if self._paused:
                return True, "Already paused."
            self._paused = True
            proc = self._capture_pos_and_detach_mpv_locked()
        self._kill_proc(proc)
        return True, "Paused."

    def resume(self) -> tuple[bool, str]:
        with self._lock:
            if not self._stream_url:
                return False, "No song is loaded to resume."
            if not self._paused:
                return True, "Already playing."
            self._paused = False
            url = self._stream_url
            vol = self._volume
            start_s = self._paused_pos_s
            ducked = self._tts_ducked
            proc = None if ducked else self._spawn_mpv(url, vol, start_s=start_s)
            self._proc = proc
        return True, "Resuming."

    def duck_for_tts(self, active: bool) -> None:
        """Temporarily free the shared ALSA device while BUMBLE speaks, then resume."""
        proc_to_kill: Optional[subprocess.Popen[bytes]] = None
        with self._lock:
            if active:
                if self._stream_url and not self._paused and not self._tts_ducked:
                    self._tts_ducked = True
                    proc_to_kill = self._capture_pos_and_detach_mpv_locked()
            else:
                if not self._tts_ducked:
                    return
                self._tts_ducked = False
                if self._stream_url and not self._paused and (self._proc is None or self._proc.poll() is not None):
                    self._proc = self._spawn_mpv(self._stream_url, self._volume, start_s=self._paused_pos_s)
        if proc_to_kill is not None:
            self._kill_proc(proc_to_kill)

    def play(self, query: str) -> tuple[bool, str]:
        """Resolve top audio match via yt-dlp and stream via mpv + web proxy."""
        clean = query.strip()
        if not clean:
            return False, "Please tell me which song to play."
        if not self.available:
            return False, "yt-dlp is not installed."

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
                proc_out = subprocess.run(
                    [
                        yt_bin,
                        "--force-ipv4",
                        "--extractor-retries",
                        "2",
                        "--socket-timeout",
                        "10",
                        "--no-playlist",
                        "--no-warnings",
                        "-f",
                        "bestaudio[ext=m4a]/bestaudio[ext=webm]/bestaudio/best",
                        "-j",
                        target,
                    ],
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=True,
                )
                lines = proc_out.stdout.splitlines()
                if not lines:
                    return False, f"Could not find {clean} right now."
                info = json.loads(lines[0])
                title = str(info.get("title") or clean)
                stream_url = str(info.get("url") or "")
                ext = str(info.get("ext") or "m4a").lower()
                raw_hdrs = info.get("http_headers") or {}
                stream_headers = {str(k): str(v) for k, v in raw_hdrs.items()} if isinstance(raw_hdrs, dict) else {}
                content_type = _CONTENT_TYPES.get(ext, "audio/mp4")
                if not stream_url:
                    return False, f"Could not find audio stream for {clean}."
            except subprocess.TimeoutExpired:
                print(f"[WARN] yt-dlp timed out for {clean!r}")
                return False, f"Sorry, {clean} took too long to look up. Please try again."
            except subprocess.CalledProcessError as exc:
                err_line = (exc.stderr or "").strip().splitlines()[-1:] or [f"exit {exc.returncode}"]
                print(f"[WARN] yt-dlp failed for {clean!r}: {err_line[0]}")
                return False, f"Sorry, I could not find {clean} right now."
            except Exception as exc:
                print(f"[WARN] Music lookup failed for {clean!r}: {exc}")
                return False, f"Sorry, I could not play {clean} right now."

            with self._lock:
                if generation != self._generation:
                    return False, "Superseded by a newer request."
                self._title = title
                self._stream_url = stream_url
                self._stream_headers = stream_headers
                self._content_type = content_type
                self._paused = False
                self._paused_pos_s = 0.0
                self._proc = None if self._tts_ducked else self._spawn_mpv(stream_url, self._volume, start_s=0.0)
        return True, title

    def stop(self) -> None:
        with self._lock:
            self._generation += 1
            proc = self._proc
            self._proc = None
            self._title = None
            self._stream_url = None
            self._stream_headers = {}
            self._paused = False
            self._tts_ducked = False
            self._paused_pos_s = 0.0
        self._kill_proc(proc)
