"""Session log: keep a rolling day of measurements, and save the ones worth keeping.

  data/observations.json  rolling log of raw readings; old ones are dropped
  data/sessions.json      recorded sessions, kept until deleted on the /log page

Both are gitignored, so the Pi's auto-update never touches them. Buoy and NWS
readings are published late, so a session recorded right afterwards keeps filling in
from the log for SETTLE_H hours after it ended.
"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from datetime import datetime

from .activities.base import compass, mean_dir
from .activities.surf import Surf

log = logging.getLogger("wxdash.sessions")
MAX_SESSION_H = 12
SETTLE_H = 3
NEAREST_S = 75 * 60      # with no reading inside a session, use the closest one this near
SOURCES = ("beach", "buoy", "air", "tide")
WATER = ("surf", "sailing")


def window_text(hours):
    return f"{hours // 24} days" if hours >= 48 and hours % 24 == 0 else f"{hours} hours"


class SessionError(ValueError):
    pass


def _load(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _save(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ---------------- rolling log ----------------
class ObsLog:
    """fetchers: {source: fn(since, now) -> {epoch: {...}}}, plus "events" for high/low tides."""

    def __init__(self, path, fetchers, window_h=24):
        self.path, self.fetchers, self.window_h = path, fetchers, window_h
        self.keep_s = (window_h + MAX_SESSION_H + 2) * 3600   # a session may START before the window
        self._lock = threading.Lock()
        self._busy = threading.Lock()
        self.errors, self.collected_at = {}, 0.0
        try:
            raw = _load(path, {})
        except (ValueError, OSError):    # damaged file: the sources refill it
            raw = {}
        self.data = {k: {int(t): r for t, r in raw.get(k, {}).items()} for k in (*SOURCES, "events")}

    def collect(self, now=None, max_age=0):
        """Fetch whatever is new. One source failing doesn't stop the others."""
        with self._busy:
            if max_age and time.time() - self.collected_at < max_age:
                return
            now = int(now or time.time())
            oldest = now - self.keep_s
            for name, fetch in self.fetchers.items():
                have = self.data[name]
                # re-read the last 3 h too, since readings can be published late
                since = oldest if not have or name == "events" else max(oldest, max(have) - 3 * 3600)
                try:
                    new = fetch(since, now)
                    self.errors.pop(name, None)
                except Exception as ex:
                    log.warning("collect %s: %s", name, ex)
                    self.errors[name] = str(ex)[:200]
                    continue
                with self._lock:
                    for t, r in new.items():
                        have[t] = {**have.get(t, {}), **r}
            with self._lock:
                for name in self.data:
                    pad = 13 * 3600 if name == "events" else 0
                    self.data[name] = {t: r for t, r in sorted(self.data[name].items()) if t >= oldest - pad}
                self.collected_at = time.time()
                _save(self.path, self.data)

    def slice(self, a, b):
        """Readings from a to b per source; when a source has none, the nearest one."""
        out = {}
        with self._lock:
            for name in SOURCES:
                series = self.data[name]
                if name == "buoy":       # most buoy rows carry no waves; those are what matter
                    series = {t: r for t, r in series.items() if "wave" in r} or series
                rows = [{"t": t, **r} for t, r in series.items() if a <= t <= b]
                if not rows and series:
                    t = min(series, key=lambda x: max(a - x, x - b))
                    if max(a - t, t - b) <= NEAREST_S:
                        rows = [{"t": t, "nearest": True, **series[t]}]
                out[name] = rows
            ev = self.data["events"]
            before, after = [t for t in ev if t <= a], [t for t in ev if t > a]
            out["events"] = [{"t": t, **ev[t]} for t in ([max(before)] if before else []) + sorted(after)[:max(2, sum(t <= b for t in after) + 1)]]
        return out


# ---------------- what a session looked like ----------------
def _range(rows, key):
    v = [r[key] for r in rows if r.get(key) is not None]
    return None if not v else {"min": min(v), "max": max(v), "avg": round(sum(v) / len(v), 2),
                               "first": v[0], "last": v[-1]}


def tide_stage(events, a, b):
    """({"stage": "high to mid", "direction": "outgoing"}) for a session from a to b.

    Works from the predicted highs and lows either side, so wind pushing the water level
    up or down doesn't shift the stage. Low/high = bottom/top 30% of that tide's range,
    the same split the dashboard's surf scoring uses.
    """
    ev = sorted((e for e in events or [] if e.get("type") in ("H", "L")), key=lambda e: e["t"])

    def at(t):
        for p, n in zip(ev, ev[1:]):
            if p["t"] <= t <= n["t"] and p["type"] != n["type"]:
                up = (1 - math.cos(math.pi * (t - p["t"]) / (n["t"] - p["t"]))) / 2
                frac = up if n["type"] == "H" else 1 - up
                return ("low" if frac < 0.3 else "high" if frac > 0.7 else "mid",
                        "incoming" if n["type"] == "H" else "outgoing")
        return None

    edge = min(600, (b - a) // 4)        # a turn in the first or last few minutes doesn't count
    # every 5 minutes, so a stage passed through mid-session isn't missed
    seen = [x for x in map(at, [*range(a + edge, b - edge, 300), b - edge]) if x]
    if not seen:
        return {}
    steps = lambda i: [x[i] for k, x in enumerate(seen) if k == 0 or seen[k - 1][i] != x[i]]
    return {"stage": " to ".join(steps(0)), "direction": " then ".join(steps(1))}


def summarize(readings, kind, place, start, end):
    """Condense the raw readings into the numbers worth comparing between sessions."""
    beach, air = readings["beach"], readings["air"]
    # Beach station for water sports, NWS station on land; the other fills any gap.
    order = [("beach", beach), ("air", air)] if kind in WATER else [("air", air), ("beach", beach)]

    def pick(key):
        for name, rows in order:
            r = _range(rows, key)
            if r:
                return r, name, rows
        return None, None, []

    wind, wind_src, wrows = pick("wind")
    if wind:
        rows = [r for r in wrows if r.get("dir") is not None and r.get("wind") is not None]
        d = mean_dir([r["dir"] for r in rows], [max(r["wind"], 0.1) for r in rows]) if rows else None
        wind.update(dir=None if d is None else round(d), compass=None if d is None else compass(d),
                    gust=(_range(wrows, "gust") or {}).get("max"), source=wind_src)
        if kind == "surf" and d is not None and place.get("facing") is not None:
            wind["kind"] = Surf(place=place).wind_kind(d)
    buoy = readings["buoy"]
    swell_dirs = [r["swell_dir"] for r in buoy if r.get("swell_dir") is not None]
    wave_dirs = [r["wave_dir"] for r in buoy if r.get("wave_dir") is not None]
    dirs = swell_dirs or wave_dirs
    tide = _range(readings["tide"], "level")
    if tide:
        change = tide["last"] - tide["first"]
        ev = readings.get("events") or []
        if abs(change) >= 0.1:
            tide["trend"] = "rising" if change > 0 else "falling"
        elif len(ev) > 1:                # short session or single reading: go by the next high/low
            nxt = next((e for e in ev if e["t"] > readings["tide"][0]["t"]), None)
            tide["trend"] = None if not nxt else "rising" if nxt["type"] == "H" else "falling"
        tide["direction"] = {"rising": "incoming", "falling": "outgoing"}.get(tide.get("trend"))
        tide.update(tide_stage(ev, start, end))
    skies = [r["sky"] for r in air if r.get("sky")]
    rain = _range(air, "rain")
    return {
        "wind": wind, "air": pick("air")[0], "feels": _range(air, "feels"),
        "water": _range(beach, "water") or _range(buoy, "water"),
        "waves": _range(buoy, "wave"), "swell": _range(buoy, "swell"),
        "period": _range(buoy, "swell_period") or _range(buoy, "period"),
        "swell_dir": compass(mean_dir(dirs)) if dirs else None,
        "tide": tide, "sky": max(skies, key=skies.count) if skies else None,
        "rain": rain["max"] if rain else None,
    }


# ---------------- saved sessions ----------------
class Sessions:
    def __init__(self, path, obs, get_place):
        self.path, self.obs, self.get_place = path, obs, get_place
        self._lock = threading.Lock()

    def _read(self):
        # A damaged file raises instead of looking empty, so a save can't wipe the log.
        return _load(self.path, {"sessions": []})

    def all(self):
        with self._lock:
            rows = self._read()["sessions"]
        for s in rows:       # from the saved readings, so older sessions get newer stats too
            s["summary"] = summarize(s["readings"], s["activity"], s["place"], s["start"], s["end"])
        return sorted(rows, key=lambda s: -s["start"])

    def _fill(self, s, now):
        old, new = s.get("readings", {}), self.obs.slice(s["start"], s["end"])
        # never trade saved readings for nothing if the log has lost them since
        s["readings"] = {k: rows or old.get(k, []) for k, rows in new.items()}
        s["summary"] = summarize(s["readings"], s["activity"], s["place"], s["start"], s["end"])
        s["settling"] = now < s["end"] + SETTLE_H * 3600

    def record(self, req, kinds, now=None):
        now = int(now or time.time())
        kind = req.get("activity")
        if kind not in kinds:
            raise SessionError("Pick an activity")
        try:
            a, b = (int(datetime.fromisoformat(str(req[k]).replace("Z", "+00:00")).timestamp())
                    for k in ("start", "end"))
        except (KeyError, ValueError):
            raise SessionError("Pick a start and end time")
        if b <= a:
            raise SessionError("The end has to be after the start")
        if b - a > MAX_SESSION_H * 3600:
            raise SessionError(f"Sessions can be up to {MAX_SESSION_H} hours")
        if b > now + 60:
            raise SessionError("That session hasn't finished yet")
        if b < now - self.obs.window_h * 3600:
            raise SessionError(f"Only the last {window_text(self.obs.window_h)} are kept, and that session ended before then")
        key = req.get("location") or "home"
        try:
            place = self.get_place(key)
        except KeyError:
            raise SessionError("Unknown place")
        s = {"id": uuid.uuid4().hex[:8], "activity": kind, "start": a, "end": b, "recorded": now,
             "location": key, "place": {k: place.get(k) for k in ("name", "facing") if place.get(k) is not None},
             "notes": str(req.get("notes") or "").strip()[:4000]}
        self._fill(s, now)
        if not any(s["readings"][k] for k in SOURCES):
            why = "; ".join(f"{k}: {v}" for k, v in self.obs.errors.items())
            raise SessionError("No measurements are stored for that time" + (f" ({why})" if why else ""))
        with self._lock:
            d = self._read()
            d["sessions"].append(s)
            _save(self.path, d)
        return s

    def set_notes(self, sid, notes):
        with self._lock:
            d = self._read()
            s = next((x for x in d["sessions"] if x["id"] == sid), None)
            if not s:
                raise KeyError(sid)
            s["notes"] = str(notes or "").strip()[:4000]
            _save(self.path, d)
            return s

    def delete(self, sid):
        with self._lock:
            d = self._read()
            left = [x for x in d["sessions"] if x["id"] != sid]
            if len(left) == len(d["sessions"]):
                raise KeyError(sid)
            _save(self.path, {**d, "sessions": left})

    def settle(self, now=None):
        """Add late-arriving readings to recently recorded sessions."""
        now = int(now or time.time())
        with self._lock:
            d = self._read()
            todo = [s for s in d["sessions"] if s.get("settling")]
            for s in todo:
                if s["start"] >= now - self.obs.keep_s:
                    self._fill(s, now)
                else:                    # the Pi was off; the log has moved on, keep what was saved
                    s["settling"] = False
            if todo:
                _save(self.path, d)


def run_collector(get_sessions, interval=900):
    """Background loop: top up the rolling log every 15 minutes."""
    while True:
        try:
            s = get_sessions()
            s.obs.collect()
            s.settle()
        except Exception:
            log.exception("collector")
        time.sleep(interval)
