"""Write a simulated drive as a stored session, with a known right answer.

For each stop along a route, IQ is generated with every transmitter's delay
and level set by its distance from that stop and by a chosen timing offset.
The result is an ordinary burst-mode session: the map, the Sessions tab and
the solver treat it like a recording, and the offsets the solver reports can
be compared with the ones put in.

This exercises the software from samples to answer. It is not a model of
radio propagation: one path per transmitter, a simple distance law for level,
no terrain, no reflections unless asked for.
"""
from __future__ import annotations

import json
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np

from . import dab, iqfile, solver
from .analyse import analyse
from .gps import SimGps
from .synth import Tx, synth


def simulate(out_root: str, network, true_offsets_us: dict[str, float],
             route: list[tuple[float, float]], stops: int = 40, speed_mps: float = 13.4,
             frames: int = 6, snr_db: float = 25.0, shadowing_db: float = 4.0,
             echo_chance: float = 0.0, seed: int = 1, name: str | None = None) -> str:
    """Create the session and return its path. `true_offsets_us` is by site name."""
    rng = np.random.default_rng(seed)
    sites = [s for s in network.transmitters if s.lat is not None]
    gps = SimGps(route, speed_mps=speed_mps)
    length = sum(float(np.linalg.norm(solver.ecef(*a) - solver.ecef(*b))) for a, b in zip(route, route[1:]))
    gap_s = length / speed_mps / max(1, stops - 1)
    started = datetime.now(timezone.utc)
    name = name or "sim-" + started.strftime("%Y-%m-%dT%H%M%SZ")
    path = os.path.join(out_root, name)
    os.makedirs(os.path.join(path, "iq"))
    n = frames * dab.FRAME
    index, fixes, metrics = [], [], []
    with open(os.path.join(path, "iq", "000000.cu8"), "wb") as f:
        for k in range(stops):
            t = k * gap_s
            lat, lon = gps.position(t)
            travel = {s.name: solver.path_us(s, lat, lon) for s in sites}
            level = {s.name: -35 * math.log10(max(travel[s.name], 0.3)) + rng.normal(0, shadowing_db) for s in sites}
            top, first = max(level.values()), min(travel.values())
            txs = []
            for s in sites:
                if level[s.name] < top - 28:
                    continue                                   # too weak to matter here
                echoes = [(float(rng.uniform(1.5, 6.0)), -6.0)] if rng.random() < echo_chance else []
                txs.append(Tx(s.comb, s.pattern, true_offsets_us.get(s.name, 0.0) + travel[s.name] - first + 20.0,
                              level[s.name] - top, echoes=echoes))
            raw = iqfile.to_cu8(synth(txs, nframes=frames, snr_db=snr_db, seed=int(rng.integers(1 << 30))))
            raw.tofile(f)
            sample = int(round(t * dab.FS))
            mono = 1000.0 + t
            index.append({"sample": sample, "count": n, "mono": mono + n / dab.FS,
                          "file": "000000.cu8", "offset": k * n})
            for dt in (0.0, n / dab.FS):
                la, lo = gps.position(t + dt)
                fixes.append({"mono": mono + dt, "lat": la, "lon": lo, "speed": speed_mps, "mode": 3})
            x, clipped = iqfile.from_cu8(raw)
            r = analyse(x, clipped, expected=network.codes)
            rec = {"sample": sample, "count": n, "mono": mono + n / dab.FS, "gain": 20.0,
                   "utc": (started + timedelta(seconds=t)).isoformat(timespec="milliseconds"),
                   "lat": lat, "lon": lon, "speed": speed_mps}
            if r.get("ok"):
                for tx in r["transmitters"]:
                    tx["name"] = network.label(tx["comb"], tx["pattern"])
                rec.update({key: r[key] for key in ("frames", "cfo_hz", "level_dbfs", "snr_db", "mer_db",
                                                   "clipped_fraction", "transmitters", "cir_peaks")})
            metrics.append(rec)
    for label, lines in (("index", index), ("gps", fixes), ("metrics", metrics), ("events", [])):
        with open(os.path.join(path, label + ".jsonl"), "w") as f:
            f.writelines(json.dumps(line, default=float) + "\n" for line in lines)
    info = {"version": "simulated", "started": started.isoformat(timespec="milliseconds"),
            "ended": (started + timedelta(seconds=stops * gap_s)).isoformat(timespec="milliseconds"),
            "mode": "burst", "note": "SIMULATED drive, not a recording", "antenna": "",
            "source": {"kind": "simulated", "sample_rate": dab.FS, "format": "cu8", "bits": 8, "gain": 20.0},
            "network": network.to_dict(), "simulation": {"true_offsets_us": true_offsets_us, "stops": stops},
            "counts": {"received": int(stops * gap_s * dab.FS), "stored": stops * n}}
    with open(os.path.join(path, "session.json"), "w") as f:
        json.dump(info, f, indent=2)
    return path
