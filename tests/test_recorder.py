"""Record simulated sessions and check what lands on disk."""
import json
import os
import socket
import threading

import pytest

from sfnprobe import dab, network
from sfnprobe.analyse import analyse
from sfnprobe.gps import GpsdClient, SimGps, distance_m
from sfnprobe.recorder import Recorder
from sfnprobe.session import Session
from sfnprobe.sources import FileSource, SynthSource
from sfnprobe.synth import Tx, synth

TXS = [Tx(1, 11, 0.0, 0.0), Tx(2, 11, 23.4, -5.0), Tx(3, 11, -8.0, -3.0), Tx(4, 11, 60.0, -12.0)]
NAMES = {1: "Alpha", 2: "Bravo", 3: "Charlie", 4: "Delta"}


def make_network():
    return network.from_dict({"name": "Test mux", "channel": "12B", "transmitters": [
        {"name": NAMES[t.comb], "comb": t.comb, "pattern": t.pattern,
         "lat": 52.4 + 0.02 * t.comb, "lon": -1.9} for t in TXS]})


def check_transmitters(found, tol_us=0.3):
    by_name = {t["name"]: t for t in found}
    assert set(by_name) == set(NAMES.values())
    for t in TXS:
        assert abs(by_name[NAMES[t.comb]]["delay_us"] - t.delay_us) < tol_us


def test_channel_table():
    assert network.CHANNELS["5A"] == 174_928_000
    assert network.CHANNELS["11D"] == 222_064_000
    assert network.CHANNELS["12B"] == 225_648_000
    assert network.CHANNELS["13F"] == 239_200_000
    assert len(network.CHANNELS) == 38


def test_network_checks(tmp_path):
    net = make_network()
    assert net.problems() == []
    assert net.frequency == 225_648_000
    net.save(tmp_path / "net.json")
    assert network.load(tmp_path / "net.json").codes == net.codes
    bad = network.from_dict({"transmitters": [
        {"name": "A", "comb": 5, "pattern": 20}, {"name": "B", "comb": 5, "pattern": 3},
        {"name": "C", "comb": 30, "pattern": 99}]})
    text = " ".join(bad.problems())
    assert "share comb 5" in text and "outside 0 to 23" in text and "outside 0 to 69" in text
    assert any("10.4" in w for w in bad.warnings())
    alias = network.from_dict({"transmitters": [{"name": "A", "sub_id": 7, "main_id": 11}]})
    assert alias.codes == [(7, 11)]


def test_drive_session(tmp_path):
    src = SynthSource(TXS, realtime=False, seconds=2.5)
    rec = Recorder(src, str(tmp_path), network=make_network(), segment_seconds=1.0, min_free_bytes=0)
    path = rec.run()
    s = Session(path)
    n = int(2.5 * dab.FS)
    assert s.info["ended"] and s.info["network"]["name"] == "Test mux"
    assert s.info["counts"]["received"] == n and s.info["counts"]["overruns"] == 0
    assert s.stretches() == [(0, n)]
    files = sorted(os.listdir(os.path.join(path, "iq")))
    assert files == ["000000.cu8", "000001.cu8", "000002.cu8"]
    assert sum(os.path.getsize(os.path.join(path, "iq", f)) for f in files) == 2 * n
    assert s.metrics, "no live measurement was written"
    check_transmitters(s.metrics[-1]["transmitters"])
    assert not [e for e in s.events if e["kind"] != "marker"]
    # read back across a segment boundary and analyse offline
    x, clipped = s.read(int(0.7 * dab.FS), int(0.8 * dab.FS))
    assert len(x) == int(0.8 * dab.FS)
    r = analyse(x, clipped)
    assert {(t["comb"], t["pattern"]) for t in r["transmitters"]} == {(t.comb, t.pattern) for t in TXS}


def test_burst_session(tmp_path):
    src = SynthSource(TXS, realtime=False, seconds=3.0)
    rec = Recorder(src, str(tmp_path), mode="burst", burst=(0.5, 1.0), min_free_bytes=0)
    s = Session(rec.run())
    half = dab.FS // 2
    assert s.stretches() == [(0, half), (dab.FS, half), (2 * dab.FS, half)]
    assert len(os.listdir(os.path.join(s.path, "iq"))) == 3
    x, _ = s.read(dab.FS, dab.FS)            # asks for more than the burst holds
    assert len(x) == half


def test_airspy_format_session(tmp_path):
    src = SynthSource(TXS, fs=3_000_000, fmt="cs16", realtime=False, seconds=1.5)
    rec = Recorder(src, str(tmp_path), network=make_network(), min_free_bytes=0)
    s = Session(rec.run())
    assert os.listdir(os.path.join(s.path, "iq")) == ["000000.cs16"]
    assert s.stored_samples == 4_500_000
    check_transmitters(s.metrics[-1]["transmitters"])


def test_live_session_with_gps(tmp_path):
    src = SynthSource(TXS, realtime=True, seconds=2.3)
    gps = SimGps([(52.50, -1.90), (52.50, -1.80)], speed_mps=20.0, rate_hz=5.0)
    rec = Recorder(src, str(tmp_path), gps=gps, network=make_network(), min_free_bytes=0)
    rec.start()
    rec.mark("lay-by")
    rec._reader_done.wait(10)
    status = rec.status()
    rec.stop()
    s = Session(rec.path)
    assert status["state"] == "recording" and status["fix"]
    assert [e["kind"] for e in s.events] == ["marker"]
    assert len(s.gps) >= 8 and len(s.metrics) >= 1
    assert "lat" in s.metrics[-1]
    lat, lon = s.position_at(int(1.5 * dab.FS))
    assert distance_m(lat, lon, *gps.position(1.5)) < 20


def test_replay_a_recorded_file(tmp_path):
    first = Session(Recorder(SynthSource(TXS, realtime=False, seconds=1.2), str(tmp_path / "a"),
                             min_free_bytes=0).run())
    capture = os.path.join(first.path, "iq", "000000.cu8")
    second = Session(Recorder(FileSource(capture), str(tmp_path / "b"), network=make_network(),
                              min_free_bytes=0).run())
    assert second.stored_samples == first.stored_samples
    check_transmitters(second.metrics[-1]["transmitters"])


def test_refuses_to_start_without_disk_space(tmp_path):
    rec = Recorder(SynthSource(TXS[:1], realtime=False, seconds=0.2), str(tmp_path), min_free_bytes=1e18)
    with pytest.raises(RuntimeError):
        rec.start()


def test_expected_codes_are_found_at_lower_levels():
    net = [Tx(1, 11), Tx(6, 30, delay_us=35.0, gain_db=-22.0)]
    x = synth(net, nframes=21, snr_db=18)
    blind = {(t["comb"], t["pattern"]) for t in analyse(x)["transmitters"]}
    told = {(t["comb"], t["pattern"]): t for t in analyse(x, expected=[(6, 30)])["transmitters"]}
    assert (6, 30) not in blind
    assert abs(told[(6, 30)]["delay_us"] - 35.0) < 0.3


def test_gpsd_messages():
    tpv = b'{"class":"TPV","mode":3,"time":"2026-12-10T12:00:00.000Z","lat":52.45,"lon":-1.93,"speed":13.1,"eph":4.2}'
    fix = GpsdClient.parse(tpv)
    assert fix["lat"] == 52.45 and fix["speed"] == 13.1 and fix["utc"].startswith("2026")
    assert GpsdClient.parse(b'{"class":"SKY","satellites":[]}') is None
    assert GpsdClient.parse(b'{"class":"TPV","mode":1}') is None
    assert GpsdClient.parse(b'not json') is None


def test_gpsd_client_over_a_socket():
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen(1)

    def serve():
        conn, _ = server.accept()
        conn.recv(200)
        conn.sendall(b'{"class":"VERSION","release":"3.25"}\n')
        for i in range(3):
            conn.sendall(json.dumps({"class": "TPV", "mode": 3, "lat": 52.0 + i, "lon": -1.0}).encode() + b"\n")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    stop = threading.Event()
    got = []
    for fix in GpsdClient(port=server.getsockname()[1]).fixes(stop):
        got.append(fix["lat"])
        if len(got) == 3:
            stop.set()
    assert got == [52.0, 53.0, 54.0]


def test_receiver_tool_restarts_on_gain_change():
    """A stand-in for rtl_sdr: a program that writes its gain value as samples."""
    import sys
    from sfnprobe.sources import _ProcessSource

    class Fake(_ProcessSource):
        kind, fs, fmt, bits = "fake", 20_000, "cu8", 8

        def __init__(self):
            self.gain = 20.0

        def command(self):
            code = ("import sys\nb = bytes([%d]) * 4096\nwhile True:\n    sys.stdout.buffer.write(b)" % int(self.gain))
            return [sys.executable, "-c", code]

    src = Fake()
    src.start()
    try:
        first = src.read()
        assert len(first) == 2 * src.chunk_samples and set(first.tolist()) == {20}
        src.set_gain(33)
        for _ in range(60):                       # the old program's output drains first
            chunk = src.read()
            assert chunk is not None and len(chunk) == 2 * src.chunk_samples
            if set(chunk.tolist()) == {33}:
                break
        else:
            raise AssertionError("never saw samples at the new gain")
    finally:
        src.stop()
