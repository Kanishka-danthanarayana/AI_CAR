"""I2S microphone capture, tone synthesis, and offline Piper / espeak-ng TTS."""

from __future__ import annotations

import io
import math
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import wave
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np

from car.audio.kitt import kitt_render, outro_wav
from car.config import detect_alsa_card


class _PiperServer:
    """Keeps one Piper process loaded so each utterance skips the ~2 s model load."""

    def __init__(self, piper_bin: Path, piper_model: Path, extra_args: tuple[str, ...] = ()) -> None:
        self._bin = piper_bin
        self._model = piper_model
        self._extra_args = list(extra_args)
        self._out_dir = Path(tempfile.mkdtemp(prefix="piper_"))
        self._proc: Optional[subprocess.Popen[str]] = None

    def _ensure(self) -> subprocess.Popen[str]:
        if self._proc is None or self._proc.poll() is not None:
            self._proc = subprocess.Popen(
                [str(self._bin), "--model", str(self._model), "--output_dir", str(self._out_dir), "-q",
                 *self._extra_args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                bufsize=1,
            )
        return self._proc

    def synthesize(self, text: str) -> Optional[bytes]:
        """Return WAV bytes for one line of text (caller must serialize calls)."""
        proc = self._ensure()
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.write(" ".join(text.split()) + "\n")
            proc.stdin.flush()
            wav_path = Path(proc.stdout.readline().strip())
        except (BrokenPipeError, OSError):
            self.close()
            return None
        if not wav_path.name or not wav_path.is_file():
            return None
        try:
            return wav_path.read_bytes()
        finally:
            wav_path.unlink(missing_ok=True)

    def close(self) -> None:
        if self._proc is not None:
            try:
                self._proc.kill()
                self._proc.wait(timeout=1.0)
            except (OSError, subprocess.TimeoutExpired):
                pass
            self._proc = None
        shutil.rmtree(self._out_dir, ignore_errors=True)


@lru_cache(maxsize=32)
def _tone_wav(sample_rate: int, freq_hz: float, duration_s: float, volume: float) -> bytes:
    n = int(sample_rate * duration_s)
    i = np.arange(n, dtype=np.float32)
    fade = np.minimum(1.0, np.minimum(i / 160.0, (n - i) / 160.0))
    amp = 32767.0 * max(0.0, min(1.0, volume))
    mono = (amp * fade * np.sin(2.0 * math.pi * freq_hz * i / sample_rate)).astype("<i2")
    stereo = np.repeat(mono, 2)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(stereo.tobytes())
    return buf.getvalue()


def _resample_wav(wav_bytes: bytes, rate: int) -> bytes:
    """Convert a 16-bit WAV to `rate` Hz stereo; the I2S card shares one clock with the running mic,
    so playback must use the mic's sample rate."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            src_rate, ch, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError):
        return wav_bytes
    if width != 2 or (src_rate == rate and ch == 2):
        return wav_bytes
    x = np.frombuffer(raw[: len(raw) // (2 * ch) * 2 * ch], dtype="<i2").reshape(-1, ch).astype(np.float32)
    if src_rate != rate and len(x) > 1:
        t = np.arange(0, len(x) - 1, src_rate / rate)
        x = np.stack([np.interp(t, np.arange(len(x)), x[:, c]) for c in range(ch)], axis=1)
    stereo = np.repeat(x[:, :1], 2, axis=1) if ch == 1 else x[:, :2]
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(rate)
        out.writeframes(np.clip(stereo, -32768, 32767).astype("<i2").tobytes())
    return buf.getvalue()


class VoiceIO:
    """Handles playback (MAX98357A) and recording (I2S mic) on ALSA `sndi2s0`."""

    def __init__(
        self,
        card_name: str = "sndi2s0",
        sample_rate: int = 16000,
        piper_bin: Optional[str | Path] = None,
        piper_model: Optional[str | Path] = None,
        on_speaking: Optional[Callable[[bool], None]] = None,
        style: str = "default",
        outro: bool = False,
    ) -> None:
        self.sample_rate = sample_rate
        self.style = style
        self.outro = outro
        self.alsa_device: Optional[str] = detect_alsa_card(card_name)
        self.piper_bin = Path(piper_bin) if piper_bin else None
        self.piper_model = Path(piper_model) if piper_model else None
        self.on_speaking = on_speaking
        self._aplay = shutil.which("aplay")
        self._espeak = shutil.which("espeak-ng")
        self._audio_lock = threading.Lock()
        self._tts_lock = threading.Lock()
        self._play_proc: Optional[subprocess.Popen[bytes]] = None
        self._stop_event = threading.Event()
        self._output_listeners: list[Callable[[bytes], None]] = []
        self.piper_available = bool(
            self.piper_bin
            and self.piper_model
            and self.piper_bin.exists()
            and self.piper_model.exists()
        )
        self._piper: Optional[_PiperServer] = None
        if self.piper_available:
            assert self.piper_bin is not None and self.piper_model is not None
            extra = ("--length_scale", "1.08", "--sentence_silence", "0.25") if style == "kitt" else ()
            self._piper = _PiperServer(self.piper_bin, self.piper_model, extra)

    @property
    def available(self) -> bool:
        return self.alsa_device is not None

    def _aplay_cmd(self) -> list[str]:
        cmd = [self._aplay or "aplay", "-q"]
        if self.alsa_device:
            cmd.extend(["-D", self.alsa_device])
        return cmd

    def add_output_listener(self, listener: Callable[[bytes], None]) -> None:
        """Receive a copy of every WAV clip at the moment it starts playing on the car speaker."""
        self._output_listeners.append(listener)

    def stop_speaking(self) -> None:
        """Immediately stop any active TTS playback or pending streamed sentences."""
        self._stop_event.set()
        proc = self._play_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def play_wav_bytes(self, wav_bytes: bytes, blocking: bool = True) -> bool:
        """Play WAV audio. With blocking=False, skip (return False) if the speaker is busy."""
        if not self._aplay:
            return False
        if not self._audio_lock.acquire(blocking=blocking):
            return False
        self._stop_event.clear()
        try:
            if self.on_speaking:
                self.on_speaking(True)
            for listener in self._output_listeners:
                try:
                    listener(wav_bytes)
                except Exception as exc:
                    print(f"[WARN] Audio output listener failed: {exc}")
            pcm_wav = _resample_wav(wav_bytes, self.sample_rate)
            proc = subprocess.Popen(
                self._aplay_cmd(),
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._play_proc = proc
            assert proc.stdin is not None
            try:
                proc.stdin.write(pcm_wav)
                proc.stdin.close()
            except BrokenPipeError:
                pass
            while proc.poll() is None:
                if self._stop_event.is_set():
                    proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                    break
                try:
                    proc.wait(timeout=0.05)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            self._play_proc = None
            if self.on_speaking:
                self.on_speaking(False)
            self._audio_lock.release()
        return True

    def play_tone(self, freq_hz: float = 880.0, duration_s: float = 0.18, volume: float = 0.25) -> None:
        self.play_wav_bytes(_tone_wav(self.sample_rate, float(freq_hz), float(duration_s), float(volume)))

    def beep_async(self, freq_hz: float = 880.0, duration_s: float = 0.12, volume: float = 0.25) -> None:
        """Fire-and-forget tone for real-time loops; dropped if the speaker is already busy."""
        if not self.available or self._audio_lock.locked():
            return
        wav = _tone_wav(self.sample_rate, float(freq_hz), float(duration_s), float(volume))
        threading.Thread(target=self.play_wav_bytes, args=(wav, False), daemon=True).start()

    def _synthesize(self, text: str, outro: bool) -> Optional[bytes]:
        wav: Optional[bytes] = None
        with self._tts_lock:
            if self._piper is not None:
                wav = self._piper.synthesize(text)
            if wav is None and self._espeak:
                tts = subprocess.run(
                    [self._espeak, "-s", "155", "-p", "55", "--stdout", text],
                    capture_output=True,
                    check=False,
                )
                if tts.returncode == 0 and tts.stdout:
                    wav = tts.stdout
        if wav and self.style == "kitt":
            wav = kitt_render(wav, outro=outro)
        return wav

    def speak(self, text: str) -> None:
        """Offline speech synthesis via Piper neural TTS (or espeak-ng fallback)."""
        clean = text.strip()
        if not clean or not self._aplay:
            return
        self._stop_event.clear()
        wav = self._synthesize(clean, outro=self.outro)
        if wav and not self._stop_event.is_set():
            self.play_wav_bytes(wav)

    def speak_stream(self, sentences: Iterable[str]) -> None:
        """Speak sentences as they arrive (e.g. from a streaming LLM), synthesizing the next while one plays."""
        if not self._aplay:
            for _ in sentences:
                pass
            return
        self._stop_event.clear()
        wavs: "queue.Queue[Optional[bytes]]" = queue.Queue(maxsize=3)

        def synth() -> None:
            try:
                for sentence in sentences:
                    if self._stop_event.is_set():
                        break
                    wav = self._synthesize(sentence, outro=False)
                    if wav and not self._stop_event.is_set():
                        wavs.put(wav)
            except Exception as exc:
                print(f"[WARN] Streaming speech failed: {exc}")
            finally:
                wavs.put(None)

        threading.Thread(target=synth, name="tts-stream", daemon=True).start()
        spoke = False
        while (wav := wavs.get()) is not None:
            if self._stop_event.is_set():
                continue
            self.play_wav_bytes(wav)
            spoke = not self._stop_event.is_set()
        if spoke and self.style == "kitt" and self.outro and not self._stop_event.is_set():
            self.play_wav_bytes(outro_wav())

    def close(self) -> None:
        if self._piper is not None:
            self._piper.close()
            self._piper = None

    def record_wav(self, duration_s: float = 2.0, out_path: Optional[str] = None) -> Optional[float]:
        """Record from the I2S mic and return normalized RMS level in [0.0, 1.0]."""
        if not shutil.which("arecord") or not self.alsa_device:
            return None
        if out_path is None:
            out_path = os.path.join(tempfile.gettempdir(), "mic_test.wav")
        secs = max(1, int(round(duration_s)))
        res = subprocess.run(
            [
                "arecord",
                "-q",
                "-D",
                self.alsa_device,
                "-f",
                "S32_LE",
                "-c",
                "2",
                "-r",
                str(self.sample_rate),
                "-d",
                str(secs),
                out_path,
            ],
            check=False,
        )
        if res.returncode != 0:
            return None

        with wave.open(out_path, "rb") as wf:
            raw = wf.readframes(wf.getnframes())
        if len(raw) < 4:
            return 0.0
        samples = np.frombuffer(raw[: len(raw) // 8 * 8], dtype="<i4")[::2].astype(np.float64) / 2147483648.0
        if samples.size == 0:
            return 0.0
        return float(math.sqrt(np.mean(samples * samples)))
