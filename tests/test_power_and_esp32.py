"""Unit tests for Esp32Bridge telemetry parsing, PowerManager, and fast power intents."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.llm_brain import LanLLMClient, fast_reply
from car.config import CarSettings
from car.hal.esp32_bridge import Esp32Bridge
from car.power import PowerManager
from car.safety import SafetySupervisor
from car.sensors.vl53l0x import ToFReading


def main() -> None:
    # 1. Esp32Bridge telemetry parsing
    b = Esp32Bridge()
    ok = b._parse_line('{"f":312,"c":48,"bv":7.84,"bp":72,"st":"OK","thr":0.42,"fo":1,"co":1}')
    assert ok
    t = b.latest()
    assert t.front_mm == 312 and t.cliff_mm == 48
    assert t.batt_pct == 72 and abs((t.batt_v or 0.0) - 7.84) < 1e-3
    assert t.safety_reason == "OK" and t.front_present and t.cliff_present
    tof = b.read_tof()
    assert tof.front_mm == 312 and tof.cliff_mm == 48

    # 1b. Multi-VL53L0X corner telemetry, steering hint, and forward/reverse safety
    ok_multi = b._parse_line(
        '{"f":145,"fc":480,"fl":145,"fr":620,"rl":190,"rr":510,"c":52,"bv":7.9,"bp":75,"st":"OBSTACLE_STOP","thr":0.0,"fo":1,"co":1,"ro":1}'
    )
    assert ok_multi
    tm = b.read_tof()
    assert tm.front_mm == 480 and tm.front_left_mm == 145 and tm.front_right_mm == 620
    assert tm.rear_left_mm == 190 and tm.rear_right_mm == 510 and tm.rear_expected
    assert tm.min_front_mm == 145 and tm.min_rear_mm == 190
    hint = tm.steer_hint(380)
    assert hint is not None and hint > 0  # Left obstacle steers right (+)

    sup = SafetySupervisor(CarSettings())
    d_fwd = sup.evaluate(0.6, tm)
    assert d_fwd.obstacle_blocked and d_fwd.safe_throttle == 0.0 and d_fwd.reason == "OBS:145mm"
    d_rev = sup.evaluate(-0.5, tm)
    assert d_rev.safe_throttle < 0.0 and abs(d_rev.safe_throttle) < 0.5 and d_rev.reason == "REAR_SLOW:190mm"
    tm_rear_stop = ToFReading(front_mm=500, cliff_mm=50, timestamp=time.monotonic(), front_expected=True, cliff_expected=True, rear_left_mm=120, rear_right_mm=400, rear_expected=True)
    d_rear_stop = sup.evaluate(-0.5, tm_rear_stop)
    assert d_rear_stop.obstacle_blocked and d_rear_stop.safe_throttle == 0.0 and d_rear_stop.reason == "REAR_OBS:120mm"

    # 1c. 6-ToF tilted-center layout (tc=1: CH0=FC tilted down, CH1=RC tilted down, CH2..5=level corners)
    assert b._parse_line(
        '{"f":600,"c":75,"fc":75,"fl":600,"fr":620,"rc":78,"rl":550,"rr":580,"bv":7.9,"bp":75,"st":"OK","thr":0.3,"fo":1,"co":1,"ro":1,"rco":1,"tc":1}'
    )
    tt = b.read_tof()
    assert tt.tilted_centers and tt.rear_center_mm == 78 and tt.rear_center_expected
    # Normal flat-floor reading (~75 mm) on tilted centers must NOT falsely trigger 160 mm corner wall stop
    assert tt.min_front_mm == 600 and tt.min_rear_mm == 550
    assert sup.evaluate(0.5, tt).reason == "OK"
    assert sup.evaluate(-0.5, tt).reason == "OK"
    # Front stair drop (>145 mm) & close center wall (<45 mm)
    assert sup.evaluate(0.5, ToFReading(front_mm=165, cliff_mm=165, timestamp=time.monotonic(), front_left_mm=600, front_right_mm=600, tilted_centers=True)).reason == "FRONT_CLIFF:165mm"
    assert sup.evaluate(0.5, ToFReading(front_mm=35, cliff_mm=35, timestamp=time.monotonic(), front_left_mm=600, front_right_mm=600, tilted_centers=True)).reason == "OBS:35mm"
    # Rear stair drop (>145 mm) & close rear center wall (<45 mm)
    assert sup.evaluate(-0.5, ToFReading(front_mm=75, cliff_mm=75, timestamp=time.monotonic(), rear_center_mm=170, rear_left_mm=600, rear_right_mm=600, tilted_centers=True)).reason == "REAR_CLIFF:170mm"
    assert sup.evaluate(-0.5, ToFReading(front_mm=75, cliff_mm=75, timestamp=time.monotonic(), rear_center_mm=35, rear_left_mm=600, rear_right_mm=600, tilted_centers=True)).reason == "REAR_OBS:35mm"
    # Level front corner obstacle (<160 mm) still stops cleanly
    assert sup.evaluate(0.5, ToFReading(front_mm=75, cliff_mm=75, timestamp=time.monotonic(), front_left_mm=140, front_right_mm=600, tilted_centers=True)).reason == "OBS:140mm"

    # 2. PowerManager eco idle transition & wake
    pm = PowerManager(idle_delay_s=0.05, profile="auto")
    assert not pm.update("idle", ai_busy=False, has_motion=False)
    time.sleep(0.06)
    assert pm.update("idle", ai_busy=False, has_motion=False)
    assert not pm.update("autonomous", ai_busy=False, has_motion=False)

    pm.set_profile("eco")
    assert pm.update("autonomous", ai_busy=True, has_motion=True)
    pm.set_profile("performance")
    assert not pm.update("idle", ai_busy=False, has_motion=False)

    # 3. Fast power-mode voice intents & unconfigured LAN client
    r_eco = fast_reply("enable eco power saving mode", style="kitt")
    assert r_eco is not None and r_eco.action == "eco_mode"
    r_perf = fast_reply("switch to performance mode", style="kitt")
    assert r_perf is not None and r_perf.action == "perf_mode"
    assert LanLLMClient().try_stream_respond("hi", "mode=idle") is None

    # 4. Verify ESP32 send_control encodes car lighting PWM fields
    import json as _json
    sent: list[bytes] = []
    class _FakeSer:
        def write(self, data: bytes) -> int:
            sent.append(data)
            return len(data)
    b._ser = _FakeSer()  # type: ignore[assignment]
    b.send_control(
        throttle=0.4, steer=0.1, door_open=False, mood="happy",
        headlight_pwm=255, taillight_pwm=95, underglow_pwm=220, hazard=True,
    )
    assert len(sent) == 1
    pkt = _json.loads(sent[0].decode("ascii"))
    assert pkt["hl"] == 255 and pkt["tl"] == 95 and pkt["ug"] == 220 and pkt["hz"] == 1

    print("All ESP32 bridge and power-saving tests passed!")


if __name__ == "__main__":
    main()
