"""Raw measurements (not forecasts) for the session log, each with its own timestamp.

  beach: NDBC station at Sandy Hook (SDHN4): wind, gust, air and water temp, every 6 min
  buoy:  NDBC wave buoy (44065, New York Harbor Entrance): waves/swell, about every 30 min
  air:   nearest NWS station: temp, sky, rain, wind, roughly hourly
  tide:  NOAA CO-OPS measured water level (ft above MLLW), every 6 min

Every fetcher returns {epoch_seconds: {field: value}} for readings newer than `since`.
NDBC files hold 45 days, newest first, so we stop reading once we're past `since`
instead of downloading the whole file every time.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import requests

from . import noaa
from .history import NWS, UA, _val, apparent_f

NDBC = "https://www.ndbc.noaa.gov/data/realtime2"
MS_MPH, M_FT = 2.23694, 3.28084
COMPASS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
           "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]


def _num(v, mul=1.0, add=0.0):
    try:
        return round(float(v) * mul + add, 2)
    except (TypeError, ValueError):      # "MM" = missing
        return None


def _deg(v):
    if v in COMPASS:
        return COMPASS.index(v) * 22.5
    return _num(v)


def parse_ndbc(lines, since):
    """Rows of an NDBC realtime2 file as [(epoch, {column: text})], newer than `since`."""
    head, out = None, []
    for line in lines:
        if not line.strip():
            continue
        if line.startswith("#"):
            head = head or line.lstrip("#").split()
            continue
        cells = line.split()
        if not head or len(cells) < 6:
            continue
        try:
            ts = int(datetime(*map(int, cells[:5]), tzinfo=timezone.utc).timestamp())
        except ValueError:
            continue
        if ts < since:
            break
        out.append((ts, dict(zip(head[5:], cells[5:]))))
    return out


def _ndbc(name, since, session=None, timeout=20):
    s = session or requests
    with s.get(f"{NDBC}/{name}", stream=True, timeout=timeout, headers={"User-Agent": UA}) as r:
        r.raise_for_status()
        r.encoding = r.encoding or "utf-8"
        return parse_ndbc(r.iter_lines(decode_unicode=True), since)


def _tidy(recs):
    """Drop missing fields, then readings with nothing left."""
    out = {t: {k: v for k, v in r.items() if v is not None} for t, r in recs.items()}
    return {t: r for t, r in out.items() if r}


def fetch_beach(station, since, session=None):
    return _tidy({t: {
        "wind": _num(c.get("WSPD"), MS_MPH), "gust": _num(c.get("GST"), MS_MPH), "dir": _deg(c.get("WDIR")),
        "air": _num(c.get("ATMP"), 1.8, 32), "water": _num(c.get("WTMP"), 1.8, 32),
    } for t, c in _ndbc(f"{station}.txt", since, session)})


def fetch_buoy(buoy, since, session=None):
    out = {}
    for t, c in _ndbc(f"{buoy}.txt", since, session):
        out[t] = {"wave": _num(c.get("WVHT"), M_FT), "period": _num(c.get("DPD")),
                  "wave_dir": _deg(c.get("MWD")), "water": _num(c.get("WTMP"), 1.8, 32)}
    try:   # swell / wind-wave split; the plain file above is enough on its own
        for t, c in _ndbc(f"{buoy}.spec", since, session):
            rec = {"wave": _num(c.get("WVHT"), M_FT), "swell": _num(c.get("SwH"), M_FT),
                   "swell_period": _num(c.get("SwP")), "swell_dir": _deg(c.get("SwD")),
                   "wind_wave": _num(c.get("WWH"), M_FT)}
            out.setdefault(t, {}).update({k: v for k, v in rec.items() if v is not None})
    except requests.RequestException:
        pass
    return _tidy(out)


def fetch_air(station, since, session=None, timeout=20):
    s = session or requests
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    features, end = [], None
    for _ in range(6):      # newest first, at most 500 per reply; page back until `since`
        r = s.get(f"{NWS}/stations/{station}/observations", timeout=timeout,
                  params={"start": iso(since), **({"end": iso(end)} if end else {})},
                  headers={"User-Agent": UA, "Accept": "application/geo+json"})
        r.raise_for_status()
        page = r.json().get("features", [])
        features += page
        if len(page) < 500:
            break
        end = min(int(datetime.fromisoformat(f["properties"]["timestamp"].replace("Z", "+00:00")).timestamp())
                  for f in page) - 1
    out = {}
    for f in features:
        p = f.get("properties", {})
        try:
            ts = int(datetime.fromisoformat(p["timestamp"].replace("Z", "+00:00")).timestamp())
        except (KeyError, ValueError):
            continue
        temp, wind = _val(p.get("temperature"), "temp"), _val(p.get("windSpeed"), "speed")
        rh = (p.get("relativeHumidity") or {}).get("value")
        rec = {"air": temp, "feels": apparent_f(temp, rh, wind), "wind": wind,
               "gust": _val(p.get("windGust"), "speed"), "dir": (p.get("windDirection") or {}).get("value"),
               "rain": _val(p.get("precipitationLastHour"), "precip")}
        rec = {k: None if v is None else round(v, 2) for k, v in rec.items()}
        rec["sky"] = p.get("textDescription") or None
        out[ts] = rec
    return _tidy(out)


def _coops(station, product, since, until, session=None, **extra):
    fmt = "%Y%m%d %H:%M"
    j = noaa._get({"station": station, "product": product, "datum": "MLLW", "time_zone": "gmt",
                   "begin_date": datetime.fromtimestamp(since, timezone.utc).strftime(fmt),
                   "end_date": datetime.fromtimestamp(until, timezone.utc).strftime(fmt), **extra}, session)
    stamp = lambda t: int(datetime.strptime(t, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())
    return [(stamp(x["t"]), x) for x in j.get("data") or j.get("predictions") or []]


def fetch_tide(station, since, now, session=None):
    return _tidy({t: {"level": _num(x.get("v"))} for t, x in _coops(station, "water_level", since, now, session)})


def fetch_tide_events(station, since, now, session=None):
    """Predicted high/low times around the logged period: {epoch: {ft, type}}."""
    pad = int(timedelta(hours=13).total_seconds())
    return {t: {"ft": _num(x.get("v")), "type": x.get("type", "")[:1]}
            for t, x in _coops(station, "predictions", since - pad, now + pad, session, interval="hilo")}
