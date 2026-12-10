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
    gain: float | None = None  # current gain, where the source has one
    GAIN: dict | None = None   # its range: min, max, step, unit

    @property
    def dtype(self):
        return np.uint8 if self.fmt == "cu8" else np.dtype("<i2")

    @property
    def chunk_samples(self) -> int:
        return int(self.fs) // 10

    def describe(self) -> dict:
        return {"kind": self.kind, "sample_rate": self.fs, "format": self.fmt, "bits": self.bits,
                "gain": self.gain}

    def set_gain(self, gain: float) -> None:
        raise RuntimeError("this source has no gain control")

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
    GAIN = {"min": 0, "max": 50, "step": 1, "unit": "dB"}

    def __init__(self, txs: list[Tx], fs: float = dab.FS, fmt: str = "cu8",
                 snr_db: float = 25.0, cfo_hz: float = 0.0, realtime: bool = True,
                 seconds: float | None = None, seed: int = 1, gain: float = 20.0):
        self.fs, self.fmt, self.realtime = fs, fmt, realtime
        self.bits = 8 if fmt == "cu8" else 12
        self.txs = txs
        self._limit = None if seconds is None else int(seconds * fs)
        x = synth(txs, nframes=10, snr_db=snr_db, rx_cfo_hz=cfo_hz, start=0, seed=seed)
        self._x = iqfile.resample(x, dab.FS, fs).astype("complex64")
        self.set_gain(gain)
        self._pos = 0
        self._count = 0

    def set_gain(self, gain: float) -> None:
        """20 dB gives a comfortable level; much more drives the samples into clipping."""
        self.gain = float(gain)
        rms = 0.18 * 10 ** ((self.gain - 20.0) / 20)
        self._loop = iqfile.to_cu8(self._x, rms) if self.fmt == "cu8" \
            else iqfile.to_cs16(self._x, rms, bits=12)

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
    """A receiver tool that writes raw samples to its standard output.

    These tools take their gain on the command line, so changing gain means
    stopping the tool and starting it again. That leaves a short gap in the
    samples, which the recorder logs.
    """
    _restarting = False

    def command(self) -> list[str]:
        raise NotImplementedError

    def _launch(self):
        return subprocess.Popen(self.command(), stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, bufsize=0)

    def start(self) -> None:
        self._proc = self._launch()

    def read(self) -> np.ndarray | None:
        want = 2 * self.chunk_samples * np.dtype(self.dtype).itemsize
        buf = bytearray()
        while len(buf) < want:
            proc = self._proc
            part = proc.stdout.read(want - len(buf))
            if not part:
                if self._restarting or proc is not self._proc:
                    while self._restarting:
                        time.sleep(0.01)
                    buf.clear()              # start again on a whole sample
                    continue
                return None
            buf += part
        return np.frombuffer(bytes(buf), dtype=self.dtype)

    def _end(self, proc) -> None:
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()

    def set_gain(self, gain: float) -> None:
        self.gain = float(gain)
        if getattr(self, "_proc", None) is None:
            return
        self._restarting = True
        try:
            self._end(self._proc)            # the receiver can only be opened once
            self._proc = self._launch()
        finally:
            self._restarting = False

    def stop(self) -> None:
        self._end(getattr(self, "_proc", None))


class RtlSdrSource(_ProcessSource):
    """RTL-SDR through `rtl_sdr`. Untested on hardware."""
    kind = "rtlsdr"
    GAIN = {"min": 0, "max": 49.6, "step": 0.1, "unit": "dB"}

    def __init__(self, frequency_hz: int, gain_db: float = 20.0, device: int = 0, ppm: int = 0):
        self.fs, self.fmt, self.bits = dab.FS, "cu8", 8
        self.frequency_hz, self.gain, self.device, self.ppm = frequency_hz, float(gain_db), device, ppm

    def command(self) -> list[str]:
        cmd = ["rtl_sdr", "-d", str(self.device), "-f", str(int(self.frequency_hz)),
               "-s", str(dab.FS), "-g", str(self.gain)]
        if self.ppm:
            cmd += ["-p", str(self.ppm)]
        return cmd + ["-"]

    def describe(self) -> dict:
        return {**super().describe(), "frequency_hz": self.frequency_hz, "ppm": self.ppm}


class AirspySource(_ProcessSource):
    """Airspy Mini or R2 through `airspy_rx`, 16-bit IQ. Untested on hardware."""
    kind = "airspy"
    GAIN = {"min": 0, "max": 21, "step": 1, "unit": "linearity step"}

    def __init__(self, frequency_hz: int, fs: int = 3_000_000, linearity_gain: int = 10):
        self.fs, self.fmt, self.bits = fs, "cs16", 12
        self.frequency_hz, self.gain = frequency_hz, float(linearity_gain)

    def command(self) -> list[str]:
        return ["airspy_rx", "-f", f"{self.frequency_hz / 1e6:.6f}", "-a", str(int(self.fs)),
                "-t", "2", "-g", str(int(self.gain)), "-r", "/dev/stdout"]

    def describe(self) -> dict:
        return {**super().describe(), "frequency_hz": self.frequency_hz}
