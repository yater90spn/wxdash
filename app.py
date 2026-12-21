#!/usr/bin/env python3
"""wxdash server.

  python3 app.py                 # live data, http://0.0.0.0:8080  (planner at /plan, sessions at /log)
  python3 app.py --demo          # synthetic data, no network needed
  python3 app.py --print         # print the cards to the terminal and exit
"""
import argparse
import json
import logging
import os
import socket
import subprocess
from datetime import datetime
from functools import partial
from math import cos, hypot, radians

import requests
from flask import Flask, jsonify, request, send_from_directory

from wxdash import display
from wxdash.activities import REGISTRY
from wxdash.engine import Engine, load_config
from wxdash.sessions import ObsLog, SessionError, Sessions, run_collector, window_text
from wxdash.store import Store, ValidationError

HERE = os.path.dirname(os.path.abspath(__file__))
GEOCODE_URL = "https://geocoding-api.open-meteo.com/v1/search"

# What the planner offers. Order = order in the dropdown.
ACTIVITIES = [
    {"kind": "spectator", "label": "Outdoor event / game", "hint": "Sitting or standing outside: games, practices, events"},
    {"kind": "surf", "label": "Surfing", "hint": "Needs a surf spot (a place with a beach direction)"},
    {"kind": "sailing", "label": "Sailing", "hint": "Wind in knots, gusts, waves"},
    {"kind": "running", "label": "Running", "hint": "Dress for +15°F; humidity matters"},
    {"kind": "yardwork", "label": "Yard work", "hint": "Pick a task: wet grass, wind and rain matter differently",
     "tasks": ["general", "mow", "leaves", "spray", "plant"]},
]


def code_version():
    """Git commit of the running code; the page reloads itself when this changes."""
    try:
        return subprocess.run(["git", "-C", HERE, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=5).stdout.strip() or "dev"
    except Exception:
        return "dev"


VERSION = code_version()


def slim(card):
    return {k: card[k] for k in ("day", "date", "when", "score", "score_label", "verdict",
                                 "lines", "advice", "advice_label", "location", "confidence",
                                 "hourly", "start", "end") if k in card}


def create_app(config_path, demo=False, data_path=None):
    app = Flask(__name__, static_folder=None)
    store = Store(data_path or os.path.join(HERE, "data", "plans.json"))
    state = {"engine": Engine(load_config(config_path), demo=demo, store=store),
             "mtime": os.path.getmtime(config_path)}

    def engine():
        # Hot-reload config.yaml when it changes.
        m = os.path.getmtime(config_path)
        if m != state["mtime"]:
            state["engine"] = Engine(load_config(config_path), demo=demo, store=store)
            state["mtime"] = m
        return state["engine"]

    # Screen on/off schedule (runs in the background for the life of the server)
    import threading
    threading.Thread(target=display.run_schedule, daemon=True,
                     args=(lambda: store.load()["display"].get("on_hours"), lambda: engine().tz, demo),
                     kwargs={"get_bright": lambda: store.load()["display"]["bright"]}).start()

    # Session log: rolling day of measurements + the sessions saved from it
    data_dir = os.path.dirname(os.path.abspath(store.path))

    def fetchers():
        from wxdash.demo import fake_observed
        from wxdash.sources import history, observed

        def live(name, since, now):
            e = engine()
            cfg, http = e.cfg, e.session
            if name == "beach":
                return observed.fetch_beach(cfg.get("beach_station", "SDHN4"), since, http)
            if name == "buoy":
                return observed.fetch_buoy(str(cfg.get("wave_buoy", "44065")), since, http)
            if name == "air":
                home = e._place(cfg.get("home", "home"))
                sid = cfg.get("obs_station") or history.find_station(home["lat"], home["lon"], http)[0]
                return observed.fetch_air(sid, since, http)
            tide = str(cfg.get("tide_station", "8531680"))
            get = observed.fetch_tide if name == "tide" else observed.fetch_tide_events
            return get(tide, since, now, http)

        return {n: partial(fake_observed if demo else live, n) for n in ("beach", "buoy", "air", "tide", "events")}

    sessions = Sessions(os.path.join(data_dir, "sessions.json"),
                        ObsLog(os.path.join(data_dir, "observations.json"), fetchers(),
                               int(engine().cfg.get("record_window_hours", 24))),
                        lambda key: engine()._place(key))
    threading.Thread(target=run_collector, args=(lambda: sessions,), daemon=True).start()

    def power_state():
        st = display.state()
        if demo:
            st["dim_available"] = True
        return st

    def err(msg, code=400):
        return jsonify({"error": msg}), code

    def body():
        return request.get_json(silent=True) or {}

    # ---------- pages ----------
    @app.get("/")
    def index():
        return send_from_directory(os.path.join(HERE, "static"), "index.html")

    @app.get("/plan")
    def planner_page():
        return send_from_directory(os.path.join(HERE, "static"), "plan.html")

    @app.get("/log")
    def log_page():
        return send_from_directory(os.path.join(HERE, "static"), "log.html")

    # ---------- app icon / home-screen shortcut ----------
    @app.get("/manifest.webmanifest")
    def manifest():
        return send_from_directory(os.path.join(HERE, "static"), "manifest.webmanifest",
                                   mimetype="application/manifest+json")

    @app.get("/icons/<path:name>")
    def icons(name):
        return send_from_directory(os.path.join(HERE, "static", "icons"), name, max_age=86400)

    @app.get("/apple-touch-icon.png")
    @app.get("/apple-touch-icon-precomposed.png")
    def apple_icon():
        return send_from_directory(os.path.join(HERE, "static", "icons"), "apple-touch-icon.png")

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(os.path.join(HERE, "static", "icons"), "favicon-32.png", mimetype="image/png")

    # ---------- dashboard ----------
    @app.get("/api/version")
    def version():
        return jsonify({"version": VERSION, "plans_rev": store.revision(),
                        "screen_on": display.quick()["on"], "dimmed": display.quick()["dimmed"]})

    @app.get("/api/dashboard")
    def dashboard():
        try:
            port = request.host.rsplit(":", 1)[-1] if ":" in request.host else "80"
            planner_url = f"{socket.gethostname()}.local:{port}/plan"
            return jsonify({**engine().dashboard(), "version": VERSION, "planner_url": planner_url,
                            "quick": quick_buttons(store.load()),
                            "display": {**store.load()["display"], "power": power_state()}})
        except Exception as e:
            logging.exception("dashboard failed")
            return err(str(e), 503)

    # ---------- planner ----------
    def location_list(e, data):
        cfg_locs = e.cfg.get("locations", {})
        out = []
        for k, v in e.locations(data).items():
            out.append({"key": k, "name": v.get("name", k), "custom": k not in cfg_locs,
                        "surf_spot": "facing" in v, "lat": v.get("lat"), "lon": v.get("lon")})
        return out

    def upcoming(e, plan, now, limit=3):
        occ, notes = [], []
        for d in e._dates(plan, now):
            card, why = e.card_for(plan, d, now)
            if card:
                occ.append(slim(card))
            elif why and plan.get("date"):
                notes.append(why)
            if len(occ) >= limit:
                break
        return occ, notes

    @app.get("/api/planner")
    def planner():
        e = engine()
        e.errors = []
        data = store.load()
        now = datetime.now(e.tz)
        plans = []
        for p in data["plans"]:
            occ, notes = upcoming(e, p, now)
            plans.append({**p, "upcoming": occ, "notes": notes})
        try:
            planned = e.build_cards(now, data)
            _, status = e.watch_scan(now, data, planned)
        except Exception as ex:
            logging.exception("watch scan failed")
            status = {}
            e.errors.append(str(ex))
        return jsonify({
            "plans": plans,
            "watches": data["watches"],
            "watch_status": status,
            "display": {**data["display"], "power": power_state()},
            "activities": ACTIVITIES,
            "locations": location_list(e, data),
            "lookahead_days": e.cfg.get("lookahead_days", 7),
            "forecast_days": e.cfg.get("forecast_days", 7),
            "today": now.date().isoformat(),
            "demo": demo,
            "errors": e.errors,
        })

    def clean(p):
        e = engine()
        return Store.clean_plan(p, set(REGISTRY), e.locations())

    @app.post("/api/rate")
    def rate():
        """Rate a plan without saving it (live preview while filling in the form)."""
        try:
            plan = clean(body())
        except ValidationError as ex:
            return err(str(ex))
        e = engine()
        now = datetime.now(e.tz)
        occ, notes = upcoming(e, plan, now, limit=7)
        if not occ and not notes:
            notes = [f"No matching days in the next {e.cfg.get('lookahead_days', 7)} days"]
        return jsonify({"upcoming": occ, "notes": notes})

    @app.post("/api/plans")
    def add_plan():
        try:
            return jsonify(store.add_plan(clean(body())))
        except ValidationError as ex:
            return err(str(ex))

    @app.put("/api/plans/<pid>")
    def update_plan(pid):
        try:
            return jsonify(store.update_plan(pid, clean(body())))
        except ValidationError as ex:
            return err(str(ex))
        except KeyError:
            return err("Plan not found", 404)

    @app.delete("/api/plans/<pid>")
    def delete_plan(pid):
        try:
            store.delete_plan(pid)
            return jsonify({"ok": True})
        except KeyError:
            return err("Plan not found", 404)

    @app.put("/api/watches/<kind>")
    def update_watch(kind):
        try:
            return jsonify(store.update_watch(kind, body(), engine().locations()))
        except (ValidationError, ValueError) as ex:
            return err(str(ex))

    # ---------- quick check ("what's it like if I go now?") ----------
    QUICK_LABELS = {"surf": "Surf", "sailing": "Sail", "running": "Run", "yardwork": "Yard"}

    def quick_buttons(data):
        return [{"kind": k, "label": QUICK_LABELS.get(k, k.title()), "location": w["location"]}
                for k in ("surf", "sailing", "running", "yardwork")
                if (w := data["watches"].get(k)) and w.get("enabled")]

    @app.get("/api/check/<kind>")
    def check(kind):
        e = engine()
        data = store.load()
        w = data["watches"].get(kind)
        if not w:
            return err("Not a watchable activity", 404)
        now = datetime.now(e.tz)
        try:
            hours = max(1, min(int(request.args.get("hours", 2)), 8))
            start = request.args.get("start")
            start = datetime.fromisoformat(start).astimezone(e.tz) if start else now
        except ValueError:
            return err("Bad start time or length")
        card, why = e.quick_check(kind, request.args.get("location") or w["location"], start, hours, now, data)
        if not card:
            return err(f"Can't rate that: {why}", 422)
        last = None
        try:
            last = e._cached_hours(w["location"])[-1]["time"].isoformat()
        except Exception:
            pass
        return jsonify({**card, "title": f"{QUICK_LABELS.get(kind, kind.title())} check",
                        "forecast_until": last})

    # ---------- session log ----------
    def record_options(data):
        """What the record form offers. Only places near home: the stations are local."""
        e = engine()
        locs = e.locations(data)
        home = locs[e.cfg.get("home", "home")]

        def miles(p):
            return hypot(p["lat"] - home["lat"], (p["lon"] - home["lon"]) * cos(radians(home["lat"]))) * 69

        return {
            "activities": [{"kind": a["kind"], "label": a["label"],
                            "location": (data["watches"].get(a["kind"]) or {}).get("location", e.cfg.get("home", "home"))}
                           for a in sorted(ACTIVITIES, key=lambda a: a["kind"] == "spectator")],
            "places": [{"key": k, "name": v.get("name", k)} for k, v in locs.items() if miles(v) <= 30],
            "window_hours": sessions.obs.window_h, "window_text": window_text(sessions.obs.window_h),
        }

    @app.get("/api/sessions")
    def list_sessions():
        try:
            rows = sessions.all()
        except ValueError:
            return err("The saved sessions file (data/sessions.json) can't be read", 500)
        return jsonify({"sessions": rows, "options": record_options(store.load()), "demo": demo,
                        "collected_at": sessions.obs.collected_at, "errors": sessions.obs.errors})

    @app.get("/api/sessions/options")
    def session_options():
        return jsonify(record_options(store.load()))

    @app.post("/api/sessions")
    def record_session():
        try:
            sessions.obs.collect(max_age=300)
            return jsonify(sessions.record(body(), set(REGISTRY)))
        except SessionError as ex:
            return err(str(ex))
        except ValueError:
            return err("The saved sessions file (data/sessions.json) can't be read", 500)

    @app.put("/api/sessions/<sid>")
    def session_notes(sid):
        try:
            return jsonify(sessions.set_notes(sid, body().get("notes")))
        except KeyError:
            return err("Session not found", 404)

    @app.delete("/api/sessions/<sid>")
    def delete_session(sid):
        try:
            sessions.delete(sid)
            return jsonify({"ok": True})
        except KeyError:
            return err("Session not found", 404)

    # ---------- display power ----------
    @app.get("/api/display")
    def get_display():
        return jsonify({**store.load()["display"], "power": power_state()})

    @app.put("/api/display")
    def put_display():
        try:
            store.update_display(body())
            return get_display()
        except (ValidationError, ValueError) as ex:
            return err(str(ex))

    @app.post("/api/display/brightness")
    def display_brightness():
        """level: "bright" | "dim" (uses saved levels) or a number 0-100 (preview)."""
        cfg = store.load()["display"]
        level = body().get("level", "bright")
        value = cfg["dim"] if level == "dim" else cfg["bright"] if level == "bright" else level
        try:
            display.set_brightness(value, dimmed=(level == "dim"), demo=demo)
            return get_display()
        except Exception as ex:
            return err(f"Couldn't change brightness: {ex}", 500)

    @app.post("/api/display/power")
    def display_power():
        on = bool(body().get("on", True))
        try:
            display.set_power(on, demo=demo)
            if on:   # coming back on: make sure it isn't still at the dim level
                try:
                    display.set_brightness(store.load()["display"]["bright"], dimmed=False, demo=demo)
                except Exception:
                    pass
            return get_display()
        except Exception as ex:
            return err(f"Couldn't turn the screen {'on' if on else 'off'}: {ex}", 500)

    # ---------- places ----------
    @app.get("/api/geocode")
    def geocode():
        q = (request.args.get("q") or "").strip()
        if len(q) < 2:
            return jsonify({"results": []})
        if demo:
            return jsonify({"results": [
                {"name": q.title(), "detail": "New Jersey, United States", "lat": 40.35, "lon": -74.07},
                {"name": q.title() + " Park", "detail": "New York, United States", "lat": 40.7, "lon": -73.9},
            ]})
        try:
            r = requests.get(GEOCODE_URL, params={"name": q, "count": 8, "language": "en",
                                                  "format": "json"}, timeout=10)
            r.raise_for_status()
            res = []
            for x in r.json().get("results", []) or []:
                detail = ", ".join(v for v in (x.get("admin1"), x.get("country")) if v)
                res.append({"name": x.get("name"), "detail": detail,
                            "lat": x.get("latitude"), "lon": x.get("longitude")})
            return jsonify({"results": res})
        except Exception as ex:
            return err(f"Place search failed: {ex}", 502)

    @app.post("/api/places")
    def add_place():
        try:
            key, rec = store.add_place(body(), engine().cfg.get("locations", {}))
            return jsonify({"key": key, **rec})
        except ValidationError as ex:
            return err(str(ex))

    @app.delete("/api/places/<key>")
    def delete_place(key):
        try:
            store.delete_place(key)
            return jsonify({"ok": True})
        except ValidationError as ex:
            return err(str(ex))
        except KeyError:
            return err("Only places added in the planner can be removed here", 404)

    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.yaml"))
    ap.add_argument("--data", default=os.path.join(HERE, "data", "plans.json"))
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--print", action="store_true", dest="print_only")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if a.print_only:
        d = Engine(load_config(a.config), demo=a.demo, store=Store(a.data)).dashboard()
        for c in d["cards"]:
            tag = "  [suggested]" if c.get("suggested") else ""
            print(f"\n{c['title']} — {c['day']}, {c['when']}  [{c['location']}]{tag}")
            print(f"{c['score_label']}: {c['score']} / 10 — {c['verdict']}")
            for line in c["lines"]:
                print(line)
            print(f"{c['advice_label']}: {c['advice']}")
            print(f"({c['confidence']})")
        if d["errors"]:
            print("\nErrors:", json.dumps(d["errors"], indent=1))
        return

    create_app(a.config, a.demo, a.data).run(host=a.host, port=a.port, threaded=True)


if __name__ == "__main__":
    main()
