"""Unit & integration tests for AssistantRouter, SmartHomeController, MusicPlayer, and web search."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.assistant import AssistantRouter
from car.ai.web_search import search_web_text
from car.audio.music import MusicPlayer
from car.smarthome.devices import SmartHomeController


def main() -> None:
    sh = SmartHomeController(Path("config/smarthome.json"))
    assert sh.find_device("turn off the bedroom light")["name"] == "bedroom light"
    assert sh.find_device("turn on fan")["name"] == "fan"

    music = MusicPlayer(yt_dlp_bin=".venv/bin/yt-dlp")
    print(f"MusicPlayer available: {music.available}")
    assert music.available

    router = AssistantRouter(llm=None, music=music, smarthome=sh)
    r_stop = router.handle("stop", "mode=idle")
    assert r_stop.action == "idle"
    r_follow = router.handle("follow me", "mode=idle")
    assert r_follow.action == "follow"
    r_gps = router.handle("go to my gps", "mode=idle")
    assert r_gps.action == "gps_follow"

    web_res = search_web_text("Orange Pi Zero 3W")
    print(f"Live web search returned: {bool(web_res)} ({len(web_res or '')} chars)")
    assert web_res is not None and len(web_res) > 20

    print("All assistant tests passed!")


if __name__ == "__main__":
    main()
