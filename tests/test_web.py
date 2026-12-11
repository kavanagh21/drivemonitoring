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
    # the only outside addresses are the optional live street map and its credit
    outside = [w for w in page.split(b'"') + page.split(b"'") if w.startswith((b"http://", b"https://"))]
    assert outside and all(b"openstreetmap.org" in w or b"//example.com/" in w for w in outside)
    code, js = site("/static/vendor/leaflet.js")
    assert code == 200 and b"Leaflet" in js[:300]
    assert site("/static/vendor/..%2Findex.html")[0] == 404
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


def test_gain_settings_and_track(site, tmp_path):
    site("/api/networks", NET)
    assert site("/api/gain", {"gain": 30})[0] == 400              # nothing running
    assert site("/api/status")[1]["gain_range"]["unit"] == "dB"
    site("/api/start", {"mode": "drive", "network": "test-mux", "gain": 20, "antenna": "roof whip"})
    wait_for(site, lambda s: s.get("metrics") and s.get("fix"))
    assert site("/api/gain", {"gain": 999})[0] == 400
    assert site("/api/gain", {"gain": "loud"})[0] == 400
    code, st = site("/api/gain", {"gain": 46})
    assert code == 200 and st["gain"] == 46
    st = wait_for(site, lambda s: (s.get("metrics") or {}).get("gain") == 46 and s["metrics"].get("clipped_fraction", 0) > 0.001)
    assert any(e["kind"] == "gain_changed" and e["old"] == 20 and e["new"] == 46 for e in st["events"])
    assert site("/api/mark", {"text": "lay-by"})[0] == 200
    live = wait_for_track(site, "current", 2)
    assert live["sites"] == [{"name": "Alpha", "lat": 52.48, "lon": -1.89, "pattern": 11, "comb": 1}]
    assert live["fix"] and live["markers"][0]["text"] == "lay-by"
    assert {t["name"] for t in live["points"][-1]["tx"]} == {"Alpha", "Bravo", "Charlie", "Delta"}
    site("/api/stop", {})
    name = site("/api/sessions")[1][0]["name"]
    stored = site("/api/track?session=" + name)[1]
    assert len(stored["points"]) >= 2 and stored["markers"][0]["text"] == "lay-by" and stored["fix"] is None
    assert site("/api/track?session=..%2F..")[0] == 400
    assert site("/api/track?session=2020-01-01T000000Z")[0] == 400
    remembered = site("/api/settings")[1]
    assert remembered["network"] == "test-mux" and remembered["gain"] == 46 and remembered["antenna"] == "roof whip"


def wait_for_track(call, session, points):
    end = time.time() + 15
    while time.time() < end:
        t = call("/api/track?session=" + session)[1]
        if len(t["points"]) >= points:
            return t
        time.sleep(0.3)
    raise AssertionError("no track")


def test_settings_survive_a_restart(tmp_path):
    first = App(str(tmp_path / "s"), str(tmp_path / "n"), min_free_bytes=0)
    first.save_network(dict(NET, name="North Birmingham"))
    first.remember(network="north-birmingham", gain=31.5)
    again = App(str(tmp_path / "s"), str(tmp_path / "n"), min_free_bytes=0)
    assert again.settings() == {"network": "north-birmingham", "gain": 31.5}
    assert [n["name"] for n in again.networks()] == ["North Birmingham"]


def test_stored_map_tiles(tmp_path):
    from sfnprobe import tiles
    assert tiles.tile_xy(52.48, -1.89, 10) == (506, 336)
    assert "OpenStreetMap" in tiles.refusal("https://tile.openstreetmap.org/{z}/{x}/{y}.png")
    assert "OpenStreetMap" in tiles.refusal("https://a.tile.openstreetmap.org/{z}/{x}/{y}.png")
    assert tiles.refusal("https://tiles.example.com/{z}/{x}.png")
    assert tiles.refusal("https://tiles.example.com/{z}/{x}/{y}.png?key=abc") is None

    app = App(str(tmp_path / "s"), str(tmp_path / "n"), min_free_bytes=0)
    app.save_network(NET)
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 50
    asked = []
    app.tile_fetch = lambda url: asked.append(url) or png
    area = {"network": "test-mux", "margin_km": 5, "zoom_min": 8, "zoom_max": 12, "delay": 0}
    plan = app.tile_plan(area)
    assert 5 <= plan["tiles"] < 200 and not plan["too_many"]
    with pytest.raises(Exception, match="OpenStreetMap"):
        app.tile_start(dict(area, source="https://tile.openstreetmap.org/{z}/{x}/{y}.png"))
    with pytest.raises(Exception, match="over the limit"):
        app.tile_start(dict(area, zoom_max=19, margin_km=200, source="https://tiles.example.com/{z}/{x}/{y}.png"))
    app.tile_start(dict(area, source="https://tiles.example.com/{z}/{x}/{y}.png?key=abc", attribution="(c) Example"))
    app.tile_job.join(10)
    st = app.tile_status()
    assert st["job"]["done"] == plan["tiles"] and st["job"]["failed"] == 0 and not st["job"]["running"]
    assert st["stored"]["tiles"] == plan["tiles"] and st["attribution"] == "(c) Example"
    assert all(u.startswith("https://tiles.example.com/") and u.endswith("?key=abc") for u in asked)
    z, x, y = tiles.tiles_for(tuple(plan["bbox"]), 12, 12)[0]
    assert app.tile_store.get(z, x, y) == png and app.tile_store.get(3, 0, 0) is None
    app.tile_start(dict(area, source="https://tiles.example.com/{z}/{x}/{y}.png?key=abc"))
    app.tile_job.join(10)
    assert app.tile_job.status()["already_stored"] == plan["tiles"] and len(asked) == plan["tiles"]
    with pytest.raises(Exception, match="no site positions"):
        app.save_network({"name": "Bare", "channel": "12B", "transmitters": [{"name": "A", "pattern": 1, "comb": 1}]})
        app.tile_plan({"network": "bare"})


def test_solving_a_session_from_the_page(site):
    assert site("/api/solve?session=..%2Fx")[0] == 400
    assert site("/api/solve?session=2020-01-01T000000Z")[0] == 400
    site("/api/networks", NET)
    site("/api/networks", {"name": "Placed", "channel": "12B", "transmitters": [
        {"name": n, "pattern": 11, "comb": c, "lat": 52.4 + 0.03 * c, "lon": -1.9 + 0.02 * c}
        for n, c in (("Alpha", 1), ("Bravo", 2), ("Charlie", 3), ("Delta", 4))]})
    site("/api/start", {"mode": "drive"})                         # recorded with no network
    wait_for(site, lambda s: s["measurements"] >= 3 and s.get("fix"))
    site("/api/stop", {})
    name = site("/api/sessions")[1][0]["name"]
    code, err = site("/api/solve?session=" + name)
    assert code == 400 and "without a network" in err["error"]
    code, r = site("/api/solve?session=" + name + "&network=placed")
    assert code == 200 and r["ok"] and r["network"] == "Placed"
    assert {t["name"] for t in r["transmitters"]} == {"Alpha", "Bravo", "Charlie", "Delta"}
    code, r = site("/api/solve?session=" + name + "&network=test-mux")   # only one site has a position
    assert code == 200 and not r["ok"] and "positions" in r["reason"]


def test_export_and_delete(site):
    import io
    import zipfile
    site("/api/networks", NET)
    site("/api/start", {"mode": "drive", "network": "test-mux"})
    wait_for(site, lambda s: s["measurements"] >= 2 and s.get("fix"))
    name = site("/api/status")[1]["path"].rsplit("/", 1)[1]
    code, err = site(f"/api/sessions/{name}/delete", {})
    assert code == 400 and "still recording" in err["error"]
    site("/api/stop", {})
    listed = site("/api/sessions")[1][0]
    assert listed["name"] == name and listed["bytes"] > 4_000_000
    code, blob = site(f"/api/sessions/{name}/export")
    assert code == 200
    z = zipfile.ZipFile(io.BytesIO(blob))
    names = set(z.namelist())
    assert f"{name}/measurements.csv" in names and f"{name}/gps.jsonl" in names
    assert not any("iq" in n.split("/") for n in names)             # no raw samples
    rows = z.read(f"{name}/measurements.csv").decode().splitlines()
    assert rows[0].startswith("utc,lat,lon") and len(rows) >= 9 and ",Alpha,11,1," in "\n".join(rows)
    assert len(blob) < 200_000
    assert site("/api/sessions/..%2F..%2Fetc/delete", {})[0] in (400, 404)
    assert site("/api/sessions/nothing-here/export")[0] == 400
    assert site(f"/api/sessions/{name}/delete", {})[1] == {"deleted": name}
    assert site("/api/sessions")[1] == []
