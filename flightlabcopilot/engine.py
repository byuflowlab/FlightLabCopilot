"""The app's state: course, progress, start point, GPS source, and what to tell the pilot.

Every GPS fix goes through :meth:`Engine.on_fix`, which updates progress and
pushes a snapshot to every open browser tab.
"""

from __future__ import annotations

import csv
import math
import queue
import threading
import time
from collections import deque
from pathlib import Path

from . import nav
from .smoothing import PositionSmoother
from .sources import Fix, ReplaySource, SerialSource, SimSource, Source
from .storage import Store, validate_course

PACKET_WINDOW = 3.0        # s over which the radio message rate is averaged
HOME_SAMPLES = 10          # fixes averaged for the start point (2 s at 5 Hz)
HOME_KEEP_HOURS = 6.0      # reuse a saved start point this recent after a restart
MAX_SEGMENT_GAP = 1.5      # s; longer gaps between fixes are not interpolated
EVENT_KEEP = 50

LOG_COLUMNS = [
    # gpslog.py columns first, so a log can be replayed or read by the 415 scripts
    "time", "fix", "NumSat", "latitude", "longitude", "altitude", "speed", "ground_course", "covariance",
    # latitude/longitude/altitude above are always the raw GPS, so a replay is not smoothed twice;
    # the smooth_* columns (empty when smoothing is off) are what the app navigated with
    "wall_time", "height_above_start", "east", "north", "active_wp", "distance_to_wp", "boundary",
    "smooth_latitude", "smooth_longitude", "smooth_altitude", "event",
]


def _wp_key(w: dict) -> tuple:
    return (round(w["lat"], 9), round(w["lon"], 9), round(w["alt"], 3))


class Recorder:
    """Writes fixes and events to a CSV between Record and Stop; one file per recording."""

    def __init__(self, folder: Path):
        self.folder = folder
        self.file = None
        self.writer = None
        self.path: Path | None = None
        self.started: float | None = None
        self.rows = 0

    @property
    def active(self) -> bool:
        return self.writer is not None

    def start(self) -> Path:
        if self.active:
            return self.path
        name = time.strftime("flight-%Y%m%d-%H%M%S")
        path = self.folder / f"{name}.csv"
        k = 2
        while path.exists():                      # two recordings in the same second
            path = self.folder / f"{name}-{k}.csv"
            k += 1
        self.path = path
        self.file = open(path, "w", newline="")
        self.writer = csv.writer(self.file)
        self.writer.writerow(LOG_COLUMNS)
        self.started = time.time()
        self.rows = 0
        return path

    def write(self, row: dict) -> None:
        if not self.active:
            return
        self.writer.writerow(["" if row.get(c) is None else row.get(c) for c in LOG_COLUMNS])
        self.file.flush()
        self.rows += 1

    def stop(self) -> None:
        if self.file:
            self.file.close()
        self.file = self.writer = None
        self.started = None

    def files(self) -> list[Path]:
        return sorted(self.folder.glob("*.csv"))


class Engine:
    def __init__(self, store: Store):
        self.store = store
        self.lock = threading.RLock()
        self.settings = store.settings()
        self.course = store.course()
        self._course_changed()
        self.run = self._load_run()
        self.measured_home = self._load_home()   # from "Set start here", or None
        self._home_changed()
        self.home_samples: list[Fix] | None = None
        self.source: Source | None = None
        self.source_status = "No GPS source selected"
        self.last_fix: Fix | None = None
        self.prev_point: tuple | None = None     # (e, n, u, received)
        self.local: dict | None = None
        self.steer: nav.Steering | None = None
        self.boundary_value: float | None = None
        self.height_above_start: float | None = None   # for the ceiling check
        self.recv_times: deque = deque(maxlen=11)
        self.packet_times: deque = deque(maxlen=1000)   # every message from the source, position or not
        self.source_started: float | None = None
        self.trail: deque = deque(maxlen=int(self.settings["trail_seconds"] * 5))
        self.events: deque = deque(maxlen=EVENT_KEEP)
        self.event_id = 0
        self.seq = 0
        self.subscribers: list[queue.Queue] = []
        self.log = Recorder(store.root / "logs")
        self.last_run_save = 0.0
        self.map_job: dict | None = None
        self.leaving: int | None = None          # waypoint just reached, still inside its bubble
        self.smoother: PositionSmoother | None = None
        self._smoothing_changed()
        self._stop = threading.Event()
        threading.Thread(target=self._heartbeat, daemon=True, name="heartbeat").start()

    # ================================================================ persistence
    def _course_changed(self):
        b = self.course["boundary"]
        self.origin = (b["center_lat"], b["center_lon"])
        self.wp_local = [(*nav.to_local(*self.origin, w["lat"], w["lon"]), w["alt"]) for w in self.course["waypoints"]]

    def _smoothing_changed(self):
        """Rebuild (and so restart) the smoother after its settings or the local frame change."""
        sm = self.settings["smoothing"]
        self.smoother = PositionSmoother(self.origin, float(sm["horizontal_s"]), float(sm["vertical_s"]),
                                         MAX_SEGMENT_GAP) if sm["enabled"] else None

    def _blank_entry(self, w):
        return {"key": list(_wp_key(w)), "status": "pending", "how": None, "at": None, "closest": None}

    def _load_run(self) -> dict:
        run = self.store.load("run.json", None)
        wps = self.course["waypoints"]
        if not run or len(run.get("waypoints", [])) != len(wps) or any(
                tuple(e.get("key", ())) != _wp_key(w) for e, w in zip(run["waypoints"], wps)):
            run = {"started": time.time(), "waypoints": [self._blank_entry(w) for w in wps]}
        return run

    def _save_run(self):
        self.store.save("run.json", self.run)
        self.last_run_save = time.time()

    def _home_changed(self):
        """The start point in use: the one taken from the GPS, else the course's default."""
        if self.measured_home:
            self.home = self.measured_home
        else:
            self.home = dict(self.course["start"], set_at=None, default=True)

    def _load_home(self):
        h = self.store.load("home.json", None)
        if h and time.time() - h.get("set_at", 0) < HOME_KEEP_HOURS * 3600:
            return h
        return None

    # ================================================================ derived
    def active_index(self) -> int | None:
        for i, e in enumerate(self.run["waypoints"]):
            if e["status"] == "pending":
                return i
        return None

    def target_for_sim(self):
        """What the simulator flies at: ``(waypoint, start_alt, finished)``.

        ``waypoint`` is the active one as (lat, lon, height), or the last one once the
        course is finished (``finished`` True; the simulator then circles it), or None
        when there are no waypoints. ``start_alt`` is the start point's GPS altitude
        (None until one is set), so the simulator holds heights above *this app's*
        start point, as a pilot following the screen would, even after it is moved."""
        with self.lock:
            start_alt = self.home["alt"] if self.home else None
            wps = self.course["waypoints"]
            if not wps:
                return None, start_alt, True
            i = self.active_index()
            w = wps[-1] if i is None else wps[i]
            return (w["lat"], w["lon"], w["alt"]), start_alt, i is None

    # ================================================================ events
    def _event(self, kind: str, text: str, **extra):
        self.event_id += 1
        ev = {"id": self.event_id, "kind": kind, "text": text, "at": time.time(), **extra}
        self.events.append(ev)
        self.log.write({"wall_time": f"{time.time():.3f}", "event": text})
        return ev

    # ================================================================ GPS input
    def on_status(self, text: str):
        with self.lock:
            self.source_status = text
        self.publish()

    def on_packet(self):
        with self.lock:
            self.packet_times.append(time.time())

    def on_fix(self, fx: Fix):
        with self.lock:
            self.last_fix = fx
            self.recv_times.append(fx.received)
            row = {
                "time": f"{fx.time:.3f}", "fix": fx.fix, "NumSat": fx.sats, "latitude": fx.lat, "longitude": fx.lon,
                "altitude": fx.alt, "speed": fx.speed, "ground_course": fx.course, "covariance": fx.hdop2,
                "wall_time": f"{fx.received:.3f}",
            }
            if not fx.usable:
                self.local = None
                self.steer = None
                if self.smoother:
                    self.smoother.reset()
                self.log.write(row)
            else:
                pos = fx
                if self.smoother:
                    pos = self.smoother.update(fx)
                    row.update(smooth_latitude=pos.lat, smooth_longitude=pos.lon, smooth_altitude=f"{pos.alt:.3f}")
                self._process(pos, row, raw=fx)
                self.log.write(row)
        self.publish()

    def _process(self, fx: Fix, row: dict, raw: Fix | None = None):
        """``fx`` is the (possibly smoothed) position to navigate with; ``raw`` the GPS fix as received."""
        # start point: averaged from the raw fixes, which is smoothing enough on the ground
        if self.home_samples is not None:
            self.home_samples.append(raw or fx)
            if len(self.home_samples) >= HOME_SAMPLES:
                s = self.home_samples
                self.measured_home = {
                    "lat": sum(f.lat for f in s) / len(s),
                    "lon": sum(f.lon for f in s) / len(s),
                    "alt": sum(f.alt for f in s) / len(s),
                    "set_at": time.time(),
                }
                self.home_samples = None
                self._home_changed()
                kind = self.source.kind if self.source else "none"
                if kind in ("sim", "replay"):
                    # only for this simulation or replay: never reused for a real flight
                    self.measured_home["from"] = kind
                else:
                    self.store.save("home.json", self.home)
                self._event("home", f"Start point set (altitude {self.home['alt']:.1f} m)")

        e, n = nav.to_local(*self.origin, fx.lat, fx.lon)
        u = fx.alt - self.home["alt"] if self.home else None
        self.local = {"e": e, "n": n, "u": u}
        self.trail.append((round(e, 2), round(n, 2)))
        row.update(east=f"{e:.2f}", north=f"{n:.2f}", height_above_start=None if u is None else f"{u:.2f}")

        b = self.course["boundary"]
        if b["enabled"]:
            self.boundary_value = nav.ellipse_value(b["center_lat"], b["center_lon"], b["semi_east"],
                                                    b["semi_north"], b["rotation_deg"], fx.lat, fx.lon)
            row["boundary"] = f"{self.boundary_value:.3f}"
        else:
            self.boundary_value = None
        self.height_above_start = u

        self.steer = None
        if u is None:
            self.prev_point = None
            return
        p1 = (e, n, u)
        p0 = None
        if self.prev_point and fx.received - self.prev_point[3] <= MAX_SEGMENT_GAP:
            p0 = self.prev_point[:3]
        self.prev_point = (e, n, u, fx.received)

        rh, rv = self.course["radius_h"], self.course["radius_v"]
        circle = self.course["circle_only"]
        # A waypoint completes on entering its bubble, but the aircraft usually gets
        # closer still; keep its closest approach updating until it leaves the bubble.
        if self.leaving is not None:
            entry = self.run["waypoints"][self.leaving]
            ap = nav.segment_approach(p0, p1, self.wp_local[self.leaving], rh, rv, circle)
            self._update_closest(entry, ap)
            if ap.bubble > 1.0 or entry["status"] != "done":
                self.leaving = None
                self._save_run()
        i = self.active_index()
        if i is not None:
            ap = nav.segment_approach(p0, p1, self.wp_local[i], rh, rv, circle)
            entry = self.run["waypoints"][i]
            self._update_closest(entry, ap)
            if ap.bubble <= 1.0:
                self.leaving = i
                entry.update(status="done", how="auto", at=time.time())
                name = self.course["waypoints"][i]["name"]
                self._event("reached", f"Reached {i + 1}: {name} (closest {entry['closest']['distance']:.1f} m)", wp=i)
                self._save_run()
                if self.active_index() is None:
                    self._event("finished", "Course complete")
            elif time.time() - self.last_run_save > 2.0:
                self._save_run()

        i = self.active_index()
        if i is not None:
            self.steer = nav.steering(p1, self.wp_local[i], math.degrees(fx.course), fx.speed,
                                      radius_v=rv, min_speed=self.settings["min_speed"], circle=circle)
            d = self.steer.distance_h if circle else self.steer.distance_3d
            row.update(active_wp=i + 1, distance_to_wp=f"{d:.2f}")

    def _ceiling(self) -> dict | None:
        b = self.course["boundary"]
        if not b["enabled"] or self.height_above_start is None:
            return None
        h, c = self.height_above_start, b["ceiling_m"]
        return {"height": h, "limit": c, "status": nav.ceiling_status(h, c)}

    @staticmethod
    def _update_closest(entry: dict, ap: nav.Approach):
        if entry["closest"] is None or ap.distance < entry["closest"]["distance"]:
            entry["closest"] = {"distance": ap.distance, "horizontal": ap.horizontal,
                                "vertical": ap.vertical, "at": time.time()}

    # ================================================================ user actions
    def set_course(self, course: dict, reset_start: bool = False):
        """``reset_start``: use the course's start point even if it did not change
        (Reset to default), dropping one taken with Set start here."""
        course = validate_course(course)
        with self.lock:
            old = {tuple(e["key"]): e for e in self.run["waypoints"]}
            new_start = reset_start or course["start"] != self.course["start"]
            self.course = course
            self.store.save("course.json", course)
            self._course_changed()
            self._smoothing_changed()   # the local frame may have moved
            if new_start:
                # a changed (or reset) default start point replaces one taken from the GPS
                self.measured_home = None
                try:
                    (self.store.root / "home.json").unlink()
                except FileNotFoundError:
                    pass
            self._home_changed()
            # keep progress of waypoints that did not move
            self.run["waypoints"] = [old.get(_wp_key(w)) or self._blank_entry(w) for w in course["waypoints"]]
            self.prev_point = None
            self.leaving = None
            self._save_run()
            self._event("course", f"Course saved: {course['name']} ({len(course['waypoints'])} waypoints)")
            if new_start:
                st = course["start"]
                self._event("home", f"Start point: course default ({st['lat']:.6f}, {st['lon']:.6f}, "
                                    f"ground {st['alt']:.1f} m)")
        self.publish()

    def mark(self, index: int, status: str):
        if status not in ("done", "pending", "skipped"):
            raise ValueError("status must be done, pending or skipped")
        with self.lock:
            if not 0 <= index < len(self.run["waypoints"]):
                raise ValueError("no such waypoint")
            entry = self.run["waypoints"][index]
            entry.update(status=status, how="manual" if status != "pending" else None,
                         at=time.time() if status != "pending" else None)
            word = {"done": "marked complete", "pending": "marked not complete", "skipped": "skipped"}[status]
            self._event("manual", f"Waypoint {index + 1} {word} by hand", wp=index)
            self.prev_point = None
            self._save_run()
        self.publish()

    def restart_run(self):
        with self.lock:
            self.run = {"started": time.time(), "waypoints": [self._blank_entry(w) for w in self.course["waypoints"]]}
            self.prev_point = None
            self.leaving = None
            self.trail.clear()
            self._save_run()
            self._event("restart", "Run restarted")
        self.publish()

    def start_recording(self):
        with self.lock:
            if not self.log.active:
                path = self.log.start()
                c = self.course
                self._event("record", f"Recording started: {path.name} (course {c['name']}, "
                                      f"bubble {c['radius_h']:g} m x {c['radius_v']:g} m)")
        self.publish()

    def stop_recording(self):
        with self.lock:
            if self.log.active:
                name = self.log.path.name
                self._event("record", f"Recording stopped: {name} ({self.log.rows} rows)")
                self.log.stop()
        self.publish()

    def history_files(self) -> list[Path]:
        with self.lock:
            return self.log.files()

    def clear_history(self):
        """Delete every recording (except one in progress), the map track and the event list."""
        with self.lock:
            current = self.log.path if self.log.active else None
            for p in self.log.files():
                if p != current:
                    p.unlink(missing_ok=True)
            self.trail.clear()
            self.events.clear()
            self._event("clear", "History cleared" + (" (the recording in progress was kept)" if current else ""))
        self.publish()

    def set_home_here(self):
        with self.lock:
            self.home_samples = []
            self.prev_point = None
            self._event("home", "Setting start point: hold the aircraft still for 2 s")
        self.publish()

    def update_settings(self, patch: dict):
        allowed = {"min_speed", "stale_after", "chime", "theme", "map", "flash_on_reach", "flash_seconds", "smoothing"}
        if "smoothing" in patch:
            patch = {**patch, "smoothing": _check_smoothing(patch["smoothing"], self.settings["smoothing"])}
        if "flash_seconds" in patch:
            try:
                secs = float(patch["flash_seconds"])
            except (TypeError, ValueError):
                raise ValueError("flash time must be a number of seconds") from None
            if not 0.2 <= secs <= 30:
                raise ValueError("flash time must be between 0.2 and 30 seconds")
            patch = {**patch, "flash_seconds": secs}
        if "flash_on_reach" in patch:
            patch = {**patch, "flash_on_reach": bool(patch["flash_on_reach"])}
        with self.lock:
            for k, v in patch.items():
                if k in allowed:
                    self.settings[k] = v
            self.store.save("settings.json", self.settings)
            if "smoothing" in patch:
                self._smoothing_changed()
                self._event("smoothing", _describe_smoothing(self.settings["smoothing"]))
        self.publish()

    # ================================================================ sources
    def set_source(self, kind: str, **kw):
        with self.lock:
            if self.source:
                self.source.stop()
                self.source = None
            self.last_fix = None
            self.local = None
            self.steer = None
            self.prev_point = None
            self.boundary_value = None
            self.height_above_start = None
            if self.measured_home and self.measured_home.get("from") in ("sim", "replay"):
                self.measured_home = self._load_home()   # back to the saved or default start point
                self._home_changed()
            self.recv_times.clear()
            self.packet_times.clear()
            self.source_started = None
            if self.smoother:
                self.smoother.reset()
            if kind == "serial":
                port = kw["port"]
                baud = int(kw.get("baudrate") or 57600)
                self.source = SerialSource(self.on_fix, self.on_status, port, baud)
                self.settings["source"].update(kind="serial", port=port, baudrate=baud)
                self.store.save("settings.json", self.settings)
            elif kind == "replay":
                self.source = ReplaySource(self.on_fix, self.on_status, kw["path"], kw["name"], kw.get("speed", 1.0))
                self.home_samples = []   # recorded flights start on the ground
            elif kind == "sim":
                lat, lon = (self.home["lat"], self.home["lon"]) if self.home else self.origin
                self.source = SimSource(self.on_fix, self.on_status, lat, lon, self.target_for_sim)
                self.home_samples = []
            elif kind == "none":
                self.source_status = "GPS source stopped"
            else:
                raise ValueError(f"unknown source {kind}")
            if self.source:
                self.source_status = f"Starting {self.source.describe()}"
                self._event("source", f"GPS source: {self.source.describe()}")
                self.source.on_packet = self.on_packet
                self.source_started = time.time()
                self.source.start()
        self.publish()

    def shutdown(self):
        self._stop.set()
        with self.lock:
            if self.source:
                self.source.stop()
            self.log.stop()

    # ================================================================ output
    def snapshot(self, full: bool = False) -> dict:
        with self.lock:
            fx = self.last_fix
            rate = None
            if len(self.recv_times) >= 3:
                span = self.recv_times[-1] - self.recv_times[0]
                if span > 0:
                    rate = (len(self.recv_times) - 1) / span
            now = time.time()
            window = min(PACKET_WINDOW, now - self.source_started) if self.source_started else 0.0
            recent = sum(1 for t in self.packet_times if t > now - PACKET_WINDOW)
            radio = {
                "last": self.packet_times[-1] if self.packet_times else None,
                "rate": recent / window if window >= 0.5 else None,
                "count": recent,
            }
            s = self.steer
            i = self.active_index()
            snap = {
                "seq": self.seq,
                "now": time.time(),
                "source": {
                    "kind": self.source.kind if self.source else "none",
                    "describe": self.source.describe() if self.source else "none",
                    "status": self.source_status,
                },
                "radio": radio,
                "gps": None if fx is None else {
                    "received": fx.received, "fix": fx.fix and fx.usable, "sats": fx.sats,
                    "hdop": math.sqrt(fx.hdop2) if fx.hdop2 == fx.hdop2 and fx.hdop2 >= 0 else None,
                    "lat": _f(fx.lat), "lon": _f(fx.lon), "speed": _f(fx.speed),
                    "course": _f(math.degrees(fx.course) % 360.0), "rate": rate,
                },
                "local": self.local,
                "home": {
                    "set": self.home is not None and self.home_samples is None,
                    "default": self.measured_home is None,
                    "setting": self.home_samples is not None,
                    "samples": len(self.home_samples) if self.home_samples is not None else 0,
                    "needed": HOME_SAMPLES,
                    "set_at": self.home["set_at"] if self.home else None,
                    "lat": self.home["lat"] if self.home else None,
                    "lon": self.home["lon"] if self.home else None,
                },
                "boundary": None if self.boundary_value is None else {
                    "value": self.boundary_value,
                    "status": nav.boundary_status(self.boundary_value, self.course["boundary"]["warn_at"]),
                },
                "ceiling": self._ceiling(),
                "active": i,
                "steer": None if s is None else s.__dict__,
                "course": self.course,
                "origin": self.origin,
                "wp_local": self.wp_local,
                "run": self.run,
                "events": list(self.events)[-10:],
                "settings": self.settings,
                "map_job": self.map_job,
                "recording": {
                    "active": self.log.active,
                    "started": self.log.started,
                    "file": self.log.path.name if self.log.active else None,
                    "rows": self.log.rows,
                },
                "history": [p.name for p in self.log.files()],
            }
            if full:
                snap["trail"] = list(self.trail)
            return snap

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=5)
        with self.lock:
            self.subscribers.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.subscribers:
                self.subscribers.remove(q)

    def publish(self):
        with self.lock:
            self.seq += 1
            snap = self.snapshot()
            subs = list(self.subscribers)
        for q in subs:
            try:
                q.put_nowait(snap)
            except queue.Full:
                # a slow tab: drop its oldest update, it only needs the newest
                try:
                    q.get_nowait()
                    q.put_nowait(snap)
                except (queue.Empty, queue.Full):
                    pass

    def _heartbeat(self):
        """Keep tabs updating (and showing 'no data') when no fixes arrive."""
        while not self._stop.wait(1.0):
            fx = self.last_fix
            if fx is None or time.time() - fx.received > 0.9:
                self.publish()


def _check_smoothing(new, old: dict) -> dict:
    if not isinstance(new, dict):
        raise ValueError("smoothing settings must be an object")
    out = {**old, **{k: v for k, v in new.items() if k in old}}
    out["enabled"] = bool(out["enabled"])
    for key, what in (("horizontal_s", "horizontal"), ("vertical_s", "vertical")):
        try:
            v = float(out[key])
        except (TypeError, ValueError):
            raise ValueError(f"{what} smoothing time must be a number of seconds") from None
        if not 0 <= v <= 10:
            raise ValueError(f"{what} smoothing time must be between 0 and 10 seconds")
        out[key] = v
    return out


def _describe_smoothing(sm: dict) -> str:
    if not sm["enabled"]:
        return "GPS smoothing off"
    return f"GPS smoothing on: horizontal {sm['horizontal_s']:g} s, vertical {sm['vertical_s']:g} s"


def _f(x):
    return None if x is None or (isinstance(x, float) and math.isnan(x)) else x
