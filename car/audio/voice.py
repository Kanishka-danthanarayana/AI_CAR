"""I2S microphone capture, tone synthesis, and offline Piper / espeak-ng TTS."""

from __future__ import annotations

import inspect
import io
import math
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np

from car.audio.kitt import kitt_render, outro_wav
from car.config import detect_alsa_card


class _KokoroServer:
    """Expressive offline neural TTS using Kokoro-82M INT8 ONNX pinned to 2 big cores."""

    def __init__(
        self,
        model_path: Path,
        voices_path: Path,
        voice: str = "am_michael",
        speed: float = 1.05,
    ) -> None:
        import onnxruntime as ort
        from kokoro_onnx import Kokoro

        self.voice = voice
        self.speed = float(speed)
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        so.inter_op_num_threads = 1
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        sess = ort.InferenceSession(str(model_path), sess_options=so, providers=["CPUExecutionProvider"])
        self._kokoro = Kokoro.from_session(sess, str(voices_path))
        self._cache: dict[str, bytes] = {}

    def set_voice(self, voice: str) -> None:
        clean = voice.strip()
        if clean and clean != self.voice:
            self.voice = clean
            self._cache.clear()

    def synthesize(self, text: str) -> Optional[bytes]:
        key = " ".join(text.split())
        if not key:
            return None
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        samples, sr = self._kokoro.create(key, voice=self.voice, speed=self.speed, lang="en-us")
        if len(samples) == 0:
            return None
        pcm16 = np.clip(samples * 32767.0, -32768, 32767).astype("<i2")
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(int(sr))
            wf.writeframes(pcm16.tobytes())
        wav = buf.getvalue()
        if len(key) <= 60:
            if len(self._cache) >= 32:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = wav
        return wav

    def close(self) -> None:
        self._cache.clear()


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


@lru_cache(maxsize=4)
def _alert_chime_wav(sample_rate: int) -> bytes:
    """Two-tone attention chime (880 Hz -> 1175 Hz) plus brief pause for spoken alerts."""
    parts = [
        _tone_wav(sample_rate, 880.0, 0.11, 0.35),
        _tone_wav(sample_rate, 0.0, 0.05, 0.0),
        _tone_wav(sample_rate, 1175.0, 0.14, 0.35),
        _tone_wav(sample_rate, 0.0, 0.09, 0.0),
    ]
    return _concat_wavs(parts, sample_rate)


def _concat_wavs(wavs: list[bytes], sample_rate: int) -> bytes:
    """Concatenate WAV clips converted to stereo `sample_rate` Hz 16-bit PCM."""
    frames: list[bytes] = []
    for w in wavs:
        if not w:
            continue
        pcm = _resample_wav(w, sample_rate)
        try:
            with wave.open(io.BytesIO(pcm), "rb") as wf:
                frames.append(wf.readframes(wf.getnframes()))
        except (wave.Error, EOFError):
            pass
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(b"".join(frames))
    return buf.getvalue()


def _slice_pcm_wav(pcm_wav: bytes, offset_bytes: int, sample_rate: int) -> bytes:
    """Wrap the remaining 16-bit stereo PCM bytes from `offset_bytes` in a valid WAV header."""
    try:
        with wave.open(io.BytesIO(pcm_wav), "rb") as wf:
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, EOFError):
        return pcm_wav
    aligned = max(0, (int(offset_bytes) // 4) * 4)
    if aligned >= len(raw):
        return b""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        out.writeframes(raw[aligned:])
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
        kokoro_model: Optional[str | Path] = None,
        kokoro_voices: Optional[str | Path] = None,
        kokoro_voice: str = "am_michael",
        kokoro_speed: float = 1.05,
    ) -> None:
        self.sample_rate = sample_rate
        self.style = style
        self.outro = outro
        self.alsa_device: Optional[str] = detect_alsa_card(card_name)
        self.piper_bin = Path(piper_bin) if piper_bin else None
        self.piper_model = Path(piper_model) if piper_model else None
        self.kokoro_model = Path(kokoro_model) if kokoro_model else None
        self.kokoro_voices = Path(kokoro_voices) if kokoro_voices else None
        self.on_speaking = on_speaking
        self._aplay = shutil.which("aplay")
        self._espeak = shutil.which("espeak-ng")
        self._audio_lock = threading.Lock()
        self._tts_lock = threading.Lock()
        self._play_proc: Optional[subprocess.Popen[bytes]] = None
        self._stop_event = threading.Event()
        self._preempt_cond = threading.Condition()
        self._preempt_depth = 0
        self._preempt_event = threading.Event()
        self._speaking_lock = threading.Lock()
        self._speaking_refs = 0
        self._output_listeners: list[Callable[..., None]] = []
        self.piper_available = bool(
            self.piper_bin
            and self.piper_model
            and self.piper_bin.exists()
            and self.piper_model.exists()
        )
        self._piper: Optional[_PiperServer] = None
        self._kokoro: Optional[_KokoroServer] = None
        self.kokoro_available = False
        if (
            self.kokoro_model is not None
            and self.kokoro_voices is not None
            and self.kokoro_model.exists()
            and self.kokoro_voices.exists()
        ):
            try:
                self._kokoro = _KokoroServer(
                    self.kokoro_model,
                    self.kokoro_voices,
                    voice=kokoro_voice,
                    speed=kokoro_speed,
                )
                self.kokoro_available = True
                print(f"Offline voice engine active: Kokoro-82M INT8 ({kokoro_voice}).")
                threading.Thread(target=self._prewarm, daemon=True).start()
            except Exception as exc:
                print(f"[WARN] Kokoro TTS unavailable, falling back to Piper: {exc}")
                self._kokoro = None
        if self._kokoro is None and self.piper_available:
            assert self.piper_bin is not None and self.piper_model is not None
            extra = ("--length_scale", "1.08", "--sentence_silence", "0.25") if style == "kitt" else ()
            self._piper = _PiperServer(self.piper_bin, self.piper_model, extra)

    @staticmethod
    def _pin_big_cores() -> None:
        try:
            avail = os.sched_getaffinity(0)
            big = {c for c in (6, 7) if c in avail}
            if big:
                os.sched_setaffinity(0, big)
        except OSError:
            pass

    def _prewarm(self) -> None:
        self._pin_big_cores()
        for phrase in ("Yes, I'm listening.", "Paused.", "Resuming."):
            try:
                with self._tts_lock:
                    if self._kokoro is not None:
                        self._kokoro.synthesize(phrase)
            except Exception:
                break

    @property
    def available(self) -> bool:
        return self.alsa_device is not None

    def _aplay_cmd(self) -> list[str]:
        cmd = [self._aplay or "aplay", "-q"]
        if self.alsa_device:
            cmd.extend(["-D", self.alsa_device])
        return cmd

    def add_output_listener(self, listener: Callable[..., None]) -> None:
        """Receive a copy of every WAV clip at the moment it starts playing on the car speaker."""
        self._output_listeners.append(listener)

    def _notify_listeners(self, wav_bytes: bytes, preempt: bool = False) -> None:
        for listener in self._output_listeners:
            try:
                if len(inspect.signature(listener).parameters) >= 2:
                    listener(wav_bytes, preempt)
                else:
                    listener(wav_bytes)
            except Exception as exc:
                print(f"[WARN] Audio output listener failed: {exc}")

    def _acquire_speaking_ref(self) -> None:
        with self._speaking_lock:
            self._speaking_refs += 1
            first = self._speaking_refs == 1
        if first and self.on_speaking:
            self.on_speaking(True)

    def _release_speaking_ref(self) -> None:
        with self._speaking_lock:
            self._speaking_refs = max(0, self._speaking_refs - 1)
            last = self._speaking_refs == 0
        if last and self.on_speaking:
            self.on_speaking(False)

    def stop_speaking(self) -> None:
        """Immediately stop any active TTS playback or pending streamed sentences."""
        self._stop_event.set()
        with self._preempt_cond:
            self._preempt_cond.notify_all()
        proc = self._play_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except OSError:
                pass

    def _run_aplay(
        self,
        pcm_wav: bytes,
        preempt: bool = False,
        interrupt_on_preempt: bool = True,
        respect_stop: bool = True,
    ) -> tuple[bool, float]:
        """Play `pcm_wav` synchronously on ALSA; returns `(preempted, played_seconds)`."""
        if not self._aplay or not pcm_wav:
            return False, 0.0
        self._notify_listeners(pcm_wav, preempt=preempt)
        proc = subprocess.Popen(
            self._aplay_cmd(),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self._play_proc = proc
        started_t = time.monotonic()
        preempted = False
        assert proc.stdin is not None
        try:
            proc.stdin.write(pcm_wav)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        while proc.poll() is None:
            if respect_stop and self._stop_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            if interrupt_on_preempt and self._preempt_event.is_set():
                preempted = True
                proc.terminate()
                try:
                    proc.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                break
            try:
                proc.wait(timeout=0.03)
            except subprocess.TimeoutExpired:
                pass
        if interrupt_on_preempt and self._preempt_event.is_set() and not (respect_stop and self._stop_event.is_set()):
            preempted = True
        self._play_proc = None
        return preempted, max(0.0, time.monotonic() - started_t)

    def play_wav_bytes(self, wav_bytes: bytes, blocking: bool = True) -> bool:
        """Play WAV audio. Supports pausing for priority alerts and resuming from the paused offset."""
        if not self._aplay:
            return False
        pcm_full = _resample_wav(wav_bytes, self.sample_rate)
        offset_bytes = 0
        bytes_per_sec = self.sample_rate * 4  # 16-bit stereo
        self._stop_event.clear()
        self._acquire_speaking_ref()
        try:
            while not self._stop_event.is_set():
                if not blocking and (self._preempt_depth > 0 or self._audio_lock.locked()):
                    return False
                with self._preempt_cond:
                    while self._preempt_depth > 0 and not self._stop_event.is_set():
                        self._preempt_cond.wait(timeout=0.2)
                if self._stop_event.is_set():
                    break
                clip = _slice_pcm_wav(pcm_full, offset_bytes, self.sample_rate) if offset_bytes > 0 else pcm_full
                if not clip:
                    break
                if not self._audio_lock.acquire(blocking=blocking):
                    return False
                try:
                    if self._preempt_event.is_set():
                        continue
                    preempted, played_s = self._run_aplay(clip, preempt=False, interrupt_on_preempt=True)
                finally:
                    self._audio_lock.release()
                if not preempted:
                    break
                # Rewind slightly (60 ms) so the resumed word starts cleanly after the alert
                offset_bytes += max(0, int((played_s - 0.06) * bytes_per_sec))
        finally:
            self._release_speaking_ref()
        return True

    def speak_priority(self, text: str, alert_sound: bool = True) -> None:
        """Pause any ongoing normal speech, play alert sound + alert text, then let normal speech resume."""
        clean = text.strip()
        if not clean or not self._aplay:
            return
        wav = self._synthesize(clean, outro=False)
        if not wav:
            return
        clips = [_alert_chime_wav(self.sample_rate), wav] if alert_sound else [wav]
        combined = _concat_wavs(clips, self.sample_rate)
        self._acquire_speaking_ref()
        with self._preempt_cond:
            self._preempt_depth += 1
            self._preempt_event.set()
            proc = self._play_proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        try:
            with self._audio_lock:
                self._run_aplay(combined, preempt=True, interrupt_on_preempt=False, respect_stop=False)
        finally:
            with self._preempt_cond:
                self._preempt_depth = max(0, self._preempt_depth - 1)
                if self._preempt_depth == 0:
                    self._preempt_event.clear()
                    self._preempt_cond.notify_all()
            self._release_speaking_ref()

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
            if self._kokoro is not None:
                try:
                    wav = self._kokoro.synthesize(text)
                except Exception as exc:
                    print(f"[WARN] Kokoro synthesis failed, falling back to Piper: {exc}")
            if wav is None and self._piper is None and self.piper_available:
                assert self.piper_bin is not None and self.piper_model is not None
                extra = ("--length_scale", "1.08", "--sentence_silence", "0.25") if self.style == "kitt" else ()
                self._piper = _PiperServer(self.piper_bin, self.piper_model, extra)
            if wav is None and self._piper is not None:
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
        """Offline expressive speech synthesis via Kokoro-82M (with Piper / espeak-ng fallback)."""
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
            self._pin_big_cores()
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
        if self._kokoro is not None:
            self._kokoro.close()
            self._kokoro = None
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
