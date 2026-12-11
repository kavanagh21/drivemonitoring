"""Offline analysis of a DAB mode I capture at 2.048 MS/s.

For each frame:
  1. the phase reference symbol gives the channel impulse response (CIR),
     which is unambiguous over 1 ms but does not say which transmitter
     produced which peak;
  2. the null symbol gives, for every TII code present, that transmitter's
     own delay and level, because nothing else is on air in the null symbol.
     This delay is precise but ambiguous in steps of Tu/48 (about 20.8 us).

Delays are reported relative to the strongest transmitter, so the receiver's
own clock and the position of the FFT window cancel out.
"""
from __future__ import annotations

import numpy as np

from . import dab

ADV = 256                    # FFT window starts this many samples before the main path
OS = 16                      # oversampling of delay profiles
M = dab.NFFT * OS
LOBE = dab.NFFT / 48         # TII delay ambiguity in samples

_PRS_C = dab.prs_carriers()
_PRS_T = dab.prs_time()
_WIN = np.hanning(dab.K + 2)[1:-1]


def _derotate(x: np.ndarray, f_hz: float) -> np.ndarray:
    if f_hz == 0:
        return x
    n = np.arange(len(x), dtype=np.float64)
    return (x * np.exp(-2j * np.pi * f_hz / dab.FS * n)).astype(np.complex64)


def _frac_cfo(x: np.ndarray) -> float:
    """Frequency offset within +/-500 Hz from the cyclic prefix repetition."""
    c = np.vdot(x[:-dab.NFFT], x[dab.NFFT:])
    return float(np.angle(c) * dab.FS / (2 * np.pi * dab.NFFT))


def _find_null(x: np.ndarray) -> int:
    """Estimated start of a null symbol, modulo the frame length."""
    p = np.abs(x) ** 2
    cs = np.concatenate([[0.0], np.cumsum(p, dtype=np.float64)])
    m = (cs[dab.NFFT:] - cs[:-dab.NFFT]) / dab.NFFT
    nf = len(m) // dab.FRAME
    prof = m[:nf * dab.FRAME].reshape(nf, dab.FRAME).mean(0) if nf >= 1 else m
    return (int(np.argmin(prof)) - (dab.NNULL - dab.NFFT) // 2) % dab.FRAME


def _td_corr(seg: np.ndarray, ref: np.ndarray) -> np.ndarray:
    n = 1 << int(np.ceil(np.log2(len(seg))))
    c = np.fft.ifft(np.fft.fft(seg, n) * np.conj(np.fft.fft(ref, n)))
    return c[:len(seg) - len(ref) + 1]


def _locate_prs(x, centre, radius, ref=_PRS_T):
    """Strongest arrival of the reference symbol near `centre`."""
    a = centre - radius
    c = np.abs(_td_corr(x[a:centre + radius + dab.NFFT], ref))
    i = int(np.argmax(c))
    return a + i, float(c[i] / (np.median(c) + 1e-30))


def _profile(indices: np.ndarray, values: np.ndarray, norm: float) -> np.ndarray:
    """Oversampled delay profile from per-carrier channel values."""
    a = np.zeros(M, dtype=np.complex64)
    a[indices % M] = values
    return np.fft.ifft(a) * (M / norm)


def _amp(k: np.ndarray, h: np.ndarray, tau: np.ndarray) -> np.ndarray:
    """Mean of h_k exp(+j 2 pi k tau / N): complex amplitude of a path at delay tau."""
    return np.exp(2j * np.pi * np.outer(np.atleast_1d(tau), k) / dab.NFFT) @ h / len(k)


def _refine(k: np.ndarray, h: np.ndarray, tau0: float) -> tuple[float, complex]:
    """Sub-sample delay and complex per-carrier amplitude near tau0."""
    best = tau0
    for span, step in ((2.0, 0.25), (0.25, 0.01)):
        grid = best + np.arange(-span, span + step / 2, step)
        p = np.abs(_amp(k, h, grid)) ** 2
        i = int(np.argmax(p))
        best = grid[i]
    if 0 < i < len(grid) - 1:
        y0, y1, y2 = p[i - 1], p[i], p[i + 1]
        d = y0 - 2 * y1 + y2
        if d < 0:
            best += 0.5 * (y0 - y2) / d * step
    return float(best), complex(_amp(k, h, best)[0])


def _frame_mer(x: np.ndarray, w0: int) -> tuple[float, float]:
    """Signal and error power of one frame's data symbols.

    DAB carries data as the phase change between consecutive symbols, so the
    error is measured on that change (differential MER). Each change involves
    two noisy symbols, so in plain noise this reads about 3 dB below the
    in-band SNR, which is 1.7 dB below the wideband figure reported as SNR.
    """
    idx = w0 + dab.NSYM * np.arange(dab.NSYMBOLS)[:, None] + np.arange(dab.NFFT)[None, :]
    sym = np.fft.fft(x[idx], axis=1)[:, dab.BINS]
    d = sym[1:] * np.conj(sym[:-1])
    d = d * np.exp(-0.25j * np.angle(-np.sum(d ** 4)))       # common rotation left by frequency error
    # Each carrier has its own strength, and counts in proportion to it, much
    # as a receiver's decoder trusts strong carriers more. Test sets that give
    # every carrier equal weight will read lower where carriers are in a null.
    a = np.mean(np.abs(d), axis=0)
    ideal = (np.sign(d.real) + 1j * np.sign(d.imag)) * (a / np.sqrt(2))
    return float(np.sum(a ** 2) * len(d)), float(np.sum(np.abs(d - ideal) ** 2))


def _block_energy(xn: np.ndarray) -> np.ndarray:
    """Null-symbol energy per [block, comb], summed over quadrants and carrier pairs."""
    return (np.abs(xn) ** 2).reshape(4, 8, dab.N_COMBS, 2).sum(axis=(0, 3))


def _detect_codes(e: np.ndarray, noise: float, nframes: int, sigmas: float,
                  expected=()):
    """TII codes present, from block energies averaged over nframes null symbols."""
    mu = 8 * noise
    sd = noise * np.sqrt(8 / nframes)
    found = {}
    # clear cases: four blocks each well above the noise, the fifth not
    for c in range(dab.N_COMBS):
        col = e[:, c] - mu
        order = np.argsort(col)[::-1]
        e4, e5 = col[order[3]], col[order[4]]
        if e4 < sigmas * sd or e4 < 3 * max(e5, sd):
            continue
        blocks = set(int(b) for b in order[:4])
        p = dab.PATTERN_INDEX[tuple(1 if b in blocks else 0 for b in range(8))]
        found[c] = (p, float(col[order[:4]].sum()))
    # weak cases: an SFN normally shares one pattern, so look on the other
    # combs for the patterns already seen, and for any codes the caller
    # expects, using the four blocks together
    seen = {v[0] for v in found.values()}
    candidates = [(c, p) for p in sorted(seen) for c in range(dab.N_COMBS)]
    candidates += [(int(c), int(p)) for c, p in expected]
    for c, p in candidates:
        if c in found:
            continue
        mask = np.array(dab.TII_PATTERNS[p], dtype=bool)
        col = e[:, c] - mu
        if col[mask].sum() / (2 * sd) > sigmas and \
                col[mask].mean() > 3 * max(col[~mask].mean(), sd / 2):
            found[c] = (p, float(col[mask].sum()))
    if not found:
        return []
    top = max(v[1] for v in found.values())
    out = []
    for c, (p, energy) in sorted(found.items()):
        if energy < top * 1e-4:
            continue
        # a strong code leaks a little into the neighbouring combs
        near = [found[d][1] for d in (c - 1, c + 1) if d in found and found[d][0] == p]
        if any(energy < n * 10 ** -2.5 for n in near):
            continue
        out.append((c, p, energy))
    return out


def _extract(xn: np.ndarray, comb: int, pattern: int):
    """Channel values at one code's 32 carriers, under both TII variants."""
    lo = dab.tii_lower_index(comb, pattern)
    xl, xu = xn[lo], xn[lo + 1]
    hl = xl * np.conj(_PRS_C[lo])
    k = np.concatenate([dab.CARRIERS[lo], dab.CARRIERS[lo] + 1])
    new = np.concatenate([hl, xu * np.conj(_PRS_C[lo])])
    old = np.concatenate([hl, xu * np.conj(_PRS_C[lo + 1])])
    # the two halves of each pair agree in phase only under the right variant
    score_new = abs(np.vdot(new[16:], new[:16]))
    score_old = abs(np.vdot(old[16:], old[:16]))
    return k, new, old, score_new, score_old


def analyse(x: np.ndarray, clipped: float | None = None, max_int_cfo: int = 4,
            sigmas: float = 5.0, max_frames: int | None = None,
            expected=()) -> dict:
    """Analyse a capture. `expected` is an optional list of (comb, pattern)
    codes to look for at lower signal levels; other codes are still reported."""
    x = np.asarray(x, dtype=np.complex64)
    x = x - x.mean()
    f_frac = _frac_cfo(x)
    x = _derotate(x, f_frac)
    null0 = _find_null(x)

    radius = 800
    need_before = radius
    need_after = radius + dab.NFFT
    starts = []
    j = 0
    while True:
        g = null0 + j * dab.FRAME + dab.NNULL + dab.NGUARD
        if g + need_after > len(x):
            break
        if g - need_before - dab.NSYM - ADV >= 0:
            starts.append(g)
        j += 1
    if max_frames:
        starts = starts[:max_frames]
    if not starts:
        return {"ok": False, "reason": "capture shorter than one frame"}

    # whole-carrier frequency offset, searched once on the first frame
    best_m, best_q = 0, -1.0
    n = np.arange(dab.NFFT)
    for m in range(-max_int_cfo, max_int_cfo + 1):
        _, q = _locate_prs(x, starts[0], radius, _PRS_T * np.exp(2j * np.pi * m * n / dab.NFFT))
        if q > best_q:
            best_m, best_q = m, q
    if best_m:
        x = _derotate(x, best_m * dab.FS / dab.NFFT)

    cir_acc = np.zeros(M)
    frames_used = 0
    sig_pow = []
    mer_sig = mer_err = 0.0
    prs_h, nulls, noise_bins = {}, {}, {}
    prev = None
    for idx, g in enumerate(starts):
        if prev is None:
            ns, q = _locate_prs(x, g, radius)
        else:
            ns, q = _locate_prs(x, prev[0] + (idx - prev[1]) * dab.FRAME, 16)
        if q < 6:
            continue
        prev = (ns, idx)
        frames_used += 1

        w0 = ns - ADV
        seg = x[w0:w0 + dab.NFFT]
        sig_pow.append(float(np.mean(np.abs(seg) ** 2)))
        h = np.fft.fft(seg)[dab.BINS] * np.conj(_PRS_C)
        prs_h[idx] = h
        prof = np.abs(_profile(dab.CARRIERS, h * _WIN, _WIN.sum())) ** 2
        cir_acc += prof

        # MER as a receiver would see it: start each symbol just before the
        # earliest significant arrival, so everything inside the guard
        # interval after it is harmless and anything beyond it is not
        strong = np.nonzero(prof > prof.max() * 10 ** -1.5)[0] / OS
        early = float(np.min(np.where(strong > dab.NFFT - 300, strong - dab.NFFT, strong)))
        wm = w0 + int(round(early)) - 16
        if wm >= 0 and wm + dab.NSYMBOLS * dab.NSYM <= len(x):
            s_pow, e_pow = _frame_mer(x, wm)
            mer_sig, mer_err = mer_sig + s_pow, mer_err + e_pow

        wn = ns - dab.NGUARD - dab.NFFT - ADV
        xn = np.fft.fft(x[wn:wn + dab.NFFT])[dab.BINS]
        nulls[idx] = xn
        noise_bins[idx] = float(np.median(np.abs(xn) ** 2) / np.log(2))

    if not frames_used:
        return {"ok": False, "reason": "no phase reference symbol found"}

    cir = cir_acc / frames_used
    p_total = float(np.mean(sig_pow))

    # TII is sent in every second null symbol. Average each parity separately
    # and keep the one that shows codes; the other gives a clean noise figure.
    best = (0.0, None, [])
    for par in (0, 1):
        ids = [i for i in nulls if i % 2 == par]
        if not ids:
            continue
        e = np.mean([_block_energy(nulls[i]) for i in ids], axis=0)
        codes = _detect_codes(e, float(np.mean([noise_bins[i] for i in ids])), len(ids), sigmas,
                              expected)
        score = sum(c[2] for c in codes)
        if score > best[0]:
            best = (score, par, codes)
    _, tii_par, codes = best
    quiet = [noise_bins[i] for i in nulls if tii_par is None or i % 2 != tii_par]
    noise_td = float(np.mean(quiet if quiet else list(noise_bins.values()))) / dab.NFFT

    tii, tii_acc, tii_variant = {}, {}, {}
    for c, p, _ in codes:
        rows, s_new, s_old = [], 0.0, 0.0
        for i in sorted(nulls):
            if i % 2 != tii_par:
                continue
            k, new, old, a_new, a_old = _extract(nulls[i], c, p)
            rows.append((i, k, new, old))
            s_new += a_new
            s_old += a_old
        variant = "new" if s_new >= s_old else "old"
        tii_variant[(c, p)] = variant
        tii[(c, p)] = [(i, k, new if variant == "new" else old) for i, k, new, old in rows]
        tii_acc[(c, p)] = sum(np.abs(_profile(k, hc, len(k))) ** 2 for _, k, hc in tii[(c, p)])

    # Per transmitter: TII gives the delay modulo LOBE. Start from the lobe the
    # TII profile itself prefers, then test the neighbours against the
    # reference-symbol channel, strongest transmitter first, removing each
    # transmitter's contribution once it has been placed.
    per_tx = {}
    for key, obs in tii.items():
        m_hat = int(np.argmax(tii_acc[key]))
        fine = {idx: _refine(k, hc, m_hat / OS) for idx, k, hc in obs}
        per_tx[key] = {
            "obs": {idx: (k, hc) for idx, k, hc in obs},
            "fine": fine,
            "power": float(np.mean([abs(a) ** 2 for _, a in fine.values()])),
            "variant": tii_variant[key],
        }
    hres = {idx: h.copy() for idx, h in prs_h.items()}
    wk = _WIN / _WIN.sum()
    for key in sorted(per_tx, key=lambda kk: -per_tx[kk]["power"]):
        d = per_tx[key]
        lobe = dab.tii_ambiguity(key[1])
        lobes = np.arange(-250, 251)
        lobes = lobes[np.abs(lobes * lobe) <= 12 * LOBE]
        metric = np.zeros(len(lobes))
        energy = 0.0
        for idx, (tau, amp) in d["fine"].items():
            cand = tau + lobes * lobe
            c = _amp(dab.CARRIERS, hres[idx] * wk, cand) * dab.K
            # the transmitter's own amplitude changes phase from lobe to lobe,
            # so it has to be evaluated at each candidate delay
            k, hc = d["obs"][idx]
            metric += np.real(c * np.conj(_amp(k, hc, cand)))
            energy += abs(amp) ** 2
        i = int(np.argmax(metric))
        d["support"] = float(metric[i] / energy)
        d["resolved_by"] = "cir" if d["support"] >= 0.25 else "tii"
        shift = lobes[i] * lobe if d["resolved_by"] == "cir" else 0.0
        for idx, (k, hc) in d["obs"].items():
            tau, amp = _refine(k, hc, d["fine"][idx][0] + shift)
            d["fine"][idx] = (tau, amp)
            hres[idx] = hres[idx] - amp * np.exp(-2j * np.pi * dab.CARRIERS * tau / dab.NFFT)
        d["power"] = float(np.mean([abs(a) ** 2 for _, a in d["fine"].values()]))

    txs = []
    ref_tau = float(np.argmax(cir)) / OS
    if per_tx:
        ref_key = max(per_tx, key=lambda kk: per_tx[kk]["power"])
        ref = per_tx[ref_key]
        ref_tau = float(np.median([t for t, _ in ref["fine"].values()]))
        for key, d in sorted(per_tx.items(), key=lambda kv: -kv[1]["power"]):
            diffs = np.array([d["fine"][i][0] - ref["fine"][i][0]
                              for i in d["fine"] if i in ref["fine"]])
            med = float(np.median(diffs)) if len(diffs) else float("nan")
            mad = float(np.median(np.abs(diffs - med))) if len(diffs) else float("nan")
            p_tx = d["power"] * dab.K / dab.NFFT ** 2        # total power of this transmitter
            txs.append({
                "comb": key[0], "pattern": key[1], "variant": d["variant"],
                "delay_us": med * dab.US_PER_SAMPLE,
                "delay_scatter_us": 1.4826 * mad * dab.US_PER_SAMPLE,
                "tii_frames": len(d["fine"]),
                "level_dbfs": 10 * np.log10(p_tx),
                "rel_db": 10 * np.log10(d["power"] / ref["power"]),
                "snr_db": 10 * np.log10(max(p_tx, 1e-30) / max(noise_td, 1e-30)),
                # "cir": the 20.8 us ambiguity was settled by the impulse response;
                # "tii": the impulse response did not show this transmitter
                # (too weak, or cancelled by another arriving at the same time)
                "resolved_by": d["resolved_by"],
                "cir_support": d["support"],
            })

    floor = float(np.median(cir))
    peak = float(cir.max())
    is_peak = (cir > np.roll(cir, 1)) & (cir >= np.roll(cir, -1)) \
        & (cir > max(floor * 16, peak * 10 ** -4.5))
    cand = np.nonzero(is_peak)[0]
    cand = cand[np.argsort(cir[cand])[::-1]][:10]
    peaks = [{"delay_us": (float(i) / OS - ref_tau) * dab.US_PER_SAMPLE,
              "rel_db": 10 * np.log10(cir[i] / peak)} for i in sorted(cand)]

    return {
        "ok": True,
        "frames": frames_used,
        "cfo_hz": f_frac + best_m * dab.FS / dab.NFFT,
        "level_dbfs": 10 * np.log10(p_total),
        "snr_db": 10 * np.log10(max(p_total - noise_td, 1e-30) / max(noise_td, 1e-30)),
        "mer_db": 10 * np.log10(mer_sig / mer_err) if mer_err > 0 else None,
        "clipped_fraction": clipped,
        "transmitters": txs,
        "cir_peaks": peaks,
        "cir_floor_db": 10 * np.log10(floor / peak),
    }
