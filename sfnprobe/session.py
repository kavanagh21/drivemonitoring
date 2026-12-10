"""Read a recorded session back: samples, and where the receiver was for each."""
from __future__ import annotations

import json
import os

import numpy as np

from . import dab, iqfile


def _jsonl(path: str) -> list[dict]:
    if not os.path.exists(path):
        return []
    out = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass                   # a line cut short by a power loss
    return out


class Session:
    def __init__(self, path: str):
        self.path = path
        with open(os.path.join(path, "session.json")) as f:
            self.info = json.load(f)
        src = self.info["source"]
        self.fs, self.fmt, self.bits = src["sample_rate"], src["format"], src["bits"]
        self.index = _jsonl(os.path.join(path, "index.jsonl"))
        self.gps = _jsonl(os.path.join(path, "gps.jsonl"))
        self.metrics = _jsonl(os.path.join(path, "metrics.jsonl"))
        self.events = _jsonl(os.path.join(path, "events.jsonl"))
        self._s = np.array([r["sample"] for r in self.index], dtype=float)
        self._m = np.array([r["mono"] for r in self.index], dtype=float)
        self._c = np.array([r["count"] for r in self.index], dtype=float)

    @property
    def stored_samples(self) -> int:
        return int(self._c.sum())

    def stretches(self) -> list[tuple[int, int]]:
        """Stored runs of consecutive samples as (first sample, count)."""
        out = []
        for r in self.index:
            if out and out[-1][0] + out[-1][1] == r["sample"]:
                out[-1] = (out[-1][0], out[-1][1] + r["count"])
            else:
                out.append((r["sample"], r["count"]))
        return out

    def mono_at(self, sample: float) -> float:
        """Monotonic clock time at which a sample was taken.

        Each index line is stamped when its buffer arrived, which is the time
        of the buffer's last sample.
        """
        return float(np.interp(sample, self._s + self._c, self._m))

    def position_at(self, sample: float) -> tuple[float, float] | None:
        """Latitude and longitude for a sample, interpolated between fixes."""
        if len(self.gps) < 1:
            return None
        t = self.mono_at(sample)
        gm = np.array([g["mono"] for g in self.gps])
        return (float(np.interp(t, gm, [g["lat"] for g in self.gps])),
                float(np.interp(t, gm, [g["lon"] for g in self.gps])))

    def read(self, sample: int, count: int) -> tuple[np.ndarray, float]:
        """Samples at 2.048 MS/s starting at a stream sample number.

        Returns fewer than asked for when the stored run ends first.
        """
        parts, clipped, need, pos = [], 0.0, count, sample
        for r in self.index:
            if need <= 0:
                break
            if r["sample"] + r["count"] <= pos:
                continue
            if r["sample"] > pos:
                break                        # gap: not stored
            skip = pos - r["sample"]
            take = min(need, r["count"] - skip)
            dtype = np.uint8 if self.fmt == "cu8" else np.dtype("<i2")
            raw = np.fromfile(os.path.join(self.path, "iq", r["file"]), dtype=dtype,
                              count=2 * take, offset=2 * (r["offset"] + skip) * np.dtype(dtype).itemsize)
            parts.append(raw)
            got = len(raw) // 2
            pos += got
            need -= got
            if got < take:
                break
        if not parts:
            return np.zeros(0, dtype=np.complex64), 0.0
        raw = np.concatenate(parts)
        x, clipped = iqfile.from_cu8(raw) if self.fmt == "cu8" else iqfile.from_cs16(raw, self.bits)
        return iqfile.resample(x, self.fs, dab.FS).astype(np.complex64), clipped
