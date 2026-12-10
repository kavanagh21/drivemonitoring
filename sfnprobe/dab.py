"""DAB transmission mode I constants and reference signals.

Values follow ETSI EN 300 401: clause 14.2 (frame structure), 14.3.2 (phase
reference symbol) and 14.8 (transmitter identification information, TII).
"""
from __future__ import annotations

import numpy as np

FS = 2_048_000            # native DAB sample rate, samples per second
NFFT = 2048               # useful symbol length Tu, samples (1 ms)
NGUARD = 504              # guard interval, samples (about 246 us)
NSYM = NFFT + NGUARD      # 2552
NNULL = 2656              # null symbol length, samples
NSYMBOLS = 76             # phase reference symbol + 75 data symbols
FRAME = NNULL + NSYMBOLS * NSYM   # 196608 samples = 96 ms
K = 1536                  # active carriers
US_PER_SAMPLE = 1e6 / FS

# Carrier numbers k in the order used throughout: -768..-1 then 1..768.
CARRIERS = np.concatenate([np.arange(-768, 0), np.arange(1, 769)])
BINS = CARRIERS % NFFT

# Table 43: h values.
_H = np.array([
    [0, 2, 0, 0, 0, 0, 1, 1, 2, 0, 0, 0, 2, 2, 1, 1,
     0, 2, 0, 0, 0, 0, 1, 1, 2, 0, 0, 0, 2, 2, 1, 1],
    [0, 3, 2, 3, 0, 1, 3, 0, 2, 1, 2, 3, 2, 3, 3, 0,
     0, 3, 2, 3, 0, 1, 3, 0, 2, 1, 2, 3, 2, 3, 3, 0],
    [0, 0, 0, 2, 0, 2, 1, 3, 2, 2, 0, 2, 2, 0, 1, 3,
     0, 0, 0, 2, 0, 2, 1, 3, 2, 2, 0, 2, 2, 0, 1, 3],
    [0, 1, 2, 1, 0, 3, 3, 2, 2, 3, 2, 1, 2, 1, 3, 2,
     0, 1, 2, 1, 0, 3, 3, 2, 2, 3, 2, 1, 2, 1, 3, 2],
])

# Table 44 (mode I): (i, n) for each block of 32 carriers.
# Negative half starts at k' = -768, positive half at k' = 1.
_IN_NEG = [(0, 1), (1, 2), (2, 0), (3, 1), (0, 3), (1, 2), (2, 2), (3, 3),
           (0, 2), (1, 1), (2, 2), (3, 3), (0, 1), (1, 2), (2, 3), (3, 3),
           (0, 2), (1, 2), (2, 2), (3, 1), (0, 1), (1, 3), (2, 1), (3, 2)]
_IN_POS = [(0, 3), (3, 1), (2, 1), (1, 1), (0, 2), (3, 2), (2, 1), (1, 0),
           (0, 2), (3, 2), (2, 3), (1, 3), (0, 0), (3, 2), (2, 1), (1, 3),
           (0, 3), (3, 3), (2, 3), (1, 0), (0, 3), (3, 0), (2, 1), (1, 1)]

_QPSK = np.array([1, 1j, -1, -1j])


def prs_quadrant_index() -> np.ndarray:
    """Phase of each carrier of the reference symbol in units of pi/2."""
    q = np.empty(K, dtype=int)
    for j, (i, n) in enumerate(_IN_NEG):
        q[32 * j:32 * j + 32] = _H[i] + n
    for j, (i, n) in enumerate(_IN_POS):
        q[768 + 32 * j:768 + 32 * j + 32] = _H[i] + n
    return q % 4


def prs_carriers() -> np.ndarray:
    """Phase reference symbol, one complex value per carrier (CARRIERS order)."""
    return _QPSK[prs_quadrant_index()]


def to_bins(values: np.ndarray) -> np.ndarray:
    """Place per-carrier values into a 2048-point FFT input."""
    x = np.zeros(NFFT, dtype=complex)
    x[BINS] = values
    return x


def to_time(bins: np.ndarray) -> np.ndarray:
    """Inverse FFT scaled so a symbol with all carriers on has unit power."""
    return np.fft.ifft(bins) * NFFT / np.sqrt(K)


def prs_time() -> np.ndarray:
    """Useful part of the phase reference symbol in the time domain."""
    return to_time(to_bins(prs_carriers()))


def _patterns() -> list[tuple[int, ...]]:
    # Table: the 70 eight-bit words with four bits set, ascending, a_0 first.
    out = []
    for v in range(256):
        if bin(v).count("1") == 4:
            out.append(tuple((v >> (7 - b)) & 1 for b in range(8)))
    return out


TII_PATTERNS = _patterns()
PATTERN_INDEX = {p: i for i, p in enumerate(TII_PATTERNS)}
N_COMBS = 24


def carrier_index(k: int) -> int:
    """Position of carrier k in CARRIERS order."""
    return k + 768 if k < 0 else k + 767


def tii_lower_index(comb: int, pattern: int) -> np.ndarray:
    """Indices (CARRIERS order) of the lower carrier of each of the 16 pairs."""
    blocks = [b for b in range(8) if TII_PATTERNS[pattern][b]]
    return np.array([q * 384 + 48 * b + 2 * comb
                     for q in range(4) for b in blocks])


def tii_carriers(comb: int, pattern: int, variant: str = "new") -> np.ndarray:
    """TII symbol, one complex value per carrier.

    variant "new" follows the standard: both carriers of a pair take the phase
    of the lower one. "old" is the non-conforming form some modulators offer,
    where each carrier keeps its own reference phase.
    """
    prs = prs_carriers()
    z = np.zeros(K, dtype=complex)
    lo = tii_lower_index(comb, pattern)
    z[lo] = prs[lo]
    z[lo + 1] = prs[lo] if variant == "new" else prs[lo + 1]
    return z


def tii_ambiguity(pattern: int) -> float:
    """Spacing in samples of the delay ambiguity of a TII code.

    The carriers of one code sit 48 apart, so its delay repeats every Tu/48
    (about 20.8 us). Patterns whose active blocks are all odd or all even
    (0101 0101 and 1010 1010) have carriers 96 apart and repeat twice as often.
    """
    from math import gcd
    blocks = [b for b in range(8) if TII_PATTERNS[pattern][b]]
    g = 0
    for b in blocks[1:]:
        g = gcd(g, b - blocks[0])
    return NFFT / (48 * g)
