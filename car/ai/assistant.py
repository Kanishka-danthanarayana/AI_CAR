"""Unified AI Assistant: Music, Practice Teacher, Internet Research, Smart Home, and Car Control."""

from __future__ import annotations

import re
from collections import deque
from typing import Optional

from car.ai.llm_brain import AIResponse, LanLLMClient, LocalLLMBrain, fast_reply
from car.ai.web_search import search_web_text
from car.audio.music import MusicPlayer
from car.smarthome.devices import SmartHomeController


_DEFAULT_SONGS = (
    "relaxing lo-fi chill beats",
    "acoustic chill instrumental",
    "upbeat synthwave driving music",
)

_MUSIC_STOP_RE = re.compile(
    r"(?:stop|pause|turn\s+off|shut\s+off|end)\s+(?:the\s+)?(?:music|song|track|playing)\b"
)
_MUSIC_PLAY_RE = re.compile(
    r"^(?:(?:hey|ok|okay|bumble|car|please|can\s+you|could\s+you|will\s+you)\s*,?\s+)*"
    r"play(?:\s+me)?(?:\s+(?:a|some|the|any|good))?\s*(.*)$"
)
_WEB_FILLER_RE = re.compile(
    r"\s*(?:from\s+(?:the\s+)?(?:web|internet|youtube|online)|on\s+(?:the\s+)?(?:web|youtube)|online|for\s+me)\s*$"
)
_NON_MUSIC_PLAY_RE = re.compile(r"^(?:a\s+)?(?:game|chess|quiz|trivia|tic\s+tac\s+toe)\b")


class AssistantRouter:
    """Coordinates natural requests across music, tutor mode, web search, smart home, and car actions."""

    def __init__(
        self,
        llm: Optional[LocalLLMBrain],
        music: MusicPlayer,
        smarthome: Optional[SmartHomeController],
        style: str = "default",
        lan_llm: Optional[LanLLMClient] = None,
    ) -> None:
        self.llm = llm
        self.lan_llm = lan_llm
        self.style = style
        self.music = music
        self.smarthome = smarthome
        self.tutor_active: bool = False
        self.tutor_topic: str = ""
        self._tutor_history: deque[tuple[str, str]] = deque(maxlen=4)
        self._song_idx: int = 0

    def _parse_music_command(self, low: str) -> Optional[tuple[str, str]]:
        """Return `('stop', '')` or `('play', query)` when text asks for web music."""
        norm = re.sub(r"[.!?,\"']+$", "", low).strip()
        if not norm:
            return None
        if _MUSIC_STOP_RE.search(norm) or norm in ("music off", "stop music", "stop the music"):
            return "stop", ""

        m = _MUSIC_PLAY_RE.match(norm)
        if not m:
            return None
        rest = m.group(1).strip()
        if _NON_MUSIC_PLAY_RE.match(rest):
            return None

        # Strip optional song/music/track lead-in and trailing "from web/youtube/online" fillers
        rest = _WEB_FILLER_RE.sub("", rest).strip()
        rest = re.sub(r"^(?:song|music|track|tune)(?:\s+(?:called|named|titled|by))?\s*", "", rest).strip()
        rest = _WEB_FILLER_RE.sub("", rest).strip()
        if rest in ("", "something", "anything", "random", "random song", "good song"):
            query = _DEFAULT_SONGS[self._song_idx % len(_DEFAULT_SONGS)]
            self._song_idx += 1
            return "play", query
        return "play", rest

    def handle(self, text: str, perception_summary: str) -> AIResponse:
        clean = text.strip()
        low = clean.lower()

        # 1. Music playback controls (handles Whisper punctuation and conversational phrasing)
        music_cmd = self._parse_music_command(low)
        if music_cmd is not None:
            act, query = music_cmd
            if act == "stop":
                self.music.stop()
                return AIResponse("Stopped the music.", action="none", mood="happy", source="music")
            ok, msg = self.music.play(query)
            reply = f"Playing {msg}." if ok else msg
            return AIResponse(reply, action="none", mood="happy" if ok else "alert", source="music")

        # 2. Wi-Fi Smart Home control
        m_turn = re.search(r"\b(?:turn|switch)\s+(on|off)\s+(?:the\s+)?(.+)$", low)
        if m_turn and self.smarthome is not None and self.smarthome.find_device(m_turn.group(2)) is not None:
            turn_on = m_turn.group(1) == "on"
            target = m_turn.group(2).strip()
            ok, msg = self.smarthome.set_power(target, turn_on)
            return AIResponse(msg, action="none", mood="happy" if ok else "alert", source="wifi-home")

        # 3. Practice / Teacher mode
        if any(p in low for p in ("stop practice", "exit practice", "stop teaching", "end lesson", "stop quiz")):
            self.tutor_active = False
            self._tutor_history.clear()
            return AIResponse("Great practice session! Let me know whenever you want to practice again.", action="none", mood="happy", source="tutor")

        m_tutor = re.search(
            r"(?:let'?s\s+practice|practice|teach\s+me|quiz\s+me\s+on|be\s+my\s+teacher(?:\s+for)?)\s*(.*)$",
            low,
        )
        if m_tutor and any(k in low for k in ("practice", "teach", "quiz", "teacher")):
            topic = m_tutor.group(1).strip(" .?!") or "spoken English and general knowledge"
            self.tutor_active = True
            self.tutor_topic = topic
            self._tutor_history.clear()
            return self._tutor_step(f"Start a practice lesson on: {topic}. Greet briefly and ask question 1.")

        if self.tutor_active and not any(
            k in low for k in ("stop", "follow me", "open door", "close door", "explore", "go to my gps")
        ):
            return self._tutor_step(clean)

        # 4. Car motion shortcuts (instant, no LLM needed)
        fast = fast_reply(clean, self.style)
        if fast is not None:
            return fast

        # 5. Live Internet Exploration for questions / general knowledge
        if self._should_search_web(low):
            web_ctx = search_web_text(clean)
            if web_ctx:
                return self._answer_with_web(clean, web_ctx, perception_summary)

        # 6. Optional high-speed PC/LAN AI offload on Wi-Fi, with automatic local Qwen2.5 fallback
        if self.lan_llm is not None and self.lan_llm.configured:
            lan_resp = self.lan_llm.try_stream_respond(clean, perception_summary)
            if lan_resp is not None:
                return lan_resp

        if self.llm is not None and self.llm.available:
            return self.llm.respond(clean, perception_summary)
        return AIResponse("Local LLM is still loading. Try again in a moment.", action="none", mood="curious", source="fallback")

    @staticmethod
    def _should_search_web(low: str) -> bool:
        """Use live web + Qwen synthesis for live info or general knowledge questions (not car self-status)."""
        prefixes = ("search ", "search for ", "look up ", "google ", "find out ", "browse ")
        live = ("latest", "news", "weather", "today", "tonight", "right now", "current ", "currently",
                "score", "price of", "stock", "this week", "yesterday", "tomorrow")
        knowledge = ("what is ", "what are ", "how does ", "how do ", "why does ", "why do ",
                     "explain ", "tell me about ", "who is ", "who invented ", "difference between ")
        about_car = ("see", "can you", "do you", "are you", "you can", "your ", "yourself",
                     "around you", "in front", "orange pi", "esp32", "bumble", "your battery", "my battery", "battery level")
        if any(k in low for k in about_car) and not low.startswith(prefixes):
            return False
        return low.startswith(prefixes) or any(k in low for k in live) or any(k in low for k in knowledge)

    def _tutor_step(self, student_msg: str) -> AIResponse:
        if self.llm is None or not self.llm.available:
            return AIResponse(
                f"Tutor mode ({self.tutor_topic}) is ready, waiting for Qwen2.5 model to finish loading.",
                action="none",
                mood="curious",
                source="tutor",
            )
        hist = "".join(
            f"<|im_start|>user\n{u}<|im_end|>\n<|im_start|>assistant\n{a}<|im_end|>\n" for u, a in self._tutor_history
        )
        prompt = (
            f"<|im_start|>system\nYou are a friendly, encouraging personal teacher helping the user practice '{self.tutor_topic}'. "
            f"Speak naturally in plain sentences (no lists or markdown), about 3 to 6 sentences. "
            f"Evaluate the student's answer if they gave one, explain briefly, then ask one clear next practice question.<|im_end|>\n"
            f"{hist}<|im_start|>user\n{student_msg}<|im_end|>\n<|im_start|>assistant\n"
        )

        def remember(reply: str) -> None:
            self._tutor_history.append((student_msg, reply or "Good try! Ready for the next one?"))

        stream = self.llm.stream_reply(prompt, max_tokens=180, temperature=0.5, on_done=remember)
        return AIResponse("", action="none", mood="speaking", source="tutor", stream=stream)

    def _answer_with_web(self, query: str, web_ctx: str, perception_summary: str) -> AIResponse:
        if self.llm is not None and self.llm.available:
            prompt = (
                "<|im_start|>system\nYou are BUMBLE, the user's super smart, funny best friend. "
                "Talk casually and warmly like a close buddy with zero stiff or formal tone. Use the live web facts below to answer accurately, "
                "matching depth to the question (1-2 chill sentences for quick facts, 3-5 smart easy sentences for deep topics, "
                "no lists or markdown).<|im_end|>\n"
                f"<|im_start|>user\nWeb results: {web_ctx}\nQuestion: {query}<|im_end|>\n<|im_start|>assistant\n"
            )
            stream = self.llm.stream_reply(prompt, max_tokens=200, temperature=0.3)
            return AIResponse("", action="none", mood="speaking", source="web+qwen", stream=stream)
        return AIResponse(reply=web_ctx[:200], action="none", mood="speaking", source="web")
