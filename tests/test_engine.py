import math
import time

import pytest

from flightlabcopilot import nav
from flightlabcopilot.engine import HOME_SAMPLES, Engine
from flightlabcopilot.sources import Fix, read_log
from flightlabcopilot.storage import DEFAULT_COURSE, Store, validate_course
from flightlabcopilot.vendor.libnmea_navsat_driver.driver import NMEADriver

LAT0, LON0 = 40.2672305, -111.635524
GROUND = 1400.0


def make_engine(tmp_path, waypoints, **course_opts):
    eng = Engine(Store(tmp_path))
    course = dict(DEFAULT_COURSE, waypoints=waypoints, **course_opts)
    eng.set_course(course)
    eng.home_samples = []
    return eng


def feed(eng, e, n, h, t, speed=15.0, course=0.0):
    lat, lon = nav.from_local(LAT0, LON0, e, n)
    eng.on_fix(Fix(t, t, True, 10, lat, lon, GROUND + h, speed, course, 0.81))


def wp(e, n, alt, name="w"):
    lat, lon = nav.from_local(LAT0, LON0, e, n)
    return {"name": name, "lat": lat, "lon": lon, "alt": alt}


def test_home_then_auto_complete_between_fixes(tmp_path):
    eng = make_engine(tmp_path, [wp(0, 100, 20, "A"), wp(100, 100, 20, "B")])
    t = time.time()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 0.2 * k, speed=0)
    assert eng.home is not None and eng.home["alt"] == pytest.approx(GROUND)
    # fly north at 20 m height, fixes 3 m apart straddling waypoint A with a 1 m offset
    t += 5
    for k, n in enumerate([94, 97, 100 - 1.4, 101.6, 104.6]):
        feed(eng, 1.0, n, 20.0, t + 0.2 * k)
    run = eng.run["waypoints"]
    assert run[0]["status"] == "done" and run[0]["how"] == "auto"
    assert run[0]["closest"]["distance"] == pytest.approx(1.0, abs=1e-6)
    assert eng.active_index() == 1
    assert any(e["kind"] == "reached" for e in eng.events)
    assert eng.steer.turn == "RIGHT"


def test_altitude_miss_is_not_complete(tmp_path):
    eng = make_engine(tmp_path, [wp(0, 100, 20)], circle_only=False)
    t = time.time()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 0.2 * k, speed=0)
    t += 5
    for k, n in enumerate(range(90, 112, 3)):
        feed(eng, 0, n, 26.0, t + 0.2 * k)   # passes directly over, 6 m too high
    e = eng.run["waypoints"][0]
    assert e["status"] == "pending"
    assert e["closest"]["vertical"] == pytest.approx(6.0)
    assert e["closest"]["horizontal"] == pytest.approx(0.0, abs=1e-6)


def test_circle_only_ignores_height(tmp_path):
    assert DEFAULT_COURSE["circle_only"] is True   # the default
    eng = make_engine(tmp_path, [wp(0, 100, 20), wp(100, 100, 20)])
    t = time.time()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 0.2 * k, speed=0)
    t += 5
    for k, n in enumerate([94, 97, 100.5]):
        feed(eng, 1.0, n, 40.0, t + 0.2 * k)   # 20 m too high, 1 m to the side
    e = eng.run["waypoints"][0]
    assert e["status"] == "done"
    assert e["closest"]["distance"] == pytest.approx(1.0, abs=0.01)   # horizontal only
    assert e["closest"]["vertical"] == pytest.approx(20.0)
    assert eng.steer.vertical == ""        # no up/down call
    eng.shutdown()


def test_ceiling_warns_and_alerts(tmp_path):
    assert DEFAULT_COURSE["boundary"]["ceiling_m"] == pytest.approx(400 * 0.3048)
    eng = make_engine(tmp_path, [wp(0, 100, 20)])
    t = time.time()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 0.2 * k, speed=0)
    feed(eng, 0, 10, 50.0, t + 5)
    assert eng.snapshot()["ceiling"]["status"] == "ok"
    feed(eng, 0, 12, 115.0, t + 5.2)
    assert eng.snapshot()["ceiling"]["status"] == "warn"
    feed(eng, 0, 14, 125.0, t + 5.4)
    assert eng.snapshot()["ceiling"]["status"] == "out"
    with pytest.raises(ValueError, match="ceiling"):
        validate_course(dict(DEFAULT_COURSE, boundary=dict(DEFAULT_COURSE["boundary"], ceiling_m=0)))
    eng.shutdown()


def test_old_course_file_gets_circle_and_ceiling_defaults(tmp_path):
    import json
    old = {k: v for k, v in DEFAULT_COURSE.items() if k != "circle_only"}
    old["boundary"] = {k: v for k, v in DEFAULT_COURSE["boundary"].items() if k != "ceiling_m"}
    (tmp_path / "course.json").write_text(json.dumps(old))
    c = Store(tmp_path).course()
    assert c["circle_only"] is True and c["boundary"]["ceiling_m"] == pytest.approx(121.92)


def test_default_start_point_until_set_from_gps(tmp_path):
    st = DEFAULT_COURSE["start"]
    assert (st["lat"], st["lon"], st["alt"]) == (40.26798432216462, -111.63456331014252, 1508.0)
    eng = Engine(Store(tmp_path))
    assert eng.home["alt"] == 1508.0 and eng.snapshot()["home"]["default"]
    assert eng.home_samples is None          # no automatic averaging: the default is used
    feed(eng, 0, 0, 10.0, time.time(), speed=0)
    assert eng.local["u"] == pytest.approx(GROUND + 10.0 - 1508.0)
    # Set start here replaces it, and survives a restart
    eng.set_home_here()
    t = time.time()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 0.2 * k, speed=0)
    assert eng.home["alt"] == pytest.approx(GROUND) and not eng.snapshot()["home"]["default"]
    eng.shutdown()
    eng = Engine(Store(tmp_path))
    assert eng.home["alt"] == pytest.approx(GROUND)
    # saving the course without touching the start point keeps it ...
    eng.set_course(dict(eng.course, name="renamed"))
    assert eng.home["alt"] == pytest.approx(GROUND)
    # ... changing (or resetting) the course's start point replaces it
    eng.set_course(dict(eng.course, start=dict(st, alt=1500.0)))
    assert eng.home["alt"] == 1500.0 and eng.snapshot()["home"]["default"]
    assert not (tmp_path / "home.json").exists()
    eng.set_course(dict(eng.course, start=st))
    assert eng.home["alt"] == 1508.0
    # Reset to default replaces a GPS start point even though the course start did not change
    eng.set_home_here()
    for k in range(HOME_SAMPLES):
        feed(eng, 0, 0, 0, t + 10 + 0.2 * k, speed=0)
    assert eng.home["alt"] == pytest.approx(GROUND)
    eng.set_course(dict(eng.course), reset_start=True)
    assert eng.home["alt"] == 1508.0 and not (tmp_path / "home.json").exists()
    eng.shutdown()


def test_simulator_start_point_is_not_kept_for_real_flights(tmp_path):
    eng = Engine(Store(tmp_path))
    eng.set_source("sim")
    for _ in range(200):
        if not eng.snapshot()["home"]["default"]:
            break
        time.sleep(0.05)
    assert eng.home["alt"] != 1508.0 and eng.home.get("from") == "sim"
    assert not (tmp_path / "home.json").exists()
    eng.set_source("none")
    assert eng.home["alt"] == 1508.0
    eng.shutdown()


def test_manual_override_and_persistence(tmp_path):
    eng = make_engine(tmp_path, [wp(0, 100, 20), wp(50, 50, 10)])
    eng.mark(0, "done")
    assert eng.active_index() == 1
    eng.mark(0, "pending")
    assert eng.active_index() == 0
    eng.mark(0, "skipped")
    eng.shutdown()
    eng2 = Engine(Store(tmp_path))
    assert eng2.run["waypoints"][0]["status"] == "skipped"
    assert len(eng2.course["waypoints"]) == 2
    eng2.shutdown()


def test_editing_course_keeps_progress_of_unchanged_waypoints(tmp_path):
    a, b = wp(0, 100, 20, "A"), wp(50, 50, 10, "B")
    eng = make_engine(tmp_path, [a, b])
    eng.mark(0, "done")
    eng.set_course(dict(DEFAULT_COURSE, waypoints=[a, dict(b, alt=12.0)]))
    assert eng.run["waypoints"][0]["status"] == "done"
    assert eng.run["waypoints"][1]["status"] == "pending"
    eng.shutdown()


def test_validate_course_messages():
    with pytest.raises(ValueError, match="waypoint 1 latitude"):
        validate_course(dict(DEFAULT_COURSE, waypoints=[{"lat": "abc", "lon": 0, "alt": 0}]))
    with pytest.raises(ValueError, match="outside -90"):
        validate_course(dict(DEFAULT_COURSE, waypoints=[{"lat": 140, "lon": 0, "alt": 0}]))
    c = validate_course(dict(DEFAULT_COURSE, waypoints=[{"lat": "40.1", "lon": "-111.2", "alt": "5"}]))
    assert c["waypoints"][0] == {"name": "WP 1", "lat": 40.1, "lon": -111.2, "alt": 5.0}


def test_sample_log_reads():
    fixes = read_log("tests/data/sample_gpslog.csv")
    assert len(fixes) > 1000
    assert fixes[0].lat == pytest.approx(40.2679268333)


def test_vendored_driver_parses_gga_and_rmc():
    d = NMEADriver()

    def nmea(body):
        cs = 0
        for ch in body:
            cs ^= ord(ch)
        return f"${body}*{cs:02X}"

    assert d.add_sentence(nmea("GPRMC,123519,A,4016.0756,N,11138.0696,W,022.4,084.4,230394,003.1,W"), 1.0) is False
    out = d.add_sentence(nmea("GPGGA,123520,4016.0756,N,11138.0696,W,1,08,0.9,1490.4,M,-17.0,M,,"), 1.2)
    t, fix, sats, lat, lon, alt, speed, course, cov = out
    assert fix and sats == 8
    assert lat == pytest.approx(40 + 16.0756 / 60)
    assert lon == pytest.approx(-(111 + 38.0696 / 60))
    assert speed == pytest.approx(22.4 * 0.514444444444)
    assert course == pytest.approx(math.radians(84.4))
    assert cov == pytest.approx(0.81)


def test_record_stop_download_clear(tmp_path):
    import csv
    import io
    import zipfile

    from flightlabcopilot.app import create_app

    app = create_app(tmp_path)
    eng = app.config["ENGINE"]
    c = app.test_client()
    t = time.time()
    feed(eng, 0, 0, 0, t, speed=0)                     # not recording: nothing written
    assert eng.snapshot()["history"] == []
    assert c.get("/api/history/download").status_code == 404

    assert c.post("/api/record", json={"action": "start"}).status_code == 200
    assert eng.snapshot()["recording"]["active"]
    for k in range(3):
        feed(eng, 0, 0, 0, t + 0.2 * (k + 1), speed=0)
    c.post("/api/record", json={"action": "stop"})
    snap = eng.snapshot()
    assert not snap["recording"]["active"] and len(snap["history"]) == 1

    r = c.get("/api/history/download")
    assert r.status_code == 200
    rows = list(csv.DictReader(io.StringIO(r.data.decode())))
    assert sum(1 for row in rows if row["latitude"]) == 3
    assert rows[0]["event"].startswith("Recording started")
    assert rows[-1]["event"].startswith("Recording stopped")
    # a recording replays like a gpslog.py file
    assert len(read_log(eng.store.root / "logs" / snap["history"][0])) == 3

    c.post("/api/record", json={"action": "start"})
    feed(eng, 0, 0, 0, t + 2, speed=0)
    c.post("/api/record", json={"action": "stop"})
    r = c.get("/api/history/download")
    assert r.mimetype == "application/zip"
    assert len(zipfile.ZipFile(io.BytesIO(r.data)).namelist()) == 2

    c.post("/api/record", json={"action": "start"})    # in progress: survives a clear
    c.post("/api/history/clear")
    snap = eng.snapshot()
    assert len(snap["history"]) == 1 and snap["recording"]["active"]
    assert list(eng.trail) == []
    assert c.post("/api/record", json={"action": "bogus"}).status_code == 400
    eng.shutdown()


def test_radio_messages_counted_without_a_position(tmp_path):
    eng = make_engine(tmp_path, [wp(0, 100, 20)])
    assert eng.snapshot()["radio"]["last"] is None
    eng.set_source("sim")
    eng.source.stop()                     # count by hand instead of the simulator thread
    eng.source_started = time.time() - 10
    eng.packet_times.clear()
    for _ in range(30):                   # e.g. GSV/GSA lines from a GPS with no fix
        eng.on_packet()
    snap = eng.snapshot()
    assert snap["radio"]["count"] == 30
    assert snap["radio"]["rate"] == pytest.approx(10.0)
    assert snap["radio"]["last"] == pytest.approx(time.time(), abs=1)
    eng.set_source("none")
    assert eng.snapshot()["radio"] == {"last": None, "rate": None, "count": 0}


def test_simulator_launches_towards_first_waypoint_and_circles_the_last(tmp_path):
    from flightlabcopilot.sources import SimSource
    eng = make_engine(tmp_path, [wp(-60, 80, 10), wp(80, 40, 10)])   # first one to the north-west
    for done in (False, True):
        if done:
            eng.mark(0, "done")
            eng.mark(1, "done")
        fixes = []
        sim = SimSource(None, lambda s: None, LAT0, LON0, eng.target_for_sim, seed=2)

        def collect(fx, fixes=fixes, sim=sim):
            fixes.append(fx)
            if len(fixes) == (25 if not done else 600):
                sim.stop()
        sim.on_fix = collect
        sim.stop_event.wait = lambda timeout=None, sim=sim: sim.stop_event.is_set()
        sim.start()
        sim.join(10)
        if not done:
            # 2 s after take-off it is heading north-west, towards the first waypoint
            e, n = nav.to_local(LAT0, LON0, fixes[-1].lat, fixes[-1].lon)
            assert math.degrees(math.atan2(e, n)) == pytest.approx(math.degrees(math.atan2(-60, 80)), abs=20)
        else:
            # course finished: after a while it stays on a circle around the last waypoint
            d = [math.hypot(*(a - b for a, b in zip(nav.to_local(LAT0, LON0, f.lat, f.lon), (80, 40))))
                 for f in fixes[-200:]]
            assert 25 < min(d) and max(d) < 60
    eng.shutdown()


def test_simulator_reports_message_rate(tmp_path):
    eng = make_engine(tmp_path, [wp(0, 100, 20)])
    eng.set_source("sim")
    try:
        time.sleep(1.2)
        r = eng.snapshot()["radio"]
        assert r["count"] >= 4 and 3.0 < r["rate"] < 7.0
    finally:
        eng.shutdown()


def test_flash_settings(tmp_path):
    eng = make_engine(tmp_path, [])
    assert eng.settings["flash_on_reach"] is True and eng.settings["flash_seconds"] == 1.6
    eng.update_settings({"flash_on_reach": False, "flash_seconds": "3.5"})
    assert eng.settings["flash_on_reach"] is False and eng.settings["flash_seconds"] == 3.5
    assert Store(tmp_path).settings()["flash_seconds"] == 3.5      # kept between sessions
    for bad in ("abc", 0, 100):
        with pytest.raises(ValueError):
            eng.update_settings({"flash_seconds": bad})
    assert eng.settings["flash_seconds"] == 3.5


def test_simulator_flies_heights_above_the_apps_start_point(tmp_path):
    """Moving the start point (e.g. "Set start here" in the air) moves the heights the simulator flies."""
    from flightlabcopilot.sources import SimSource
    eng = make_engine(tmp_path, [wp(0, 300, 15)])
    heights = []
    for start_alt in (None, SimSource.GROUND_ALT + 15.0):
        eng.home = None if start_alt is None else {"lat": LAT0, "lon": LON0, "alt": start_alt, "set_at": 0}
        fixes = []
        sim = SimSource(None, lambda s: None, LAT0, LON0, eng.target_for_sim, seed=1)

        def collect(fx, fixes=fixes, sim=sim):
            fixes.append(fx)
            if len(fixes) == 150:          # 30 simulated seconds, then stop exactly here
                sim.stop()
        sim.on_fix = collect
        sim.stop_event.wait = lambda timeout=None, sim=sim: sim.stop_event.is_set()   # no real-time pacing
        sim.start()
        sim.join(10)
        assert len(fixes) == 150
        heights.append(sum(f.alt for f in fixes[-25:]) / 25 - SimSource.GROUND_ALT)
    # same seed, same noise: the only difference is the 15 m higher start point
    assert heights[0] == pytest.approx(15.0, abs=3.0)
    assert heights[1] - heights[0] == pytest.approx(15.0, abs=0.5)
