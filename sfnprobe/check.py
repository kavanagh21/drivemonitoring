"""Self-check for a newly set-up probe: is everything there and fast enough?

    python -m sfnprobe check --source rtlsdr --channel 12B --gps gpsd --out /path/to/sessions

Each check reports ok, warn or FAIL with a line of detail. Nothing is changed
on the system apart from a temporary file written to test the disk.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time

import numpy as np

from . import dab, iqfile
from .analyse import analyse
from .gps import GpsdClient
from .synth import Tx, synth

OK, WARN, FAIL = "ok", "warn", "FAIL"


def check_python() -> tuple[str, str]:
    import platform
    import scipy
    return OK, f"Python {platform.python_version()}, numpy {np.__version__}, scipy {scipy.__version__}"


def check_cpu(period_s: float = 1.0) -> tuple[str, str]:
    """Can a live measurement finish inside the measurement period?"""
    x = synth([Tx(1, 11), Tx(2, 11, 20.0, -5), Tx(3, 11, 40.0, -8), Tx(4, 11, 60.0, -10)], nframes=6, seed=1)
    x, clipped = iqfile.from_cu8(iqfile.to_cu8(x))
    analyse(x, clipped)                                   # first run includes one-off set-up
    t0 = time.perf_counter()
    analyse(x, clipped)
    took = time.perf_counter() - t0
    detail = f"one live measurement takes {took:.2f} s (it is made once every {period_s:.0f} s)"
    if took < 0.6 * period_s:
        return OK, detail
    if took < period_s:
        return WARN, detail + "; close to the limit, some will be skipped"
    return FAIL, detail + "; too slow, measurements will be skipped"


def check_disk(out_root: str, need_bytes_per_s: float, megabytes: int = 64) -> tuple[str, str]:
    """Free space, and whether the disk can keep up with the receiver."""
    try:
        os.makedirs(out_root, exist_ok=True)
        free = shutil.disk_usage(out_root).free
        path = os.path.join(out_root, ".speed-test")
        block = os.urandom(1 << 20)
        t0 = time.perf_counter()
        with open(path, "wb") as f:
            for _ in range(megabytes):
                f.write(block)
            f.flush()
            os.fsync(f.fileno())
        rate = megabytes * (1 << 20) / (time.perf_counter() - t0)
        os.remove(path)
    except OSError as exc:
        return FAIL, f"cannot write to {out_root}: {exc}"
    hours = free / need_bytes_per_s / 3600
    detail = (f"{free / 1e9:.0f} GB free, about {hours:.1f} h of recording; "
              f"writes at {rate / 1e6:.0f} MB/s, the receiver needs {need_bytes_per_s / 1e6:.1f} MB/s")
    if rate < 2 * need_bytes_per_s:
        return FAIL, detail + "; too slow to be safe"
    if hours < 1:
        return WARN, detail + "; less than an hour of space"
    return OK, detail


def check_tool(name: str) -> tuple[str, str]:
    path = shutil.which(name)
    return (OK, path) if path else (FAIL, f"{name} is not installed or not on the path")


def check_receiver(kind: str, frequency_hz: int, gain: float = 20.0) -> tuple[str, str]:
    """Take one second from the receiver and look at it."""
    if kind == "rtlsdr":
        cmd = ["rtl_sdr", "-f", str(frequency_hz), "-s", str(dab.FS), "-g", str(gain), "-n", str(dab.FS), "-"]
        fs, fmt = dab.FS, "cu8"
    else:
        cmd = ["airspy_rx", "-f", f"{frequency_hz / 1e6:.6f}", "-a", "3000000", "-t", "2",
               "-g", str(int(gain)), "-n", "3000000", "-r", "/dev/stdout"]
        fs, fmt = 3_000_000, "cs16"
    try:
        done = subprocess.run(cmd, capture_output=True, timeout=20)
    except FileNotFoundError:
        return FAIL, f"{cmd[0]} is not installed"
    except subprocess.TimeoutExpired:
        return FAIL, f"{cmd[0]} did not finish in 20 s; is the receiver plugged in?"
    raw = np.frombuffer(done.stdout, dtype=np.uint8 if fmt == "cu8" else np.dtype("<i2"))
    raw = raw[:len(raw) // 2 * 2]
    if len(raw) < fs:                                     # less than half a second
        tail = done.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["no message"]
        return FAIL, f"{cmd[0]} returned {len(raw) // 2} samples: {tail[0]}"
    x, clipped = iqfile.from_cu8(raw) if fmt == "cu8" else iqfile.from_cs16(raw)
    r = analyse(iqfile.resample(x, fs, dab.FS), clipped)
    if not r.get("ok"):
        return WARN, f"samples received, but no DAB signal found at {frequency_hz / 1e6:.3f} MHz ({r.get('reason')})"
    codes = ", ".join(f"{t['pattern']}/{t['comb']}" for t in r["transmitters"]) or "none"
    detail = (f"level {r['level_dbfs']:.1f} dBFS, SNR {r['snr_db']:.0f} dB, clipped {100 * clipped:.2f}%, "
              f"frequency offset {r['cfo_hz']:+.0f} Hz, TII codes (main/sub): {codes}")
    if clipped > 0.001:
        return WARN, detail + "; clipping, reduce gain"
    if not r["transmitters"]:
        return WARN, detail + "; signal found but no TII codes"
    return OK, detail


def check_gps(wait_s: float = 8.0) -> tuple[str, str]:
    stop = threading.Event()
    found = []

    def listen():
        for fix in GpsdClient().fixes(stop):
            found.append(fix)
            stop.set()

    t = threading.Thread(target=listen, daemon=True)
    t.start()
    t.join(wait_s)
    stop.set()
    if not found:
        return FAIL, f"no fix from gpsd in {wait_s:.0f} s (is gpsd running, and does the receiver see the sky?)"
    f = found[0]
    return OK, f"fix at {f['lat']:.5f}, {f['lon']:.5f}" + (f", GPS time {f['utc']}" if "utc" in f else "")


def check_clock() -> tuple[str, str]:
    """Without a network the Pi has no clock of its own; it needs GPS time."""
    try:
        out = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                             capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return WARN, "could not ask the system whether its clock is synchronised"
    if out == "yes":
        return OK, "system clock is synchronised"
    return WARN, ("system clock is not synchronised; session names may carry the wrong date. "
                  "True time is still stored with every GPS fix")


def run(source: str, gps: str, out_root: str, frequency_hz: int | None, gain: float = 20.0) -> list[tuple]:
    need = {"rtlsdr": 2 * dab.FS, "airspy": 4 * 3_000_000}.get(source, 2 * dab.FS)
    results = [("Python", *check_python()), ("Speed", *check_cpu()), ("Disk", *check_disk(out_root, need))]
    if source in ("rtlsdr", "airspy"):
        tool = "rtl_sdr" if source == "rtlsdr" else "airspy_rx"
        status, detail = check_tool(tool)
        results.append((tool, status, detail))
        if status == OK:
            if frequency_hz:
                results.append(("Receiver", *check_receiver(source, frequency_hz, gain)))
            else:
                results.append(("Receiver", WARN, "give --channel or --network to test reception"))
    if gps == "gpsd":
        results.append(("GPS", *check_gps()))
        results.append(("Clock", *check_clock()))
    return results
