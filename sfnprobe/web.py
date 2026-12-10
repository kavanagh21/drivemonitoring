"""Phone page: a small web server for controlling and watching the recorder.

Uses only the standard library and serves one self-contained page, so it works
on the Pi's own hotspot with no internet. There is no login: anyone who can
join the hotspot can use it.

    python -m sfnprobe serve --source synth --gps sim
    python -m sfnprobe serve --source rtlsdr --gps gpsd
"""
from __future__ import annotations

import json
import os
import re
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import network
from .gps import GpsdClient, SimGps
from .recorder import Recorder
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
                 fs: float = 2_048_000, fmt: str = "cu8", min_free_bytes: float = 2e9):
        self.out_root, self.networks_dir = out_root, networks_dir
        self.source_kind, self.gps_kind = source, gps
        self.file, self.fs, self.fmt = file, fs, fmt
        self.min_free = min_free_bytes
        self.recorder: Recorder | None = None
        self._lock = threading.Lock()
        os.makedirs(out_root, exist_ok=True)
        os.makedirs(networks_dir, exist_ok=True)

    # ---- networks ------------------------------------------------------

    def _net_path(self, net_id: str) -> str:
        if not re.fullmatch(r"[a-z0-9-]+", net_id):
            raise BadRequest("bad network id")
        return os.path.join(self.networks_dir, net_id + ".json")

    def networks(self) -> list[dict]:
        out = []
        for name in sorted(os.listdir(self.networks_dir)):
            if name.endswith(".json"):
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
            return SynthSource(txs, fs=self.fs, fmt=self.fmt)
        if self.source_kind == "file":
            return FileSource(self.file, fs=self.fs, fmt=self.fmt, realtime=True, loop=True)
        if not freq:
            raise BadRequest("choose a network with a channel first")
        return RtlSdrSource(freq, gain) if self.source_kind == "rtlsdr" else AirspySource(freq)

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
        base = {"state": "idle", "source": self.source_kind, "gps": self.gps_kind,
                "free_bytes": shutil.disk_usage(self.out_root).free}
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
            out.append({"name": name, "started": info["started"], "ended": info["ended"],
                        "mode": info["mode"], "note": info.get("note", ""),
                        "network": (info.get("network") or {}).get("name"),
                        "seconds": info["counts"]["stored"] / fs})
        return out


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, code: int, body: bytes, kind: str = "application/json"):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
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
                if method == "GET" and path == "/api/networks":
                    return self._json(app.networks())
                if method == "GET" and path == "/api/channels":
                    return self._json(network.CHANNELS)
                if method == "GET" and path == "/api/sessions":
                    return self._json(app.sessions())
                if path.startswith("/api/networks/"):
                    net_id = path.rsplit("/", 1)[1]
                    if method == "GET":
                        return self._json(app.network(net_id))
                    if method == "DELETE":
                        return self._json(app.delete_network(net_id))
                if method == "POST":
                    actions = {"/api/networks": app.save_network, "/api/start": app.start,
                               "/api/mark": app.mark}
                    if path in actions:
                        return self._json(actions[path](self._body()))
                    if path == "/api/stop":
                        return self._json(app.stop())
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
