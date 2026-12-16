"""Unit & integration tests for AssistantRouter, SmartHomeController, MusicPlayer, and web search."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.assistant import AssistantRouter
from car.ai.memory import BeeMemory, TimerManager, parse_timer_command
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

    # Verify BeeMemory, TimerManager, queue/favorites, phonetic cleanup, and compound intents
    import tempfile
    import time

    with tempfile.TemporaryDirectory() as tmp:
        mem_file = Path(tmp) / "bee_memory.json"
        mem = BeeMemory(mem_file)
        timers = TimerManager()
        smart_router = AssistantRouter(llm=None, music=music, smarthome=sh, memory=mem, timers=timers)

        # Memory roundtrip via router + reload
        r_mem = smart_router.handle("remember my name is Kanishka", "mode=idle")
        assert r_mem.source == "memory"
        assert "my name is Kanishka" in mem.list_facts()
        mem2 = BeeMemory(mem_file)
        assert "my name is Kanishka" in mem2.list_facts()
        r_recall = smart_router.handle("what did you remember about me?", "mode=idle")
        assert "Kanishka" in r_recall.reply

        # Timers & reminders
        assert parse_timer_command("set a 5 minute timer for coffee") == ("add", 300.0, "coffee")
        r_tm = smart_router.handle("set a 1 second timer for stretch", "mode=idle")
        assert r_tm.source == "timer" and timers.active_count() == 1
        time.sleep(1.1)
        assert timers.pop_due() == ["stretch"]
        assert timers.active_count() == 0

        # Music queue & phonetic cleanup
        assert smart_router._clean_song_query("kazun kalharis") == "Kasun Kalhara"
        assert smart_router._clean_song_query("clarence wijewardana") == "Clarence Wijewardena"
        r_q1 = smart_router.handle("queue believer", "mode=idle")
        assert "position 1" in r_q1.reply and music.list_queue() == ["believer"]
        assert music.pop_queued() == "believer" and music.list_queue() == []

        # Favorites empty prompt check & forgetting memory
        r_fav_empty = smart_router.handle("play my favorites", "mode=idle")
        assert "haven't saved any favorite songs yet" in r_fav_empty.reply
        mem.add_favorite("Coldplay Viva La Vida")
        assert "My favorite songs: Coldplay Viva La Vida" in mem.prompt_context()
        assert mem.forget("Kanishka") == 1

        # Instant clock / date, sentry, chat mode, snapshot, and compound commands
        r_time = smart_router.handle("what time is it", "mode=idle")
        assert r_time.source == "assistant" and (":" in r_time.reply)
        r_date = smart_router.handle("what day is today", "mode=idle")
        assert r_date.source == "assistant" and "Today is" in r_date.reply
        assert smart_router.handle("sentry mode", "mode=idle").action == "sentry"
        assert smart_router.handle("let's chat", "mode=idle").action == "chat_on"
        assert smart_router.handle("stop chatting", "mode=idle").action == "chat_off"
        assert smart_router.handle("take a photo", "mode=idle").action == "snapshot"

        r_comp = smart_router.handle("open the door and follow me", "mode=idle")
        assert r_comp.action == "open_door" and r_comp.extra_actions == ("follow",)
        r_comp_pause = smart_router.handle("turn on fan and close the door", "mode=idle")
        assert r_comp_pause.action == "close_door"

        # Verify MusicPlayer local Range proxy forwards headers and byte ranges cleanly
        import http.server
        import threading
        import urllib.request

        payload = b"BEE-AUDIO-TEST-0123456789"
        seen_ua: list[str] = []

        class _StubAudio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                seen_ua.append(self.headers.get("User-Agent", ""))
                rng = self.headers.get("Range")
                if rng == "bytes=0-3":
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes 0-3/{len(payload)}")
                    self.send_header("Content-Length", "4")
                    self.end_headers()
                    self.wfile.write(payload[:4])
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StubAudio)
        threading.Thread(target=stub.serve_forever, daemon=True).start()
        try:
            proxy_port = music._ensure_proxy_port()
            with music._lock:
                music._generation = 99
                music._stream_url = f"http://127.0.0.1:{stub.server_port}/track.m4a"
                music._stream_headers = {"User-Agent": "BeeTestUA/1.0"}
                music._content_type = "audio/mp4"
            req = urllib.request.Request(f"http://127.0.0.1:{proxy_port}/?gen=99", headers={"Range": "bytes=0-3"})
            with urllib.request.urlopen(req, timeout=3) as resp:
                assert resp.status == 206 and resp.read() == b"BEE-"
            assert seen_ua == ["BeeTestUA/1.0"]
        finally:
            music.stop()
            stub.shutdown()
            stub.server_close()

    web_res = search_web_text("Orange Pi")
    print(f"Live web search returned: {bool(web_res)} ({len(web_res or '')} chars)")
    assert web_res is not None and len(web_res) > 20

    # Verify AssistantRouter invokes on_status with LLM-generated wait-note while searching
    from car.ai.llm_brain import _clean_wait_note
    assert _clean_wait_note('"Hold on, checking the internet now!<action:none>"') == "Hold on, checking the internet now!"

    class _StubLLM:
        available = True
        def record_turn(self, u, a):
            pass
        def generate_wait_note(self, q):
            return f"Not sure about {q}, let me check online."
        def stream_reply(self, prompt, max_tokens=180, temperature=0.5, on_done=None):
            return None
        def respond(self, user_text, perception_summary, memory_context=""):
            from car.ai.llm_brain import AIResponse
            return AIResponse("Offline answer", source="stub")

    notes: list[str] = []
    web_router = AssistantRouter(llm=_StubLLM(), music=music, smarthome=sh)
    web_router.handle("what is photosynthesis", "mode=idle", on_status=notes.append)
    assert len(notes) == 1 and "check online" in notes[0]

    # Ensure general "what do you know about <topic>" triggers web search rather than personal memory
    import tempfile as _tf
    with _tf.TemporaryDirectory() as tmp2:
        mem_w = BeeMemory(Path(tmp2) / "m.json")
        notes2: list[str] = []
        wr2 = AssistantRouter(llm=_StubLLM(), music=music, smarthome=sh, memory=mem_w)
        r_whale = wr2.handle("what do you know about whale watching", "mode=idle", on_status=notes2.append)
        assert r_whale.source != "memory" and len(notes2) == 1
        r_me = wr2.handle("what do you know about me?", "mode=idle")
        assert r_me.source == "memory"
        assert wr2._should_search_web("what is the mod we'll save you a battery") is False
        assert wr2._should_search_web("who is the car's producer") is False
        assert wr2._should_search_web("what is the car's origin") is False
        assert wr2._should_search_web("who is your owner") is False
        assert wr2._should_search_web("what is your country") is False

    # Verify AutonomousCar._announce_event speaks priority alerts with sound even when busy
    from car.brain import AutonomousCar
    from car.audio.relay import AudioRelay
    from car.audio.voice import _alert_chime_wav, _slice_pcm_wav, _tone_wav

    spoken_alerts: list[tuple[str, bool]] = []
    fake = object.__new__(AutonomousCar)
    fake._state_lock = threading.Lock()
    fake._chat_log = []
    fake._llm_busy = True
    fake._ai_busy = True
    class _Pow:
        def note_activity(self): pass
    class _V:
        available = True
        def beep_async(self, hz, dur): pass
        def speak(self, txt): spoken_alerts.append((txt, False))
        def speak_priority(self, txt, alert_sound=True): spoken_alerts.append((txt, alert_sound))
    fake.power = _Pow()
    fake.voice = _V()
    fake._announce_event("Car (alert)", "Test thermal alert", priority=True)
    time.sleep(0.05)
    assert spoken_alerts == [("Test thermal alert", True)]

    # Verify alert chime, PCM slicing for pause/resume, and AudioRelay preempt flag
    chime = _alert_chime_wav(16000)
    assert len(chime) > 44
    tone_2s = _tone_wav(16000, 440.0, 2.0, 0.2)
    sliced = _slice_pcm_wav(tone_2s, 16000 * 4, 16000)
    assert len(sliced) == 44 + 16000 * 4
    relay = AudioRelay()
    relay.publish(b"A", preempt=False)
    relay.publish(b"B", preempt=True)
    seq1, w1, p1 = relay.wait_next_clip(0, timeout=1.0)
    seq2, w2, p2 = relay.wait_next_clip(seq1, timeout=1.0)
    assert (w1, p1) == (b"A", False) and (w2, p2) == (b"B", True)

    # Verify _perception_summary reports live camera scene state even with 0 YOLO objects
    import numpy as _np
    from car.vision.camera import VisionEstimate
    from car.ai.memory import TimerManager as _TM
    cam_fake = object.__new__(AutonomousCar)
    cam_fake._state_lock = threading.Lock()
    cam_fake._telemetry = {"detections": [], "door_open": False, "mode": "idle"}
    cam_fake._yolo_paused = False
    cam_fake._vis_frame = None
    cam_fake._vis_estimate = None
    cam_fake.vision_worker = None
    cam_fake.timers = _TM()
    class _Cam:
        connected = True
        def get_frame(self):
            return _np.full((64, 64, 3), 200, dtype=_np.uint8)
    cam_fake.camera = _Cam()
    cam_fake._free_path = lambda f: VisionEstimate(0.0, 0.9, 0.1, 0.1, 0.1)
    summary = cam_fake._perception_summary()
    assert "camera LIVE" in summary and "bright" in summary and "no YOLO-recognized objects" in summary

    print("All assistant tests passed!")


if __name__ == "__main__":
    main()
