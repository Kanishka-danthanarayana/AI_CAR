"""Unit tests for NMEA GPS parsing, bearing/distance math, and GpsNavigator."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from car.nav.gps_nav import GpsNavigator, bearing_deg, haversine_m
from car.sensors.gps import GpsFix, NmeaGpsReader, _nmea_checksum_ok, _parse_lat_lon


def main() -> None:
    sample = "$GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W*6A"
    assert _nmea_checksum_ok(sample)
    lat = _parse_lat_lon("4807.038", "N")
    lon = _parse_lat_lon("01131.000", "E")
    assert lat is not None and abs(lat - 48.1173) < 1e-4
    assert lon is not None and abs(lon - 11.516667) < 1e-4

    reader = NmeaGpsReader(port=None)
    reader._handle_sentence(sample[1:].split("*")[0])
    fix = reader.read()
    assert fix.has_fix and fix.course_deg == 84.4

    dist = haversine_m(6.9271, 79.8612, 6.9272, 79.8612)
    brg = bearing_deg(6.9271, 79.8612, 6.9272, 79.8612)
    assert 10.0 < dist < 12.0
    assert brg < 1.0 or brg > 359.0

    nav = GpsNavigator(arrival_radius_m=2.5)
    # Facing East (90 deg), target is North (0 deg) -> should steer Left (< 0)
    cmd = nav.step(GpsFix(True, 6.9271, 79.8612, 0.5, 90.0, 8, 1.0), 6.9272, 79.8612)
    assert cmd.steer < 0 and cmd.throttle > 0

    # Within arrival radius -> should stop
    arrived = nav.step(GpsFix(True, 6.9272, 79.8612, 0.2, 0.0, 8, 2.0), 6.9272, 79.8612)
    assert arrived.throttle == 0.0 and arrived.status == "GPS_ARRIVED"

    print(f"GPS tests passed: dist={dist:.2f}m brg={brg:.1f}deg steer={cmd.steer:.2f}")


if __name__ == "__main__":
    main()
