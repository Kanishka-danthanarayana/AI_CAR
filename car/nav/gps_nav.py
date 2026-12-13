"""Outdoor GPS homing controller fusing GPS bearing, optional compass, and obstacle avoidance."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

from car.sensors.gps import GpsFix

EARTH_RADIUS_M = 6_371_000.0


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def wrap_angle_180(deg: float) -> float:
    return (deg + 180.0) % 360.0 - 180.0


@dataclass(frozen=True)
class GpsNavCommand:
    throttle: float
    steer: float
    distance_m: Optional[float]
    target_bearing_deg: Optional[float]
    car_heading_deg: Optional[float]
    status: str


class GpsNavigator:
    """Drives toward target smartphone GPS coordinates while respecting obstacles."""

    def __init__(self, arrival_radius_m: float = 2.5, slow_radius_m: float = 6.0) -> None:
        self.arrival_radius_m = arrival_radius_m
        self.slow_radius_m = slow_radius_m
        self._anchor_lat: Optional[float] = None
        self._anchor_lon: Optional[float] = None
        self._cog_heading: Optional[float] = None

    def update_heading_estimate(self, fix: GpsFix, compass_deg: Optional[float]) -> Optional[float]:
        if compass_deg is not None:
            return compass_deg
        if fix.has_fix and fix.lat is not None and fix.lon is not None:
            if fix.course_deg is not None and fix.speed_mps >= 0.35:
                self._cog_heading = fix.course_deg
            elif self._anchor_lat is not None and self._anchor_lon is not None:
                moved = haversine_m(self._anchor_lat, self._anchor_lon, fix.lat, fix.lon)
                if moved >= 0.7:
                    self._cog_heading = bearing_deg(self._anchor_lat, self._anchor_lon, fix.lat, fix.lon)
                    self._anchor_lat, self._anchor_lon = fix.lat, fix.lon
            else:
                self._anchor_lat, self._anchor_lon = fix.lat, fix.lon
        return self._cog_heading

    def step(
        self,
        fix: GpsFix,
        target_lat: Optional[float],
        target_lon: Optional[float],
        compass_deg: Optional[float] = None,
        vision_avoid_steer: Optional[float] = None,
    ) -> GpsNavCommand:
        if target_lat is None or target_lon is None:
            return GpsNavCommand(0.0, 0.0, None, None, compass_deg, "GPS_WAIT_PHONE")
        if not fix.has_fix or fix.lat is None or fix.lon is None:
            return GpsNavCommand(0.0, 0.0, None, None, compass_deg, "GPS_WAIT_FIX")

        dist = haversine_m(fix.lat, fix.lon, target_lat, target_lon)
        brg = bearing_deg(fix.lat, fix.lon, target_lat, target_lon)
        heading = self.update_heading_estimate(fix, compass_deg)

        if dist <= self.arrival_radius_m:
            return GpsNavCommand(0.0, 0.0, dist, brg, heading, "GPS_ARRIVED")

        if heading is None:
            # Roll straight briefly so GPS displacement establishes initial heading
            steer = vision_avoid_steer if vision_avoid_steer is not None else 0.0
            return GpsNavCommand(0.42, steer, dist, brg, None, "GPS_CALIBRATING_HDG")

        err = wrap_angle_180(brg - heading)
        gps_steer = max(-1.0, min(1.0, err / 55.0))
        steer = vision_avoid_steer if vision_avoid_steer is not None else gps_steer
        throttle = 0.38 if dist < self.slow_radius_m else 0.60
        return GpsNavCommand(throttle, steer, dist, brg, heading, f"GPS_GO:{dist:.1f}m")
