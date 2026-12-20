"""Offline speech-to-text: Vosk detects where each spoken phrase ends, Whisper transcribes it accurately."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from car.config import detect_alsa_card

try:
    from vosk import KaldiRecognizer, Model, SetLogLevel
except ImportError:
    KaldiRecognizer = None  # type: ignore[assignment]
    Model = None  # type: ignore[assignment]
    SetLogLevel = None  # type: ignore[assignment]

try:
    from faster_whisper import WhisperModel
except ImportError:
    WhisperModel = None  # type: ignore[assignment]


Transcript = Callable[[str], None]

# Words Whisper tends to invent for silence or noise
def _collapse_repeat(text: str) -> str:
    """Whisper tiny often doubles a short utterance ("stop moving, stop moving"); keep one copy."""
    parts = [p.strip() for p in re.split(r"[.!?,;]+\s*", text) if p.strip()]
    if len(parts) >= 2 and len({re.sub(r"[^a-z ]", "", p.lower()).strip() for p in parts}) == 1:
        return parts[0]
    return text


def _is_loop_hallucination(text: str) -> bool:
    """Reject Whisper runaway repetition loops like "I can't do it, I can't do it, ..."."""
    words = re.findall(r"[a-z']+", text.lower())
    if len(words) < 6:
        return False
    for span in (1, 2, 3, 4, 5):
        if len(words) < span * 3:
            continue
        counts: dict[tuple[str, ...], int] = {}
        for i in range(len(words) - span + 1):
            ng = tuple(words[i : i + span])
            counts[ng] = counts.get(ng, 0) + 1
            if counts[ng] >= 4:
                return True
        # Also catch 3 back-to-back exact repeats of a 2-5 word phrase
        if span >= 2:
            for i in range(len(words) - span * 3 + 1):
                if words[i : i + span] == words[i + span : i + span * 2] == words[i + span * 2 : i + span * 3]:
                    return True
    return False


_WHISPER_HALLUCINATIONS = frozenset({
    "you", "thank you", "thanks", "thanks for watching", "thank you for watching", "bye", "subscribe",
    "please subscribe", "thank you very much", "okay", "so",
})
_WHISPER_PROMPT = (
    "Spoken English command or question for assistant Bee: "
    "Bee, hey Bee, okay Bee, Bee play a song, Bee play another song, "
    "Bee play a Sinhala song, Bee play a Sri Lankan song, Bee play Kasun Kalhara, "
    "Bee pause the song, Bee resume the music, Bee stop the music, "
    "Bee open the door, Bee close the door, Bee follow me, "
    "Bee turn on the light, Bee turn off the fan, Bee what can you see."
)

_WAKE_GREETING = r"(?:hey|hi|hello|ok|okay|yo|dear)"
_WAKE_MISHEAR_GREETING = r"(?:try|high|my|by|aye)"
_WAKE_PREFIX_RE = re.compile(
    rf"^(?:"
    rf"(?:{_WAKE_GREETING}\s*,?\s+)+(?:bee|bea|be|b)(?:\s*[,:;!?.]+\s*|\s+|$)"
    rf"|(?:{_WAKE_MISHEAR_GREETING}\s*,?\s+)(?:bee|bea)(?:\s*[,:;!?.]+\s*|\s+|$)"
    rf"|(?:bee|bea)(?:['’]s)?(?:\s*[,:;!?.]+\s*|\s+|$)"
    rf"|(?:be|b)\s*[,:;!?]+\s*"
    rf")",
    re.IGNORECASE,
)
_WAKE_SUFFIX_RE = re.compile(
    rf"(?:\s*[,:;]+\s*(?:(?:{_WAKE_GREETING})\s*,?\s+)?(?:bee|bea|be|b)"
    rf"|\s+(?:(?:{_WAKE_GREETING})\s*,?\s+)?(?:bee|bea))\s*[.!?,;:]*$",
    re.IGNORECASE,
)


def extract_wake_command(text: str) -> Optional[str]:
    """Return the command with wake word `Bee` stripped, or None if not addressed to Bee."""
    clean = text.strip()
    if not clean:
        return None
    m = _WAKE_PREFIX_RE.match(clean)
    if m:
        return clean[m.end():].strip(" ,:;")
    m = _WAKE_SUFFIX_RE.search(clean)
    if m:
        return clean[:m.start()].strip(" ,:;")
    return None


class _PhraseStream:
    """One audio source (car mic or laptop mic): Vosk endpointing plus the raw audio of the current phrase."""

    _MAX_PHRASE_S = 15.0
    _LEADIN_S = 0.6
    _SPEECH_RMS_THRESHOLD = 0.0045

    def __init__(self, listener: "VoskListener", on_transcript: Transcript) -> None:
        self._listener = listener
        self._on_transcript = on_transcript
        self._rec = KaldiRecognizer(listener._model, listener.sample_rate)
        self._chunks: list[bytes] = []
        self._bytes = 0
        self._in_speech = False
        self._quiet_chunks = 0
        self._max_bytes = int(listener.sample_rate * 2 * self._MAX_PHRASE_S)
        self._leadin_bytes = int(listener.sample_rate * 2 * self._LEADIN_S)

    def reset(self) -> None:
        self._rec.Reset()
        self._chunks.clear()
        self._bytes = 0
        self._in_speech = False
        self._quiet_chunks = 0

    @staticmethod
    def _chunk_rms(pcm16: bytes) -> float:
        if len(pcm16) < 2:
            return 0.0
        x = np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        return float(np.sqrt(np.mean(x * x)))

    def accept(self, pcm16: bytes) -> None:
        rms = self._chunk_rms(pcm16)
        if not self._in_speech:
            self._chunks.append(pcm16)
            self._bytes += len(pcm16)
            if rms < self._SPEECH_RMS_THRESHOLD:
                # Silence gate: skip Vosk Kaldi decode during quiet room idle to save CPU/battery
                while self._bytes > self._leadin_bytes and len(self._chunks) > 1:
                    self._bytes -= len(self._chunks.pop(0))
                return
            self._in_speech = True
            self._quiet_chunks = 0
            # Replay pre-roll chunks into Vosk so the start of "Bee" is never clipped
            for pre in self._chunks[:-1]:
                self._rec.AcceptWaveform(pre)
        else:
            self._chunks.append(pcm16)
            self._bytes += len(pcm16)
            self._quiet_chunks = self._quiet_chunks + 1 if rms < self._SPEECH_RMS_THRESHOLD else 0

        if self._rec.AcceptWaveform(pcm16):
            text = str(json.loads(self._rec.Result()).get("text", "")).strip()
            audio = b"".join(self._chunks)
            self._chunks.clear()
            self._bytes = 0
            self._in_speech = False
            self._quiet_chunks = 0
            if text:
                self._listener._phrase_done(text, audio, self._on_transcript)
            return
        # Reset back to low-power silence gate if speaker stopped without emitting final result
        partial = str(json.loads(self._rec.PartialResult()).get("partial", "")).strip()
        if not partial and self._quiet_chunks >= 6:
            self._in_speech = False
            self._quiet_chunks = 0
        cap = self._max_bytes if partial else self._leadin_bytes
        while self._bytes > cap and len(self._chunks) > 1:
            self._bytes -= len(self._chunks.pop(0))


class VoskListener:
    """Streams audio from `sndi2s0` (S32_LE stereo -> S16_LE mono) and remote mics into the recognizer."""

    def __init__(
        self,
        model_dir: str | Path,
        on_transcript: Transcript,
        card_name: str = "sndi2s0",
        sample_rate: int = 16000,
        whisper_model_dir: Optional[str | Path] = None,
        fast_check: Optional[Callable[[str], bool]] = None,
    ) -> None:
        self.model_dir = Path(model_dir)
        self.on_transcript = on_transcript
        self._fast_check = fast_check
        self.sample_rate = sample_rate
        self.alsa_device = detect_alsa_card(card_name)
        self.local_mic = bool(self.alsa_device and shutil.which("arecord"))
        self._model: Optional[object] = None
        self._running = False
        self._muted = False
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._thread: Optional[threading.Thread] = None
        self._remote_lock = threading.Lock()
        self._remote: Optional[_PhraseStream] = None
        self._remote_last_t = 0.0
        self._remote_unmute_t = 0.0

        self._whisper_dir = Path(whisper_model_dir) if whisper_model_dir else None
        self._whisper: Optional[object] = None
        self._whisper_thread: Optional[threading.Thread] = None
        self._whisper_jobs: "queue.Queue[tuple[bytes, str, Transcript]]" = queue.Queue(maxsize=4)

        if Model is not None and self.model_dir.exists():
            if SetLogLevel is not None:
                SetLogLevel(-1)
            self._model = Model(str(self.model_dir))

    @property
    def available(self) -> bool:
        return self._model is not None

    @property
    def whisper_active(self) -> bool:
        return self._whisper is not None

    # Laptop speakers finish playing slightly after the car speaker, so keep remote mics deaf a bit longer
    _REMOTE_MUTE_TAIL_S = 1.0

    def set_muted(self, muted: bool) -> None:
        self._muted = muted
        if not muted:
            self._remote_unmute_t = time.monotonic() + self._REMOTE_MUTE_TAIL_S

    def start(self) -> bool:
        """Start listening; the local I2S mic is optional because remote mics can feed `feed_remote`."""
        if not self.available or self._running:
            return False
        self._running = True
        if WhisperModel is not None and self._whisper_dir is not None and (self._whisper_dir / "model.bin").exists():
            try:
                self._whisper = WhisperModel(str(self._whisper_dir), device="cpu", compute_type="int8", cpu_threads=4)
                self._whisper_thread = threading.Thread(target=self._whisper_loop, name="whisper", daemon=True)
                self._whisper_thread.start()
            except Exception as exc:
                print(f"[WARN] Whisper unavailable, using Vosk only: {exc}")
                self._whisper = None
        if self.local_mic:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
        return True

    # ------------------------------------------------------------ phrases --
    def _phrase_done(self, vosk_text: str, audio: bytes, on_transcript: Transcript) -> None:
        if self._whisper is None:
            if self._is_meaningful(vosk_text):
                on_transcript(vosk_text)
            return
        # Fast-path: execute obvious commands (stop, headlights on, pause, come to me) in ~10 ms
        if self._fast_check is not None and self._is_meaningful(vosk_text):
            try:
                if self._fast_check(vosk_text):
                    on_transcript(vosk_text)
                    return
            except Exception:
                pass
        try:
            self._whisper_jobs.put_nowait((audio, vosk_text, on_transcript))
        except queue.Full:
            pass

    def _whisper_loop(self) -> None:
        try:
            avail = os.sched_getaffinity(0)
            fast = {c for c in (2, 3, 4, 5, 6, 7) if c in avail}
            if fast:
                os.sched_setaffinity(0, fast)
        except OSError:
            pass
        while self._running:
            try:
                audio, vosk_text, on_transcript = self._whisper_jobs.get(timeout=0.5)
            except queue.Empty:
                continue
            text = self._transcribe(audio)
            if text is None:  # Whisper failed: fall back to what Vosk heard
                text = vosk_text
            if self._is_meaningful(text):
                on_transcript(text)

    @staticmethod
    def _normalize_audio(pcm16: bytes, sample_rate: int = 16000) -> Optional[np.ndarray]:
        """Convert S16_LE PCM bytes to DC-free float32 audio with peak-safe RMS gain."""
        x = np.frombuffer(pcm16[: len(pcm16) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        if x.size < sample_rate // 4:
            return None
        x = x - float(np.mean(x))  # remove DC offset
        rms = float(np.sqrt(np.mean(x * x)))
        peak = float(np.max(np.abs(x)))
        if rms > 1e-4 and peak > 1e-4:
            # Peak-safe RMS gain preserves consonant dynamics while lifting quiet laptop/far mics
            gain = min(15.0, 0.14 / rms, 0.92 / peak)
            x = x * gain
        return x

    def _transcribe(self, pcm16: bytes) -> Optional[str]:
        x = self._normalize_audio(pcm16, self.sample_rate)
        if x is None:
            return ""
        try:
            segments, _ = self._whisper.transcribe(  # type: ignore[union-attr]
                x,
                language="en",
                beam_size=1,
                temperature=0.0,
                compression_ratio_threshold=2.0,
                vad_filter=False,
                without_timestamps=True,
                condition_on_previous_text=False,
                initial_prompt=_WHISPER_PROMPT,
            )
            # Keep genuine accented words (and standalone wake calls) while dropping non-speech hallucinations
            text = " ".join(
                seg.text
                for seg in segments
                if seg.no_speech_prob < 0.60 and (seg.avg_logprob > -1.25 or extract_wake_command(seg.text) is not None)
            ).strip()
        except Exception as exc:
            print(f"[WARN] Whisper transcription failed: {exc}")
            return None
        text = re.sub(r"[.!?,;:]+$", "", text).strip()
        if re.sub(r"[^a-z ]", "", text.lower()).strip() in _WHISPER_HALLUCINATIONS:
            return ""
        if _is_loop_hallucination(text):
            return ""
        return _collapse_repeat(text)

    # ------------------------------------------------------------- remote --
    def feed_remote(self, pcm16: bytes, on_transcript: Transcript) -> None:
        """Recognize 16 kHz mono S16_LE audio from a remote mic (e.g. the laptop dashboard)."""
        if not self.available or KaldiRecognizer is None or len(pcm16) < 2:
            return
        with self._remote_lock:
            now = time.monotonic()
            if self._remote is None:
                self._remote = _PhraseStream(self, on_transcript)
            stream = self._remote
            stream._on_transcript = on_transcript
            # Wi-Fi can delay uploads by a second or two; only a longer gap means the laptop mic stopped
            if self._muted or now < self._remote_unmute_t or now - self._remote_last_t > 3.0:
                stream.reset()
            self._remote_last_t = now
            if self._muted or now < self._remote_unmute_t:
                return
            stream.accept(pcm16[: len(pcm16) // 2 * 2])

    # -------------------------------------------------------------- local --
    def _loop(self) -> None:
        assert self._model is not None and KaldiRecognizer is not None and self.alsa_device is not None
        stream = _PhraseStream(self, self.on_transcript)
        cmd = ["arecord", "-q", "-D", self.alsa_device, "-f", "S32_LE", "-c", "2", "-r", str(self.sample_rate), "-t", "raw"]
        # 200ms chunk at 16kHz * 2 channels * 4 bytes = 25600 bytes
        chunk_bytes = int(self.sample_rate * 0.2) * 2 * 4
        was_muted = False
        while self._running:
            try:
                self._proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                assert self._proc.stdout is not None
                while self._running:
                    raw = self._proc.stdout.read(chunk_bytes)
                    if not raw:
                        break
                    if self._muted:
                        if not was_muted:
                            # Drop half-heard words so our own TTS isn't stitched into the next phrase
                            stream.reset()
                            was_muted = True
                        continue
                    was_muted = False
                    # Extract left channel (32-bit signed) and convert to 16-bit mono PCM
                    samples = np.frombuffer(raw[: len(raw) // 8 * 8], dtype=np.int32)[::2]
                    stream.accept((samples >> 16).astype(np.int16).tobytes())
            except Exception:
                time.sleep(0.5)
            finally:
                proc, self._proc = self._proc, None
                if proc is not None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.0)
                    except (OSError, subprocess.TimeoutExpired):
                        proc.kill()

    _NOISE_WORDS = frozenset({"the", "a", "an", "huh", "uh", "um", "hmm", "oh", "ah", "eh", "and", "but", "it"})

    @classmethod
    def _is_meaningful(cls, text: str) -> bool:
        """Reject single filler words that recognizers emit for background noise."""
        words = text.lower().split()
        if not words:
            return False
        return not (len(words) == 1 and (words[0] in cls._NOISE_WORDS or len(words[0]) < 3))

    def stop(self) -> None:
        self._running = False
        if self._proc is not None:
            try:
                self._proc.terminate()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.5)
            self._thread = None
        if self._whisper_thread is not None:
            self._whisper_thread.join(timeout=1.5)
            self._whisper_thread = None
        self._whisper = None
