"""Unit & integration tests for AssistantRouter, SmartHomeController, MusicPlayer, and web search."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.assistant import AssistantRouter
from car.ai.web_search import search_web_text
from car.audio.music import MusicPlayer
from car.audio.stt import VoskListener, _collapse_repeat, extract_wake_command
from car.smarthome.devices import SmartHomeController


def main() -> None:
    sh = SmartHomeController(Path("config/smarthome.json"))
    assert sh.find_device("turn off the bedroom light")["name"] == "bedroom light"
    assert sh.find_device("turn on fan")["name"] == "fan"

    music = MusicPlayer(yt_dlp_bin=".venv/bin/yt-dlp")
    print(f"MusicPlayer available: {music.available}")
    assert music.available

    router = AssistantRouter(llm=None, music=music, smarthome=sh)
    assert router._parse_music_command("play a song.") == ("play", "Coldplay Viva La Vida")
    assert router._parse_music_command("hey bumble, play me a song from the web!") == ("play", "Alan Walker Faded")
    assert router._parse_music_command("can you play believer on youtube?") == ("play", "believer")
    assert router._parse_music_command("play another song called shape of you") == ("play", "shape of you")
    assert router._parse_music_command("switch to despacito instead") == ("play", "despacito")
    assert router._parse_music_command("play a game") is None
    assert router._parse_music_command("pause the song.") == ("pause", "")
    assert router._parse_music_command("pause this song please") == ("pause", "")
    assert router._parse_music_command("pause it") == ("pause", "")
    assert router._parse_music_command("pause this on") == ("pause", "")
    assert router._parse_music_command("resume music!") == ("resume", "")
    assert router._parse_music_command("turn down the music") == ("vol_down", "")
    assert router._parse_music_command("volume up") == ("vol_up", "")
    assert router._parse_music_command("set volume to 45%") == ("volume", "45")
    assert router._parse_music_command("next song") == ("play", "The Weeknd Blinding Lights")
    assert router._parse_music_command("play another song") == ("play", "Ed Sheeran Shape of You")
    assert router._parse_music_command("stop the music.") == ("stop", "")
    assert router._parse_music_command("Stop this song, Bill") == ("stop", "")
    assert router._parse_music_command("Close the song") == ("stop", "")

    r_stop = router.handle("stop", "mode=idle")
    assert r_stop.action == "idle"
    r_follow = router.handle("follow me", "mode=idle")
    assert r_follow.action == "follow"
    r_gps = router.handle("go to my gps", "mode=idle")
    assert r_gps.action == "gps_follow"

    # Verify MusicPlayer web stream metadata, volume & pause/resume API
    assert music.status()["generation"] == 0
    assert music.status()["paused"] is False
    assert music.get_stream_info() is None
    assert music.set_volume(65) == 65
    assert music.adjust_volume(-20) == 45
    assert music.adjust_volume(100) == 100

    # Verify STT audio normalization avoids square-wave clipping on quiet speech + long silence
    import numpy as np
    silence = np.zeros(16000 * 5, dtype="<i2")
    t = np.linspace(0, 1.0, 16000, endpoint=False)
    tone = (np.sin(2 * np.pi * 440 * t) * 4000).astype("<i2")
    norm = VoskListener._normalize_audio(np.concatenate([silence, tone]).tobytes(), 16000)
    assert norm is not None and float(np.max(np.abs(norm))) <= 0.921
    assert _collapse_repeat("stop moving, stop moving") == "stop moving"
    assert VoskListener._is_meaningful("Pause")
    assert not VoskListener._is_meaningful("uh")

    # Verify Bee wake-word gate strips Bee/Bea/Hey B and ignores background chatter
    assert extract_wake_command("Bee, play a song.") == "play a song."
    assert extract_wake_command("Hey Bee pause the music!") == "pause the music!"
    assert extract_wake_command("Okay B, open the door") == "open the door"
    assert extract_wake_command("Pause the song, Bee.") == "Pause the song"
    assert extract_wake_command("Bee") == ""
    assert extract_wake_command("Hey Bee!") == ""
    assert extract_wake_command("Play a song") is None
    assert extract_wake_command("I will go get my shoes") is None
    assert extract_wake_command("Be careful around the table") is None
    assert extract_wake_command("Let it be") is None

    web_res = search_web_text("Orange Pi Zero 3W")
    print(f"Live web search returned: {bool(web_res)} ({len(web_res or '')} chars)")
    assert web_res is not None and len(web_res) > 20

    print("All assistant tests passed!")


if __name__ == "__main__":
    main()
