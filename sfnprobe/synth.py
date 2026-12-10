"""Synthetic single-frequency-network signals with known ground truth.

Every transmitter sends the same frames and differs only in its TII code,
delay, level and (optionally) carrier frequency. The output is complex
baseband at 2.048 MS/s.
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from . import dab


@dataclass
class Tx:
    comb: int
    pattern: int
    delay_us: float = 0.0
    gain_db: float = 0.0
    cfo_hz: float = 0.0
    variant: str = "new"
    # extra paths for this transmitter: (additional delay in us, level in dB)
    echoes: list[tuple[float, float]] = field(default_factory=list)


def _symbol(values: np.ndarray, guard: int) -> np.ndarray:
    t = dab.to_time(dab.to_bins(values))
    return np.concatenate([t[-guard:], t])


def _frame_body(rng: np.random.Generator) -> np.ndarray:
    z = dab.prs_carriers()
    parts = [_symbol(z, dab.NGUARD)]
    for _ in range(dab.NSYMBOLS - 1):
        y = np.exp(1j * (np.pi / 4 + np.pi / 2 * rng.integers(0, 4, dab.K)))
        z = z * y                      # differential QPSK between symbols
        parts.append(_symbol(z, dab.NGUARD))
    return np.concatenate(parts)


def synth(txs: list[Tx], nframes: int = 10, snr_db: float = 30.0,
          rx_cfo_hz: float = 0.0, start: int = 50_000, seed: int = 1) -> np.ndarray:
    """Return nframes worth of samples starting part-way through a frame."""
    rng = np.random.default_rng(seed)
    total = nframes + 2
    bodies = [_frame_body(rng) for _ in range(total)]
    n = total * dab.FRAME
    freq = np.fft.fftfreq(n, 1 / dab.FS)
    t = np.arange(n) / dab.FS
    acc = np.zeros(n, dtype=complex)
    silent = np.zeros(dab.NNULL, dtype=complex)
    for tx in txs:
        null = _symbol(dab.tii_carriers(tx.comb, tx.pattern, tx.variant),
                       dab.NNULL - dab.NFFT)
        s = np.concatenate([np.concatenate([null if j % 2 == 0 else silent, bodies[j]])
                            for j in range(total)])
        spec = np.fft.fft(s)
        paths = [(0.0, 0.0)] + list(tx.echoes)
        out = np.zeros(n, dtype=complex)
        for extra_us, rel_db in paths:
            g = 10 ** ((tx.gain_db + rel_db) / 20) * np.exp(1j * rng.uniform(0, 2 * np.pi))
            d = (tx.delay_us + extra_us) * 1e-6
            out += g * np.fft.ifft(spec * np.exp(-2j * np.pi * freq * d))
        if tx.cfo_hz:
            out *= np.exp(2j * np.pi * tx.cfo_hz * t)
        acc += out
    p = np.mean(np.abs(acc) ** 2)
    sigma = np.sqrt(p / 10 ** (snr_db / 10) / 2)
    acc += sigma * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
    if rx_cfo_hz:
        acc *= np.exp(2j * np.pi * rx_cfo_hz * t)
    return acc[start:start + nframes * dab.FRAME]
