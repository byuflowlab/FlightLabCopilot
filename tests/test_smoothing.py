import csv
import math
import random
import statistics
import time

import pytest

from flightlabcopilot import nav
from flightlabcopilot.engine import Engine
from flightlabcopilot.smoothing import AlphaBeta, PositionSmoother
from flightlabcopilot.sources import Fix
from flightlabcopilot.storage import DEFAULT_COURSE, Store

LAT0, LON0 = 40.2672305, -111.635524
DT = 0.2


def fix_at(t, e, n, alt, speed=0.0, course=0.0):
    lat, lon = nav.from_local(LAT0, LON0, e, n)
    return Fix(t, t, True, 10, lat, lon, alt, speed, course, 0.81)


def test_no_lag_in_steady_straight_flight():
    sm = PositionSmoother((LAT0, LON0), 0.5, 1.5, max_gap=1.5)
    for k in range(50):                        # 14 m/s east, climbing 1 m/s
        t = 100 + k * DT
        out = sm.update(fix_at(t, 14 * k * DT, 0, 1400 + k * DT, speed=14, course=math.pi / 2))
    e, n = nav.to_local(LAT0, LON0, out.lat, out.lon)
    assert e == pytest.approx(14 * 49 * DT, abs=0.01)
    assert out.alt == pytest.approx(1400 + 49 * DT, abs=0.05)


def test_reduces_noise_and_zero_means_off():
    rng = random.Random(3)
    raw = [1400 + rng.gauss(0, 2.0) for _ in range(500)]
    f = AlphaBeta(1.5)
    smooth = [f.update(z, DT) for z in raw]
    assert statistics.stdev(smooth[50:]) < 0.5 * statistics.stdev(raw[50:])
    off = AlphaBeta(0.0)
    assert [off.update(z, DT) for z in raw[:20]] == raw[:20]


def test_restarts_after_a_gap():
    sm = PositionSmoother((LAT0, LON0), 1.0, 1.0, max_gap=1.5)
    for k in range(10):
        sm.update(fix_at(k * DT, 0, 0, 1400))
    out = sm.update(fix_at(10.0, 50, 0, 1450))   # after 8 s without fixes: take the new fix as it is
    assert out.alt == 1450
    assert nav.to_local(LAT0, LON0, out.lat, out.lon)[0] == pytest.approx(50, abs=1e-6)


def test_engine_smooths_navigation_but_records_raw_gps(tmp_path):
    eng = Engine(Store(tmp_path))
    eng.set_course(dict(DEFAULT_COURSE, waypoints=[]))
    eng.home = {"lat": LAT0, "lon": LON0, "alt": 1400.0, "set_at": time.time()}
    eng.home_samples = None
    with pytest.raises(ValueError):
        eng.update_settings({"smoothing": {"enabled": True, "vertical_s": 20}})
    eng.update_settings({"smoothing": {"enabled": True, "horizontal_s": 0, "vertical_s": "2"}})
    assert eng.settings["smoothing"] == {"enabled": True, "horizontal_s": 0.0, "vertical_s": 2.0}
    assert Store(tmp_path).settings()["smoothing"]["vertical_s"] == 2.0     # kept between sessions

    eng.start_recording()
    rng = random.Random(5)
    t = time.time()
    heights, raws = [], []
    for k in range(100):
        alt = 1420 + rng.gauss(0, 2.0)
        raws.append(alt)
        eng.on_fix(fix_at(t + k * DT, 0, 0, alt))
        heights.append(eng.local["u"])
    eng.stop_recording()
    assert statistics.stdev(heights[20:]) < 0.5 * statistics.stdev(raws[20:])
    with open(eng.history_files()[0]) as f:
        rows = list(csv.DictReader(f))
    fixes = [r for r in rows if r["altitude"]]
    assert [float(r["altitude"]) for r in fixes] == pytest.approx(raws)          # raw GPS, replayable
    assert float(fixes[-1]["smooth_altitude"]) == pytest.approx(1400 + heights[-1], abs=1e-3)

    eng.update_settings({"smoothing": {"enabled": False}})
    eng.on_fix(fix_at(t + 30, 0, 0, 1430))
    assert eng.local["u"] == pytest.approx(30)
