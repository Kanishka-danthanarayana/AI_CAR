"""Unit tests for BleRssiTracker and ComeToMeNavigator homing state machine."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.nav.gps_nav import GpsNavigator
from car.nav.homing import (
    BleRssiTracker,
    ComeToMeNavigator,
    WifiApRssiTracker,
    mac_for_ip_arp,
    parse_iw_station_dump,
)
from car.sensors.gps import GpsFix
from car.sensors.vl53l0x import ToFReading


def _det(label: str, conf: float, cx: float, area: float):
    return SimpleNamespace(label=label, confidence=conf, center_x_norm=cx, area_ratio=area)


def main() -> None:
    tof_clear = ToFReading(front_mm=1200, cliff_mm=50, timestamp=0.0, front_left_mm=900, front_right_mm=900)
    tof_left_close = ToFReading(front_mm=900, cliff_mm=50, timestamp=0.0, front_left_mm=210, front_right_mm=850)

    # 1. BLE tracker binding, EMA smoothing, and persistence
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / "phone_beacon.json"
        tr = BleRssiTracker(cfg)
        tr.bind_target(mac="AA:BB:CC:DD:EE:FF", name="Galaxy S23 Ultra")
        tr.ingest_sample("AA:BB:CC:DD:EE:FF", "Galaxy S23 Ultra", -70, now=1.0)
        tr.ingest_sample("AA:BB:CC:DD:EE:FF", "Galaxy S23 Ultra", -60, now=1.5)
        info = tr.target_info()
        assert info["mac"] == "AA:BB:CC:DD:EE:FF"
        assert info["rssi_dbm"] is not None and -67.0 <= info["rssi_dbm"] <= -65.0
        tr2 = BleRssiTracker(cfg)
        assert tr2.target_info()["name"] == "Galaxy S23 Ultra"

        # 1b. Zero MAC ignored, vendor labeling for unnamed BLE, paired sorts first, hcitool parser
        import time as _time
        from car.nav.homing import _parse_hcitool_rssi
        assert _parse_hcitool_rssi("RSSI return value: -58\n") == -58
        assert _parse_hcitool_rssi("Not connected.") is None
        t_now = _time.monotonic()
        tr.ingest_sample("AA:BB:CC:DD:EE:FF", "Galaxy S23 Ultra", -60, now=t_now)
        tr.ingest_sample("00:00:00:00:00:00", "", -90, now=t_now)
        tr.ingest_sample("11:22:33:44:55:66", "11-22-33-44-55-66", -60, now=t_now, mfr_ids=(117,))
        tr.ingest_sample("22:33:44:55:66:77", "Kanishka S23 Ultra", None, now=t_now, paired=True, connected=True)
        devs = tr.list_devices()
        assert not any(d["mac"] == "00:00:00:00:00:00" for d in devs)
        assert devs[0]["mac"] == "AA:BB:CC:DD:EE:FF"  # bound first
        assert devs[1]["name"] == "Kanishka S23 Ultra" and devs[1]["paired"]  # paired second
        assert any(d["name"].startswith("Samsung BLE") for d in devs)

    # 2. Visual person lock -> APPROACH -> ARRIVED
    nav = ComeToMeNavigator()
    c1 = nav.step(now=10.0, dets=[_det("person", 0.72, 0.35, 0.12)], tof=tof_clear, rssi_dbm=-68.0)
    assert c1.stage == "APPROACH" and c1.target_found and c1.steer > 0.2 and c1.throttle > 0.3
    c2 = nav.step(now=10.5, dets=[_det("person", 0.80, 0.0, 0.40)], tof=tof_clear, rssi_dbm=-50.0)
    assert c2.stage == "ARRIVED" and c2.arrived and c2.throttle == 0.0

    # Front ToF arrival trigger when person is centered and close
    c3 = nav.step(
        now=11.0,
        dets=[_det("person", 0.65, 0.05, 0.22)],
        tof=ToFReading(front_mm=420, cliff_mm=50, timestamp=0.0),
    )
    assert c3.stage == "ARRIVED" and c3.arrived

    # 3. BLE warmer/colder gradient + same-room SCAN_PERSON
    nav.reset()
    s0 = nav.step(now=20.0, dets=[], tof=tof_clear, rssi_dbm=-74.0)
    assert s0.stage == "SEARCH"
    s_warm = nav.step(now=21.0, dets=[], tof=tof_clear, rssi_dbm=-70.0)
    assert s_warm.stage == "WARMER" and s_warm.delta_db is not None and s_warm.delta_db >= 2.0
    # Sustained drop triggers TURN_BACK away from left wall
    nav.step(now=22.0, dets=[], tof=tof_clear, rssi_dbm=-78.5)
    s_turn = nav.step(now=25.0, dets=[], tof=tof_left_close, rssi_dbm=-79.0)
    assert s_turn.stage == "TURN_BACK" and s_turn.steer > 0.5
    # Very strong RSSI (same room) -> SCAN_PERSON
    nav.reset()
    s_close = nav.step(now=30.0, dets=[], tof=tof_clear, rssi_dbm=-48.0)
    assert s_close.stage == "SCAN_PERSON" and s_close.throttle > 0.0

    # 4. Outdoor GPS assist + no-signal EXPLORE fallback
    nav.reset()
    gnav = GpsNavigator(arrival_radius_m=2.5)
    fix = GpsFix(True, 6.92700, 79.86120, 0.5, 0.0, 8, 1.0)
    cg = nav.step(now=40.0, dets=[], tof=tof_clear, rssi_dbm=None, gps_nav=gnav, gps_fix=fix, target_lat=6.92710, target_lon=79.86120)
    assert cg.stage == "GPS_GO" and cg.throttle > 0.0
    ce = nav.step(now=41.0, dets=[], tof=tof_clear, rssi_dbm=None)
    assert ce.stage == "EXPLORE" and ce.throttle > 0.0

    # 5. BLE GATT command/status protocol serialization
    from car.nav.ble_gatt import pack_ble_status, parse_ble_command
    assert parse_ble_command(b'{"a":"come_to_me"}') == ("come_to_me", {})
    assert parse_ble_command(b'{"a":"lights","headlights":"high"}') == ("lights", {"headlights": "high"})
    assert parse_ble_command(b"not-json") is None
    raw_st = pack_ble_status({
        "mode": "come_to_me",
        "reason": "HOMING:WARMER OK",
        "battery": {"percent": 82},
        "lights": {"headlights": "high", "hazard": True, "underglow": "on"},
        "homing": {"stage": "WARMER", "rssi_dbm": -61.4},
        "chat_log": [{"role": "assistant", "text": "On my way! " + "x" * 160}],
    })
    assert len(raw_st) <= 180
    import json as _json
    st_obj = _json.loads(raw_st.decode("utf-8"))
    assert st_obj["m"] == "come_to_me" and st_obj["s"] == -61.4 and st_obj["hl"] == "high" and st_obj["hz"] == 1 and st_obj["b"] == 82

    # 5b. Multiplexed Bluetooth RFCOMM tunnel loopback (full HTTP over single socket)
    import socket as _sock
    import threading as _thr
    from http.server import BaseHTTPRequestHandler as _H, HTTPServer as _S
    from car.nav.ble_gatt import (
        FRAME_CLOSE, FRAME_DATA, FRAME_EOF, FRAME_HEADER, FRAME_OPEN, FRAME_PING, FRAME_PONG,
        _RfcommMuxSession, pack_frame, recv_exact,
    )

    class _EchoHandler(_H):
        def log_message(self, *_a): return
        def do_GET(self):
            body = b"OK:" + self.path.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = _S(("127.0.0.1", 0), _EchoHandler)
    srv_port = srv.server_address[1]
    _thr.Thread(target=srv.serve_forever, daemon=True).start()
    bt_server, bt_client = _sock.socketpair()
    bt_server.setblocking(False)  # Match BlueZ Profile1.NewConnection O_NONBLOCK fd behavior
    bt_client.settimeout(5.0)
    mux = _RfcommMuxSession(bt_server, target_port=srv_port)
    mux.start()
    try:
        # Ping/Pong keepalive
        bt_client.sendall(pack_frame(FRAME_PING, 0))
        ft, sid, ln = FRAME_HEADER.unpack(recv_exact(bt_client, FRAME_HEADER.size))
        assert ft == FRAME_PONG and ln == 0
        # HTTP GET round-trip over stream 7 with FRAME_EOF half-close before response finishes
        bt_client.sendall(pack_frame(FRAME_OPEN, 7))
        bt_client.sendall(pack_frame(FRAME_DATA, 7, b"GET /hello HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"))
        bt_client.sendall(pack_frame(FRAME_EOF, 7))
        got = bytearray()
        while True:
            hdr = recv_exact(bt_client, FRAME_HEADER.size)
            assert hdr is not None
            ft, sid, ln = FRAME_HEADER.unpack(hdr)
            data = recv_exact(bt_client, ln) if ln else b""
            assert sid == 7
            if ft == FRAME_DATA:
                got.extend(data)
            elif ft == FRAME_CLOSE:
                break
        assert b"OK:/hello" in got, f"Unexpected tunneled response: {got!r}"
    finally:
        mux.close()
        bt_client.close()
        srv.shutdown()
        srv.server_close()

    # 6. Full S23 Ultra phone UI & APK download route smoke check
    repo_root = Path(__file__).resolve().parent.parent
    stream_src = (repo_root / "car" / "vision" / "stream.py").read_text(encoding="utf-8")
    for token in (
        "tab-bee", "tab-car", "tab-gps", "tab-sys",
        "callBeeToMe", "BeeNativeBle", "webMusicAudio", "togglePhoneMic",
        "togglePhoneSpeaker", "bodyShell", "tofBeamFL", "/download/BeeCar.apk",
        "def do_HEAD", '"/apk"', "_read_apk_info", "triggerAppUpdate", "onNativeUpdateState",
        "connectSplash", "connectToBee", "connectHomeWifi", "inetWifiBtn",
        "openWifiPicker", "disconnectCarWifi",
        "/api/wifi_scan", "/api/wifi_connect", "/api/wifi_status", "/api/wifi_disconnect",
    ):
        assert token in stream_src, f"Missing {token} in car/vision/stream.py"

    # 6b. v2.0 Direct Car Wi-Fi AP RSSI tracker & ARP lookup unit tests
    sample_dump = (
        "Station aa:bb:cc:dd:ee:11 (on ap0)\n"
        "\tinactive time:\t120 ms\n"
        "\tsignal:\t\t-52 [-52] dBm\n"
        "\tsignal avg:\t-54 dBm\n"
        "Station 22:33:44:55:66:77 (on ap0)\n"
        "\tinactive time:\t24000 ms\n"
        "\tsignal avg:\t-39 dBm\n"
    )
    parsed = parse_iw_station_dump(sample_dump)
    assert len(parsed) == 2
    assert parsed[0] == {"mac": "AA:BB:CC:DD:EE:11", "rssi": -52, "inactive_ms": 120}
    assert parsed[1] == {"mac": "22:33:44:55:66:77", "rssi": -39, "inactive_ms": 24000}

    with tempfile.TemporaryDirectory() as tmp:
        arp_file = Path(tmp) / "arp"
        arp_file.write_text(
            "IP address       HW type     Flags       HW address            Mask     Device\n"
            "10.42.0.25       0x1         0x2         aa:bb:cc:dd:ee:11     *        ap0\n",
            encoding="utf-8",
        )
        assert mac_for_ip_arp("10.42.0.25", arp_path=arp_file) == "AA:BB:CC:DD:EE:11"
        assert mac_for_ip_arp("127.0.0.1", arp_path=arp_file) is None
        ap_tr = WifiApRssiTracker(iface="ap0")
        assert ap_tr.bind_from_ip("10.42.0.25", arp_path=arp_file) == "AA:BB:CC:DD:EE:11"
        ap_tr.ingest_stations(parsed, now=10.0)
        assert ap_tr.target_info()["rssi_dbm"] == -52.0
        ap_tr.ingest_stations([{"mac": "AA:BB:CC:DD:EE:11", "rssi": -42, "inactive_ms": 50}], now=10.5)
        assert -49.0 <= ap_tr.target_info()["rssi_dbm"] <= -47.0
        assert ap_tr.target_info()["source"] == "car_wifi"

        # Unbound fallback picks most recently active station (ignores stale station)
        ap_tr2 = WifiApRssiTracker(iface="ap0")
        ap_tr2.ingest_stations(parsed, now=10.0)
        assert ap_tr2.target_info()["mac"] == "AA:BB:CC:DD:EE:11"
        assert ap_tr2.target_info()["rssi_dbm"] == -52.0

    # 7. v2.0 Car AP (Bee-Car-WiFi) + Internet Wi-Fi proxy smoke check
    brain_src = (repo_root / "car" / "brain.py").read_text(encoding="utf-8")
    for token in (
        "def _call_agent", 'action == "wifi_scan"', 'action == "wifi_connect"',
        'action == "wifi_status"', 'action == "wifi_disconnect"',
        "WifiApRssiTracker", 'BEE_ENABLE_BT', '"car_ap"', '"internet_wifi"',
    ):
        assert token in brain_src, f"Missing {token} in car/brain.py"
    agent_src = (repo_root / "pi_agent" / "car_agent.py").read_text(encoding="utf-8")
    for token in ("class CarApManager", 'AP_SSID = "Bee-Car-WiFi"', 'AP_IP = "10.42.0.1"', '"--port=0"', '"/wifi/disconnect"', '"connection.autoconnect", "no"'):
        assert token in agent_src, f"Missing {token} in pi_agent/car_agent.py"

    # 8. v1.9 phone voice accuracy regression checks
    assert '"Phone (BT mic)"' in brain_src and '"Phone mic"' in brain_src, "Missing phone mic entries in _VOICE_SOURCES"
    assert "setTtsPlaying" in stream_src, "Missing setTtsPlaying sync in car/vision/stream.py"
    main_java = (repo_root / "android_app" / "src" / "com" / "bee" / "car" / "MainActivity.java").read_text(encoding="utf-8")
    for token in ("VOICE_RECOGNITION", "ArrayBlockingQueue", "setTtsPlaying", "bee-mic-send"):
        assert token in main_java, f"Missing {token} in MainActivity.java"

    # 9. v1.10 transparent proportional drag joystick on phone Car tab (desktop pad untouched)
    phone_html = stream_src.split("_PHONE_HTML =", 1)[1]
    for token in ("carJoy", "joyRing", "joyKnob", "joyHud"):
        assert token in phone_html, f"Missing {token} in _PHONE_HTML"
    assert '<div class="pad">' not in phone_html, "Old 3x3 manual pad should be removed from _PHONE_HTML"
    for token in (
        "tofBeamRC", "tofDotFC", "doorFL", "doorFR", "doorRL", "doorRR",
        "carHornBtn", "handleCarTap", 'data-car-hit="headlights"',
        "closest('#joyKnob')", "joyOriginX",
    ):
        assert token in phone_html, f"Missing {token} in _PHONE_HTML"

    # 10. Fit-to-screen wiring diagram & 3-Ch Car Lights PWM check
    wiring_html = (repo_root / "docs" / "wiring_diagram.html").read_text(encoding="utf-8")
    for token in (
        "view-schematic", "view-tof", "view-layout", "view-tables", "view-safety",
        "setZoom", "switchView", "Car Lights (3-Ch PWM)", "GPIO19", "Bee-Car",
        "zoom-canvas", "touchstart", "zoomAt",
    ):
        assert token in wiring_html, f"Missing {token} in docs/wiring_diagram.html"
    assert "min-width: 1380px" not in wiring_html, "Legacy fixed min-width should be removed from wiring_diagram.html"

    # 11. v2.0 zero-Bluetooth direct Car Wi-Fi & camera reliability regression checks
    for token in ("get_snapshot", '"/snap.jpg"', "subjectAltName", "onNativeWifiState", "camSnapMode", "reconnectCam(0)"):
        assert token in stream_src, f"Missing {token} in car/vision/stream.py"
    assert not (repo_root / "android_app" / "src" / "com" / "bee" / "car" / "BtTunnel.java").exists(), "BtTunnel.java should be removed in v2.0"
    manifest_xml = (repo_root / "android_app" / "AndroidManifest.xml").read_text(encoding="utf-8")
    assert "CHANGE_NETWORK_STATE" in manifest_xml
    assert "BLUETOOTH" not in manifest_xml, "Bluetooth permissions should be removed in v2.0"
    for token in ("isPiHttpAlive", "findWifiNetwork", "onNativeWifiState", "startNativeGps", "WifiNetworkSpecifier", "Bee-Car-WiFi", "connectToBee", "connectHomeWifi"):
        assert token in main_java, f"Missing {token} in MainActivity.java"
    assert "https://\" + finalHost" not in main_java, "MainActivity should load HTTP_PORT for WebView"

    # 12. v1.15 default-ON speaker & mic regression checks
    for token in ("phoneSpeaker') !== '0'", "laptopSpeaker') !== '0'", "startPhoneMicAuto", "startLaptopMic(true)"):
        assert token in stream_src, f"Missing {token} in car/vision/stream.py"
    assert "onRequestPermissionsResult" in main_java and "onNativeMicPermissionGranted" in main_java

    # 13. v1.16 Car tab 1/3 camera + 2/3 animation merge (Drive tab removed)
    assert "tab-drive" not in phone_html, "Drive tab should be removed from _PHONE_HTML"
    for token in (
        'pane active" id="tab-car"',
        "activeTab = 'tab-car'",
        "car-split-cam",
        "flex:1 1 0",
        "car-split-anim",
        "flex:2 1 0",
        "repeat(4,1fr)",
        "safetyBypassOn",
    ):
        assert token in phone_html, f"Missing {token} in _PHONE_HTML"
    assert 'id="frontMm"' not in phone_html, "Removed ToF strip should not remain in _PHONE_HTML"
    # 14. v1.18 car modes on left side, Bypass/Ctr/Haz/Horn/Glow/Stop on right side
    left_side = phone_html.split('<div class="car-side left">', 1)[1].split("</div>", 1)[0]
    right_side = phone_html.split('<div class="car-side right">', 1)[1].split("</div>", 1)[0]
    for tok in ("btnIdle", "btnManual", "btnAuto", "btnFollow", "btnCome", "btnGps", "btnSentry"):
        assert tok in left_side, f"Missing {tok} in left car-side"
    for tok in ("carBypassBtn", "carCtrBtn", "carHazBtn", "carHornBtn", "carGlowBtn", "carStopBtn"):
        assert tok in right_side, f"Missing {tok} in right car-side"
    assert ".car-fab.active" in phone_html
    for tok in ("carSplitBar", "car-split-bar", "applyCarSplit"):
        assert tok in phone_html, f"Missing {tok} in _PHONE_HTML"
    assert "<h2>Camera</h2>" not in phone_html, "Camera header row should be removed from _PHONE_HTML"
    assert "CALL BEE TO ME" not in phone_html, "Duplicate top Call Bee button should be removed"
    assert 'id="btnCome" onclick="callBeeToMe()"' in phone_html

    # 15. Complete wiring diagram components & vector pictures check
    for token in ("2S Balance BMS", "USB-C 2S Charger", "Main Switch", "1000µF", "470µF", "MOSFET", "drawComponentArt"):
        assert token in wiring_html, f"Missing {token} in docs/wiring_diagram.html"

    # 16. Cloud OTA updater (with rollback) & Safe Power/Shutdown regression checks
    assert 'LOG_DIR = Path("/tmp/bee_logs")' in agent_src, "car_app.log should be stored in RAM (/tmp)"
    for token in (
        "class OtaManager", "OTA_TOKEN_FILE", "_scrub_secret", "_build_github_auth_url",
        "_rollback", '"/ota/status"', '"/ota/check"', '"/ota/update"', '"sync"',
    ):
        assert token in agent_src, f"Missing {token} in pi_agent/car_agent.py"
    for token in (
        "def _trigger_safe_shutdown", 'action == "pi_shutdown"',
        'action == "ota_check"', 'action == "ota_update"', 'action == "ota_status"',
        "batt_v >= 4.5", "_crit_batt_since",
    ):
        assert token in brain_src, f"Missing {token} in car/brain.py"
    for token in (
        "shutdownBtn", "shutdownBee", "otaCarBtn", "triggerCarOta", "pollCarOtaStatus",
        "checkCarOta", "clearManualWaypoint", "setPowerProfile", "setAiBrain",
        "carSwChip", "hwCountChip", "gpsFixChip", "statusStickyUntil",
    ):
        assert token in phone_html, f"Missing {token} in _PHONE_HTML"
    for token in ('"ai_reloading"', '"sw_ver"', "Coordinates out of range", 'data.get("clear")'):
        assert token in brain_src, f"Missing {token} in car/brain.py"
    # Direct unit test of OTA URL builder & token scrubber (POSIX runtime)
    if sys.platform != "win32":
        from pi_agent.car_agent import _build_github_auth_url, _scrub_secret
        assert _build_github_auth_url("https://github.com/org/repo.git", "ghp_abc") == "https://x-access-token:ghp_abc@github.com/org/repo.git"
        assert _build_github_auth_url("https://github.com/org/repo.git", "") == "https://github.com/org/repo.git"
        assert "ghp_abc" not in _scrub_secret("fatal: bad token ghp_abc", "ghp_abc")

    print("All homing tests passed!")


if __name__ == "__main__":
    main()
