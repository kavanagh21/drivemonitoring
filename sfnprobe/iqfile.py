"""Reading and writing raw IQ in the formats the two receivers produce.

cu8  : unsigned 8-bit interleaved I/Q, as written by rtl_sdr.
cs16 : signed 16-bit little-endian interleaved I/Q, as written by airspy_rx.

Analysis always runs at 2.048 MS/s; other rates are resampled on load.
"""
from __future__ import annotations

from fractions import Fraction

import numpy as np
from scipy.signal import resample_poly

from . import dab


def _scale(x: np.ndarray, rms: float) -> np.ndarray:
    return x * (rms / np.sqrt(np.mean(np.abs(x) ** 2)))


def to_cu8(x: np.ndarray, rms: float = 0.18) -> np.ndarray:
    y = _scale(x, rms)
    iq = np.empty(2 * len(y))
    iq[0::2], iq[1::2] = y.real, y.imag
    return np.clip(np.round(iq * 127.5 + 127.5), 0, 255).astype(np.uint8)


def from_cu8(raw: np.ndarray) -> tuple[np.ndarray, float]:
    """Return complex samples (full scale = 1) and the clipped fraction."""
    clipped = float(np.mean((raw == 0) | (raw == 255)))
    v = (raw.astype(np.float32) - 127.5) / 127.5
    return (v[0::2] + 1j * v[1::2]).astype(np.complex64), clipped


def to_cs16(x: np.ndarray, rms: float = 0.18, bits: int = 12) -> np.ndarray:
    full = 2 ** (bits - 1) - 1
    y = _scale(x, rms)
    iq = np.empty(2 * len(y))
    iq[0::2], iq[1::2] = y.real, y.imag
    return np.clip(np.round(iq * full), -full - 1, full).astype("<i2")


def from_cs16(raw: np.ndarray, bits: int = 12) -> tuple[np.ndarray, float]:
    full = 2 ** (bits - 1) - 1
    clipped = float(np.mean((raw <= -full - 1) | (raw >= full)))
    v = raw.astype(np.float32) / full
    return (v[0::2] + 1j * v[1::2]).astype(np.complex64), clipped


def resample(x: np.ndarray, fs_in: float, fs_out: float) -> np.ndarray:
    if fs_in == fs_out:
        return x
    r = Fraction(int(fs_out), int(fs_in))
    return resample_poly(x, r.numerator, r.denominator)


def load(path: str, fmt: str = "cu8", fs: float = dab.FS, bits: int = 12,
         max_samples: int | None = None, skip_samples: int = 0) -> tuple[np.ndarray, float]:
    """Load a capture and return (samples at 2.048 MS/s, clipped fraction)."""
    dtype = np.uint8 if fmt == "cu8" else np.dtype("<i2")
    count = -1 if max_samples is None else 2 * max_samples
    raw = np.fromfile(path, dtype=dtype, count=count,
                      offset=2 * skip_samples * np.dtype(dtype).itemsize)
    x, clipped = from_cu8(raw) if fmt == "cu8" else from_cs16(raw, bits)
    return resample(x, fs, dab.FS).astype(np.complex64), clipped
