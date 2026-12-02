"""Optional smoothing of GPS positions, tuned separately for horizontal and vertical.

Each axis (east, north, altitude) runs a critically damped alpha-beta (g-h)
filter: it tracks position *and* velocity, so in straight, steady flight it
follows the aircraft with no lag, unlike a moving average, which trails a 14 m/s
aircraft by 7 m per half-second of averaging. It still lags a little in turns
and climbs, more the longer the response time.

The single tuning knob per axis is the response time ``tau`` in seconds: how
long the filter takes to believe a change. 0 means no smoothing. The gains are
the critically damped ones, g = 1 - theta^2 and h = (1 - theta)^2 with
theta = exp(-dt / tau), recomputed for every fix so uneven fix spacing is fine.
"""

from __future__ import annotations

import math
from dataclasses import replace

from . import nav
from .sources import Fix


class AlphaBeta:
    """Critically damped alpha-beta filter for one axis."""

    def __init__(self, tau: float):
        self.tau = tau
        self.x: float | None = None
        self.v = 0.0

    def reset(self, x: float, v: float = 0.0) -> None:
        self.x, self.v = x, v

    def update(self, z: float, dt: float) -> float:
        if self.x is None or self.tau <= 0 or dt <= 0:
            if self.x is not None and dt > 0:
                self.v = (z - self.x) / dt
            self.x = z
            return z
        theta = math.exp(-dt / self.tau)
        g, h = 1.0 - theta * theta, (1.0 - theta) ** 2
        pred = self.x + self.v * dt
        r = z - pred
        self.x = pred + g * r
        self.v += h * r / dt
        return self.x


class PositionSmoother:
    """Smooths a stream of fixes. Works in a local east/north frame about ``origin``."""

    def __init__(self, origin: tuple[float, float], horizontal_s: float, vertical_s: float, max_gap: float):
        self.origin = origin
        self.max_gap = max_gap
        self.e, self.n = AlphaBeta(horizontal_s), AlphaBeta(horizontal_s)
        self.u = AlphaBeta(vertical_s)
        self.last_t: float | None = None

    def reset(self) -> None:
        self.last_t = None

    def update(self, fx: Fix) -> Fix:
        e, n = nav.to_local(*self.origin, fx.lat, fx.lon)
        t = fx.time   # the source's own clock, so a replay at 5x is smoothed the same as live
        if self.last_t is None or not 0 < t - self.last_t <= self.max_gap:
            # (re)start on this fix, with the GPS's own ground velocity so a filter
            # started in flight does not first have to learn the aircraft is moving
            ve, vn = fx.speed * math.sin(fx.course), fx.speed * math.cos(fx.course)
            if math.isnan(ve) or math.isnan(vn):
                ve = vn = 0.0
            self.e.reset(e, ve)
            self.n.reset(n, vn)
            self.u.reset(fx.alt, 0.0)
            self.last_t = t
            return fx
        dt = t - self.last_t
        self.last_t = t
        se, sn, su = self.e.update(e, dt), self.n.update(n, dt), self.u.update(fx.alt, dt)
        lat, lon = nav.from_local(*self.origin, se, sn)
        return replace(fx, lat=lat, lon=lon, alt=su)
