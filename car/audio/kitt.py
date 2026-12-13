"""KITT-style voice colouring and a synthesized scanner-sweep outro (or a user-supplied outro WAV)."""

from __future__ import annotations

import io
import math
import shutil
import subprocess
import wave
from functools import lru_cache
from pathlib import Path
from typing import Optional

import numpy as np


def read_wav_mono(wav_bytes: bytes) -> tuple[np.ndarray, int]:
    """Return float32 samples in [-1, 1] (first channel) and the sample rate."""
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        rate, ch, width = wf.getframerate(), wf.getnchannels(), wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if width != 2:
        raise ValueError("expected 16-bit WAV")
    x = np.frombuffer(raw[: len(raw) // (2 * ch) * 2 * ch], dtype="<i2").reshape(-1, ch)[:, 0]
    return x.astype(np.float32) / 32768.0, rate


def write_wav_mono(x: np.ndarray, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes((np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes())
    return buf.getvalue()


def kitt_voice_fx(x: np.ndarray, rate: int) -> np.ndarray:
    """Calm male voice -> slightly metallic 'car computer' timbre, like a voice from a dashboard speaker."""
    if x.size == 0:
        return x
    # Remove rumble (subtract a ~140 Hz moving average) so the voice sits forward and crisp
    w = max(1, int(rate / 140.0))
    hp = x - np.convolve(x, np.ones(w, dtype=np.float32) / w, mode="same")
    # No delayed copies (they read as echo); just a faint electronic shimmer and gentle saturation
    t = np.arange(x.size, dtype=np.float32) / rate
    out = hp * (1.0 + 0.04 * np.sin(2.0 * math.pi * 38.0 * t))
    out = np.tanh(out * 1.4) / math.tanh(1.4)
    peak = float(np.max(np.abs(out))) or 1.0
    return (out / peak * 0.85).astype(np.float32)


CUSTOM_OUTRO = Path(__file__).resolve().parent.parent.parent / "config" / "sounds" / "outro.wav"

# Scanner synth parameters: one "vwoom" per light-bar pass
_PASS_S = 0.62        # duration of one sweep (light travels one way)
_PASSES = 4
_PITCH_HZ = 98.0      # buzzy base tone
_CUTOFF_LO = 140.0    # filter closed ("oo")
_CUTOFF_HI = 2600.0   # filter open ("waa")
_RESONANCE = 0.22     # lower = more resonant / vocal


@lru_cache(maxsize=4)
def scanner_outro(rate: int) -> np.ndarray:
    """Synthesized scanner sweep: detuned saw + pulse through a resonant low-pass whose cutoff
    rises and falls once per light-bar pass, giving the classic 'vwoom ... vwoom'."""
    duration_s = _PASS_S * _PASSES + 0.5
    n = int(rate * duration_s)
    t = np.arange(n, dtype=np.float64) / rate

    def saw(freq: float) -> np.ndarray:
        return 2.0 * ((t * freq) % 1.0) - 1.0

    vib = 1.0 + 0.003 * np.sin(2.0 * math.pi * 5.5 * t)
    phase = np.cumsum(_PITCH_HZ * vib) / rate
    pulse = np.where((phase % 1.0) < 0.3, 1.0, -1.0)
    src = 0.45 * saw(_PITCH_HZ * 1.004) + 0.35 * saw(_PITCH_HZ * 0.996) + 0.3 * pulse + 0.25 * saw(_PITCH_HZ * 0.5)

    # Each pass: cutoff swells up then falls back (asymmetric, fast attack / slower release)
    pos = (t % _PASS_S) / _PASS_S
    swell = np.where(pos < 0.35, np.sin(0.5 * math.pi * pos / 0.35), np.cos(0.5 * math.pi * (pos - 0.35) / 0.65)) ** 2
    cutoff = _CUTOFF_LO * (_CUTOFF_HI / _CUTOFF_LO) ** swell
    f = 2.0 * np.sin(math.pi * np.minimum(cutoff, rate / 6.0) / rate)

    # Chamberlin state-variable low-pass (per-sample, cached so it only runs once)
    low = band = 0.0
    out = np.empty(n, dtype=np.float64)
    for i in range(n):
        fi = f[i]
        low += fi * band
        high = src[i] - low - _RESONANCE * band
        band += fi * high
        out[i] = low

    loud = 0.12 + 0.88 * swell
    env = np.clip(np.minimum(t / 0.08, (duration_s - t) / 0.5), 0.0, 1.0)
    sig = np.tanh(out * loud * env * 1.4)
    peak = float(np.max(np.abs(sig))) or 1.0
    return (sig / peak * 0.5).astype(np.float32)


def _convert_custom_outro() -> None:
    """Turn config/sounds/outro.<mp3|ogg|m4a|flac|...> into outro.wav once, using mpv."""
    if CUSTOM_OUTRO.exists() or not shutil.which("mpv"):
        return
    sources = [p for p in CUSTOM_OUTRO.parent.glob("outro.*") if p.suffix.lower() != ".wav"]
    if not sources:
        return
    raw = CUSTOM_OUTRO.with_suffix(".raw")
    rate = 22050
    try:
        # Raw PCM, because mpv's WAV header (WAVE_FORMAT_EXTENSIBLE) is unreadable by Python's wave module
        subprocess.run(
            ["mpv", "--no-video", "--really-quiet", "--ao=pcm", "--ao-pcm-waveheader=no", f"--ao-pcm-file={raw}",
             "--audio-format=s16", "--audio-channels=mono", f"--audio-samplerate={rate}", str(sources[0])],
            check=False,
            timeout=60,
        )
        pcm = raw.read_bytes() if raw.exists() else b""
        if len(pcm) >= 2:
            x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
            CUSTOM_OUTRO.write_bytes(write_wav_mono(x, rate))
    finally:
        raw.unlink(missing_ok=True)


def _custom_outro(rate: int) -> Optional[np.ndarray]:
    """A user-supplied sound at config/sounds/outro.* replaces the synthesized sweep."""
    try:
        _convert_custom_outro()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[WARN] Could not convert custom outro sound: {exc}")
    try:
        x, src_rate = read_wav_mono(CUSTOM_OUTRO.read_bytes())
    except (OSError, wave.Error, EOFError, ValueError):
        return None
    if src_rate != rate and x.size > 1:
        x = np.interp(np.arange(0, x.size - 1, src_rate / rate), np.arange(x.size), x).astype(np.float32)
    return x


def outro_samples(rate: int) -> np.ndarray:
    custom = _custom_outro(rate)
    return custom if custom is not None else scanner_outro(rate)


def outro_wav(rate: int = 22050) -> bytes:
    return write_wav_mono(outro_samples(rate), rate)


def kitt_render(wav_bytes: bytes, outro: bool = True) -> bytes:
    """Apply the KITT voice colour to a TTS clip and optionally append the scanner sound."""
    try:
        x, rate = read_wav_mono(wav_bytes)
    except (wave.Error, EOFError, ValueError):
        return wav_bytes
    voice = kitt_voice_fx(x, rate)
    if outro:
        voice = np.concatenate([voice, np.zeros(int(rate * 0.15), np.float32), outro_samples(rate)])
    return write_wav_mono(voice, rate)
