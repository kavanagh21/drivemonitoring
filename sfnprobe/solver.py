"""Timing offset of each transmitter, solved from a whole drive.

At a position, a transmitter's signal arrives at

    emission offset + distance / c  (+ the receiver's unknown clock)

The analysis gives arrival times relative to one transmitter at that position,
so the receiver's clock drops out. Subtracting the difference in distance,
known from the GPS fix and the site positions, leaves the difference between
two transmitters' emission offsets. Every position gives a few such
differences; all of them are solved together for one offset per transmitter.

Reflections arrive late and the 20.8 us TII ambiguity is occasionally settled
wrongly, so the fit is robust: measurements that disagree with the consensus
are weighted down to nothing rather than averaged in.

Offsets are relative to a reference transmitter. Positive means later.
"""
from __future__ import annotations

import math

import numpy as np

from . import dab
from .analyse import analyse

C_M_PER_US = 299.792458          # metres travelled per microsecond
RECEIVER_HEIGHT_M = 1.5


def ecef(lat: float, lon: float, height_m: float = 0.0) -> np.ndarray:
    """WGS84 position as Earth-centred coordinates in metres."""
    a, e2 = 6378137.0, 6.69437999014e-3
    la, lo = math.radians(lat), math.radians(lon)
    n = a / math.sqrt(1 - e2 * math.sin(la) ** 2)
    return np.array([(n + height_m) * math.cos(la) * math.cos(lo),
                     (n + height_m) * math.cos(la) * math.sin(lo),
                     (n * (1 - e2) + height_m) * math.sin(la)])


def path_us(site, lat: float, lon: float) -> float:
    """Travel time from a site to a receiver position, in microseconds.

    Heights are above local ground and terrain is ignored. Beyond a few
    hundred metres from a mast that changes the answer by nanoseconds.
    """
    d = np.linalg.norm(ecef(site.lat, site.lon, site.height_m or 0.0)
                       - ecef(lat, lon, RECEIVER_HEIGHT_M))
    return float(d / C_M_PER_US)


# ---- measurements -----------------------------------------------------------

def from_metrics(session) -> list[dict]:
    """Measurements made live during the recording."""
    out = []
    for m in session.metrics:
        if not m.get("transmitters"):
            continue
        pos = session.position_at(m["sample"] + m["count"] / 2) if session.gps else None
        if pos is None:
            continue
        out.append({"sample": m["sample"], "lat": pos[0], "lon": pos[1], "tx": m["transmitters"]})
    return out


def from_iq(session, period_s: float = 1.0, window_s: float = 1.0, expected=()) -> list[dict]:
    """Measurements made again from the stored samples.

    Slower than using the live results, but the window can be longer, the
    spacing closer, and a corrected list of expected codes can be applied.
    """
    out = []
    win, step = int(window_s * session.fs), int(period_s * session.fs)
    for first, count in session.stretches():
        start = first
        while start + win <= first + count:
            pos = session.position_at(start + win / 2) if session.gps else None
            if pos is not None:
                x, clipped = session.read(start, win)
                r = analyse(x, clipped, expected=expected)
                if r.get("ok") and r["transmitters"]:
                    out.append({"sample": start, "lat": pos[0], "lon": pos[1], "tx": r["transmitters"]})
            start += step
    return out


# ---- solving ----------------------------------------------------------------

def _mad_scale(e: np.ndarray, floor: float = 0.02) -> float:
    return max(floor, 1.4826 * float(np.median(np.abs(e - np.median(e)))))


def solve(measurements: list[dict], network, reference: str | None = None,
          use_unsettled: bool = False) -> dict:
    """Solve per-transmitter offsets. `network` supplies positions and names."""
    sites = {(s.comb, s.pattern): s for s in network.transmitters if s.lat is not None}
    if len(sites) < 2:
        return {"ok": False, "reason": "the network needs positions for at least two transmitters"}

    rows = []                    # (i, r, y, weight, point index)
    unsettled = unknown = 0
    seen_unknown = set()
    for n, m in enumerate(measurements):
        usable = []
        for t in m["tx"]:
            key = (t["comb"], t["pattern"])
            if key not in sites:
                unknown += 1
                seen_unknown.add(key)
                continue
            if t.get("resolved_by") == "tii" and not use_unsettled:
                unsettled += 1
                continue
            usable.append((key, t))
        if len(usable) < 2:
            continue
        usable.sort(key=lambda kt: -kt[1].get("rel_db", 0.0))
        rkey, rt = usable[0]                               # strongest known transmitter here
        r_path = path_us(sites[rkey], m["lat"], m["lon"])
        for key, t in usable[1:]:
            geometry = path_us(sites[key], m["lat"], m["lon"]) - r_path
            y = (t["delay_us"] - rt["delay_us"]) - geometry
            sd = math.hypot(t.get("delay_scatter_us") or 0.0, 0.05)
            rows.append((key, rkey, y, 1.0 / sd ** 2, n))
    if not rows:
        return {"ok": False, "reason": "no position had two usable transmitters from this network"}

    keys = sorted({k for row in rows for k in row[:2]})
    counts = {k: sum(1 for row in rows if k in row[:2]) for k in keys}
    if reference:
        match = [k for k in keys if sites[k].name == reference]
        if not match:
            return {"ok": False, "reason": f"{reference!r} was not measured in this session"}
        ref = match[0]
    else:
        # the first site listed in the network that was measured, so the
        # zero is the user's choice and stays put from one drive to the next
        order = [(s.comb, s.pattern) for s in network.transmitters]
        ref = next((k for k in order if k in counts), None) or max(keys, key=lambda k: counts[k])

    # which transmitters are tied to the reference through shared positions
    linked, grew = {ref}, True
    while grew:
        grew = False
        for i, r, *_ in rows:
            if (i in linked) != (r in linked):
                linked |= {i, r}
                grew = True
    rows = [row for row in rows if row[0] in linked]
    cols = [k for k in keys if k in linked and k != ref]
    col = {k: j for j, k in enumerate(cols)}

    a = np.zeros((len(rows), len(cols)))
    y = np.array([row[2] for row in rows])
    w0 = np.array([row[3] for row in rows])
    for n, (i, r, *_) in enumerate(rows):
        if i != ref:
            a[n, col[i]] += 1
        if r != ref:
            a[n, col[r]] -= 1

    def fit(w):
        sw = np.sqrt(w)
        return np.linalg.lstsq(a * sw[:, None], y * sw, rcond=None)[0]

    # start from the median of each pair, which outliers cannot drag
    pairs = {}
    for n, (i, r, *_) in enumerate(rows):
        pairs.setdefault((i, r), []).append(n)
    w = np.zeros(len(rows))
    y_start = y.copy()
    for idx in pairs.values():
        y_start[idx] = np.median(y[idx])
        w[idx] = 1.0
    sw = np.sqrt(w)
    o = np.linalg.lstsq(a * sw[:, None], y_start * sw, rcond=None)[0] if cols else np.zeros(0)

    for _ in range(30):                                    # Tukey biweight
        e = y - a @ o
        scale = _mad_scale(e)
        u = e / (4.685 * scale)
        w = w0 * np.where(np.abs(u) < 1, (1 - u ** 2) ** 2, 0.0)
        new = fit(w) if cols else o
        if cols and np.max(np.abs(new - o)) < 1e-5:
            o = new
            break
        o = new
    e = y - a @ o
    scale = _mad_scale(e)
    kept = np.abs(e) < 4.685 * scale
    dof = max(1, int(np.sum(w > 0)) - len(cols))
    s2 = float(np.sum(w * e ** 2) / dof)
    try:
        # statistical error only: it does not include site position errors
        # or reflections that bias every measurement the same way
        cov = s2 * np.linalg.inv(a.T @ (a * w[:, None])) if cols else np.zeros((0, 0))
    except np.linalg.LinAlgError:
        cov = np.full((len(cols), len(cols)), np.nan)

    ref_site = sites[ref]
    out = []
    for k in [ref] + cols:
        s = sites[k]
        mine = np.array([n for n, (i, r, *_) in enumerate(rows) if k in (i, r)], dtype=int)
        lobe_us = dab.tii_ambiguity(k[1]) * dab.US_PER_SAMPLE
        em = e[mine]
        steps = np.round(em / lobe_us)
        slips = int(np.sum((steps != 0) & (np.abs(em - steps * lobe_us) < 1.0)))
        offset = 0.0 if k == ref else float(o[col[k]])
        configured = (s.offset_us or 0.0) - (ref_site.offset_us or 0.0)
        out.append({
            "name": s.name, "comb": k[0], "pattern": k[1], "reference": k == ref,
            "offset_us": offset,
            "std_error_us": 0.0 if k == ref else float(np.sqrt(max(0.0, cov[col[k], col[k]]))),
            "configured_us": configured,
            "error_us": offset - configured,
            "measurements": int(len(mine)),
            "rejected": int(np.sum(~kept[mine])),
            "ambiguity_slips": slips,
            "spread_us": _mad_scale(em[kept[mine]], 0.0) if kept[mine].any() else float("nan"),
        })
    not_tied = [sites[k].name for k in keys if k not in linked]
    never = [s.name for k, s in sites.items() if k not in keys]
    return {"ok": True, "reference": ref_site.name, "transmitters": out,
            "positions": len({row[4] for row in rows}), "measurements": len(rows),
            "few_positions": len({row[4] for row in rows}) < 20,
            "residual_scale_us": scale, "rejected": int(np.sum(~kept)),
            "unsettled_skipped": unsettled, "unknown_codes": sorted(seen_unknown),
            "not_tied_to_reference": not_tied, "never_measured": never}


def report(result: dict) -> str:
    if not result.get("ok"):
        return "no result: " + result.get("reason", "")
    lines = [f"reference: {result['reference']}   positions: {result['positions']}   "
             f"measurements: {result['measurements']} ({result['rejected']} rejected)   "
             f"typical residual: {result['residual_scale_us']:.3f} us", "",
             "  site                   offset us   stat.   configured   error us   used  rejected  spread"]
    for t in result["transmitters"]:
        lines.append(f"  {t['name']:20s} {t['offset_us']:+10.3f} {t['std_error_us']:7.3f} {t['configured_us']:+11.3f} "
                     f"{t['error_us']:+10.3f} {t['measurements']:6d} {t['rejected']:9d} {t['spread_us']:7.3f}"
                     + ("   (reference)" if t["reference"] else ""))
    lines.append("")
    if result["few_positions"]:
        lines.append("Too few positions to rely on: reflections cannot be told apart from timing errors.")
    lines.append("offset: when the site transmits, relative to the reference; positive is later.")
    lines.append("error: offset minus what the network definition says it should be.")
    for name in result["not_tied_to_reference"]:
        lines.append(f"{name}: never measured at the same position as the others, so it cannot be compared.")
    for name in result["never_measured"]:
        lines.append(f"{name}: not measured in this session.")
    if result["unknown_codes"]:
        lines.append("codes received that are not in the network (pattern/comb): "
                     + ", ".join(f"{p}/{c}" for c, p in result["unknown_codes"]))
    if result["unsettled_skipped"]:
        lines.append(f"{result['unsettled_skipped']} measurements skipped because their 20.8 us ambiguity was not settled.")
    return "\n".join(lines)
