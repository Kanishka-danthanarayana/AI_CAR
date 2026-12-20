"""Unified AI Assistant: Music, Practice Teacher, Internet Research, Smart Home, and Car Control."""

from __future__ import annotations

import random
import re
from collections import deque
from datetime import datetime
from typing import Callable, Optional

from car.ai.llm_brain import _SENSOR_TOPICS, AIResponse, LanLLMClient, LocalLLMBrain, fast_reply, wants_detail
from car.ai.memory import BeeMemory, TimerManager, parse_timer_command
from car.ai.web_search import submit_web_search
from car.audio.music import MusicPlayer
from car.audio.stt import extract_wake_command
from car.smarthome.devices import SmartHomeController


_DEFAULT_SONGS = (
    "Coldplay Viva La Vida",
    "Alan Walker Faded",
    "The Weeknd Blinding Lights",
    "Ed Sheeran Shape of You",
    "Daft Punk Get Lucky",
    "Imagine Dragons Believer",
    "Bruno Mars Uptown Funk",
    "Dua Lipa Levitating",
    "OneRepublic Counting Stars",
    "Avicii Wake Me Up",
    "Post Malone Sunflower",
    "Maroon 5 Sugar",
    "Billie Eilish Birds of a Feather",
    "Harry Styles As It Was",
    "Sia Unstoppable",
    "Linkin Park Numb",
    "Kasun Kalhara Mal Mitak",
    "Clarence Wijewardena Gamen Liyumak",
    "Yohani Manike Mage Hithe",
    "Rookantha Gunathilake Dawasak Da",
    "Daddy Ai Kale",
    "Sanuka Wickramasinghe Saragaye",
    "Coldplay Yellow",
    "Acoustic Guitar Relaxing Instrumental",
)

_SRI_LANKAN_SONGS = (
    "Kasun Kalhara Mal Mitak",
    "Kasun Kalhara Oba Apple Malak Wage",
    "Clarence Wijewardena Gamen Liyumak",
    "Clarence Wijewardena Sihina Lowak",
    "Rookantha Gunathilake Dawasak Da",
    "Rookantha Gunathilake Bambara Pahasa",
    "Yohani Manike Mage Hithe",
    "Sanuka Wickramasinghe Saragaye",
    "Daddy Ai Kale",
    "Bathiya and Santhush Siri Sangabodhi",
    "Milton Mallawarachchi Oruwaka Pawena",
    "W D Amaradeva Sasara Wasana Thuru",
    "Gypsies Kurumitto",
    "Lahiru Perera Rambari",
    "Ridma Weerawardena Kuveni",
    "Dinesh Gamage Hitha Langa",
    "Kanchana Anuradhi Nadagam Geeya",
    "Mihindu Ariyaratne Sihina Dewduwe",
    "Supun Perera Radhawani",
    "Umaria Sinhawansa Manda Pama",
)

_GENERIC_SL_SONG_RE = re.compile(
    r"^(?:(?:a|an|another|different|new|good|nice|any|some)\s+)*(?:sri\s*lankan|sinhala)(?:\s+(?:song|songs|music|track|tune|hits?))?$",
    re.I,
)

_MUSIC_STOP_RE = re.compile(
    r"(?:stop|halt|close|turn\s+off|shut\s+off|end)\s+(?:the\s+|this\s+|that\s+)?(?:music|song|track|playing)\b"
    r"|^(?:stop|close)\s+it\b"
)
_MUSIC_STOP_MISHEAR_RE = re.compile(r"^stop\s+(?:this|the|that)\s+(?:all|home|on|one)(?:\s*,?\s+\w+)?$")
_MUSIC_PAUSE_RE = re.compile(
    r"^(?:(?:hey|ok|okay|bumble|bee|bea|car|please|can\s+you|could\s+you)\s*[,.:;!?]*\s+)*"
    r"(?:pause|hold)(?:\s+(?:the\s+|this\s+|that\s+)?(?:music|song|track|playing|it|on|this\s+on))?"
    r"(?:\s*[,.:;!?]*\s+(?:please|bumble|bee|bea|car))?$"
)
_MUSIC_PAUSE_MISHEAR_RE = re.compile(r"^(?:ours|paws|pass|boss)\s+(?:the|this|that)\s+(?:song|music|track|on)$")
_MUSIC_RESUME_RE = re.compile(
    r"^(?:(?:hey|ok|okay|bumble|bee|bea|car|please|can\s+you|could\s+you)\s*[,.:;!?]*\s+)*"
    r"(?:resume|unpause|continue|keep\s+playing)(?:\s+(?:the\s+|this\s+|that\s+)?(?:music|song|track|it))?"
    r"(?:\s*[,.:;!?]*\s+(?:please|bumble|bee|bea|car))?$"
)
_MUSIC_NEXT_RE = re.compile(
    r"^(?:(?:hey|hi|try|pay|lay|ok|okay|bumble|bee|bea|car|please|can\s+you)\s*[,.:;!?]*\s+)*(?:next|skip|change)(?:\s+(?:the\s+|this\s+|a\s+)?(?:song|music|track))?(?:\s*[,.:;!?]*\s*(?:please|for\s+me|bee|bea))?$"
    r"|^(?:(?:hey|hi|try|pay|lay|ok|okay|bumble|bee|bea|car|please|can\s+you)\s*[,.:;!?]*\s+)*(?:play\s+)?(?:another|next|a\s+different|different|new)\s+(?:song|music|track)(?:\s*[,.:;!?]*\s*(?:please|for\s+me|bee|bea))?$"
)
_MUSIC_VOL_SET_RE = re.compile(
    r"(?:set\s+)?(?:the\s+)?(?:music\s+|song\s+)?volume(?:\s+(?:to|at))?\s+(\d{1,3})\s*%?"
)
_MUSIC_VOL_UP_RE = re.compile(
    r"(?:volume\s+up|turn\s+(?:up|it\s+up)(?:\s+the)?(?:\s+(?:music|song|volume))?|increase\s+(?:the\s+)?volume|louder)\b"
)
_MUSIC_VOL_DOWN_RE = re.compile(
    r"(?:volume\s+down|turn\s+(?:down|it\s+down)(?:\s+the)?(?:\s+(?:music|song|volume))?|decrease\s+(?:the\s+)?volume|lower\s+(?:the\s+)?volume|quieter|softer)\b"
)
_MUSIC_MUTE_RE = re.compile(r"^(?:(?:please|can\s+you)\s+)*(?:mute)(?:\s+(?:the\s+)?(?:music|song|sound))?$")
_MUSIC_UNMUTE_RE = re.compile(r"^(?:(?:please|can\s+you)\s+)*(?:unmute)(?:\s+(?:the\s+)?(?:music|song|sound))?$")
_MUSIC_PLAY_RE = re.compile(
    r"^(?:(?:hey|hi|try|ok|okay|bumble|bee|bea|car|please|can\s+you|could\s+you|will\s+you)\s*[,.:;!?]*\s+)*"
    r"(?:play(?:\s+me)?|switch\s+(?:to|song\s+to)|change\s+(?:song|music)?\s*to|put\s+on)"
    r"(?:\s+(?:another|different|some|good|next|new|the|any|a)\b)*\s*(.*)$"
)
_WEB_FILLER_RE = re.compile(
    r"\s*(?:from\s+(?:the\s+)?(?:web|internet|youtube|online)|on\s+(?:the\s+)?(?:web|youtube)|online|for\s+me|instead)\s*$"
)
_NON_MUSIC_PLAY_RE = re.compile(r"^(?:a\s+)?(?:game|chess|quiz|trivia|tic\s+tac\s+toe)\b")


class AssistantRouter:
    """Coordinates natural requests across music, memory, timers, tutor mode, web search, smart home, and car actions."""

    def __init__(
        self,
        llm: Optional[LocalLLMBrain],
        music: MusicPlayer,
        smarthome: Optional[SmartHomeController],
        style: str = "default",
        lan_llm: Optional[LanLLMClient] = None,
        memory: Optional[BeeMemory] = None,
        timers: Optional[TimerManager] = None,
    ) -> None:
        self.llm = llm
        self.lan_llm = lan_llm
        self.style = style
        self.music = music
        self.smarthome = smarthome
        self.memory = memory
        self.timers = timers
        self.tutor_active: bool = False
        self.tutor_topic: str = ""
        self._tutor_history: deque[tuple[str, str]] = deque(maxlen=4)
        self._song_deck: list[str] = []
        self._recent_songs: deque[str] = deque(maxlen=12)
        self._sl_song_deck: list[str] = []
        self._recent_sl_songs: deque[str] = deque(maxlen=14)

    def pick_random_song(self, advance: bool = True) -> str:
        """Pick a fresh non-repeating song from a shuffled deck of defaults + user favorites."""
        seen: set[str] = set()
        candidates: list[str] = []
        favs = self.memory.list_favorites() if self.memory is not None else []
        for s in (*_DEFAULT_SONGS, *favs):
            k = s.strip().lower()
            if k and k not in seen:
                seen.add(k)
                candidates.append(s.strip())
        if not self._song_deck:
            recent = {r.lower() for r in self._recent_songs}
            deck = [c for c in candidates if c.lower() not in recent] or list(candidates)
            random.shuffle(deck)
            self._song_deck = deck
        if not advance:
            return self._song_deck[-1]
        pick = self._song_deck.pop()
        self._recent_songs.append(pick)
        return pick

    def pick_sri_lankan_song(self, advance: bool = True) -> str:
        """Pick a fresh non-repeating single-track Sri Lankan / Sinhala song."""
        if not self._sl_song_deck:
            recent = {r.lower() for r in self._recent_sl_songs}
            deck = [s for s in _SRI_LANKAN_SONGS if s.lower() not in recent] or list(_SRI_LANKAN_SONGS)
            random.shuffle(deck)
            self._sl_song_deck = deck
        if not advance:
            return self._sl_song_deck[-1]
        pick = self._sl_song_deck.pop()
        self._recent_sl_songs.append(pick)
        return pick

    def _record_turn(self, user_text: str, reply: str) -> None:
        if self.llm is not None:
            self.llm.record_turn(user_text, reply)
        if self.lan_llm is not None:
            self.lan_llm.record_turn(user_text, reply)

    def _memory_ctx(self) -> str:
        return self.memory.prompt_context() if self.memory is not None else ""

    @staticmethod
    def _clean_song_query(rest: str) -> str:
        low = rest.lower()
        if re.search(r"\b(?:kazun|kasun)\s+(?:kalhar\w*|kanhar\w*)|\bcousin\s+call\s+her\b", low):
            return "Kasun Kalhara"
        if re.search(r"\b(?:clarence|clarens|clarice)\b.*(?:wije\w*|goodness|soul|video|song|which)", low):
            return "Clarence Wijewardena"
        cleaned = re.sub(
            r"\bsing[\s,]+hala(?:\s+soul)?\b|\bsinghala(?:\s+soul)?\b|\bsinhala\s+soul\b",
            "Sinhala song",
            rest,
            flags=re.I,
        )
        cleaned = re.sub(r"\bsri\s*lankan?\s+soul\b", "Sri Lankan song", cleaned, flags=re.I)
        return re.sub(r"\bsrilankan\b", "Sri Lankan", cleaned, flags=re.I)

    def _parse_music_command(
        self,
        text: str,
        allow_idle_stop_mishear: bool = False,
        advance: bool = True,
    ) -> Optional[tuple[str, str]]:
        """Return `(action, arg)` when text asks to play or control web music."""
        w = extract_wake_command(text)
        if w:
            text = w
        norm = re.sub(r"[.!?,\"']+$", "", text.strip().lower()).strip()
        if not norm:
            return None
        if _MUSIC_STOP_RE.search(norm) or norm in ("music off", "stop music", "stop the music"):
            return "stop", ""
        if allow_idle_stop_mishear and self.music.is_playing and _MUSIC_STOP_MISHEAR_RE.match(norm):
            return "stop", ""
        if _MUSIC_PAUSE_RE.match(norm) or (self.music.is_playing and _MUSIC_PAUSE_MISHEAR_RE.match(norm)):
            return "pause", ""
        if _MUSIC_RESUME_RE.match(norm):
            return "resume", ""
        m_vol = _MUSIC_VOL_SET_RE.search(norm)
        if m_vol:
            return "volume", m_vol.group(1)
        if _MUSIC_VOL_UP_RE.search(norm):
            return "vol_up", ""
        if _MUSIC_VOL_DOWN_RE.search(norm):
            return "vol_down", ""
        if _MUSIC_MUTE_RE.match(norm):
            return "volume", "0"
        if _MUSIC_UNMUTE_RE.match(norm):
            return "volume", "80"
        if _MUSIC_NEXT_RE.match(norm):
            queued = self.music.pop_queued() if advance else None
            if queued:
                return "play", queued
            return "play", self.pick_random_song(advance=advance)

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
        if rest in (
            "", "something", "anything", "random", "random song", "good song",
            "a song", "song", "music", "nice song", "any song",
            "that", "this", "one", "that song", "this song", "it",
        ):
            return "play", self.pick_random_song(advance=advance)
        cleaned = self._clean_song_query(rest)
        if _GENERIC_SL_SONG_RE.match(cleaned):
            return "play", self.pick_sri_lankan_song(advance=advance)
        return "play", cleaned

    def try_fast_music_control(self, text: str, car_mode: str = "idle") -> Optional[AIResponse]:
        """Execute instant playback/volume controls (`stop`, `pause`, `resume`, `volume`) without queuing."""
        music_cmd = self._parse_music_command(text, allow_idle_stop_mishear=(car_mode == "idle"), advance=False)
        if music_cmd is None or music_cmd[0] == "play":
            return None
        act, arg = music_cmd
        if act == "stop":
            self.music.stop()
            return AIResponse("Stopped the music.", action="none", mood="happy", source="music")
        if act == "pause":
            ok, msg = self.music.pause()
            return AIResponse(msg, action="none", mood="happy" if ok else "curious", source="music")
        if act == "resume":
            ok, msg = self.music.resume()
            return AIResponse(msg, action="none", mood="happy" if ok else "curious", source="music")
        if act == "volume":
            vol = self.music.set_volume(int(arg))
            return AIResponse(f"Music volume set to {vol}%.", action="none", mood="happy", source="music")
        if act == "vol_up":
            vol = self.music.adjust_volume(15)
            return AIResponse(f"Turned music volume up to {vol}%.", action="none", mood="happy", source="music")
        if act == "vol_down":
            vol = self.music.adjust_volume(-15)
            return AIResponse(f"Turned music volume down to {vol}%.", action="none", mood="happy", source="music")
        return None

    def _wifi_needed_reply(self, kind: str, query: str = "") -> AIResponse:
        """Return a natural, situation-aligned reply when Bluetooth-only mode needs Wi-Fi."""
        q = query.strip()
        low = q.lower()
        if kind == "music":
            if q == "__favorites__":
                msg = "Connect through Wi-Fi to play your favorite songs."
            elif q == "__queue__":
                msg = "Connect through Wi-Fi to queue and play songs."
            elif not q or q in ("something", "anything", "random", "random song", "good song", "a song", "song", "music"):
                msg = "Connect through Wi-Fi to play songs."
            else:
                msg = f"Connect through Wi-Fi to play {q}."
            return AIResponse(msg, action="none", mood="curious", source="bluetooth")
        if kind == "smarthome":
            return AIResponse("Connect through Wi-Fi to control smart home devices.", action="none", mood="curious", source="bluetooth")
        if kind == "web":
            if any(k in low for k in ("weather", "forecast", "temperature outside", "rain")):
                msg = "Connect through Wi-Fi so I can check the weather for you."
            elif any(k in low for k in ("news", "headlines", "latest")):
                msg = "Connect through Wi-Fi so I can check the latest news."
            elif any(k in low for k in ("price", "stock", "score", "match", "exchange rate")):
                msg = "Connect through Wi-Fi so I can check live prices and scores."
            elif low.startswith(("search ", "search for ", "look up ", "google ", "find out ", "browse ")):
                msg = "Connect through Wi-Fi so I can search the web for that."
            else:
                msg = "Connect through Wi-Fi so I can look that up online."
            return AIResponse(msg, action="none", mood="curious", source="bluetooth")
        return AIResponse("Connect through Wi-Fi to use that feature.", action="none", mood="curious", source="bluetooth")

    def _handle_utility_intent(self, clean: str, low: str, offline_only: bool = False) -> Optional[AIResponse]:
        """Handle instant timers, persistent memory, song queue/favorites, chat mode, snapshot, and clock."""
        norm = re.sub(r"[.!?,]+$", "", low).strip()

        # Chat mode toggles
        if re.match(r"^(?:enable|start|enter|turn\s+on)?\s*(?:chat|continuous|conversation)\s+mode$|^let'?s\s+(?:chat|talk)(?:\s+freely)?$", norm):
            return AIResponse(
                "Chat mode is on! Talk naturally without saying Bee. Say stop chatting anytime.",
                action="chat_on", mood="listening", source="assistant",
            )
        if re.match(r"^(?:stop|exit|end|quit|disable|turn\s+off)\s+(?:chat|chatting|continuous|conversation)(?:\s+mode)?$|^back\s+to\s+wake\s+mode$", norm):
            return AIResponse("Got it, switching back to Bee wake mode.", action="chat_off", mood="happy", source="assistant")

        # Instant snapshot
        if re.search(r"\b(?:take|snap|capture)\s+(?:a\s+)?(?:photo|picture|snapshot|pic)\b", norm):
            return AIResponse("Taking a snapshot now.", action="snapshot", mood="happy", source="assistant")

        # Instant clock / date / active song queries (avoids LLM hallucination)
        if re.search(r"^(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:current\s+)?time|what\s+time\s+is\s+it|tell\s+me\s+the\s+time|time\s+now)$", norm):
            now_str = datetime.now().strftime("%I:%M %p").lstrip("0")
            return AIResponse(f"It's {now_str}.", action="none", mood="happy", source="assistant")
        if re.search(r"^(?:what(?:'s|\s+is)\s+(?:the\s+)?(?:today'?s\s+)?date|what\s+day\s+is\s+(?:it|today))$", norm):
            return AIResponse(datetime.now().strftime("Today is %A, %B %d, %Y."), action="none", mood="happy", source="assistant")
        if re.search(r"^(?:what\s+(?:song|music|track)\s+is\s+(?:this|playing)|what'?s\s+playing)$", norm):
            title = self.music.current_title
            reply = f"Currently playing {title}." if title else "Nothing is playing right now."
            return AIResponse(reply, action="none", mood="happy", source="music")

        # Timers
        if self.timers is not None:
            t_cmd = parse_timer_command(clean)
            if t_cmd is not None:
                kind, secs, label = t_cmd
                if kind == "add":
                    _, span = self.timers.add_timer(secs, label)
                    msg = f"Timer set for {span}" + (f": {label}." if label != "Timer" else ".")
                    return AIResponse(msg, action="none", mood="happy", source="timer")
                if kind == "list":
                    active = self.timers.list_active()
                    msg = "Active timers: " + ", ".join(active) + "." if active else "No active timers right now."
                    return AIResponse(msg, action="none", mood="happy", source="timer")
                if kind == "cancel":
                    n = self.timers.cancel_all()
                    msg = f"Cancelled {n} timer{'s' if n != 1 else ''}." if n else "No active timers to cancel."
                    return AIResponse(msg, action="none", mood="happy", source="timer")

        # Music queue & saved favorites
        m_queue = re.match(r"^(?:queue|add\s+to\s+queue)\s+(.+)$", norm)
        if not m_queue:
            m_queue = re.match(r"^add\s+(.+?)\s+to\s+(?:the\s+)?(?:music\s+)?queue$", norm)
        if m_queue:
            if offline_only:
                return self._wifi_needed_reply("music", "__queue__")
            q = self._clean_song_query(m_queue.group(1).strip())
            pos = self.music.enqueue(q)
            return AIResponse(f"Queued {q} at position {pos}.", action="none", mood="happy", source="music")

        if self.memory is not None:
            if re.search(r"\b(?:save|favorite|favourite|like)\s+(?:this|the)\s+(?:song|track|music)\b|\badd\s+(?:this\s+song\s+)?to\s+favou?rites\b", norm):
                title = self.music.current_title
                if not title:
                    return AIResponse("Play a song first and I'll save it to your favorites.", action="none", mood="curious", source="music")
                self.memory.add_favorite(title)
                return AIResponse(f"Saved {title} to your favorites.", action="none", mood="happy", source="memory")
            if re.search(r"\bplay\s+(?:my\s+)?favou?rite(?:s|\s+songs?)?\b", norm):
                if offline_only:
                    return self._wifi_needed_reply("music", "__favorites__")
                favs = self.memory.list_favorites()
                if not favs:
                    return AIResponse("You haven't saved any favorite songs yet.", action="none", mood="curious", source="memory")
                for extra in favs[1:]:
                    self.music.enqueue(extra)
                ok, msg = self.music.play(favs[0])
                return AIResponse(f"Playing your favorites, starting with {msg}." if ok else msg, action="none", mood="happy" if ok else "alert", source="music")

            # Long-term memory remember / forget / recall
            m_rem = re.match(r"^(?:please\s+)?remember(?:\s+that)?\s+(.+)$", clean, re.IGNORECASE)
            if not m_rem:
                m_rem = re.match(r"^(?:my\s+name\s+is|call\s+me)\s+([a-zA-Z][a-zA-Z0-9 .'-]{1,40})$", clean, re.IGNORECASE)
                if m_rem:
                    fact = f"User's name is {m_rem.group(1).strip()}"
                    self.memory.remember(fact)
                    return AIResponse(f"Nice to meet you, {m_rem.group(1).strip()}! I'll remember that.", action="none", mood="happy", source="memory")
            if m_rem:
                fact = m_rem.group(1).strip()
                if self.memory.remember(fact):
                    return AIResponse(f"Got it, I'll remember: {fact}.", action="none", mood="happy", source="memory")
            m_fgt = re.match(r"^(?:please\s+)?forget(?:\s+about)?\s+(.+)$", clean, re.IGNORECASE)
            if m_fgt:
                removed = self.memory.forget(m_fgt.group(1))
                msg = f"Done, removed {removed} saved note{'s' if removed != 1 else ''}." if removed else "I didn't have anything saved matching that."
                return AIResponse(msg, action="none", mood="happy", source="memory")
            if re.search(
                r"\bwhat\s+(?:(?:do|did)\s+you\s+(?:remember(?:\s+about\s+me)?|know\s+about\s+me)|is\s+my\s+name|are\s+my\s+notes)\b",
                norm,
            ):
                facts = self.memory.list_facts()
                msg = "Here is what I remember: " + "; ".join(facts[-6:]) + "." if facts else "I haven't saved any personal notes about you yet."
                return AIResponse(msg, action="none", mood="happy", source="memory")

        return None

    def _try_deterministic(self, clean: str, perception_summary: str, offline_only: bool = False) -> Optional[AIResponse]:
        """Try instant non-LLM actions cleanly (used by both single and compound requests)."""
        low = clean.lower()
        fast_mus = self.try_fast_music_control(clean)
        if fast_mus is not None:
            return fast_mus
        util = self._handle_utility_intent(clean, low, offline_only=offline_only)
        if util is not None:
            return util
        music_cmd = self._parse_music_command(low, advance=(not offline_only))
        if music_cmd is not None:
            _, arg = music_cmd
            if offline_only:
                is_generic_sl = bool(
                    arg in _SRI_LANKAN_SONGS
                    and not any(w in low for w in re.findall(r"[a-z]{4,}", arg.lower()))
                )
                is_generic = bool(
                    re.match(
                        r"^(?:.*?\b)?(?:play(?:\s+me)?|put\s+on)\s+(?:another|different|some|good|next|new|a|any|random|nice)?\s*(?:song|music|track|something|anything)?(?:\s+from\s+.*)?$",
                        low,
                    )
                ) or (
                    arg in _DEFAULT_SONGS
                    and not any(w in low for w in re.findall(r"[a-z]{4,}", arg.lower()))
                )
                if is_generic_sl:
                    return self._wifi_needed_reply("music", "Sri Lankan songs")
                return self._wifi_needed_reply("music", "" if is_generic else arg)
            ok, msg = self.music.play(arg)
            reply = f"Playing {msg}." if ok else msg
            return AIResponse(reply, action="none", mood="happy" if ok else "alert", source="music")
        m_turn = re.search(r"\b(?:turn|switch)\s+(on|off)\s+(?:the\s+)?(.+)$", low)
        if m_turn and self.smarthome is not None and self.smarthome.find_device(m_turn.group(2)) is not None:
            if offline_only:
                return self._wifi_needed_reply("smarthome")
            turn_on = m_turn.group(1) == "on"
            target = m_turn.group(2).strip()
            ok, msg = self.smarthome.set_power(target, turn_on)
            return AIResponse(msg, action="none", mood="happy" if ok else "alert", source="wifi-home")
        if not self.tutor_active:
            fast = fast_reply(clean, self.style)
            if fast is not None:
                return fast
        return None

    def handle(
        self,
        text: str,
        perception_summary: str,
        on_status: Optional[Callable[[str], None]] = None,
        offline_only: bool = False,
    ) -> AIResponse:
        clean = text.strip()
        w = extract_wake_command(clean)
        if w:
            clean = w
        low = clean.lower()

        # Support safe compound requests ("turn on the light and play Believer", "open the door and follow me")
        if not low.startswith(("what ", "who ", "why ", "how ", "explain ", "search ")):
            parts = re.split(r"\s+(?:and\s+then|then|and)\s+", clean, maxsplit=1, flags=re.IGNORECASE)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                first = self._try_deterministic(parts[0].strip(), perception_summary, offline_only=offline_only)
                if first is not None and first.stream is None:
                    second = self._handle_single(parts[1].strip(), perception_summary, on_status=on_status, offline_only=offline_only)
                    if second.stream is None:
                        act = first.action if first.action != "none" else second.action
                        extras = (
                            ((second.action,) if first.action != "none" and second.action != "none" else ())
                            + second.extra_actions
                        )
                        combined = f"{first.reply} {second.reply}".strip()
                        self._record_turn(clean, combined)
                        return AIResponse(combined, action=act, mood=second.mood, source=second.source, extra_actions=extras)
                    second.extra_actions = ((first.action,) if first.action != "none" else ()) + second.extra_actions
                    return second

        resp = self._handle_single(clean, perception_summary, on_status=on_status, offline_only=offline_only)
        if resp.stream is None and resp.reply:
            self._record_turn(clean, resp.reply)
        return resp

    def _generate_search_note(self, clean: str) -> Optional[str]:
        if self.lan_llm is not None and self.lan_llm.configured:
            note = self.lan_llm.generate_wait_note(clean)
            if note:
                return note
        if self.llm is not None and self.llm.available:
            return self.llm.generate_wait_note(clean)
        return None

    def _handle_single(
        self,
        clean: str,
        perception_summary: str,
        on_status: Optional[Callable[[str], None]] = None,
        offline_only: bool = False,
    ) -> AIResponse:
        low = clean.lower()

        # 1. Music, timers, memory, utility & smart home shortcuts
        det = self._try_deterministic(clean, perception_summary, offline_only=offline_only)
        if det is not None:
            return det

        # 2. Practice / Teacher mode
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

        # 3. Live Internet Exploration for questions / general knowledge
        if self._should_search_web(low):
            if offline_only:
                return self._wifi_needed_reply("web", clean)
            web_future = submit_web_search(clean)
            wait_note = self._generate_search_note(clean)
            if wait_note and on_status is not None:
                on_status(wait_note)
            web_ctx = web_future.result()
            if web_ctx:
                return self._answer_with_web(clean, web_ctx, perception_summary)

        # 4. Optional high-speed PC/LAN AI offload on Wi-Fi, with automatic local Qwen2.5 fallback
        mem_ctx = self._memory_ctx()
        if not offline_only and self.lan_llm is not None and self.lan_llm.configured:
            lan_resp = self.lan_llm.try_stream_respond(clean, perception_summary, memory_context=mem_ctx)
            if lan_resp is not None:
                return lan_resp

        if self.llm is not None and self.llm.available:
            return self.llm.respond(clean, perception_summary, memory_context=mem_ctx)
        # Dependency-free fallback when local/LAN LLM isn't loaded: still answer status/sensor/memory queries
        if _SENSOR_TOPICS.search(low):
            mem_note = ""
            if mem_ctx and any(k in low for k in ("owner", "producer", "creator", "country", "origin", "remember", "name")):
                mem_note = f" Notes: {'; '.join(self.memory.list_facts()[-3:])}." if self.memory is not None and self.memory.list_facts() else ""
            return AIResponse(
                f"Right now: {perception_summary}.{mem_note}",
                action="none",
                mood="curious",
                source="fallback",
            )
        return AIResponse("Local LLM is still loading. Try commands, music, timers, or ask about my status.", action="none", mood="curious", source="fallback")

    @staticmethod
    def _should_search_web(low: str) -> bool:
        """Use live web + Qwen synthesis for live info or general knowledge questions (not car self-status)."""
        prefixes = ("search ", "search for ", "look up ", "google ", "find out ", "browse ")
        live = ("latest", "news", "weather", "today", "tonight", "right now", "current ", "currently",
                "score", "price of", "stock", "this week", "yesterday", "tomorrow")
        knowledge = ("what is ", "what are ", "how does ", "how do ", "why does ", "why do ",
                     "explain ", "tell me about ", "who is ", "who invented ", "difference between ",
                     "what do you know about ")
        about_car = ("see", "can you", "do you", "are you", "you can", "your ", "yourself",
                     "around you", "in front", "orange pi", "esp32", "bee", "bumble",
                     "this car", "car's", "owner", "producer", "creator", "made you", "built you", "origin",
                     "your battery", "my battery", "battery level", "save battery", "save you a battery",
                     "power mode", "sentry mode", "follow mode")
        if low.startswith("what do you know about ") and not any(
            k in low for k in ("yourself", "your ", "bee", "bumble", "orange pi", "esp32", " me", " my ")
        ):
            return True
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
            f"<|im_start|>system\nYou are Bee, a friendly, encouraging personal teacher helping the user practice '{self.tutor_topic}'. "
            f"Speak naturally in plain sentences (no lists or markdown), about 3 to 6 sentences. "
            f"Evaluate the student's answer if they gave one, explain briefly, then ask one clear next practice question.<|im_end|>\n"
            f"{hist}<|im_start|>user\n{student_msg}<|im_end|>\n<|im_start|>assistant\n"
        )

        def remember(reply: str) -> None:
            self._tutor_history.append((student_msg, reply or "Good try! Ready for the next one?"))
            self._record_turn(student_msg, reply)

        stream = self.llm.stream_reply(prompt, max_tokens=180, temperature=0.5, on_done=remember)
        return AIResponse("", action="none", mood="speaking", source="tutor", stream=stream)

    def _answer_with_web(self, query: str, web_ctx: str, perception_summary: str) -> AIResponse:
        mem_ctx = self._memory_ctx()
        # Use fast LAN PC LLM if configured, else local Qwen2.5
        if self.lan_llm is not None and self.lan_llm.configured:
            enriched = f"Web results: {web_ctx}\nQuestion: {query}"
            lan_resp = self.lan_llm.try_stream_respond(enriched, perception_summary, memory_context=mem_ctx)
            if lan_resp is not None:
                return lan_resp
        if self.llm is not None and self.llm.available:
            mem_line = f"\nUser notes: {mem_ctx}" if mem_ctx else ""
            detail = wants_detail(query)
            len_rule = (
                "Give a clear 3-4 sentence explanation (no lists or markdown)."
                if detail
                else "Keep it brief: 1-2 short natural sentences (under 35 words, no lists or markdown)."
            )
            prompt = (
                "<|im_start|>system\nYou are Bee, this smart AI Audi RS7 car speaking in first person ('I', 'my') like the user's loyal, witty best friend. "
                f"Use the live web facts below to answer accurately. {len_rule}{mem_line}<|im_end|>\n"
                f"<|im_start|>user\nWeb results: {web_ctx}\nQuestion: {query}<|im_end|>\n<|im_start|>assistant\n"
            )
            stream = self.llm.stream_reply(
                prompt,
                max_tokens=(160 if detail else 85),
                temperature=0.3,
                on_done=lambda r: self._record_turn(query, r),
            )
            return AIResponse("", action="none", mood="speaking", source="web+qwen", stream=stream)
        return AIResponse(reply=web_ctx[:200], action="none", mood="speaking", source="web")
