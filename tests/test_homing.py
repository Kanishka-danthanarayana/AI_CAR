"""Unit tests for BleRssiTracker and ComeToMeNavigator homing state machine."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.nav.gps_nav import GpsNavigator
from car.nav.homing import BleRssiTracker, ComeToMeNavigator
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

    print("All homing tests passed!")


if __name__ == "__main__":
    main()
