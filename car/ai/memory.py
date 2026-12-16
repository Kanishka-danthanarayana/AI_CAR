"""Persistent long-term memory, song favorites, and voice timers for Bee."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional


class BeeMemory:
    """Thread-safe JSON store for user facts, preferences, and favorite songs."""

    MAX_FACTS = 40
    MAX_FAVORITES = 30

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        self._facts: list[str] = []
        self._favorites: list[str] = []
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                facts = data.get("facts") or []
                favs = data.get("favorites") or []
                self._facts = [str(f).strip() for f in facts if str(f).strip()][: self.MAX_FACTS]
                self._favorites = [str(s).strip() for s in favs if str(s).strip()][: self.MAX_FAVORITES]
        except Exception:
            pass

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"facts": self._facts, "favorites": self._favorites}, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except OSError as exc:
            print(f"[WARN] Could not save Bee memory: {exc}")

    def remember(self, fact: str) -> bool:
        clean = re.sub(r"\s+", " ", fact.strip(" .!?"))
        if not clean:
            return False
        key = clean.lower()
        with self._lock:
            self._facts = [f for f in self._facts if f.lower() != key]
            self._facts.append(clean)
            if len(self._facts) > self.MAX_FACTS:
                self._facts = self._facts[-self.MAX_FACTS :]
            self._save_locked()
        return True

    def forget(self, keyword: str) -> int:
        kw = keyword.strip().lower()
        if not kw:
            return 0
        with self._lock:
            before = len(self._facts)
            if kw in ("all", "everything"):
                self._facts.clear()
            else:
                self._facts = [f for f in self._facts if kw not in f.lower()]
            removed = before - len(self._facts)
            if removed > 0:
                self._save_locked()
        return removed

    def list_facts(self) -> list[str]:
        with self._lock:
            return list(self._facts)

    def add_favorite(self, song: str) -> bool:
        clean = song.strip()
        if not clean:
            return False
        key = clean.lower()
        with self._lock:
            self._favorites = [s for s in self._favorites if s.lower() != key]
            self._favorites.append(clean)
            if len(self._favorites) > self.MAX_FAVORITES:
                self._favorites = self._favorites[-self.MAX_FAVORITES :]
            self._save_locked()
        return True

    def list_favorites(self) -> list[str]:
        with self._lock:
            return list(self._favorites)

    def prompt_context(self) -> str:
        with self._lock:
            parts: list[str] = []
            if self._facts:
                parts.append("Facts I know: " + "; ".join(self._facts[-8:]))
            if self._favorites:
                parts.append("My favorite songs: " + ", ".join(self._favorites[-5:]))
            return " | ".join(parts)


@dataclass
class _TimerItem:
    tid: int
    label: str
    duration_s: float
    fire_at: float


class TimerManager:
    """Thread-safe voice timers and reminders."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._next_id = 1
        self._timers: list[_TimerItem] = []

    def add_timer(self, duration_s: float, label: str = "Timer") -> tuple[int, str]:
        secs = max(1.0, float(duration_s))
        clean_label = label.strip() or "Timer"
        now = time.monotonic()
        with self._lock:
            tid = self._next_id
            self._next_id += 1
            self._timers.append(_TimerItem(tid=tid, label=clean_label, duration_s=secs, fire_at=now + secs))
        return tid, format_duration(secs)

    def cancel_all(self, keyword: str = "") -> int:
        kw = keyword.strip().lower()
        with self._lock:
            before = len(self._timers)
            if not kw or kw in ("all", "everything", "timer", "timers"):
                self._timers.clear()
            else:
                self._timers = [t for t in self._timers if kw not in t.label.lower()]
            return before - len(self._timers)

    def list_active(self) -> list[str]:
        now = time.monotonic()
        with self._lock:
            return [
                f"{t.label} ({format_duration(max(0.0, t.fire_at - now))} left)"
                for t in sorted(self._timers, key=lambda x: x.fire_at)
            ]

    def active_count(self) -> int:
        with self._lock:
            return len(self._timers)

    def pop_due(self) -> list[str]:
        now = time.monotonic()
        due: list[str] = []
        keep: list[_TimerItem] = []
        with self._lock:
            for item in self._timers:
                if now >= item.fire_at:
                    due.append(item.label)
                else:
                    keep.append(item)
            self._timers = keep
        return due


def format_duration(seconds: float) -> str:
    total = max(1, int(round(seconds)))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    parts: list[str] = []
    if hrs:
        parts.append(f"{hrs} hour{'s' if hrs != 1 else ''}")
    if mins:
        parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
    if secs or not parts:
        parts.append(f"{secs} second{'s' if secs != 1 else ''}")
    return " ".join(parts)


_UNIT_MAP = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "m": 60.0, "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
    "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0,
}
_WORD_NUMS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "fifteen": 15,
    "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45, "half": 0.5,
}
_TIMER_ADD_PRE_RE = re.compile(
    r"set\s+(?:a\s+)?(.+?)\s+(?:timer|alarm|reminder)(?:\s+(?:for|to|about)\s+(.+))?$",
    re.IGNORECASE,
)
_TIMER_ADD_RE = re.compile(
    r"(?:set\s+(?:a\s+)?(?:timer|alarm|reminder)|remind\s+me)(?:\s+(?:for|in))?\s+(.+)$",
    re.IGNORECASE,
)
_TIMER_LIST_RE = re.compile(r"(?:check|list|show|what(?:'s|\s+is))\s+(?:my\s+|the\s+|active\s+)?timers?|how\s+much\s+time\s+(?:is\s+)?left", re.I)
_TIMER_CANCEL_RE = re.compile(r"(?:cancel|stop|clear|delete|remove)\s+(?:the\s+|my\s+|all\s+)?timers?", re.I)


def parse_timer_command(text: str) -> Optional[tuple[str, float, str]]:
    """Return `('add', seconds, label)`, `('list', 0, '')`, `('cancel', 0, '')`, or None."""
    norm = re.sub(r"[.!?,]+$", "", text.strip())
    low = norm.lower()
    if _TIMER_CANCEL_RE.search(low):
        return "cancel", 0.0, ""
    if _TIMER_LIST_RE.search(low):
        return "list", 0.0, ""
    pre_m = _TIMER_ADD_PRE_RE.search(low)
    if pre_m:
        body = pre_m.group(1).strip()
        explicit_label = (pre_m.group(2) or "").strip()
    else:
        m = _TIMER_ADD_RE.search(low)
        if not m:
            return None
        body = m.group(1).strip()
        explicit_label = ""
    total_s = 0.0
    consumed_end = 0
    for um in re.finditer(
        r"(\d+(?:\.\d+)?|half|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty|forty(?:-five)?|an?)\s+"
        r"(hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b",
        body,
        re.IGNORECASE,
    ):
        num_tok = um.group(1).lower()
        unit = _UNIT_MAP.get(um.group(2).lower(), 0.0)
        val = float(_WORD_NUMS[num_tok]) if num_tok in _WORD_NUMS else float(num_tok)
        total_s += val * unit
        consumed_end = um.end()
    if total_s <= 0:
        return None
    tail = explicit_label or re.sub(r"^(?:to|for|about)\s+", "", body[consumed_end:].strip(), flags=re.IGNORECASE).strip()
    return "add", total_s, tail or "Timer"
