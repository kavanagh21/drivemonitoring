"""Recorder: raw IQ to disk, with GPS, an index and a live metrics log.

Session directory:

    session.json    receiver, network definition, mode, start and end
    iq/NNNNNN.cu8   raw samples exactly as the receiver produced them
    index.jsonl     one line per stored buffer: stream sample number, clock, file, offset
    gps.jsonl       every fix, with the same monotonic clock
    metrics.jsonl   one analysis result per metrics period
    events.jsonl    markers, missing samples, overruns, disk warnings

Sample numbers count every sample the receiver delivered since the session
started, whether or not it was stored, so burst recordings keep their place.

Threads: the reader does nothing but take buffers from the receiver and pass
them on; the writer stores them; the metrics thread analyses the most recent
stretch when it is free and skips a turn when it is not.
"""
from __future__ import annotations

import collections
import json
import os
import platform
import queue
import shutil
import threading
import time
from datetime import datetime, timezone

import numpy as np

from . import dab, iqfile
from .analyse import analyse

VERSION = "0.2.0"


def _utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Recorder:
    def __init__(self, source, out_root: str, gps=None, network=None, mode: str = "drive",
                 burst: tuple[float, float] = (1.0, 5.0), segment_seconds: float = 60.0,
                 metrics_period: float = 1.0, metrics_window: float = 0.6,
                 note: str = "", antenna: str = "", min_free_bytes: float = 2e9):
        if mode not in ("drive", "burst", "parked", "preview"):
            raise ValueError("mode must be drive, burst, parked or preview")
        self.source, self.gps, self.network = source, gps, network
        self.mode, self.burst = mode, burst
        self.segment_samples = int(segment_seconds * source.fs)
        self.metrics_period, self.metrics_window = metrics_period, metrics_window
        self.note, self.antenna, self.min_free = note, antenna, min_free_bytes
        self.out_root = out_root
        self.path = None
        self.latest_metrics = None
        self.latest_fix = None
        self.state = "idle"
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._q = queue.Queue(maxsize=100)
        self._ring = collections.deque()
        self._ring_samples = 0
        self._metrics_due = threading.Event()
        self._reader_done = threading.Event()
        self.recent_events = collections.deque(maxlen=20)
        self.track = []                      # every measurement that has a position
        self._gain_changed = threading.Event()
        self._counts = {"received": 0, "stored": 0, "overruns": 0, "missing_events": 0,
                        "measurements": 0, "measurements_skipped": 0}

    # ---- public --------------------------------------------------------

    def start(self) -> str | None:
        """Begin. Preview mode measures without writing anything to disk."""
        os.makedirs(self.out_root, exist_ok=True)
        self._files = {}
        self._started = _utc()
        if self.mode != "preview":
            free = shutil.disk_usage(self.out_root).free
            if free < self.min_free:
                raise RuntimeError(f"only {free / 1e9:.1f} GB free; refusing to start")
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
            self.path = os.path.join(self.out_root, stamp)
            n = 1
            while os.path.exists(self.path):
                n += 1
                self.path = os.path.join(self.out_root, f"{stamp}-{n}")
            os.makedirs(os.path.join(self.path, "iq"))
            self._files = {name: open(os.path.join(self.path, name + ".jsonl"), "w")
                           for name in ("index", "gps", "metrics", "events")}
            self._write_session()
        self.state = "recording"
        self._threads = [threading.Thread(target=self._read_loop, name="reader", daemon=True),
                         threading.Thread(target=self._write_loop, name="writer", daemon=True),
                         threading.Thread(target=self._metrics_loop, name="metrics", daemon=True)]
        if self.gps is not None:
            self._threads.append(threading.Thread(target=self._gps_loop, name="gps", daemon=True))
        for t in self._threads:
            t.start()
        return self.path

    def stop(self) -> None:
        if self.state != "recording":
            return
        self.state = "stopping"
        self._stop.set()
        self._metrics_due.set()
        for t in self._threads:
            t.join(timeout=30)
        self.source.stop()
        self._write_session(ended=_utc())
        for f in self._files.values():
            f.close()
        self.state = "stopped"

    def run(self, seconds: float | None = None) -> str:
        """Record until the source ends or `seconds` have passed."""
        path = self.start()
        self._reader_done.wait(timeout=seconds)
        self.stop()
        return path

    def mark(self, text: str) -> None:
        fix = self.latest_fix or {}
        where = {k: fix[k] for k in ("lat", "lon") if k in fix}
        self._event("marker", text=text, **where)

    def set_gain(self, gain: float) -> None:
        """Change receiver gain. Levels before and after are not comparable,
        so the change is logged and each measurement carries its gain."""
        old = self.source.gain
        self.source.set_gain(gain)
        self._gain_changed.set()
        self._event("gain_changed", old=old, new=self.source.gain)

    def status(self) -> dict:
        with self._lock:
            counts = dict(self._counts)
        fs = self.source.fs
        return {"state": self.state, "mode": self.mode, "path": self.path,
                "seconds": counts["received"] / fs, "stored_seconds": counts["stored"] / fs,
                "started": getattr(self, "_started", None),
                "network": self.network.name if self.network else None,
                "gain": self.source.gain, "gain_range": self.source.GAIN,
                "source": self.source.kind, "bytes_per_second": 2 * fs * np.dtype(self.source.dtype).itemsize,
                **counts, "fix": self.latest_fix, "metrics": self.latest_metrics,
                "events": list(self.recent_events)}

    # ---- internals -----------------------------------------------------

    def _write_session(self, ended: str | None = None) -> None:
        if self.path is None:
            return
        info = {"version": VERSION, "started": self._started, "ended": ended,
                "mode": self.mode, "burst_seconds": list(self.burst) if self.mode == "burst" else None,
                "note": self.note, "antenna": self.antenna, "host": platform.node(),
                "source": self.source.describe(),
                "network": self.network.to_dict() if self.network else None,
                "counts": dict(self._counts)}
        tmp = os.path.join(self.path, "session.json.tmp")
        with open(tmp, "w") as f:
            json.dump(info, f, indent=2)
        os.replace(tmp, os.path.join(self.path, "session.json"))

    def _log(self, name: str, record: dict) -> None:
        with self._lock:
            f = self._files.get(name)
            if f:
                f.write(json.dumps(record, default=float) + "\n")
                f.flush()

    def _event(self, kind: str, **data) -> None:
        record = {"kind": kind, "mono": time.monotonic(), "utc": _utc(),
                  "sample": self._counts["received"], **data}
        self.recent_events.append(record)
        self._log("events", record)

    def _read_loop(self) -> None:
        src, fs = self.source, self.source.fs
        keep = int((self.metrics_window + 0.3) * fs)
        next_metrics = int(self.metrics_period * fs)
        n, t0, lag_ref = 0, None, None
        lags = collections.deque(maxlen=10)
        try:
            src.start()
            while not self._stop.is_set():
                raw = src.read()
                if raw is None:
                    break
                now = time.monotonic()
                ns = len(raw) // 2
                if self._gain_changed.is_set():
                    # the receiver was restarted: begin timing afresh, and do
                    # not measure across the change
                    self._gain_changed.clear()
                    t0, lag_ref = None, None
                    lags.clear()
                    with self._lock:
                        self._ring.clear()
                        self._ring_samples = 0
                if t0 is None:
                    t0 = now - (n + ns) / fs
                if src.realtime:
                    # Samples the clock says should have arrived but did not.
                    # A late buffer catches up again; lost samples never do,
                    # so judge by the smallest shortfall over the last second.
                    lags.append((now - t0) * fs - (n + ns))
                    low = min(lags)
                    if lag_ref is None:
                        lag_ref = low
                    if len(lags) == lags.maxlen and low - lag_ref > 0.02 * fs:
                        self._counts["missing_events"] += 1
                        self._event("samples_missing", approx_samples=int(low - lag_ref))
                        lag_ref = low
                    else:
                        lag_ref += 0.02 * (low - lag_ref)
                with self._lock:
                    self._ring.append((n, raw))
                    self._ring_samples += ns
                    while self._ring_samples - len(self._ring[0][1]) // 2 >= keep:
                        self._ring_samples -= len(self._ring.popleft()[1]) // 2
                if src.realtime:
                    try:
                        self._q.put_nowait((n, now, raw))
                    except queue.Full:       # never hold up a live receiver
                        self._counts["overruns"] += 1
                        self._event("writer_overrun", lost_samples=ns)
                else:
                    self._q.put((n, now, raw))
                n += ns
                self._counts["received"] = n
                if n >= next_metrics:
                    next_metrics += int(self.metrics_period * fs)
                    self._metrics_due.set()
        except Exception as exc:                      # keep what was recorded
            self._event("reader_error", error=repr(exc))
        finally:
            self._q.put(None)
            self._reader_done.set()

    def _write_loop(self) -> None:
        fs = self.source.fs
        seg, seg_name, seg_count, seg_no, expect = None, None, 0, 0, None
        on, period = (int(v * fs) for v in self.burst)

        def close():
            nonlocal seg
            if seg:
                seg.flush()
                os.fsync(seg.fileno())
                seg.close()
                seg = None

        while True:
            item = self._q.get()
            if item is None:
                break
            n, now, raw = item
            ns = len(raw) // 2
            if self.mode == "preview" or (self.mode == "burst" and n % period >= on):
                continue
            if seg is None or seg_count >= self.segment_samples or \
                    (self.mode == "burst" and n != expect):
                close()
                if shutil.disk_usage(self.path).free < self.min_free / 2:
                    self._event("disk_low_stopping")
                    self._stop.set()
                    continue
                seg_name = f"{seg_no:06d}.{self.source.fmt}"
                seg = open(os.path.join(self.path, "iq", seg_name), "wb")
                seg_no, seg_count = seg_no + 1, 0
            raw.tofile(seg)
            self._log("index", {"sample": n, "count": ns, "mono": now,
                                "file": seg_name, "offset": seg_count})
            seg_count += ns
            expect = n + ns
            self._counts["stored"] += ns
        close()

    def _gps_loop(self) -> None:
        try:
            for fix in self.gps.fixes(self._stop):
                rec = {"mono": time.monotonic(), **fix}
                self.latest_fix = rec
                self._log("gps", rec)
        except Exception as exc:
            self._event("gps_error", error=repr(exc))

    def _metrics_loop(self) -> None:
        while True:
            self._metrics_due.wait(timeout=0.2)
            if self._metrics_due.is_set():
                self._metrics_due.clear()
                try:
                    self._measure()
                except Exception as exc:
                    self._event("metrics_error", error=repr(exc))
                if self._metrics_due.is_set() and not self._stop.is_set():
                    # a period went by while analysing: skip it, stay current
                    self._counts["measurements_skipped"] += 1
                    self._metrics_due.clear()
            if self._stop.is_set() and self._reader_done.is_set() and not self._metrics_due.is_set():
                break

    def _measure(self) -> None:
        fs = self.source.fs
        want = int(self.metrics_window * fs)
        with self._lock:
            chunks = list(self._ring)
        if not chunks:
            return
        raw = np.concatenate([c[1] for c in chunks])[-2 * want:]
        end = chunks[-1][0] + len(chunks[-1][1]) // 2
        first = end - len(raw) // 2
        x, clipped = iqfile.from_cu8(raw) if self.source.fmt == "cu8" \
            else iqfile.from_cs16(raw, self.source.bits)
        x = iqfile.resample(x, fs, dab.FS)
        r = analyse(x, clipped, expected=self.network.codes if self.network else ())
        rec = {"sample": first, "count": len(raw) // 2, "mono": time.monotonic(), "utc": _utc(),
               "gain": self.source.gain}
        fix = self.latest_fix
        if fix:
            rec.update({k: fix[k] for k in ("lat", "lon", "speed") if k in fix})
        if r.get("ok"):
            for t in r["transmitters"]:
                t["name"] = self.network.label(t["comb"], t["pattern"]) if self.network else None
            rec.update({k: r[k] for k in ("frames", "cfo_hz", "level_dbfs", "snr_db", "mer_db",
                                          "clipped_fraction", "transmitters", "cir_peaks")})
        else:
            rec["no_signal"] = r.get("reason")
        self.latest_metrics = rec
        if "lat" in rec:
            self.track.append(rec)
        self._counts["measurements"] += 1
        self._log("metrics", rec)
