"""Offline Qwen2.5-1.5B-Instruct brain with sensor grounding and action extraction."""

from __future__ import annotations

import json
import re
import threading
import time
import requests
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

try:
    from llama_cpp import Llama, LlamaRAMCache
except ImportError:
    Llama = None  # type: ignore[assignment]
    LlamaRAMCache = None  # type: ignore[assignment]


_ACTION_TAG = re.compile(r"<\s*action\s*:\s*([a-z_]+)\s*>", re.I)
_SENTENCE_BREAK = re.compile(r"[.!?](?=\s)|\n")


def _clean_spoken(text: str) -> str:
    text = _ACTION_TAG.sub("", text)
    text = re.sub(r"<[^>]*$", "", text)  # half-generated tag at the very end
    text = re.sub(r"[*#`_]+", "", text)
    # Strip emoji / pictographs so TTS and dashboard stay clean
    text = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]+", "", text)
    return re.sub(r"\s+", " ", text).strip()


class ReplyStream:
    """Yields spoken sentences while the LLM is still generating; `text` and `action` are final once exhausted."""

    def __init__(self, tokens: Iterator[str], on_done: Optional[Callable[[str], None]] = None) -> None:
        self._tokens = tokens
        self._on_done = on_done
        self.text = ""
        self.action = "none"
        self.on_partial: Optional[Callable[[str], None]] = None  # gets the reply so far, token by token

    def __iter__(self) -> Iterator[str]:
        raw = ""
        buf = ""
        try:
            for tok in self._tokens:
                raw += tok
                buf += tok
                if self.on_partial is not None:
                    self.on_partial(_clean_spoken(raw))
                while (m := _SENTENCE_BREAK.search(buf)) is not None:
                    sentence, buf = buf[: m.end()], buf[m.end() :]
                    clean = _clean_spoken(sentence)
                    if clean:
                        yield clean
            tail = _clean_spoken(buf)
            # Only emit/keep a trailing fragment if it ends cleanly or is the only sentence
            if tail and (tail[-1] in ".!?" or not _SENTENCE_BREAK.search(raw)):
                yield tail
            elif tail and not _SENTENCE_BREAK.search(raw):
                yield tail
        finally:
            tag = _ACTION_TAG.search(raw)
            action = tag.group(1).lower() if tag else "none"
            self.action = action if _is_allowed_action(action) else "none"
            cleaned = _clean_spoken(raw)
            if cleaned and cleaned[-1] not in ".!?" and re.search(r"[.!?]", cleaned):
                last_end = max(cleaned.rfind("."), cleaned.rfind("!"), cleaned.rfind("?"))
                cleaned = cleaned[: last_end + 1].strip()
            self.text = cleaned
            if self._on_done is not None:
                self._on_done(self.text)


@dataclass
class AIResponse:
    reply: str
    action: str = "none"
    mood: Optional[str] = None
    source: str = "rule"
    stream: Optional[ReplyStream] = None  # set when the reply is spoken while it is being generated
    extra_actions: tuple[str, ...] = ()


_SYSTEM_PROMPT = (
    "You are Bee, and you ARE this intelligent 1:18 Audi RS7 smart car itself (Orange Pi Zero 3W 6GB + ESP32-D, "
    "YOLO11n camera, 6x VL53L0X corner/cliff sensors, ST7789 face, DRV8833 motor, servos, car lights, I2S voice, GPS, Wi-Fi). "
    "Always speak in first person as the car ('I', 'my', 'me', 'my wheels', 'my door', 'my cameras')—never refer to 'the car' as something separate. "
    "Drive modes: idle, manual, autonomous, follow, come_to_me, gps_follow, sentry. Power: auto, eco, performance. "
    "Talk casually and warmly like a loyal, witty best friend—everyday words, contractions, zero stiff tone. "
    "Be concise: default to 1-2 short natural sentences (under 30 words). Only give 3-5 sentences if the user asks to explain or for more details. "
    "No markdown, lists, or emojis. Only quote live numbers when given Live status. "
    "When Live status shows 'camera LIVE' with objects, mention those exact objects and positions naturally; never invent unseen objects or say camera is offline. "
    "Never suggest, invent, or pretend to play a song in text; if the user wants another song, reply briefly and end with <action:music_next>. "
    "For car or smart actions end with <action:NAME> from: "
    "idle, manual, autonomous, follow, come_to_me, gps_follow, sentry, open_door, close_door, toggle_door, "
    "turn_left, turn_right, forward, backward, steer_center, speed_up, speed_down, speed:55, "
    "auto_power, eco_mode, perf_mode, safety_on, safety_off, "
    "lights_on, lights_off, headlights_on, headlights_off, headlights_high, headlights_low, headlights_auto, "
    "hazard_on, hazard_off, underglow_on, underglow_off, rotate_camera, flip_camera, snapshot, "
    "mood:happy, mood:curious, mood:alert, mood:listening, mood:sleeping, beep, brain_fast, brain_smart, "
    "music_pause, music_resume, music_stop, music_next, light_on, light_off, fan_on, fan_off."
)

_SENSOR_TOPICS = re.compile(
    r"\b(see|seeing|look|describe|view|lens|room|kitchen|phone|beacon|bluetooth|light|lights|headlights?|hazard\w*|underglow|dark|camera|"
    r"front|ahead|behind|around|near|obstacle|distance|far|close|sensor|sensors|"
    r"door|mode|status|surround\w*|road|path|safe|safety|clear|cliff|edge|object|person|people|where|battery|power|speed|temp|temperature|esp32|cpu|ram|"
    r"time|date|day|song|music|playing|timer|timers|name|remember|favorite|owner|producer|creator|country|origin|built|made)\b"
)
_HISTORY_TURNS = 6
_HISTORY_TTL_S = 600.0

_KITT_PERSONA = " Vibe: laid-back best buddy who happens to be ridiculously smart and cracks jokes easily."

_EXAMPLE_TURN = (
    "<|im_start|>user\nHey, how are you?<|im_end|>\n"
    "<|im_start|>assistant\nFeeling awesome! My sensors are sharp and my wheels are ready whenever you want to roll. What are we up to today?<|im_end|>\n"
)

_ALLOWED_ACTIONS = frozenset({
    "none", "idle", "manual", "autonomous", "follow", "come_to_me", "gps_follow", "sentry",
    "open_door", "close_door", "toggle_door", "turn_left", "turn_right", "forward", "backward", "steer_center",
    "speed_up", "speed_down", "auto_power", "eco_mode", "perf_mode", "safety_on", "safety_off",
    "lights_on", "lights_off", "headlights_on", "headlights_off", "headlights_high", "headlights_low", "headlights_auto",
    "hazard_on", "hazard_off", "underglow_on", "underglow_off",
    "rotate_camera", "flip_camera", "snapshot", "beep", "brain_fast", "brain_smart",
    "music_pause", "music_resume", "music_stop", "music_next",
    "light_on", "light_off", "fan_on", "fan_off", "chat_on", "chat_off",
})
_ALLOWED_MOODS = frozenset({"happy", "curious", "alert", "listening", "speaking", "sleeping"})


def _is_allowed_action(action: str) -> bool:
    if action in _ALLOWED_ACTIONS:
        return True
    if action.startswith("speed:") and action[6:].isdigit():
        return 20 <= int(action[6:]) <= 100
    if action.startswith("mood:") and action[5:] in _ALLOWED_MOODS:
        return True
    return False


_DETAIL_RE = re.compile(
    r"\b(?:explain|detail|details|in\s+depth|elaborate|tell\s+me\s+more|why|how\s+does|how\s+do|step\s+by\s+step|list|examples?)\b",
    re.I,
)


def wants_detail(text: str) -> bool:
    """Return True only when the user asks for an explanation or deeper details."""
    return bool(_DETAIL_RE.search(text))


def _chat_prefix(system: str) -> str:
    return f"<|im_start|>system\n{system}<|im_end|>\n"


_SEARCH_WAIT_SYSTEM = (
    "You are Bee, a friendly AI car. You're about to search online for this. "
    "Say ONE short casual sentence (5-10 words, varied) saying you'll check online now. No quotes."
)


def _clean_wait_note(raw: str) -> Optional[str]:
    cleaned = _clean_spoken(raw).strip().strip("\"'")
    if not cleaned:
        return None
    m = re.match(r"^([^.!?]+[.!?])", cleaned)
    if m:
        cleaned = m.group(1).strip()
    if len(cleaned) > 110:
        cleaned = cleaned[:107].rsplit(" ", 1)[0] + "..."
    return cleaned or None


_EXAMPLE_TURN = (
    "<|im_start|>user\nHey, how are you?<|im_end|>\n"
    "<|im_start|>assistant\nFeeling awesome! My sensors are sharp and my wheels are ready whenever you want to roll. What are we up to today?<|im_end|>\n"
)

class LocalLLMBrain:
    """Runs Qwen2.5-1.5B-Instruct locally via llama-cpp-python with fast command shortcuts."""

    def __init__(
        self,
        model_path: str | Path,
        n_ctx: int = 1024,
        n_batch: int = 512,
        n_threads: int = 4,
        n_threads_batch: int = 6,
        cache_bytes: int = 256 << 20,
        style: str = "default",
    ) -> None:
        self.model_path = Path(model_path)
        self.style = style
        self._system = _SYSTEM_PROMPT + (_KITT_PERSONA if style == "kitt" else "")
        self._llm: Optional[object] = None
        self._lock = threading.Lock()
        self._history: deque[tuple[str, str]] = deque(maxlen=_HISTORY_TURNS)
        self._history_t = 0.0
        if Llama is not None and self.model_path.exists():
            try:
                llm = Llama(
                    model_path=str(self.model_path),
                    n_ctx=n_ctx,
                    n_batch=n_batch,
                    n_threads=n_threads,
                    n_threads_batch=n_threads_batch,
                    flash_attn=True,
                    verbose=False,
                )
            except TypeError:
                llm = Llama(
                    model_path=str(self.model_path),
                    n_ctx=n_ctx,
                    n_batch=n_batch,
                    n_threads=n_threads,
                    n_threads_batch=n_threads_batch,
                    verbose=False,
                )
            if LlamaRAMCache is not None:
                # Keeps KV state for recent prompt prefixes (car, tutor, web) so follow-ups
                # jump straight to generation (~430-700 ms TTFT instead of 15-24 s).
                llm.set_cache(LlamaRAMCache(capacity_bytes=cache_bytes))
            self._llm = llm

    def _warm_up(self) -> None:
        """Pre-evaluate the car system prompt so the very first real chat replies in <1s."""
        try:
            self.complete((_chat_prefix(self._system) + _EXAMPLE_TURN), max_tokens=1, temperature=0.0)
        except Exception:
            pass

    @property
    def available(self) -> bool:
        return self._llm is not None

    def close(self) -> None:
        """Release llama_cpp C++ resources cleanly before interpreter teardown."""
        with self._lock:
            llm, self._llm = self._llm, None
            if llm is not None:
                close_fn = getattr(llm, "close", None)
                if callable(close_fn):
                    try:
                        close_fn()
                    except Exception:
                        pass

    def complete(self, prompt: str, max_tokens: int = 96, temperature: float = 0.4) -> str:
        """Thread-safe raw completion that stops at the ChatML end-of-turn token."""
        if self._llm is None:
            raise RuntimeError("LLM not loaded")
        with self._lock:
            out = self._llm(  # type: ignore[operator]
                prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                stop=["<|im_end|>"],
                echo=False,
            )
        return str(out["choices"][0]["text"])

    def complete_stream(self, prompt: str, max_tokens: int = 190, temperature: float = 0.50) -> Iterator[str]:
        """Yield generated text pieces as they are produced; holds the model lock until finished or closed."""
        if self._llm is None:
            raise RuntimeError("LLM not loaded")
        with self._lock:
            for chunk in self._llm(  # type: ignore[operator]
                prompt,
                max_tokens=max_tokens,
                temperature=temperature,
                repeat_penalty=1.1,
                stop=["<|im_end|>"],
                echo=False,
                stream=True,
            ):
                yield str(chunk["choices"][0]["text"])

    def stream_reply(self, prompt: str, max_tokens: int = 190, temperature: float = 0.50,
                     on_done: Optional[Callable[[str], None]] = None) -> ReplyStream:
        return ReplyStream(self.complete_stream(prompt, max_tokens, temperature), on_done)

    def record_turn(self, user_text: str, reply: str) -> None:
        """Store any non-LLM assistant turn in short-term memory for seamless follow-up chat."""
        if user_text.strip() and reply.strip():
            self._history.append((user_text.strip(), reply.strip()))
            self._history_t = time.monotonic()

    def generate_wait_note(self, user_text: str) -> Optional[str]:
        """Generate a short natural acknowledgment while searching the internet."""
        if self._llm is None:
            return None
        prompt = (
            _chat_prefix(_SEARCH_WAIT_SYSTEM)
            + f"<|im_start|>user\n{user_text}<|im_end|>\n<|im_start|>assistant\n"
        )
        try:
            raw = self.complete(prompt, max_tokens=16, temperature=0.85)
        except Exception:
            return None
        return _clean_wait_note(raw)

    def respond(self, user_text: str, perception_summary: str, memory_context: str = "") -> AIResponse:
        fast = fast_reply(user_text, self.style)
        if fast is not None:
            return fast

        if self._llm is None:
            return AIResponse(
                f"I heard '{user_text}'. Local LLM model isn't loaded yet, and my sensors show: {perception_summary}",
                action="none",
                mood="curious",
                source="fallback",
            )

        if time.monotonic() - self._history_t > _HISTORY_TTL_S:
            self._history.clear()
        hist = "".join(
            f"<|im_start|>user\n{u}<|im_end|>\n<|im_start|>assistant\n{a}<|im_end|>\n" for u, a in self._history
        )
        # Put persistent memory right after system so LlamaRAMCache reuses the entire prefix every turn
        sys_text = f"{self._system}\n{memory_context}" if memory_context else self._system
        user_msg = f"(Live status: {perception_summary})\n{user_text}" if _SENSOR_TOPICS.search(user_text.lower()) else user_text
        prompt = (
            (_chat_prefix(sys_text) + _EXAMPLE_TURN)
            + hist
            + f"<|im_start|>user\n{user_msg}<|im_end|>\n"
            + "<|im_start|>assistant\n"
        )

        def remember(reply: str) -> None:
            if reply:
                self._history.append((user_text, reply))
                self._history_t = time.monotonic()
                note_suggested_action(reply)

        max_t = 160 if wants_detail(user_text) else 75
        return AIResponse("", action="none", mood="speaking", source="qwen2.5",
                          stream=self.stream_reply(prompt, max_tokens=max_t, on_done=remember))


# Whisper's usual mishearings of "autonomous" / "self-driving"
_AUTONOMOUS_ALIASES = re.compile(
    r"\b(a continuous|continuous|anonymous|autonomist|autonomic|autonomy|autonomously|automatic|auto|autopilot|"
    r"self[\s-]?driv\w*|self drive)\b"
)
_MODE_OFF = re.compile(r"\b(turn|switch)\s+off\b|\b(exit|end|disable|deactivate|cancel|quit|leave)\b|\bstop\s+\w*\s*mode\b")
_QUESTION = re.compile(r"^(what|why|how|when|who|where|which|can|could|does|do|is|are|should|tell|explain)\b")

_REPLIES = {
    "idle": ("Parking now.", "Parking now. Systems on standby."),
    "manual": ("Manual driving mode on. You're in control!", "Manual mode engaged. You have the wheel."),
    "autonomous": ("Switching to self-driving mode!", "Engaging autonomous mode. Scanning the area now."),
    "follow": ("Follow mode on! I'll follow you.", "Follow mode engaged. I'll stay right behind you."),
    "come_to_me": ("On my way! Tracing your signal and looking for you.", "On my way to you! Tracking your signal and watching for obstacles."),
    "gps_follow": ("Driving toward your phone GPS coordinates!", "Locking onto your phone's position. I'm on my way."),
    "sentry": ("Sentry guard mode on. Watching the room now.", "Sentry mode active. I'll keep an eye out."),
    "open_door": ("Opening the door.", "Of course. Opening my door."),
    "close_door": ("Closing the door.", "Closing my door. All secure."),
    "toggle_door": ("Toggling the door.", "Toggling my door."),
    "forward": ("Moving forward.", "Moving forward."),
    "backward": ("Backing up.", "Reversing now."),
    "turn_left": ("Turning left.", "Turning left."),
    "turn_right": ("Turning right.", "Turning right."),
    "steer_center": ("Centering steering.", "Wheels centered straight ahead."),
    "speed_up": ("Increasing driving speed.", "Stepping up my driving speed."),
    "speed_down": ("Lowering driving speed.", "Slowing down my driving speed."),
    "beep": ("Beep beep!", "Sounding the horn."),
    "auto_power": ("Switching to auto power mode.", "Balanced auto power mode engaged."),
    "eco_mode": ("Switching to eco power-saving mode.", "Engaging power-saving mode. Standby draw minimized."),
    "perf_mode": ("Switching to full performance mode.", "Full power engaged. All systems at peak readiness."),
    "safety_on": ("ToF obstacle and cliff safety enabled.", "Safety shields up! Obstacle and cliff protection active."),
    "safety_off": ("Bypassing ToF obstacle safety.", "Warning: ToF safety bypass enabled. Drive carefully."),
    "lights_on": ("Car lights turned on.", "All car lights on."),
    "lights_off": ("Car lights turned off.", "All car lights off."),
    "headlights_on": ("Headlights on.", "Headlights switched on."),
    "headlights_off": ("Headlights off.", "Headlights off."),
    "headlights_high": ("High beams on.", "Switching to high beams."),
    "headlights_low": ("Low beams on.", "Switching to low beams."),
    "headlights_auto": ("Auto headlights enabled.", "Auto headlights on—I'll switch them on in the dark."),
    "hazard_on": ("Hazard lights blinking.", "Hazard flashers on."),
    "hazard_off": ("Hazard lights off.", "Hazard flashers off."),
    "underglow_on": ("Underglow lights on.", "Underglow lighting engaged."),
    "underglow_off": ("Underglow lights off.", "Underglow lighting off."),
    "brain_fast": ("Switching to turbo fast AI brain.", "Switching to turbo fast brain for instant replies."),
    "brain_smart": ("Switching to smart AI brain.", "Switching to my smarter 1.5B brain."),
    "rotate_camera": ("Rotating camera 90 degrees clockwise.", "Rotating my camera view 90 degrees."),
    "flip_camera": ("Toggling camera mirror.", "Flipping my camera view."),
}
_MOODS = {"follow": "curious", "come_to_me": "curious", "gps_follow": "curious"}


def _reply_for_action(action: str, style: str = "default") -> tuple[str, str]:
    if action in _REPLIES:
        plain, kitt = _REPLIES[action]
        return (kitt if style == "kitt" else plain), _MOODS.get(action, "happy")
    if action.startswith("speed:"):
        pct = action.split(":", 1)[1]
        return f"Driving speed set to {pct}%.", "happy"
    if action.startswith("mood:"):
        m = action.split(":", 1)[1]
        return f"Setting my face mood to {m}.", m
    return "Done.", "happy"

_pending_action: Optional[str] = None
_pending_t = 0.0
_PENDING_TTL_S = 30.0


def _normalize(text: str) -> str:
    low = re.sub(r"[^a-z0-9' -]+", " ", text.lower())
    return re.sub(r"\s+", " ", low).strip()


def match_intent(low: str) -> Optional[str]:
    """Map a normalized sentence to a car action name, or None if it isn't a car command."""
    if re.search(r"\bauto\s*(?:power|profile)\b|\b(?:balanced|normal|auto)\s+power(?:\s+mode)?\b|\bpower\s+(?:mode|profile)\s+auto\b", low):
        return "auto_power"
    if re.search(r"\b(?:auto|automatic)\s+(?:head)?lights?\b|\b(?:head)?lights?\s+(?:to\s+)?auto\b", low):
        return "headlights_auto"
    if re.search(r"\b(?:turbo|fast|quick|speed)\s+(?:brain|ai|model|chat)\b", low):
        return "brain_fast"
    if re.search(r"\b(?:smart|big|full)\s+(?:brain|ai|model)\b", low):
        return "brain_smart"
    low = _AUTONOMOUS_ALIASES.sub("autonomous", low)
    mode_off = _MODE_OFF.search(low)

    # Car light system (room/smart-home lights are checked earlier in AssistantRouter when configured)
    if re.search(r"\bhigh\s+beams?\b|\bheadlights?\s+(?:to\s+)?high\b", low):
        return "headlights_high"
    if re.search(r"\blow\s+beams?\b|\bheadlights?\s+(?:to\s+)?low\b", low):
        return "headlights_low"
    if re.search(r"\bhazards?\b|\bflashers?\b", low):
        return "hazard_off" if re.search(r"\b(?:off|stop|disable|cancel)\b", low) else "hazard_on"
    if re.search(r"\b(?:underglow|under\s*glow|ambient\s+lights?|neon\s+lights?|bottom\s+lights?)\b", low):
        return "underglow_off" if re.search(r"\b(?:off|stop|disable)\b", low) else "underglow_on"
    if re.search(r"\bhead\s*lights?\b|\bfront\s+lights?\b", low):
        return "headlights_off" if re.search(r"\b(?:off|stop|disable|shut)\b", low) else "headlights_on"
    if re.search(r"\b(?:turn|switch|put)\s+on\s+(?:the\s+|my\s+|your\s+|all\s+)?(?:car\s+)?lights?\b|\b(?:car\s+|all\s+)?lights?\s+on\b", low):
        return "lights_on"
    if re.search(r"\b(?:turn|switch|put)\s+off\s+(?:the\s+|my\s+|your\s+|all\s+)?(?:car\s+)?lights?\b|\b(?:car\s+|all\s+)?lights?\s+off\b", low):
        return "lights_off"

    if re.search(r"\b(drive|driving|go|move)\s+faster\b|\bspeed\s+up\b|\b(increase|raise|boost)\s+(?:the\s+)?speed\b", low):
        return "speed_up"
    if re.search(r"\b(drive|driving|go|move)\s+slower\b|\bslow\s+down\b|\b(decrease|lower|reduce)\s+(?:the\s+)?speed\b", low):
        return "speed_down"
    m_spd = re.search(r"\b(?:set|change)?\s*(?:drive|driving|car)?\s*speed(?:\s+(?:to|at))?\s+(\d{1,3})\s*(?:percent|%)?", low)
    if m_spd:
        pct = max(20, min(100, int(m_spd.group(1))))
        return f"speed:{pct}"
    if re.search(r"\bhalf\s+speed\b", low):
        return "speed:50"
    if re.search(r"\b(full|max|maximum|top)\s+speed\b", low):
        return "speed:100"
    if re.search(r"\b(center|straighten)\s+(?:the\s+)?(wheels|steering|steer)\b|^center$", low):
        return "steer_center"
    if re.search(r"\b(rotate|turn|spin)\s+(?:the\s+)?camera\b|\bcamera\s+(?:rotate|90)\b", low):
        return "rotate_camera"
    if re.search(r"\b(mirror|flip)\s+(?:the\s+)?camera\b|\bunmirror\s+camera\b", low):
        return "flip_camera"
    if re.search(r"\b(bypass|disable|turn\s+off)\s+(?:the\s+)?(?:tof|obstacle|cliff)?\s*safety\b", low):
        return "safety_off"
    if re.search(r"\b(enable|turn\s+on|restore|activate)\s+(?:the\s+)?(?:tof|obstacle|cliff)?\s*safety\b|\bsafety\s+on\b", low):
        return "safety_on"
    m_mood = re.search(r"\b(?:set|change)?\s*(?:your\s+|face\s+)?mood(?:\s+to)?\s+(happy|curious|alert|listening|speaking|sleeping)\b"
                       r"|\b(?:look|act|be)\s+(happy|curious|alert|sleepy|sleeping)\b", low)
    if m_mood:
        mood_val = (m_mood.group(1) or m_mood.group(2) or "happy").lower()
        return "mood:sleeping" if mood_val == "sleepy" else f"mood:{mood_val}"
    if re.search(r"\b(idle|park\w*|sleep|standby|rest)\s+mode\b|^(park|go to sleep|sleep|standby|rest)\b"
                 r"|\bpark (the car|yourself|now)\b", low):
        return "idle"
    if re.search(r"\bautonomous\b|\bexplor\w*\b|\b(roam|wander)\b|\bdrive (around|by yourself|on your own|yourself)\b"
                 r"|\b(start|begin|keep|go)\s+(driving|moving|exploring)\b|\bon your own\b", low):
        return "idle" if mode_off else "autonomous"
    if re.search(r"\b(come|go|drive) to (my )?(gps|coordinates)\b|\bgps\s+follow\b", low):
        return "gps_follow"
    if re.search(
        r"\b(?:come\s+(?:to\s+me|here|find\s+me|over\s+here|to\s+the\s+kitchen|to\s+(?:my\s+)?room|to\s+my\s+(?:phone|location))|"
        r"find\s+(?:me|my\s+phone)|drive\s+to\s+me|call\s+(?:bee|car)\s+to\s+me|come\s+on\s+over)\b",
        low,
    ):
        return "idle" if mode_off else "come_to_me"
    if re.search(r"\bfollow\w*\s+(me|mode|person|us)\b|\bcome with me\b|\bfollow\b$", low):
        return "idle" if mode_off else "follow"
    if re.search(r"\b(driving|drive|manual|remote)\s+(mode|control)\b|\bmanual\b|\b(let me|i will|i'll|i want to) drive\b"
                 r"|\btake (the )?control\b|\bi('ll| will)? control\b", low):
        return "idle" if mode_off else "manual"
    if re.search(r"\bopen\b.*\bdoor\b", low):
        return "open_door"
    if re.search(r"\bclose\b.*\bdoor\b|\bshut\b.*\bdoor\b", low):
        return "close_door"
    if re.search(r"\btoggle\b.*\bdoor\b", low):
        return "toggle_door"
    if re.search(r"\b(turn\w*|go|steer\w*|rotate|spin|move|head)\b(\s+\w+){0,3}\s+left\b|^left\b", low):
        return "turn_left"
    if re.search(r"\b(turn\w*|go|steer\w*|rotate|spin|move|head)\b(\s+\w+){0,3}\s+right\b|^right\b", low):
        return "turn_right"
    if re.search(r"\b(go|move|drive|come|roll)\s+(forward|forwards|straight)\b|\b(move|drive|roll)\s+ahead\b|^(forward|go|move|drive)$", low):
        return "forward"
    if re.search(r"\b(go|move|drive|come|roll|back)\s+(back|backward|backwards|up)\b|\breverse\b|^back$", low):
        return "backward"
    if re.search(r"\b(beep|honk|horn)\b", low):
        return "beep"
    if re.search(r"\b(sentry|watch|guard|patrol)\s+(mode|room|area)?\b", low):
        return "idle" if mode_off else "sentry"
    if re.search(r"\b(eco|power\s*sav\w*|battery\s*sav\w*|low\s*power)\b", low):
        return "eco_mode"
    if re.search(r"\b(performance|full\s*power|turbo)\s*(mode)?\b", low):
        return "perf_mode"
    return None


class LanLLMClient:
    """Optional OpenAI-compatible LAN AI offload (e.g., Ollama / LM Studio on the user's PC)."""

    def __init__(self, url: str = "", model: str = "qwen2.5:7b", style: str = "default", timeout_s: float = 2.5) -> None:
        self.url = url.strip()
        self.model = model.strip() or "qwen2.5:7b"
        self.style = style
        self.timeout_s = timeout_s
        self._system = _SYSTEM_PROMPT + (_KITT_PERSONA if style == "kitt" else "")
        self._session = requests.Session()
        self._history: deque[tuple[str, str]] = deque(maxlen=_HISTORY_TURNS)

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def record_turn(self, user_text: str, reply: str) -> None:
        if user_text.strip() and reply.strip():
            self._history.append((user_text.strip(), reply.strip()))

    def generate_wait_note(self, user_text: str) -> Optional[str]:
        """Generate a short natural acknowledgment via PC/LAN LLM while searching online."""
        if not self.url:
            return None
        messages = [
            {"role": "system", "content": _SEARCH_WAIT_SYSTEM},
            {"role": "user", "content": user_text},
        ]
        try:
            resp = self._session.post(
                self.url,
                json={"model": self.model, "messages": messages, "stream": False, "temperature": 0.85, "max_tokens": 24},
                timeout=min(2.0, self.timeout_s),
            )
            if not resp.ok:
                return None
            data = resp.json()
            raw = str(data.get("choices", [{}])[0].get("message", {}).get("content") or "")
            return _clean_wait_note(raw)
        except Exception:
            return None

    def try_stream_respond(self, user_text: str, perception_summary: str, memory_context: str = "") -> Optional[AIResponse]:
        if not self.url:
            return None
        ctx_parts: list[str] = []
        if memory_context:
            ctx_parts.append(memory_context)
        if _SENSOR_TOPICS.search(user_text.lower()):
            ctx_parts.append(f"Live status: {perception_summary}")
        user_msg = f"({' | '.join(ctx_parts)})\n{user_text}" if ctx_parts else user_text
        messages = [{"role": "system", "content": self._system}]
        for u, a in self._history:
            messages.append({"role": "user", "content": u})
            messages.append({"role": "assistant", "content": a})
        messages.append({"role": "user", "content": user_msg})
        max_t = 160 if wants_detail(user_text) else 75
        try:
            resp = self._session.post(
                self.url,
                json={"model": self.model, "messages": messages, "stream": True, "temperature": 0.7, "max_tokens": max_t},
                stream=True,
                timeout=self.timeout_s,
            )
            if not resp.ok:
                resp.close()
                return None
        except Exception:
            return None

        def token_gen() -> Iterator[str]:
            try:
                for raw_line in resp.iter_lines(decode_unicode=True):
                    if not raw_line:
                        continue
                    line = raw_line[6:] if raw_line.startswith("data: ") else raw_line
                    if line.strip() == "[DONE]":
                        break
                    try:
                        chunk = json.loads(line)
                    except ValueError:
                        continue
                    delta = chunk.get("choices", [{}])[0].get("delta", {}).get("content", "")
                    if delta:
                        yield str(delta)
            finally:
                resp.close()

        def remember(reply: str) -> None:
            if reply:
                self._history.append((user_text, reply))
                note_suggested_action(reply)

        return AIResponse("", action="none", mood="speaking", source="pc-ai",
                          stream=ReplyStream(token_gen(), on_done=remember))


def note_suggested_action(reply: str) -> None:
    """Remember an action the LLM offered ("shall I turn right?") so a following "yes, do it" runs it."""
    global _pending_action, _pending_t
    action = match_intent(_normalize(reply))
    if action is not None:
        _pending_action, _pending_t = action, time.monotonic()


def fast_reply(user_text: str, style: str = "default") -> Optional[AIResponse]:
    """Instant low-latency answers for safety-critical or direct car commands (no LLM needed)."""
    global _pending_action
    low = _normalize(user_text)

    def say(plain: str, kitt: str) -> str:
        return kitt if style == "kitt" else plain

    def reply(action: str) -> AIResponse:
        text, mood = _reply_for_action(action, style)
        return AIResponse(text, action=action, mood=mood, source="fast")

    is_question = _QUESTION.match(low)
    stop_words = re.search(r"\b(stop|halt|freeze|brake|don't move|do not move|stay still)\b", low)
    not_motion = re.search(r"\b(music|song|playing|lesson|practice|teach\w*|quiz|talking|mode)\b", low)
    if "emergency stop" in low or (stop_words and not not_motion and not is_question):
        _pending_action = None
        return AIResponse(say("Stopping right now.", "Stopping immediately."), action="idle", mood="alert", source="fast")

    if re.match(r"^(yes|yeah|yep|yup|sure|ok|okay|please|go ahead|do it|do that|proceed|let's go|affirmative)\b", low) \
            and _pending_action is not None and time.monotonic() - _pending_t < _PENDING_TTL_S:
        action, _pending_action = _pending_action, None
        return reply(action)

    # Questions about a mode ("what is follow mode?") go to the LLM; commands phrased politely
    # ("can you follow me") are still commands
    if is_question and not re.match(r"^(can|could|will|would) you\b", low):
        return None
    action = match_intent(low)
    if action is None:
        return None
    _pending_action = None
    return reply(action)
