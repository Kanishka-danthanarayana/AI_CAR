"""Unit & integration tests for AssistantRouter, SmartHomeController, MusicPlayer, and web search."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.assistant import _DEFAULT_SONGS, _SRI_LANKAN_SONGS, AssistantRouter
from car.ai.memory import BeeMemory, TimerManager, parse_timer_command
from car.ai.web_search import search_web_text
from car.audio.music import MusicPlayer, _TrackBuffer
from car.audio.stt import VoskListener, _collapse_repeat, _is_loop_hallucination, extract_wake_command
from car.smarthome.devices import SmartHomeController


def main() -> None:
    sh = SmartHomeController(Path("config/smarthome.json"))
    assert sh.find_device("turn off the bedroom light")["name"] == "bedroom light"
    assert sh.find_device("turn on fan")["name"] == "fan"

    music = MusicPlayer(yt_dlp_bin=".venv/bin/yt-dlp")
    print(f"MusicPlayer available: {music.available}")
    assert music.available

    router = AssistantRouter(llm=None, music=music, smarthome=sh)
    p1 = router._parse_music_command("play a song.")
    p2 = router._parse_music_command("hey bumble, play me a song from the web!")
    assert p1 is not None and p1[0] == "play" and p1[1] in _DEFAULT_SONGS
    assert p2 is not None and p2[0] == "play" and p2[1] in _DEFAULT_SONGS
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
    p3 = router._parse_music_command("next song")
    p4 = router._parse_music_command("play another song")
    assert p3 is not None and p3[0] == "play" and p3[1] in _DEFAULT_SONGS
    assert p4 is not None and p4[0] == "play" and p4[1] in _DEFAULT_SONGS
    assert len({p1[1], p2[1], p3[1], p4[1]}) == 4, f"Expected 4 distinct songs, got {[p1[1], p2[1], p3[1], p4[1]]}"
    deck_picks = [router.pick_random_song() for _ in range(10)]
    assert len(set(deck_picks)) == 10, f"Expected 10 unique songs from shuffled deck, got {deck_picks}"
    p_try = router._parse_music_command("Try Bee play another song")
    assert p_try is not None and p_try[0] == "play" and p_try[1] in _DEFAULT_SONGS
    p_that = router._parse_music_command("Play that song")
    assert p_that is not None and p_that[0] == "play" and p_that[1] in _DEFAULT_SONGS
    p_hey_another = router._parse_music_command("hey another song")
    assert p_hey_another is not None and p_hey_another[0] == "play" and p_hey_another[1] in _DEFAULT_SONGS
    assert router._parse_music_command("stop the music.") == ("stop", "")
    assert router._parse_music_command("Stop this song, Bill") == ("stop", "")
    assert router._parse_music_command("Close the song") == ("stop", "")

    r_stop = router.handle("stop", "mode=idle")
    assert r_stop.action == "idle"
    r_follow = router.handle("follow me", "mode=idle")
    assert r_follow.action == "follow"
    r_gps = router.handle("go to my gps", "mode=idle")
    assert r_gps.action == "gps_follow"
    r_come = router.handle("come to me", "mode=idle")
    assert r_come.action == "come_to_me"
    r_kitchen = router.handle("come to the kitchen", "mode=idle")
    assert r_kitchen.action == "come_to_me"

    # Verify MusicPlayer web stream metadata, volume & pause/resume API
    music_src = (Path(__file__).resolve().parent.parent / "car" / "audio" / "music.py").read_text(encoding="utf-8")
    for tok in ("--ao=alsa,null", "--audio-samplerate=16000", "--audio-format=s32", "urlopen_ipv4"):
        assert tok in music_src, f"Missing {tok} in car/audio/music.py"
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
    assert _is_loop_hallucination("I'm not taking any, I can't do it, I can't do it, I can't do it, I can't do it")
    assert not _is_loop_hallucination("Hi Bee, play a song")
    assert VoskListener._is_meaningful("Pause")
    assert not VoskListener._is_meaningful("uh")

    # Verify Bee wake-word gate strips Bee/Bea/Hey B and ignores background chatter
    assert extract_wake_command("Bee, play a song.") == "play a song."
    assert extract_wake_command("Hey Bee pause the music!") == "pause the music!"
    assert extract_wake_command("Okay B, open the door") == "open the door"
    assert extract_wake_command("Pause the song, Bee.") == "Pause the song"
    assert extract_wake_command("Bee") == ""
    assert extract_wake_command("Hey Bee!") == ""
    assert extract_wake_command("Try Bee play another song") == "play another song"
    assert extract_wake_command("High beam") is None
    assert extract_wake_command("Try to be nice") is None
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
        assert smart_router._clean_song_query("kasun kanhara song") == "Kasun Kalhara"
        assert smart_router._clean_song_query("cousin call her a song") == "Kasun Kalhara"
        assert smart_router._clean_song_query("another srilankan song") == "another Sri Lankan song"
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

        # Verify bounded-Range chunk proxy defeats YouTube's 403 on plain GET and bytes=0-
        import re as _re
        big_payload = b"0123456789ABCDEF" * 40000  # 640 KB (> 512 KB single chunk)

        class _StrictRangeAudio(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass
            def do_GET(self):
                rng = self.headers.get("Range")
                m = _re.match(r"^bytes=(\d+)-(\d+)$", rng or "")
                if not m:
                    self.send_error(403)
                    return
                s, e = int(m.group(1)), min(int(m.group(2)), len(big_payload) - 1)
                part = big_payload[s : e + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {s}-{e}/{len(big_payload)}")
                self.send_header("Content-Length", str(len(part)))
                self.end_headers()
                self.wfile.write(part)

        strict_stub = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StrictRangeAudio)
        threading.Thread(target=strict_stub.serve_forever, daemon=True).start()
        try:
            proxy_port = music._ensure_proxy_port()
            with music._lock:
                music._generation = 100
                music._stream_url = f"http://127.0.0.1:{strict_stub.server_port}/strict.m4a"
                music._stream_headers = {}
                music._content_type = "audio/mp4"
            # Plain GET (like mpv)
            with urllib.request.urlopen(f"http://127.0.0.1:{proxy_port}/?gen=100", timeout=5) as resp:
                body = resp.read()
                assert resp.status == 200 and body == big_payload
            # Open-ended Range: bytes=0- (like Chrome/Phone <audio>)
            req_open = urllib.request.Request(f"http://127.0.0.1:{proxy_port}/?gen=100", headers={"Range": "bytes=0-"})
            with urllib.request.urlopen(req_open, timeout=5) as resp:
                body = resp.read()
                assert resp.status == 206 and body == big_payload

            # Verify local progressive _TrackBuffer buffers >=64KB once and serves both GET & bytes=0-
            tbuf = _TrackBuffer(f"http://127.0.0.1:{strict_stub.server_port}/strict.m4a", {}, "audio/mp4", 101)
            ok_buf, err_buf = tbuf.start_and_wait_ready(min_bytes=65536, timeout_s=5.0)
            assert ok_buf and err_buf is None, f"_TrackBuffer failed: {err_buf}"
            with music._lock:
                music._generation = 101
                music._track_buf = tbuf
            with urllib.request.urlopen(f"http://127.0.0.1:{proxy_port}/?gen=101", timeout=5) as resp:
                body = resp.read()
                assert resp.status == 200 and body == big_payload
            req_open2 = urllib.request.Request(f"http://127.0.0.1:{proxy_port}/?gen=101", headers={"Range": "bytes=0-"})
            with urllib.request.urlopen(req_open2, timeout=5) as resp:
                body = resp.read()
                assert resp.status == 206 and body == big_payload
        finally:
            music.stop()
            strict_stub.shutdown()
            strict_stub.server_close()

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

    # Verify all modes/settings assistant commands and zero-dependency sensor fallback (llm=None)
    assert router.handle("set speed to 75%", summary).action == "speed:75"
    assert router.handle("drive faster", summary).action == "speed_up"
    assert router.handle("slow down", summary).action == "speed_down"
    assert router.handle("auto power mode", summary).action == "auto_power"
    assert router.handle("eco mode", summary).action == "eco_mode"
    assert router.handle("performance mode", summary).action == "perf_mode"
    assert router.handle("bypass tof safety", summary).action == "safety_off"
    assert router.handle("enable tof safety", summary).action == "safety_on"
    assert router.handle("rotate camera", summary).action == "rotate_camera"
    assert router.handle("mirror camera", summary).action == "flip_camera"
    assert router.handle("center steering", summary).action == "steer_center"
    assert router.handle("set mood to curious", summary).action == "mood:curious"
    assert router.handle("toggle door", summary).action == "toggle_door"
    offline_stat = router.handle("what is your mode and battery?", summary)
    assert offline_stat.source == "fallback" and "camera LIVE" in offline_stat.reply

    # Verify camera + ToF steering fusion and speed/safety API controls
    from car.config import CarSettings
    from car.power import PowerManager
    from car.sensors.vl53l0x import ToFReading
    drv_fake = object.__new__(AutonomousCar)
    drv_fake._state_lock = threading.Lock()
    drv_fake.settings = CarSettings()
    drv_fake.power = PowerManager(12.0, "auto")
    drv_fake.esp32 = None
    drv_fake._drive_speed = 0.55
    drv_fake._safety_bypass = False
    drv_fake._jog_bypass_safety = False
    drv_fake._jog_throttle = 0.0
    drv_fake._jog_steer = 0.0
    drv_fake._jog_deadline = 0.0
    drv_fake._voice_drive_until = 0.0
    drv_fake._mode = "idle"
    drv_fake._manual_mood = None
    drv_fake.motor = None
    drv_fake.steering = None
    drv_fake.camera = _Cam()
    drv_fake._free_path = lambda f: VisionEstimate(0.4, 0.8, 0.3, 0.1, 0.1)
    assert drv_fake._handle_api_command("speed", {"percent": 80})["drive_speed"] == 0.80
    assert drv_fake._handle_api_command("safety", {"bypass": True})["safety_bypass"] is True
    assert drv_fake._handle_api_command("estop", {})["mode"] == "idle" and drv_fake._safety_bypass is False
    tof_left_obs = ToFReading(front_mm=500, cliff_mm=50, timestamp=0.0, front_left_mm=190, front_right_mm=800)
    fused_steer, fused_clear = drv_fake._steer_with_camera_and_tof([], tof_left_obs)
    assert fused_steer > 0.3 and 0.0 <= fused_clear <= 1.0

    # Verify car light system commands + smart-home priority for named room lights
    assert router.handle("headlights on", summary).action == "headlights_on"
    assert router.handle("headlights off", summary).action == "headlights_off"
    assert router.handle("high beam", summary).action == "headlights_high"
    assert router.handle("low beam", summary).action == "headlights_low"
    assert router.handle("auto headlights", summary).action == "headlights_auto"
    assert router.handle("hazard lights on", summary).action == "hazard_on"
    assert router.handle("turn off hazards", summary).action == "hazard_off"
    assert router.handle("underglow on", summary).action == "underglow_on"
    assert router.handle("underglow off", summary).action == "underglow_off"
    assert router.handle("turn on car lights", summary).action == "lights_on"
    assert router.handle("turn off all lights", summary).action == "lights_off"
    assert router.handle("turbo brain", summary).action == "brain_fast"
    assert router.handle("smart brain", summary).action == "brain_smart"
    # Named room light still routes to SmartHomeController (never hijacked by car headlights)
    assert sh.find_device("turn on bedroom light")["name"] == "bedroom light"

    # Verify Vosk silence gate RMS helper & fast_check parameter
    from car.audio.stt import _PhraseStream
    quiet = np.zeros(3200, dtype="<i2").tobytes()
    loud = (np.sin(2 * np.pi * 440 * np.linspace(0, 0.2, 3200, endpoint=False)) * 8000).astype("<i2").tobytes()
    assert _PhraseStream._chunk_rms(quiet) < _PhraseStream._SPEECH_RMS_THRESHOLD
    assert _PhraseStream._chunk_rms(loud) > _PhraseStream._SPEECH_RMS_THRESHOLD

    # Verify Bluetooth-only (offline_only=True) gives situation-aligned Wi-Fi prompts
    r_mus = router.handle("play Believer", summary, offline_only=True)
    assert r_mus.source == "bluetooth" and "wi-fi" in r_mus.reply.lower() and "believer" in r_mus.reply.lower()
    r_song = router.handle("play a song", summary, offline_only=True)
    assert r_song.source == "bluetooth" and "wi-fi" in r_song.reply.lower() and "song" in r_song.reply.lower()
    r_wx = router.handle("what is the weather today", summary, offline_only=True)
    assert r_wx.source == "bluetooth" and "wi-fi" in r_wx.reply.lower() and "weather" in r_wx.reply.lower()
    r_srch = router.handle("search for SpaceX", summary, offline_only=True)
    assert r_srch.source == "bluetooth" and "wi-fi" in r_srch.reply.lower() and "search" in r_srch.reply.lower()
    r_sh = router.handle("turn on bedroom light", summary, offline_only=True)
    assert r_sh.source == "bluetooth" and "wi-fi" in r_sh.reply.lower()
    # Local car controls still execute normally in Bluetooth-only mode
    assert router.handle("turn on headlights", summary, offline_only=True).action == "headlights_on"
    assert router.handle("open door", summary, offline_only=True).action == "open_door"

    # Regression tests: punctuated wake prefix, Sinhala mishears, Sri Lankan shuffled deck,
    # flat-playlist duration/live filtering, and lyrics-bleed wake-gate / explicit wake preemption
    p_sl_punct = router._parse_music_command("Hi bee. Play another srilankan song")
    assert p_sl_punct is not None and p_sl_punct[0] == "play" and p_sl_punct[1] in _SRI_LANKAN_SONGS
    r_sl_punct = router.handle("Hi bee. Play another srilankan song", summary, offline_only=True)
    assert r_sl_punct.source == "bluetooth" and "sri lankan" in r_sl_punct.reply.lower()
    assert smart_router._clean_song_query("sing, Hala Soul") == "Sinhala song"
    p_sinhala_mishear = router._parse_music_command("Hi Bee, play a sing, Hala Soul")
    assert p_sinhala_mishear is not None and p_sinhala_mishear[0] == "play" and p_sinhala_mishear[1] in _SRI_LANKAN_SONGS
    sl_picks = [router._parse_music_command("Play another srilankan song")[1] for _ in range(6)]
    assert len(set(sl_picks)) == 6 and all(s in _SRI_LANKAN_SONGS for s in sl_picks), f"Got {sl_picks}"

    sample_rows = [
        "live1\t200\tis_live",
        "up1\t200\tis_upcoming",
        "short1\t25\tNA",
        "long1\t1800\tNA",
        "excl1\t210\tNA",
        "rec1\t220\tNA",
        "last1\t230\tNA",
        "ok1\t240\tNA",
        "ok2\t300\tNA",
    ]
    filtered = MusicPlayer._filter_search_rows(
        sample_rows,
        allow_long=False,
        recent_ids={"rec1", "last1"},
        last_id="last1",
        exclude_ids={"excl1"},
        shuffle=False,
    )
    assert [vid for vid, _ in filtered] == ["ok1", "ok2", "rec1", "last1"], f"Got {filtered}"
    filtered_long = MusicPlayer._filter_search_rows(
        sample_rows,
        allow_long=True,
        recent_ids=set(),
        last_id=None,
        exclude_ids={"excl1"},
        shuffle=False,
    )
    assert "long1" in [vid for vid, _ in filtered_long]
    assert "live1" not in [vid for vid, _ in filtered_long]

    import queue as _q
    gate_fake = object.__new__(AutonomousCar)
    gate_fake._state_lock = threading.Lock()
    gate_fake._mode = "idle"
    gate_fake._chat_log = []
    gate_fake._chat_mode = True
    gate_fake._chat_mode_until = time.monotonic() + 60.0
    gate_fake._chat_mode_ttl_s = 300.0
    gate_fake._wake_until = time.monotonic() + 15.0
    gate_fake._llm_busy = False
    gate_fake._ai_busy = True
    gate_fake._ai_queue = _q.Queue(maxsize=3)
    gate_fake.settings = CarSettings()
    gate_fake.power = _Pow()
    class _MuteV:
        available = False
        def stop_speaking(self): pass
    gate_fake.voice = _MuteV()
    class _PlayingMusic:
        is_playing = True
        def status(self): return {"playing": True, "paused": False}
    gate_fake.music = _PlayingMusic()
    gate_fake.assistant = router
    # Song lyrics bleeding from speaker must NOT pass wake gate even when _wake_until / _chat_mode are armed
    gate_fake._submit_ai_prompt("I make them boys stay", who="Laptop mic")
    assert gate_fake._ai_queue.empty(), "Lyrics bleed should be ignored while music is playing"
    # Explicit "Hi Bee" command MUST still be queued even when _ai_busy is True (and queue is empty)
    gate_fake._submit_ai_prompt("Hi Bee, play a song", who="Laptop mic")
    assert gate_fake._ai_queue.qsize() == 1, "Explicit wake command should be queued when queue is empty"

    print("All assistant tests passed!")


if __name__ == "__main__":
    main()
