"""Command line: analyse a capture, or write a synthetic test capture.

    python -m sfnprobe analyse capture.cu8
    python -m sfnprobe analyse capture.cs16 --format cs16 --fs 3000000
    python -m sfnprobe synth test.cu8 --tx 1,11,0,0 --tx 2,11,23.4,-5
    python -m sfnprobe network mux.json
    python -m sfnprobe record --source synth --gps sim --seconds 10
    python -m sfnprobe record --source rtlsdr --network mux.json --gps gpsd
    python -m sfnprobe session sessions/2026-12-14T093012Z
    python -m sfnprobe serve --source synth --gps sim
    python -m sfnprobe solve sessions/2026-12-14T093012Z --reprocess
"""
from __future__ import annotations

import argparse
import json

import numpy as np

from . import dab, iqfile, network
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


def _network(path: str) -> None:
    net = network.load(path)
    print(f"{net.name}: {len(net.transmitters)} transmitters, "
          f"frequency {net.frequency / 1e6:.3f} MHz" if net.frequency else f"{net.name}: no frequency")
    for t in net.transmitters:
        where = f"{t.lat:.5f}, {t.lon:.5f}" if t.lat is not None else "no position"
        print(f"  {t.name:20s} comb {t.comb:2d} pattern {t.pattern:2d}  {where}  offset {t.offset_us:+.1f} us")
    for line in net.problems():
        print("PROBLEM:", line)
    for line in net.warnings():
        print("note:", line)


def _record(args) -> None:
    from .gps import GpsdClient, SimGps
    from .recorder import Recorder
    from .sources import AirspySource, FileSource, RtlSdrSource, SynthSource

    net = network.load(args.network) if args.network else None
    if net and net.problems():
        raise SystemExit("network definition: " + "; ".join(net.problems()))
    freq = network.CHANNELS.get(args.channel.upper()) if args.channel else (net.frequency if net else None)
    if args.source == "synth":
        txs = [Tx(t.comb, t.pattern, 7.0 * i, -3.0 * i) for i, t in enumerate(net.transmitters)] \
            if net else [Tx(1, 11), Tx(2, 11, 23.4, -5), Tx(3, 11, -8.0, -3), Tx(4, 11, 60.0, -12)]
        src = SynthSource(txs, fs=args.fs, fmt=args.format)
    elif args.source == "file":
        src = FileSource(args.file, fs=args.fs, fmt=args.format, realtime=True)
    else:
        if not freq:
            raise SystemExit("give --channel, or a network definition with a channel")
        src = RtlSdrSource(freq, args.gain) if args.source == "rtlsdr" else AirspySource(freq)
    gps = {"none": None, "gpsd": GpsdClient(),
           "sim": SimGps([(52.50, -1.90), (52.50, -1.70)])}[args.gps]
    on, period = (float(v) for v in args.burst.split(","))
    rec = Recorder(src, args.out, gps=gps, network=net, mode=args.mode, burst=(on, period),
                   note=args.note, antenna=args.antenna)
    print("recording to", rec.start(), "- Ctrl-C to stop")
    import time
    t0 = time.monotonic()
    try:
        while not rec._reader_done.is_set():
            time.sleep(1.0)
            st = rec.status()
            m = st["metrics"] or {}
            seen = ", ".join(f"{t['name'] or str(t['comb']) + '/' + str(t['pattern'])} "
                             f"{t['delay_us']:+.1f}us {t['rel_db']:.0f}dB"
                             for t in m.get("transmitters", []))
            print(f"{st['seconds']:6.0f} s  level {m.get('level_dbfs', float('nan')):6.1f} dBFS  "
                  f"missing {st['missing_events']}  {seen}")
            if args.seconds and time.monotonic() - t0 >= args.seconds:
                break
    except KeyboardInterrupt:
        pass
    rec.stop()
    print("stopped:", rec.status()["stored_seconds"], "seconds stored")


def _session(path: str) -> None:
    from .session import Session
    s = Session(path)
    info = s.info
    print(f"{path}\n  {info['started']} to {info['ended']}  mode {info['mode']}  "
          f"source {info['source']['kind']}")
    print(f"  stored {s.stored_samples / s.fs:.1f} s in {len(s.stretches())} stretch(es), "
          f"{len(s.gps)} GPS fixes, {len(s.metrics)} measurements, {len(s.events)} events")
    for e in s.events:
        print("  event:", e["kind"], e.get("text", ""))
    seen = {}
    for m in s.metrics:
        for t in m.get("transmitters", []):
            key = t["name"] or f"comb {t['comb']} pattern {t['pattern']}"
            seen.setdefault(key, []).append(t["delay_us"])
    for key, delays in seen.items():
        delays.sort()
        print(f"  {key:24s} seen {len(delays):4d} times, median delay {delays[len(delays) // 2]:+9.3f} us")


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

    n = sub.add_parser("network", help="check a network definition file")
    n.add_argument("path")

    r = sub.add_parser("record", help="record a session")
    r.add_argument("--source", choices=["synth", "file", "rtlsdr", "airspy"], required=True)
    r.add_argument("--file", help="capture to replay with --source file")
    r.add_argument("--format", choices=["cu8", "cs16"], default="cu8")
    r.add_argument("--fs", type=float, default=dab.FS)
    r.add_argument("--network", help="network definition file")
    r.add_argument("--channel", help="DAB block such as 12B, if not taken from the network")
    r.add_argument("--gain", type=float, default=20.0)
    r.add_argument("--gps", choices=["none", "sim", "gpsd"], default="none")
    r.add_argument("--mode", choices=["drive", "burst", "parked"], default="drive")
    r.add_argument("--burst", default="1,5", metavar="ON,PERIOD", help="seconds, for burst mode")
    r.add_argument("--seconds", type=float, help="stop after this long")
    r.add_argument("--out", default="sessions")
    r.add_argument("--note", default="")
    r.add_argument("--antenna", default="")

    v = sub.add_parser("session", help="summarise a recorded session")
    v.add_argument("path")

    o = sub.add_parser("solve", help="solve transmitter timing offsets from a session")
    o.add_argument("path")
    o.add_argument("--network", help="network definition to use in place of the one recorded")
    o.add_argument("--reference", help="site name to measure the others against")
    o.add_argument("--reprocess", action="store_true", help="measure again from the stored samples")
    o.add_argument("--period", type=float, default=1.0, help="seconds between measurements when reprocessing")
    o.add_argument("--window", type=float, default=1.0, help="seconds analysed per measurement when reprocessing")
    o.add_argument("--json", action="store_true")

    m = sub.add_parser("simulate", help="write a simulated drive with known transmitter offsets")
    m.add_argument("--network", required=True, help="network definition with site positions")
    m.add_argument("--offset", action="append", default=[], metavar="SITE=US",
                   help="true timing offset of a site in microseconds; repeat as needed")
    m.add_argument("--route", required=True, metavar="LAT,LON;LAT,LON;...")
    m.add_argument("--stops", type=int, default=40)
    m.add_argument("--echoes", type=float, default=0.0, help="chance of a reflection per site per stop")
    m.add_argument("--out", default="sessions")

    c = sub.add_parser("check", help="check that a newly set-up probe is ready")
    c.add_argument("--source", choices=["synth", "rtlsdr", "airspy"], default="rtlsdr")
    c.add_argument("--gps", choices=["none", "gpsd"], default="gpsd")
    c.add_argument("--channel", help="DAB block to test reception on, such as 12B")
    c.add_argument("--network", help="network definition to take the channel from")
    c.add_argument("--gain", type=float, default=20.0)
    c.add_argument("--out", default="sessions", help="where sessions will be recorded")

    w = sub.add_parser("serve", help="run the phone page")
    w.add_argument("--source", choices=["synth", "file", "rtlsdr", "airspy"], required=True)
    w.add_argument("--file", help="capture to replay with --source file")
    w.add_argument("--format", choices=["cu8", "cs16"], default="cu8")
    w.add_argument("--fs", type=float, default=dab.FS)
    w.add_argument("--gps", choices=["none", "sim", "gpsd"], default="none")
    w.add_argument("--out", default="sessions")
    w.add_argument("--networks", default="networks")
    w.add_argument("--port", type=int, default=8080)

    args = ap.parse_args()
    if args.cmd == "network":
        _network(args.path)
        return
    if args.cmd == "record":
        _record(args)
        return
    if args.cmd == "session":
        _session(args.path)
        return
    if args.cmd == "solve":
        from . import solver
        from .session import Session
        s = Session(args.path)
        net = network.load(args.network) if args.network else \
            (network.from_dict(s.info["network"]) if s.info.get("network") else None)
        if net is None:
            raise SystemExit("this session has no network definition; give one with --network")
        m = solver.from_iq(s, args.period, args.window, net.codes) if args.reprocess else solver.from_metrics(s)
        result = solver.solve(m, net, reference=args.reference)
        print(json.dumps(result, indent=1, default=float) if args.json else solver.report(result))
        return
    if args.cmd == "simulate":
        from .simulate import simulate
        net = network.load(args.network)
        offsets = {k.strip(): float(v) for k, v in (item.split("=", 1) for item in args.offset)}
        route = [tuple(float(v) for v in leg.split(",")) for leg in args.route.split(";")]
        print("wrote", simulate(args.out, net, offsets, route, stops=args.stops, echo_chance=args.echoes))
        return
    if args.cmd == "check":
        from . import check
        freq = network.CHANNELS.get(args.channel.upper()) if args.channel else \
            (network.load(args.network).frequency if args.network else None)
        results = check.run(args.source, args.gps, args.out, freq, args.gain)
        for name, status, detail in results:
            print(f"{status:5s} {name:10s} {detail}")
        raise SystemExit(1 if any(status == check.FAIL for _, status, _ in results) else 0)
    if args.cmd == "serve":
        from .web import App, serve
        app = App(args.out, args.networks, source=args.source, gps=args.gps, file=args.file,
                  fs=args.fs, fmt=args.format)
        server = serve(app, port=args.port)
        print(f"phone page on port {args.port}; Ctrl-C to stop")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        app.stop()
        return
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
