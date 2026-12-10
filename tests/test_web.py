"""Drive the phone page's API against a simulated receiver."""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from sfnprobe.web import App, serve

NET = {"name": "Test mux", "channel": "12B", "transmitters": [
    {"name": "Alpha", "pattern": 11, "comb": 1, "lat": 52.48, "lon": -1.89, "height_m": 40, "offset_us": 0},
    {"name": "Bravo", "pattern": 11, "comb": 2, "lat": None, "lon": None, "height_m": None, "offset_us": 0},
    {"name": "Charlie", "pattern": 11, "comb": 3},
    {"name": "Delta", "pattern": 11, "comb": 4}]}


@pytest.fixture
def site(tmp_path):
    app = App(str(tmp_path / "sessions"), str(tmp_path / "networks"), source="synth", gps="sim",
              min_free_bytes=0)
    server = serve(app, host="127.0.0.1", port=0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    def call(path, body=None, method=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, method=method or ("POST" if data else "GET"),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                raw = r.read()
                return r.status, json.loads(raw) if r.headers["Content-Type"].startswith("application/json") else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    yield call
    app.stop()
    server.shutdown()


def wait_for(call, test, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        st = call("/api/status")[1]
        if test(st):
            return st
        time.sleep(0.2)
    raise AssertionError("timed out; last status: " + json.dumps(st)[:400])


def test_page_and_tables(site):
    code, page = site("/")
    assert code == 200 and b"<title>SFN probe</title>" in page
    assert b"http://" not in page and b"https://" not in page      # nothing fetched from the internet
    assert site("/api/channels")[1]["12B"] == 225_648_000
    assert site("/api/status")[1]["state"] == "idle"
    assert site("/api/nothing")[0] == 404


def test_network_editing(site):
    code, saved = site("/api/networks", NET)
    assert code == 200 and saved["id"] == "test-mux"
    assert any("Bravo" in w for w in saved["warnings"])           # no position
    assert site("/api/networks")[1] == [{"id": "test-mux", "name": "Test mux", "channel": "12B", "transmitters": 4}]
    got = site("/api/networks/test-mux")[1]
    assert [t["name"] for t in got["transmitters"]] == ["Alpha", "Bravo", "Charlie", "Delta"]
    clash = dict(NET, name="Clash", transmitters=NET["transmitters"] + [{"name": "Echo", "pattern": 3, "comb": 1}])
    code, err = site("/api/networks", clash)
    assert code == 400 and "share comb 1" in err["error"]
    assert site("/api/networks", dict(NET, name=""))[0] == 400
    assert site("/api/networks", dict(NET, name="X", transmitters=[{"name": "A", "pattern": "11", "comb": 1}]))[0] == 400
    assert site("/api/networks/..%2Fsecrets")[0] == 400
    assert site("/api/networks/test-mux", method="DELETE")[0] == 200
    assert site("/api/networks")[1] == []


def test_preview_then_record(site):
    site("/api/networks", NET)
    assert site("/api/mark", {"text": "too early"})[0] == 400
    code, st = site("/api/start", {"mode": "preview", "network": "test-mux"})
    assert code == 200 and st["mode"] == "preview"
    st = wait_for(site, lambda s: (s.get("metrics") or {}).get("transmitters"))
    assert {t["name"] for t in st["metrics"]["transmitters"]} == {"Alpha", "Bravo", "Charlie", "Delta"}
    assert site("/api/sessions")[1] == []                         # preview stores nothing

    code, st = site("/api/start", {"mode": "burst", "burst_on": 5, "burst_period": 1})
    assert code == 400
    code, st = site("/api/start", {"mode": "drive", "network": "test-mux", "note": "A38 run", "gain": "20"})
    assert code == 200 and st["mode"] == "drive"
    assert site("/api/start", {"mode": "drive"})[0] == 400        # already recording
    wait_for(site, lambda s: s["stored_seconds"] > 1.5 and s.get("fix") and s.get("metrics"))
    assert site("/api/mark", {"text": "junction 6"})[0] == 200
    st = site("/api/stop", {})[1]
    assert st["state"] == "idle"
    sessions = site("/api/sessions")[1]
    assert len(sessions) == 1 and sessions[0]["note"] == "A38 run" and sessions[0]["network"] == "Test mux"
    assert sessions[0]["ended"] and sessions[0]["seconds"] > 1.5
