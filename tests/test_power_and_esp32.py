"""Unit tests for Esp32Bridge telemetry parsing, PowerManager, and fast power intents."""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.ai.llm_brain import LanLLMClient, fast_reply
from car.hal.esp32_bridge import Esp32Bridge
from car.power import PowerManager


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

    print("All ESP32 bridge and power-saving tests passed!")


if __name__ == "__main__":
    main()
