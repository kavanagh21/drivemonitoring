"""Position sources: gpsd, and a simulated drive for testing.

Both yield fixes as dictionaries with at least lat and lon in degrees, and
where known: utc, alt (m), speed (m/s), track (degrees), mode (2 or 3) and
eph (estimated horizontal error, m).
"""
from __future__ import annotations

import json
import math
import socket
import threading
import time
from typing import Iterator

EARTH_M = 6_371_000.0


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + \
        math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * EARTH_M * math.asin(math.sqrt(a))


class SimGps:
    """Drive along straight lines between waypoints at a steady speed."""

    def __init__(self, route: list[tuple[float, float]], speed_mps: float = 13.4,
                 rate_hz: float = 1.0, realtime: bool = True):
        self.route, self.speed, self.rate, self.realtime = route, speed_mps, rate_hz, realtime

    def position(self, t: float) -> tuple[float, float]:
        d = t * self.speed
        for (la1, lo1), (la2, lo2) in zip(self.route, self.route[1:]):
            leg = distance_m(la1, lo1, la2, lo2)
            if d <= leg and leg > 0:
                f = d / leg
                return la1 + f * (la2 - la1), lo1 + f * (lo2 - lo1)
            d -= leg
        return self.route[-1]

    def fixes(self, stop: threading.Event) -> Iterator[dict]:
        t0 = time.monotonic()
        i = 0
        while not stop.is_set():
            t = i / self.rate
            if self.realtime and stop.wait(max(0.0, t0 + t - time.monotonic())):
                return
            lat, lon = self.position(t)
            yield {"lat": lat, "lon": lon, "alt": 100.0, "speed": self.speed, "mode": 3,
                   "eph": 3.0, "sim_time": t}
            i += 1
            if not self.realtime:
                time.sleep(0.001)


class GpsdClient:
    """Read fixes from a running gpsd. Untested against a real receiver."""

    def __init__(self, host: str = "127.0.0.1", port: int = 2947):
        self.host, self.port = host, port

    def fixes(self, stop: threading.Event) -> Iterator[dict]:
        while not stop.is_set():
            try:
                with socket.create_connection((self.host, self.port), timeout=5) as s:
                    s.sendall(b'?WATCH={"enable":true,"json":true}\n')
                    s.settimeout(1.0)
                    buf = b""
                    while not stop.is_set():
                        try:
                            part = s.recv(4096)
                        except socket.timeout:
                            continue
                        if not part:
                            break
                        buf += part
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            fix = self.parse(line)
                            if fix:
                                yield fix
            except OSError:
                pass
            stop.wait(2.0)          # gpsd not there yet, or it went away: try again

    @staticmethod
    def parse(line: bytes) -> dict | None:
        try:
            msg = json.loads(line)
        except ValueError:
            return None
        if msg.get("class") != "TPV" or msg.get("mode", 0) < 2:
            return None
        if "lat" not in msg or "lon" not in msg:
            return None
        keep = ("lat", "lon", "alt", "speed", "track", "mode", "eph")
        fix = {k: msg[k] for k in keep if k in msg}
        if "time" in msg:
            fix["utc"] = msg["time"]
        return fix
