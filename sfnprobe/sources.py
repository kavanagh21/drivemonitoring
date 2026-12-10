"""Sample sources with one interface: synthetic, file replay, RTL-SDR, Airspy.

A source hands out raw interleaved I/Q exactly as it will be stored:
unsigned 8-bit ("cu8") or signed 16-bit little-endian ("cs16"). `read()`
returns about a tenth of a second at a time, or None when the source ends.

The RTL-SDR and Airspy sources run the receivers' own command-line tools and
read their output. They have not been run against hardware yet.
"""
from __future__ import annotations

import subprocess
import time

import numpy as np

from . import dab, iqfile
from .synth import Tx, synth


class Source:
    kind = "source"
    fs: float = dab.FS
    fmt: str = "cu8"
    bits: int = 8
    realtime: bool = True      # samples arrive at the rate they were taken

    @property
    def dtype(self):
        return np.uint8 if self.fmt == "cu8" else np.dtype("<i2")

    @property
    def chunk_samples(self) -> int:
        return int(self.fs) // 10

    def describe(self) -> dict:
        return {"kind": self.kind, "sample_rate": self.fs, "format": self.fmt, "bits": self.bits}

    def start(self) -> None:
        pass

    def read(self) -> np.ndarray | None:
        raise NotImplementedError

    def stop(self) -> None:
        pass


class _Paced(Source):
    """Shared pacing for sources that are not a live receiver."""

    def _pace_start(self):
        self._t0 = time.monotonic()
        self._sent = 0

    def _pace(self, n: int):
        self._sent += n
        if self.realtime:
            wait = self._t0 + self._sent / self.fs - time.monotonic()
            if wait > 0:
                time.sleep(wait)


class SynthSource(_Paced):
    """Endless synthetic network. Ten frames are generated once and repeated."""
    kind = "synthetic"

    def __init__(self, txs: list[Tx], fs: float = dab.FS, fmt: str = "cu8",
                 snr_db: float = 25.0, cfo_hz: float = 0.0, realtime: bool = True,
                 seconds: float | None = None, seed: int = 1):
        self.fs, self.fmt, self.realtime = fs, fmt, realtime
        self.bits = 8 if fmt == "cu8" else 12
        self.txs = txs
        self._limit = None if seconds is None else int(seconds * fs)
        x = synth(txs, nframes=10, snr_db=snr_db, rx_cfo_hz=cfo_hz, start=0, seed=seed)
        x = iqfile.resample(x, dab.FS, fs)
        self._loop = iqfile.to_cu8(x) if fmt == "cu8" else iqfile.to_cs16(x, bits=12)
        self._pos = 0
        self._count = 0

    def describe(self) -> dict:
        d = super().describe()
        d["transmitters"] = [{"comb": t.comb, "pattern": t.pattern, "delay_us": t.delay_us,
                              "gain_db": t.gain_db} for t in self.txs]
        return d

    def start(self) -> None:
        self._pace_start()

    def read(self) -> np.ndarray | None:
        n = self.chunk_samples
        if self._limit is not None:
            n = min(n, self._limit - self._count)
            if n <= 0:
                return None
        idx = (self._pos + np.arange(2 * n)) % len(self._loop)
        self._pos = (self._pos + 2 * n) % len(self._loop)
        self._count += n
        self._pace(n)
        return self._loop[idx]


class FileSource(_Paced):
    """Replay a raw capture file."""
    kind = "file"

    def __init__(self, path: str, fs: float = dab.FS, fmt: str = "cu8", bits: int | None = None,
                 realtime: bool = False, loop: bool = False):
        self.path, self.fs, self.fmt, self.realtime, self.loop = path, fs, fmt, realtime, loop
        self.bits = bits or (8 if fmt == "cu8" else 12)
        self._f = None

    def describe(self) -> dict:
        return {**super().describe(), "path": self.path}

    def start(self) -> None:
        self._f = open(self.path, "rb")
        self._pace_start()

    def read(self) -> np.ndarray | None:
        want = 2 * self.chunk_samples
        raw = np.fromfile(self._f, dtype=self.dtype, count=want)
        if len(raw) < want and self.loop:
            self._f.seek(0)
            raw = np.concatenate([raw, np.fromfile(self._f, dtype=self.dtype, count=want - len(raw))])
        raw = raw[:len(raw) // 2 * 2]
        if len(raw) == 0:
            return None
        self._pace(len(raw) // 2)
        return raw

    def stop(self) -> None:
        if self._f:
            self._f.close()


class _ProcessSource(Source):
    """A receiver tool that writes raw samples to its standard output."""
    command: list[str] = []

    def start(self) -> None:
        self._proc = subprocess.Popen(self.command, stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, bufsize=0)

    def read(self) -> np.ndarray | None:
        want = 2 * self.chunk_samples * np.dtype(self.dtype).itemsize
        buf = bytearray()
        while len(buf) < want:
            part = self._proc.stdout.read(want - len(buf))
            if not part:
                return None
            buf += part
        return np.frombuffer(bytes(buf), dtype=self.dtype)

    def stop(self) -> None:
        proc = getattr(self, "_proc", None)
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()


class RtlSdrSource(_ProcessSource):
    """RTL-SDR through `rtl_sdr`. Untested on hardware."""
    kind = "rtlsdr"

    def __init__(self, frequency_hz: int, gain_db: float = 20.0, device: int = 0, ppm: int = 0):
        self.fs, self.fmt, self.bits = dab.FS, "cu8", 8
        self.frequency_hz, self.gain_db, self.device, self.ppm = frequency_hz, gain_db, device, ppm
        self.command = ["rtl_sdr", "-d", str(device), "-f", str(int(frequency_hz)),
                        "-s", str(dab.FS), "-g", str(gain_db)]
        if ppm:
            self.command += ["-p", str(ppm)]
        self.command += ["-"]

    def describe(self) -> dict:
        return {**super().describe(), "frequency_hz": self.frequency_hz,
                "gain_db": self.gain_db, "ppm": self.ppm}


class AirspySource(_ProcessSource):
    """Airspy Mini or R2 through `airspy_rx`, 16-bit IQ. Untested on hardware."""
    kind = "airspy"

    def __init__(self, frequency_hz: int, fs: int = 3_000_000, linearity_gain: int = 10):
        self.fs, self.fmt, self.bits = fs, "cs16", 12
        self.frequency_hz, self.linearity_gain = frequency_hz, linearity_gain
        self.command = ["airspy_rx", "-f", f"{frequency_hz / 1e6:.6f}", "-a", str(int(fs)),
                        "-t", "2", "-g", str(linearity_gain), "-r", "/dev/stdout"]

    def describe(self) -> dict:
        return {**super().describe(), "frequency_hz": self.frequency_hz,
                "linearity_gain": self.linearity_gain}
