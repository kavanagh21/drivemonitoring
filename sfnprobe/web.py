"""Phone page: a small web server for controlling and watching the recorder.

Uses only the standard library and serves one self-contained page, so it works
on the Pi's own hotspot with no internet. There is no login: anyone who can
join the hotspot can use it.

    python -m sfnprobe serve --source synth --gps sim
    python -m sfnprobe serve --source rtlsdr --gps gpsd
"""
from __future__ import annotations

import csv
import io
import json
import os
import re
import zipfile
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

from . import network, solver, tiles
from .gps import GpsdClient, SimGps
from .recorder import Recorder
from .session import Session, _jsonl
from .sources import AirspySource, FileSource, RtlSdrSource, SynthSource
from .synth import Tx

STATIC = os.path.join(os.path.dirname(__file__), "static")
_SLUG = re.compile(r"[^a-z0-9]+")


def slug(name: str) -> str:
    return _SLUG.sub("-", name.lower()).strip("-") or "network"


class BadRequest(Exception):
    pass


class App:
    def __init__(self, out_root: str = "sessions", networks_dir: str = "networks",
                 source: str = "synth", gps: str = "none", file: str | None = None,
                 fs: float = 2_048_000, fmt: str = "cu8", min_free_bytes: float = 2e9,
                 tile_dir: str | None = None):
        self.out_root, self.networks_dir = out_root, networks_dir
        self.source_kind, self.gps_kind = source, gps
        self.file, self.fs, self.fmt = file, fs, fmt
        self.min_free = min_free_bytes
        self.recorder: Recorder | None = None
        self._lock = threading.Lock()
        os.makedirs(out_root, exist_ok=True)
        os.makedirs(networks_dir, exist_ok=True)
        self.tile_store = tiles.TileStore(tile_dir or os.path.join(networks_dir, "_tiles"))
        self.tile_job: tiles.Download | None = None
        self.tile_fetch = tiles.http_fetch
        self._settings_path = os.path.join(networks_dir, "_settings.json")

    # ---- remembered choices ---------------------------------------------

    def settings(self) -> dict:
        try:
            with open(self._settings_path) as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def remember(self, **values) -> None:
        data = {**self.settings(), **values}
        with open(self._settings_path + ".tmp", "w") as f:
            json.dump(data, f, indent=2)
        os.replace(self._settings_path + ".tmp", self._settings_path)

    # ---- networks ------------------------------------------------------

    def _net_path(self, net_id: str) -> str:
        if not re.fullmatch(r"[a-z0-9-]+", net_id):
            raise BadRequest("bad network id")
        return os.path.join(self.networks_dir, net_id + ".json")

    def networks(self) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.networks_dir)):
            if name.endswith(".json") and not name.startswith("_"):
                try:
                    net = network.load(os.path.join(self.networks_dir, name))
                except (ValueError, TypeError, KeyError):
                    continue
                out.append({"id": name[:-5], "name": net.name, "channel": net.channel,
                            "transmitters": len(net.transmitters)})
        return out

    def network(self, net_id: str) -> dict:
        path = self._net_path(net_id)
        if not os.path.exists(path):
            raise BadRequest("no such network")
        net = network.load(path)
        return {"id": net_id, **net.to_dict(), "warnings": net.warnings()}

    def save_network(self, body: dict) -> dict:
        try:
            net = network.from_dict(body)
        except (TypeError, ValueError) as exc:
            raise BadRequest(f"could not read the network: {exc}")
        if not net.name.strip() or net.name == "unnamed":
            raise BadRequest("give the network a name")
        for t in net.transmitters:
            if not str(t.name).strip():
                raise BadRequest("every transmitter needs a name")
            if not isinstance(t.comb, int) or not isinstance(t.pattern, int):
                raise BadRequest(f"{t.name}: main ID and sub ID must be whole numbers")
            for value in (t.lat, t.lon, t.height_m, t.offset_us):
                if value is not None and not isinstance(value, (int, float)):
                    raise BadRequest(f"{t.name}: position, height and offset must be numbers")
            if t.lat is not None and t.lon is not None and not (-90 <= t.lat <= 90 and -180 <= t.lon <= 180):
                raise BadRequest(f"{t.name}: latitude or longitude out of range")
        problems = net.problems()
        if not net.frequency:
            problems.append("choose a channel")
        if problems:
            raise BadRequest("; ".join(problems))
        net_id = body.get("id") or slug(net.name)
        net.save(self._net_path(net_id))
        return {"id": net_id, "warnings": net.warnings()}

    def delete_network(self, net_id: str) -> dict:
        path = self._net_path(net_id)
        if os.path.exists(path):
            os.remove(path)
        return {"deleted": net_id}

    # ---- recording -----------------------------------------------------

    def _source(self, net, gain: float):
        freq = net.frequency if net else None
        if self.source_kind == "synth":
            txs = [Tx(t.comb, t.pattern, 7.0 * i, -3.0 * i) for i, t in enumerate(net.transmitters)] \
                if net and net.transmitters else \
                [Tx(1, 11), Tx(2, 11, 23.4, -5), Tx(3, 11, -8.0, -3), Tx(4, 11, 60.0, -12)]
            return SynthSource(txs, fs=self.fs, fmt=self.fmt, gain=gain)
        if self.source_kind == "file":
            return FileSource(self.file, fs=self.fs, fmt=self.fmt, realtime=True, loop=True)
        if not freq:
            raise BadRequest("choose a network with a channel first")
        return RtlSdrSource(freq, gain) if self.source_kind == "rtlsdr" \
            else AirspySource(freq, linearity_gain=int(gain))

    def _gps(self):
        if self.gps_kind == "gpsd":
            return GpsdClient()
        if self.gps_kind == "sim":
            return SimGps([(52.50, -1.90), (52.50, -1.60)])
        return None

    def start(self, body: dict) -> dict:
        with self._lock:
            if self.recorder and self.recorder.state == "recording":
                if self.recorder.mode != "preview":
                    raise BadRequest("already recording")
                self.recorder.stop()
            mode = body.get("mode", "drive")
            if mode not in ("drive", "burst", "parked", "preview"):
                raise BadRequest("unknown mode")
            net = None
            if body.get("network"):
                self.network(body["network"])            # raises if it does not exist
                net = network.load(self._net_path(body["network"]))
            try:
                burst = (float(body.get("burst_on", 1)), float(body.get("burst_period", 5)))
                gain = float(body.get("gain", 20))
            except (TypeError, ValueError):
                raise BadRequest("burst times and gain must be numbers")
            if mode == "burst" and not 0 < burst[0] < burst[1]:
                raise BadRequest("burst length must be shorter than its period")
            rec = Recorder(self._source(net, gain), self.out_root, gps=self._gps(), network=net,
                           mode=mode, burst=burst, note=str(body.get("note", ""))[:500],
                           antenna=str(body.get("antenna", ""))[:200], min_free_bytes=self.min_free)
            try:
                rec.start()
            except RuntimeError as exc:
                raise BadRequest(str(exc))
            self.recorder = rec
            self.remember(network=body.get("network") or "", gain=gain, antenna=rec.antenna,
                          burst_on=burst[0], burst_period=burst[1],
                          **({} if mode == "preview" else {"mode": mode}))
            return self.status()

    def set_gain(self, body: dict) -> dict:
        rec = self.recorder
        if not rec or rec.state != "recording":
            raise BadRequest("start a preview or a recording first")
        rng = rec.source.GAIN
        if not rng:
            raise BadRequest("this source has no gain control")
        try:
            gain = float(body.get("gain"))
        except (TypeError, ValueError):
            raise BadRequest("gain must be a number")
        if not rng["min"] <= gain <= rng["max"]:
            raise BadRequest(f"gain must be between {rng['min']} and {rng['max']}")
        rec.set_gain(gain)
        self.remember(gain=gain)
        return self.status()

    def stop(self) -> dict:
        with self._lock:
            if self.recorder:
                self.recorder.stop()
            return self.status()

    def mark(self, body: dict) -> dict:
        rec = self.recorder
        if not rec or rec.state != "recording" or rec.mode == "preview":
            raise BadRequest("not recording")
        rec.mark(str(body.get("text", ""))[:200])
        return {"ok": True}

    def status(self) -> dict:
        rec = self.recorder
        kinds = {"synth": SynthSource, "rtlsdr": RtlSdrSource, "airspy": AirspySource}
        base = {"state": "idle", "source": self.source_kind, "gps": self.gps_kind,
                "free_bytes": shutil.disk_usage(self.out_root).free,
                "gain_range": getattr(kinds.get(self.source_kind), "GAIN", None)}
        if not rec:
            return base
        st = rec.status()
        if st["state"] != "recording":
            st["state"] = "idle"
        return {**base, **st, "gps": self.gps_kind}

    def sessions(self) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.out_root), reverse=True)[:50]:
            try:
                with open(os.path.join(self.out_root, name, "session.json")) as f:
                    info = json.load(f)
            except (OSError, ValueError):
                continue
            fs = info["source"]["sample_rate"]
            iq = os.path.join(self.out_root, name, "iq")
            size = sum(e.stat().st_size for e in os.scandir(iq)) if os.path.isdir(iq) else 0
            out.append({"name": name, "started": info["started"], "ended": info["ended"], "bytes": size,
                        "mode": info["mode"], "note": info.get("note", ""),
                        "network": (info.get("network") or {}).get("name"),
                        "seconds": info["counts"]["stored"] / fs})
        return out


    def _session_path(self, name: str) -> str:
        if not re.fullmatch(r"[0-9A-Za-z-]+", name):
            raise BadRequest("bad session name")
        path = os.path.join(self.out_root, name)
        if not os.path.exists(os.path.join(path, "session.json")):
            raise BadRequest("no such session")
        return path

    def export(self, name: str) -> bytes:
        """Everything about a session except the raw samples, as a zip."""
        path = self._session_path(name)
        table = io.StringIO()
        out = csv.writer(table)
        out.writerow(["utc", "lat", "lon", "speed_mps", "gain", "level_dbfs", "snr_db", "mer_db", "clipped_fraction",
                      "site", "main_id", "sub_id", "delay_us", "relative_db", "site_level_dbfs", "ambiguity_settled_by"])
        for m in _jsonl(os.path.join(path, "metrics.jsonl")):
            head = [m.get(k, "") for k in ("utc", "lat", "lon", "speed", "gain", "level_dbfs", "snr_db", "mer_db", "clipped_fraction")]
            for t in m.get("transmitters") or [{}]:
                out.writerow(head + [t.get(k, "") for k in ("name", "pattern", "comb", "delay_us", "rel_db",
                                                              "level_dbfs", "resolved_by")])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr(f"{name}/measurements.csv", table.getvalue())
            for part in ("session.json", "gps.jsonl", "metrics.jsonl", "events.jsonl", "index.jsonl"):
                full = os.path.join(path, part)
                if os.path.exists(full):
                    z.write(full, f"{name}/{part}")
        return buf.getvalue()

    def delete_session(self, name: str) -> dict:
        """Remove a session and its samples for good."""
        path = self._session_path(name)
        rec = self.recorder
        if rec and rec.state == "recording" and rec.path and os.path.samefile(rec.path, path):
            raise BadRequest("that session is still recording")
        shutil.rmtree(path)
        return {"deleted": name}

    # ---- map ---------------------------------------------------------------

    @staticmethod
    def _point(m: dict) -> dict:
        return {"t": m.get("utc"), "lat": m["lat"], "lon": m["lon"], "speed": m.get("speed"),
                "level": m.get("level_dbfs"), "snr": m.get("snr_db"), "mer": m.get("mer_db"), "gain": m.get("gain"),
                "tx": [{"name": t.get("name") or f"{t['pattern']}/{t['comb']}", "known": bool(t.get("name")),
                        "delay": t["delay_us"], "rel": t["rel_db"], "level": t["level_dbfs"]}
                       for t in m.get("transmitters", [])]}

    def track(self, session: str) -> dict:
        """Positioned measurements of the current or a stored session."""
        rec = self.recorder
        if session in ("", "current"):
            metrics = list(rec.track) if rec else []
            net = rec.network.to_dict() if rec and rec.network else None
            events = list(rec.recent_events) if rec else []
            fix = rec.latest_fix if rec and rec.state == "recording" else None
        else:
            if not re.fullmatch(r"[0-9A-Za-z-]+", session):
                raise BadRequest("bad session name")
            path = os.path.join(self.out_root, session)
            try:
                with open(os.path.join(path, "session.json")) as f:
                    net = json.load(f).get("network")
            except (OSError, ValueError):
                raise BadRequest("no such session")
            metrics = [m for m in _jsonl(os.path.join(path, "metrics.jsonl")) if "lat" in m]
            events = _jsonl(os.path.join(path, "events.jsonl"))
            fix = None
        step = max(1, -(-len(metrics) // 2000))            # at most 2000 points
        sites = [{"name": t["name"], "lat": t["lat"], "lon": t["lon"],
                  "pattern": t["pattern"], "comb": t["comb"]}
                 for t in (net or {}).get("transmitters", []) if t.get("lat") is not None]
        return {"points": [self._point(m) for m in metrics[::step]], "total": len(metrics),
                "sites": sites, "fix": fix,
                "markers": [{"lat": e["lat"], "lon": e["lon"], "text": e.get("text", "")}
                            for e in events if e.get("kind") == "marker" and "lat" in e]}

    def solve(self, session: str, net_id: str = "") -> dict:
        """Transmitter timing offsets from a stored session's live measurements."""
        if not re.fullmatch(r"[0-9A-Za-z-]+", session):
            raise BadRequest("bad session name")
        path = os.path.join(self.out_root, session)
        if not os.path.exists(os.path.join(path, "session.json")):
            raise BadRequest("no such session")
        s = Session(path)
        if net_id:
            self.network(net_id)
            net = network.load(self._net_path(net_id))
        elif s.info.get("network"):
            net = network.from_dict(s.info["network"])
        else:
            raise BadRequest("this session was recorded without a network; choose one to solve against")
        if not s.gps:
            raise BadRequest("this session has no GPS fixes")
        result = solver.solve(solver.from_metrics(s), net)
        result["network"] = net.name
        return result

    # ---- stored map tiles -------------------------------------------------

    def _tile_plan(self, body: dict):
        try:
            zmin, zmax = int(body.get("zoom_min", 8)), int(body.get("zoom_max", 15))
            margin = float(body.get("margin_km", 10))
        except (TypeError, ValueError):
            raise BadRequest("zoom levels and margin must be numbers")
        if not 0 <= zmin <= zmax <= 19:
            raise BadRequest("zoom levels must run from low to high, within 0 to 19")
        if body.get("bbox"):
            try:
                south, west, north, east = (float(v) for v in body["bbox"])
            except (TypeError, ValueError):
                raise BadRequest("bad area")
            bbox = (south, west, north, east)
        elif body.get("network"):
            self.network(body["network"])
            net = network.load(self._net_path(body["network"]))
            points = [(t.lat, t.lon) for t in net.transmitters if t.lat is not None]
            if not points:
                raise BadRequest("that network has no site positions to draw an area around")
            bbox = tiles.bbox_around(points, max(0.0, margin))
        else:
            raise BadRequest("choose a network or use the area on screen")
        return bbox, zmin, zmax, tiles.count_for(bbox, zmin, zmax)

    def tile_plan(self, body: dict) -> dict:
        bbox, _, _, count = self._tile_plan(body)
        return {"bbox": bbox, "tiles": count, "approx_bytes": count * tiles.TYPICAL_TILE_BYTES,
                "too_many": count > tiles.MAX_TILES, "limit": tiles.MAX_TILES}

    def tile_start(self, body: dict) -> dict:
        source = str(body.get("source", "")).strip()
        why = tiles.refusal(source)
        if why:
            raise BadRequest(why)
        if self.tile_job and self.tile_job.running:
            raise BadRequest("a download is already running")
        bbox, zmin, zmax, count = self._tile_plan(body)
        if count > tiles.MAX_TILES:
            raise BadRequest(f"{count} tiles is over the limit of {tiles.MAX_TILES}; "
                             "use a smaller area or fewer zoom levels")
        wanted = tiles.tiles_for(bbox, zmin, zmax)
        self.remember(tile_source=source, tile_attribution=str(body.get("attribution", ""))[:200])
        self.tile_job = tiles.Download(self.tile_store, source, wanted, fetch=self.tile_fetch,
                                       delay=float(body.get("delay", 0.1)))
        self.tile_job.start()
        return self.tile_status()

    def tile_stop(self) -> dict:
        if self.tile_job:
            self.tile_job.stop()
        return self.tile_status()

    def tile_status(self) -> dict:
        s = self.settings()
        return {"stored": self.tile_store.usage(), "source": s.get("tile_source", ""),
                "attribution": s.get("tile_attribution", ""),
                "job": self.tile_job.status() if self.tile_job else None}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, body: bytes, kind: str = "application/json", cache: bool = False,
                  filename: str | None = None):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400" if cache else "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj, default=float).encode())

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if n > 1_000_000:
                raise BadRequest("too large")
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                raise BadRequest("not JSON")
            if not isinstance(data, dict):
                raise BadRequest("expected an object")
            return data

        def _route(self, method: str):
            path = self.path.split("?")[0].rstrip("/") or "/"
            try:
                if method == "GET" and path == "/":
                    with open(os.path.join(STATIC, "index.html"), "rb") as f:
                        return self._send(200, f.read(), "text/html; charset=utf-8")
                if method == "GET" and path == "/api/status":
                    return self._json(app.status())
                if method == "GET" and path == "/api/settings":
                    return self._json(app.settings())
                if method == "GET" and path == "/api/track":
                    query = dict(q.split("=", 1) for q in self.path.partition("?")[2].split("&") if "=" in q)
                    return self._json(app.track(unquote(query.get("session", "current"))))
                if method == "GET" and path == "/api/solve":
                    query = dict(q.split("=", 1) for q in self.path.partition("?")[2].split("&") if "=" in q)
                    return self._json(app.solve(unquote(query.get("session", "")), unquote(query.get("network", ""))))
                if method == "GET" and path == "/api/tiles":
                    return self._json(app.tile_status())
                if method == "GET" and path.startswith("/static/vendor/"):
                    name = path.rsplit("/", 1)[1]
                    vendor = os.path.join(STATIC, "vendor")
                    kinds = {".js": "application/javascript", ".css": "text/css", ".txt": "text/plain"}
                    if name in os.listdir(vendor) and os.path.splitext(name)[1] in kinds:
                        with open(os.path.join(vendor, name), "rb") as f:
                            return self._send(200, f.read(), kinds[os.path.splitext(name)[1]], cache=True)
                if method == "GET" and path.startswith("/tiles/"):
                    m = re.fullmatch(r"/tiles/(\d{1,2})/(\d{1,7})/(\d{1,7})\.png", path)
                    data = app.tile_store.get(*m.groups()) if m else None
                    if data is None:
                        return self._send(404, b"", "text/plain")
                    return self._send(200, data, tiles.content_type(data), cache=True)
                if method == "GET" and path == "/api/networks":
                    return self._json(app.networks())
                if method == "GET" and path == "/api/channels":
                    return self._json(network.CHANNELS)
                if method == "GET" and path == "/api/sessions":
                    return self._json(app.sessions())
                m = re.fullmatch(r"/api/sessions/([^/]+)/(export|delete)", path)
                if m and method == "GET" and m.group(2) == "export":
                    name = unquote(m.group(1))
                    return self._send(200, app.export(name), "application/zip", filename=name + ".zip")
                if m and method == "POST" and m.group(2) == "delete":
                    return self._json(app.delete_session(unquote(m.group(1))))
                if path.startswith("/api/networks/"):
                    net_id = path.rsplit("/", 1)[1]
                    if method == "GET":
                        return self._json(app.network(net_id))
                    if method == "DELETE":
                        return self._json(app.delete_network(net_id))
                if method == "POST":
                    actions = {"/api/networks": app.save_network, "/api/start": app.start,
                               "/api/mark": app.mark, "/api/gain": app.set_gain,
                               "/api/tiles/plan": app.tile_plan, "/api/tiles/start": app.tile_start}
                    if path in actions:
                        return self._json(actions[path](self._body()))
                    if path == "/api/stop":
                        return self._json(app.stop())
                    if path == "/api/tiles/stop":
                        return self._json(app.tile_stop())
                self._json({"error": "not found"}, 404)
            except BadRequest as exc:
                self._json({"error": str(exc)}, 400)
            except Exception as exc:                 # report, keep serving
                self._json({"error": repr(exc)}, 500)

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_DELETE(self):
            self._route("DELETE")

    return Handler


def serve(app: App, host: str = "0.0.0.0", port: int = 8080) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(app))
    server.daemon_threads = True
    return server
