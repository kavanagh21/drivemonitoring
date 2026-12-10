"""Command line: analyse a capture, or write a synthetic test capture.

    python -m sfnprobe analyse capture.cu8
    python -m sfnprobe analyse capture.cs16 --format cs16 --fs 3000000
    python -m sfnprobe synth test.cu8 --tx 1,11,0,0 --tx 2,11,23.4,-5
"""
from __future__ import annotations

import argparse
import json

import numpy as np

from . import dab, iqfile
from .analyse import analyse
from .synth import Tx, synth


def _print(r: dict) -> None:
    if not r.get("ok"):
        print("no result:", r.get("reason"))
        return
    clip = r["clipped_fraction"]
    print(f"frames {r['frames']}   level {r['level_dbfs']:.1f} dBFS   "
          f"SNR {r['snr_db']:.1f} dB   frequency offset {r['cfo_hz']:+.0f} Hz"
          + (f"   clipped {100 * clip:.3f}%" if clip is not None else ""))
    print("\ntransmitters (delay relative to the strongest)")
    print("  comb pattern   delay us  scatter us  level dB  frames  ambiguity settled by")
    for t in r["transmitters"]:
        print(f"  {t['comb']:4d} {t['pattern']:7d} {t['delay_us']:10.3f} {t['delay_scatter_us']:11.3f}"
              f" {t['rel_db']:9.1f} {t['tii_frames']:7d}  {t['resolved_by']}"
              + ("  (old TII variant)" if t["variant"] == "old" else ""))
    print("\nimpulse response peaks")
    for p in r["cir_peaks"]:
        print(f"  {p['delay_us']:10.2f} us  {p['rel_db']:6.1f} dB")


def main() -> None:
    ap = argparse.ArgumentParser(prog="sfnprobe")
    sub = ap.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("analyse", help="analyse a raw IQ capture")
    a.add_argument("path")
    a.add_argument("--format", choices=["cu8", "cs16"], default="cu8")
    a.add_argument("--fs", type=float, default=dab.FS, help="sample rate of the file")
    a.add_argument("--bits", type=int, default=12, help="ADC bits for cs16 files")
    a.add_argument("--seconds", type=float, default=2.0, help="how much of the file to use")
    a.add_argument("--skip", type=float, default=0.0, help="seconds to skip at the start")
    a.add_argument("--json", action="store_true")

    s = sub.add_parser("synth", help="write a synthetic capture with known delays")
    s.add_argument("path")
    s.add_argument("--tx", action="append", required=True,
                   metavar="COMB,PATTERN,DELAY_US,GAIN_DB")
    s.add_argument("--frames", type=int, default=11)
    s.add_argument("--snr", type=float, default=25.0)
    s.add_argument("--cfo", type=float, default=0.0)
    s.add_argument("--format", choices=["cu8", "cs16"], default="cu8")
    s.add_argument("--fs", type=float, default=dab.FS)
    s.add_argument("--seed", type=int, default=1)

    args = ap.parse_args()
    if args.cmd == "analyse":
        x, clipped = iqfile.load(args.path, args.format, args.fs, args.bits,
                                 max_samples=int(args.seconds * args.fs),
                                 skip_samples=int(args.skip * args.fs))
        r = analyse(x, clipped)
        if args.json:
            print(json.dumps(r, indent=1, default=float))
        else:
            _print(r)
    else:
        txs = []
        for spec in args.tx:
            c, p, d, g = spec.split(",")
            txs.append(Tx(int(c), int(p), float(d), float(g)))
        x = synth(txs, nframes=args.frames, snr_db=args.snr, rx_cfo_hz=args.cfo, seed=args.seed)
        x = iqfile.resample(x, dab.FS, args.fs)
        raw = iqfile.to_cu8(x) if args.format == "cu8" else iqfile.to_cs16(x)
        np.asarray(raw).tofile(args.path)
        print(f"wrote {args.path}: {len(x)} samples at {args.fs:.0f} S/s, {args.format}")


if __name__ == "__main__":
    main()
