"""Solve transmitter offsets from simulated drives with known answers."""
import json
import os

import numpy as np

from sfnprobe import dab, iqfile, network, solver
from sfnprobe.session import Session
from sfnprobe.synth import Tx, synth

SITES = [("Alpha", 1, 52.520, -1.930, 45), ("Bravo", 2, 52.530, -1.840, 30),
         ("Charlie", 3, 52.480, -1.880, 60), ("Delta", 4, 52.490, -1.800, 25)]
TRUE = {"Alpha": 0.0, "Bravo": 3.2, "Charlie": -1.5, "Delta": 12.0}        # when each really transmits
CONFIGURED = {"Alpha": 0.0, "Bravo": 0.0, "Charlie": 0.0, "Delta": 10.0}     # what was intended


def make_network(sites=SITES):
    return network.from_dict({"name": "Sim", "channel": "12B", "transmitters": [
        {"name": n, "comb": c, "pattern": 11, "lat": la, "lon": lo, "height_m": h,
         "offset_us": CONFIGURED.get(n, 0.0)} for n, c, la, lo, h in sites]})


def drive(net, n=600, noise=0.05, reflections=0.05, slips=0.03, seed=3, true=TRUE, visible=None):
    """Measurements along a wandering route, as the analysis would report them."""
    rng = np.random.default_rng(seed)
    out = []
    for i in range(n):
        lat = 52.47 + 0.07 * (i / n) + 0.004 * np.sin(i / 17)
        lon = -1.95 + 0.17 * ((i * 7) % n) / n
        seen = []
        for s in net.transmitters:
            if visible and not visible(s.name, i):
                continue
            path = solver.path_us(s, lat, lon)
            level = -35 * np.log10(path) + rng.normal(0, 4)          # shadowing
            arrival = true[s.name] + path + rng.normal(0, noise)
            if rng.random() < reflections:
                arrival += rng.uniform(0.5, 3.0)                      # a reflection, always late
            if rng.random() < slips:
                arrival += rng.choice([-1, 1]) * dab.NFFT / 48 * dab.US_PER_SAMPLE
            seen.append((level, arrival, s))
        seen = [x for x in seen if x[0] > max(v[0] for v in seen) - 25]
        if len(seen) < 2:
            continue
        seen.sort(key=lambda x: -x[0])
        out.append({"sample": i, "lat": lat, "lon": lon, "tx": [
            {"comb": s.comb, "pattern": s.pattern, "delay_us": a - seen[0][1], "rel_db": lv - seen[0][0],
             "delay_scatter_us": 0.02, "resolved_by": "cir"} for lv, a, s in seen]})
    return out


def test_distances():
    one_degree = np.linalg.norm(solver.ecef(53.0, -1.9) - solver.ecef(52.0, -1.9))
    assert abs(one_degree - 111_267) < 30                 # a degree of latitude at 52.5 N
    east = np.linalg.norm(solver.ecef(52.5, -1.0) - solver.ecef(52.5, -2.0))
    assert abs(east - 67_896) < 60                        # a degree of longitude there
    assert abs(solver.C_M_PER_US * 3.33564 - 1000) < 0.01


def test_offsets_recovered_despite_reflections_and_slips():
    net = make_network()
    r = solver.solve(drive(net), net, reference="Alpha")
    assert r["ok"] and r["reference"] == "Alpha" and r["positions"] > 400
    got = {t["name"]: t for t in r["transmitters"]}
    for name, truth in TRUE.items():
        assert abs(got[name]["offset_us"] - truth) < 0.03, name
        assert abs(got[name]["error_us"] - (truth - CONFIGURED[name])) < 0.03
    assert got["Delta"]["configured_us"] == 10.0
    assert r["rejected"] > 20 and sum(t["ambiguity_slips"] for t in r["transmitters"]) > 10
    assert "Delta" in solver.report(r)


def test_reference_is_chosen_and_changes_nothing_but_the_zero():
    net = make_network()
    m = drive(net)
    a = {t["name"]: t["offset_us"] for t in solver.solve(m, net, reference="Alpha")["transmitters"]}
    c = {t["name"]: t["offset_us"] for t in solver.solve(m, net, reference="Charlie")["transmitters"]}
    for name in TRUE:
        assert abs((a[name] - a["Charlie"]) - c[name]) < 0.01
    assert solver.solve(m, net)["reference"] in TRUE
    assert not solver.solve(m, net, reference="Nowhere")["ok"]


def test_transmitter_never_seen_with_the_others():
    extra = SITES + [("Echo", 5, 52.60, -1.60, 20), ("Foxtrot", 6, 52.61, -1.61, 20)]
    net = make_network(extra)
    true = dict(TRUE, Echo=5.0, Foxtrot=7.0)
    west = lambda name, i: (name in ("Echo", "Foxtrot")) == (i % 10 == 0)   # the two groups never overlap
    r = solver.solve(drive(net, true=true, visible=west), net, reference="Alpha")
    assert set(r["not_tied_to_reference"]) == {"Echo", "Foxtrot"}
    assert {t["name"] for t in r["transmitters"]} == set(TRUE)


def test_unusable_inputs():
    net = make_network()
    bare = network.from_dict({"transmitters": [{"name": "A", "comb": 1, "pattern": 11}]})
    assert "positions" in solver.solve(drive(net), bare)["reason"]
    assert not solver.solve([], net)["ok"]
    unsettled = drive(net, n=50)
    for m in unsettled:
        for t in m["tx"]:
            t["resolved_by"] = "tii"
    assert not solver.solve(unsettled, net)["ok"]
    assert solver.solve(unsettled, net, use_unsettled=True)["ok"]
    stranger = drive(net, n=50)
    stranger[0]["tx"].append({"comb": 9, "pattern": 40, "delay_us": 1.0, "rel_db": -3.0})
    assert solver.solve(stranger, net)["unknown_codes"] == [(9, 40)]


def test_from_stored_samples(tmp_path):
    """A hand-built burst session: six stops, IQ generated for the true geometry."""
    net = make_network()
    path = tmp_path / "sess"
    os.makedirs(path / "iq")
    stops = [(52.500, -1.900), (52.505, -1.870), (52.495, -1.850), (52.510, -1.905), (52.488, -1.862), (52.515, -1.842)]
    frames = 6
    n = frames * dab.FRAME
    index, gps = [], []
    with open(path / "iq" / "000000.cu8", "wb") as f:
        for k, (lat, lon) in enumerate(stops):
            paths = {s.name: solver.path_us(s, lat, lon) for s in net.transmitters}
            first = min(paths.values())
            txs = [Tx(s.comb, s.pattern, TRUE[s.name] + paths[s.name] - first + 5.0, -3.0 * j)
                   for j, s in enumerate(net.transmitters)]
            iqfile.to_cu8(synth(txs, nframes=frames, snr_db=25, seed=10 + k)).tofile(f)
            start = k * 5 * dab.FS                       # a burst every five seconds
            index.append({"sample": start, "count": n, "mono": 100.0 + k * 5 + n / dab.FS,
                          "file": "000000.cu8", "offset": k * n})
            gps.append({"mono": 100.0 + k * 5, "lat": lat, "lon": lon})
            gps.append({"mono": 100.0 + k * 5 + 1.0, "lat": lat, "lon": lon})
    for name, lines in (("index", index), ("gps", gps), ("metrics", []), ("events", [])):
        with open(path / f"{name}.jsonl", "w") as f:
            f.writelines(json.dumps(x) + "\n" for x in lines)
    with open(path / "session.json", "w") as f:
        json.dump({"source": {"sample_rate": dab.FS, "format": "cu8", "bits": 8}, "network": net.to_dict()}, f)

    s = Session(str(path))
    assert solver.from_metrics(s) == []
    m = solver.from_iq(s, period_s=1.0, window_s=frames * 0.096, expected=net.codes)
    assert len(m) == len(stops)
    r = solver.solve(m, net, reference="Alpha")
    got = {t["name"]: t["offset_us"] for t in r["transmitters"]}
    for name, truth in TRUE.items():
        assert abs(got[name] - truth) < 0.1, (name, got[name])


def test_simulated_drive_from_samples_to_answer(tmp_path):
    from sfnprobe.simulate import simulate
    net = make_network()
    route = [(52.500, -1.930), (52.512, -1.880), (52.492, -1.840), (52.505, -1.800)]
    path = simulate(str(tmp_path), net, TRUE, route, stops=14, seed=5)
    s = Session(path)
    assert s.info["note"].startswith("SIMULATED") and len(s.metrics) == 14 and len(s.stretches()) == 14
    live = solver.solve(solver.from_metrics(s), net, reference="Alpha")
    again = solver.solve(solver.from_iq(s, period_s=1.0, window_s=0.55, expected=net.codes), net, reference="Alpha")
    for result in (live, again):
        got = {t["name"]: t["offset_us"] for t in result["transmitters"]}
        for name, truth in TRUE.items():
            assert abs(got[name] - truth) < 0.1, (name, got)
    assert s.position_at(s.metrics[5]["sample"]) is not None
