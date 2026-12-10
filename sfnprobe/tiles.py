"""Map tiles stored on the Pi, so the map has a background with no internet.

Tiles are fetched in advance while the Pi is on a wired connection, from a
tile source chosen by the user as a URL with {z}, {x} and {y} in it.

The source must be one whose terms allow downloading for offline use.
OpenStreetMap's own server (tile.openstreetmap.org) does not: its policy
prohibits fetching tiles a person is not actively viewing. Downloads from it
are refused here.
"""
from __future__ import annotations

import math
import os
import threading
import time
import urllib.request
from urllib.parse import urlparse

USER_AGENT = "sfnprobe/0.3 (DAB SFN field probe; offline map cache)"
MAX_TILES = 20_000
TYPICAL_TILE_BYTES = 20_000


def tile_xy(lat: float, lon: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    lat = max(-85.0511, min(85.0511, lat))
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def bbox_around(points: list[tuple[float, float]], margin_km: float) -> tuple[float, float, float, float]:
    """(south, west, north, east) enclosing the points with a margin."""
    lats, lons = [p[0] for p in points], [p[1] for p in points]
    dlat = margin_km / 111.2
    dlon = margin_km / (111.2 * max(0.1, math.cos(math.radians(sum(lats) / len(lats)))))
    return min(lats) - dlat, min(lons) - dlon, max(lats) + dlat, max(lons) + dlon


def count_for(bbox: tuple[float, float, float, float], zoom_min: int, zoom_max: int) -> int:
    """How many tiles an area needs, without listing them."""
    south, west, north, east = bbox
    total = 0
    for z in range(zoom_min, zoom_max + 1):
        x0, y0 = tile_xy(north, west, z)
        x1, y1 = tile_xy(south, east, z)
        total += max(0, x1 - x0 + 1) * max(0, y1 - y0 + 1)
    return total


def tiles_for(bbox: tuple[float, float, float, float], zoom_min: int, zoom_max: int) -> list[tuple[int, int, int]]:
    south, west, north, east = bbox
    out = []
    for z in range(zoom_min, zoom_max + 1):
        x0, y0 = tile_xy(north, west, z)
        x1, y1 = tile_xy(south, east, z)
        out += [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
    return out


def refusal(template: str) -> str | None:
    """Why this tile source cannot be used for downloads, or None if it can."""
    if not all(k in template for k in ("{z}", "{x}", "{y}")):
        return "the tile source must contain {z}, {x} and {y}"
    url = urlparse(template)
    if url.scheme not in ("http", "https") or not url.hostname:
        return "the tile source must be an http or https address"
    if url.hostname == "openstreetmap.org" or url.hostname.endswith(".openstreetmap.org"):
        return ("OpenStreetMap's own tile server does not allow downloading for offline use; "
                "choose a source whose terms do")
    return None


def http_fetch(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def content_type(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


class TileStore:
    def __init__(self, root: str):
        self.root = root
        os.makedirs(root, exist_ok=True)

    def path(self, z: int, x: int, y: int) -> str:
        return os.path.join(self.root, str(int(z)), str(int(x)), f"{int(y)}.tile")

    def get(self, z: int, x: int, y: int) -> bytes | None:
        try:
            with open(self.path(z, x, y), "rb") as f:
                return f.read()
        except OSError:
            return None

    def put(self, z: int, x: int, y: int, data: bytes) -> None:
        path = self.path(z, x, y)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".part", "wb") as f:
            f.write(data)
        os.replace(path + ".part", path)

    def usage(self) -> dict:
        count = size = 0
        for folder, _, files in os.walk(self.root):
            for name in files:
                if name.endswith(".tile"):
                    count += 1
                    size += os.path.getsize(os.path.join(folder, name))
        return {"tiles": count, "bytes": size}


class Download:
    """Fetch a list of tiles into a store, one at a time, in the background."""

    def __init__(self, store: TileStore, template: str, tiles: list[tuple[int, int, int]],
                 fetch=http_fetch, delay: float = 0.1):
        self.store, self.template, self.tiles = store, template, tiles
        self.fetch, self.delay = fetch, delay
        self.done = self.failed = self.already = 0
        self.error = None
        self.running = False
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> None:
        self.running = True
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def status(self) -> dict:
        return {"running": self.running, "total": len(self.tiles), "done": self.done,
                "already_stored": self.already, "failed": self.failed, "error": self.error}

    def _run(self) -> None:
        try:
            for z, x, y in self.tiles:
                if self._stop.is_set():
                    break
                if os.path.exists(self.store.path(z, x, y)):
                    self.already += 1
                    continue
                url = self.template.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
                try:
                    data = self.fetch(url)
                    if content_type(data) == "application/octet-stream":
                        raise ValueError("the reply was not an image")
                    self.store.put(z, x, y, data)
                    self.done += 1
                except Exception as exc:
                    self.failed += 1
                    self.error = f"{type(exc).__name__}: {exc}"
                    if self.failed >= 20 and self.done == 0:
                        break                 # wrong address or key: stop asking
                time.sleep(self.delay)
        finally:
            self.running = False
