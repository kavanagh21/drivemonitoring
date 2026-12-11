"""The self-check, and the RTL-SDR source, against a stand-in for rtl_sdr."""
import os
import stat

import pytest

from sfnprobe import check, dab, iqfile, network
from sfnprobe.recorder import Recorder
from sfnprobe.session import Session
from sfnprobe.sources import RtlSdrSource
from sfnprobe.synth import Tx, synth

TXS = [Tx(1, 11), Tx(2, 11, 23.4, -5.0), Tx(3, 11, -8.0, -3.0)]


@pytest.fixture
def fake_rtl_sdr(tmp_path, monkeypatch):
    """Put a program called rtl_sdr on the path that plays a generated capture.

    It logs the arguments it was given, honours -n, and otherwise repeats the
    capture for ever at the real sample rate, as a receiver would.
    """
    capture = tmp_path / "capture.cu8"
    iqfile.to_cu8(synth(TXS, nframes=10, snr_db=25, start=0)).tofile(capture)
    tool = tmp_path / "bin" / "rtl_sdr"
    tool.parent.mkdir()
    tool.write_text(f"""#!/usr/bin/env python3
import sys, time
args = sys.argv[1:]
open({str(tmp_path / "args.log")!r}, "a").write(" ".join(args) + "\\n")
data = open({str(capture)!r}, "rb").read()
out = sys.stdout.buffer
try:
    if "-n" in args:
        out.write(data[:2 * int(args[args.index("-n") + 1])])
    else:
        step, sent, t0 = 409600, 0, time.monotonic()        # a tenth of a second at a time, in real time
        while True:
            start = sent % len(data)
            out.write((data + data)[start:start + step])
            out.flush()
            sent += step
            time.sleep(max(0.0, t0 + sent / 4096000 - time.monotonic()))
except BrokenPipeError:
    pass
""")
    tool.chmod(tool.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{tool.parent}{os.pathsep}{os.environ['PATH']}")
    return tmp_path / "args.log"


def test_speed_disk_and_tools(tmp_path):
    assert check.check_cpu()[0] in (check.OK, check.WARN)
    status, detail = check.check_disk(str(tmp_path / "sessions"), 4_096_000, megabytes=8)
    assert status in (check.OK, check.WARN) and "MB/s" in detail and not os.listdir(tmp_path / "sessions")
    assert check.check_disk("/proc/nowhere/at/all", 4_096_000)[0] == check.FAIL
    assert check.check_tool("surely-not-a-real-tool")[0] == check.FAIL


def test_receiver_check(fake_rtl_sdr):
    status, detail = check.check_receiver("rtlsdr", network.CHANNELS["12B"], gain=20)
    assert status == check.OK, detail
    assert "11/1" in detail and "11/2" in detail and "11/3" in detail
    assert "-f 225648000 -s 2048000 -g 20" in fake_rtl_sdr.read_text()


def test_receiver_check_without_the_tool(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path))
    status, detail = check.check_receiver("rtlsdr", 225_648_000)
    assert status == check.FAIL and "not installed" in detail


def test_recording_through_the_rtlsdr_source(fake_rtl_sdr, tmp_path):
    src = RtlSdrSource(network.CHANNELS["12B"], gain_db=28.0)
    rec = Recorder(src, str(tmp_path / "sessions"), min_free_bytes=0)
    rec.start()
    for _ in range(100):
        if rec.status()["measurements"] >= 2:
            break
        rec._reader_done.wait(0.1)
    rec.set_gain(33.0)                                   # restarts the tool
    for _ in range(100):
        if (rec.latest_metrics or {}).get("gain") == 33.0:
            break
        rec._reader_done.wait(0.1)
    rec.stop()
    s = Session(rec.path)
    assert s.info["source"]["kind"] == "rtlsdr" and s.info["source"]["frequency_hz"] == 225_648_000
    assert s.stored_samples > dab.FS and len(s.stretches()) == 1
    found = {(t["pattern"], t["comb"]) for t in s.metrics[-1]["transmitters"]}
    assert found == {(11, 1), (11, 2), (11, 3)} and s.metrics[-1]["gain"] == 33.0
    log = fake_rtl_sdr.read_text().splitlines()
    assert len(log) == 2 and "-g 28.0" in log[0] and "-g 33.0" in log[1] and log[0].endswith(" -")
    assert [e["kind"] for e in s.events] == ["gain_changed"]
