#!/usr/bin/env python3
"""
qingping_logger.py - save every Qingping Air Monitor Lite reading to your Mac.

Pulls readings from Qingping's cloud Open API (apis.cleargrass.com) and stores
them as CSV and/or SQLite, each row tagged with a place label (bedroom, car,
outside, ...). Uses only the Python standard library, so nothing to install.

Commands
  devices                 list monitors on your account and their intervals
  sync                    fetch new readings since the last one saved
  run [--every 300]       keep syncing every N seconds (Ctrl+C to stop)
  place NAME [--at TIME]  record that the monitor moved to NAME (now, or at TIME)
  places                  show the place log
  latest                  show the newest saved readings
  set-interval --report S --collect S   change how often the monitor reports
  fast on|off [--seconds 60]  switch the monitor to a reading every minute and back

Live readings over Bluetooth (needs bleak in a venv, see README)
  ble scan [--seconds 20]              check that the Mac hears the monitor
  ble log [--every 5]                  save a reading every few seconds, with a live line

Experiments (an activity you want to measure, like vacuuming a room)
  experiment start NAME [--place P] [--at TIME] [--fast]
  experiment mark NOTE [--at TIME]      add a note (e.g. "opened window")
  experiment stop [--at TIME]           ends it (and turns fast mode off if --fast)
  experiment add NAME --start TIME --stop TIME [--place P]   record one afterwards
  experiment list
  experiment report [ID] [--open]       sync, print a summary, write an HTML page

Keys are read from env vars QINGPING_APP_KEY / QINGPING_APP_SECRET, or from
~/.qingping/credentials.json  {"app_key": "...", "app_secret": "..."}.
"""
from __future__ import annotations

import argparse
import base64
import csv
import json
import os
import sqlite3
import ssl
import zlib
import gzip
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

TOKEN_URL = "https://oauth.cleargrass.com/oauth2/token"
API = "https://apis.cleargrass.com/v1/apis"
CONFIG_DIR = Path(os.environ.get("QINGPING_CONFIG_DIR", Path.home() / ".qingping"))
DEFAULT_DATA_DIR = Path(os.environ.get("QINGPING_DATA_DIR", Path.home() / "QingpingData"))
DEFAULT_FORMAT = os.environ.get("QINGPING_FORMAT", "both")  # csv | sqlite | both
FIRST_SYNC_DAYS = 7  # how far back the very first sync looks
PAGE = 200           # API max per page
WINDOW = 24 * 3600   # fetch history one day at a time
OVERLAP = 6 * 3600   # re-check the last 6 h each sync for readings that arrive late

FIELDS = ["pm25", "pm10", "co2", "temperature", "humidity", "battery"]
COLUMNS = ["timestamp", "time_local", "time_utc", "mac", "device", "place",
           "pm25_ugm3", "pm10_ugm3", "co2_ppm", "temp_c", "temp_f",
           "humidity_pct", "battery_pct", "source"]


# ---------------------------------------------------------------- credentials
def load_credentials() -> tuple[str, str]:
    key = os.environ.get("QINGPING_APP_KEY")
    secret = os.environ.get("QINGPING_APP_SECRET")
    if key and secret:
        return key, secret
    path = CONFIG_DIR / "credentials.json"
    if not path.exists():
        sys.exit(f"No keys found. Put them in {path} (see README) or set "
                 "QINGPING_APP_KEY and QINGPING_APP_SECRET.")
    mode = path.stat().st_mode
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"Warning: {path} is readable by others. Run: chmod 600 {path}",
              file=sys.stderr)
    data = json.loads(path.read_text())
    return data["app_key"], data["app_secret"]


# ---------------------------------------------------------------- HTTPS
def ssl_context() -> ssl.SSLContext:
    """Trust store that works with python.org Python on macOS without the
    Install Certificates step: certifi if installed, else the macOS bundle."""
    try:
        import certifi  # type: ignore
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    for bundle in ("/etc/ssl/cert.pem", "/usr/local/etc/openssl/cert.pem"):
        if os.path.exists(bundle):
            return ssl.create_default_context(cafile=bundle)
    return ssl.create_default_context()


SSL_CTX = ssl_context()


def read_body(resp) -> bytes:
    raw = resp.read()
    enc = (resp.headers.get("Content-Encoding") or "").lower()
    if "gzip" in enc or raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if "deflate" in enc:
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


# ---------------------------------------------------------------- API client
class QingpingAPI:
    def __init__(self, app_key: str, app_secret: str):
        self._basic = base64.b64encode(f"{app_key}:{app_secret}".encode()).decode()
        self._token = None
        self._token_exp = 0.0

    def _get_token(self) -> str:
        if self._token and time.time() < self._token_exp - 60:
            return self._token
        body = urllib.parse.urlencode({"grant_type": "client_credentials",
                                       "scope": "device_full_access"}).encode()
        req = urllib.request.Request(TOKEN_URL, data=body, method="POST", headers={
            "Authorization": f"Basic {self._basic}",
            "Content-Type": "application/x-www-form-urlencoded"})
        resp = self._send(req)
        self._token = resp["access_token"]
        self._token_exp = time.time() + float(resp.get("expires_in", 3600))
        return self._token

    def _send(self, req: urllib.request.Request) -> dict:
        req.add_header("Accept", "application/json")
        req.add_header("Accept-Encoding", "gzip, deflate")
        req.add_header("User-Agent", "qingping-logger/1.1")
        where = req.full_url.split("?")[0]
        try:
            with urllib.request.urlopen(req, timeout=30, context=SSL_CTX) as r:
                status, ctype = r.status, r.headers.get("Content-Type", "")
                body = read_body(r)
        except urllib.error.HTTPError as e:
            try:
                detail = read_body(e).decode("utf-8", errors="replace")[:300]
            except Exception:
                detail = "(unreadable body)"
            if e.code in (401, 403):
                raise SystemExit(f"Qingping refused the keys ({e.code}): {detail}")
            raise RuntimeError(f"HTTP {e.code} from {where}: {detail}")
        text = body.decode("utf-8", errors="replace").strip()
        if not text:
            return {}
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            raise SystemExit(
                f"Qingping sent something that isn't JSON.\n  URL: {where}\n"
                f"  HTTP {status}, Content-Type: {ctype or '(none)'}\n"
                f"  First 300 characters: {text[:300]!r}")

    def _call(self, method: str, path: str, params: dict | None = None,
              body: dict | None = None) -> dict:
        params = dict(params or {})
        ts = int(time.time() * 1000)
        headers = {"Authorization": f"Bearer {self._get_token()}"}
        data = None
        if method == "GET":
            params["timestamp"] = ts
        else:
            body = dict(body or {}, timestamp=ts)
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        url = f"{API}/{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        time.sleep(0.01)  # request timestamps must be unique
        return self._send(urllib.request.Request(url, data=data, method=method,
                                                 headers=headers))

    def devices(self) -> list[dict]:
        return self._call("GET", "devices", {"limit": 50}).get("devices", [])

    def history(self, mac: str, start: int, end: int) -> list[dict]:
        out, offset = [], 0
        while True:
            resp = self._call("GET", "devices/data", {
                "mac": mac, "start_time": start, "end_time": end,
                "offset": offset, "limit": PAGE})
            items = resp.get("data", []) or []
            out.extend(items)
            offset += len(items)
            if not items or offset >= int(resp.get("total", 0)):
                return out

    def set_interval(self, macs: list[str], report: int, collect: int) -> dict:
        return self._call("PUT", "devices/settings", body={
            "mac": macs, "report_interval": report, "collect_interval": collect})


# ---------------------------------------------------------------- storage
class Store:
    def __init__(self, data_dir: Path, fmt: str):
        self.dir = data_dir
        self.fmt = fmt
        self.dir.mkdir(parents=True, exist_ok=True)
        self.csv_path = self.dir / "readings.csv"
        self.db_path = self.dir / "readings.sqlite"
        self.state_path = self.dir / "state.json"
        self.places_path = self.dir / "places.csv"
        if fmt in ("sqlite", "both"):
            self.db = sqlite3.connect(self.db_path, timeout=30)
            self._migrate_db()
            self.db.execute(f"""CREATE TABLE IF NOT EXISTS readings (
                {', '.join(c + (' INTEGER' if c == 'timestamp' else '') for c in COLUMNS)},
                PRIMARY KEY (mac, timestamp, source))""")
        else:
            self.db = None
        self._migrate_csv()

    # Version 1 files had no 'source' column: everything in them came from the cloud.
    def _migrate_db(self) -> None:
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(readings)")]
        if cols and "source" not in cols:
            old = [c for c in COLUMNS if c != "source"]
            self.db.executescript(f"""
                ALTER TABLE readings RENAME TO readings_v1;
                CREATE TABLE readings (
                  {', '.join(c + (' INTEGER' if c == 'timestamp' else '') for c in COLUMNS)},
                  PRIMARY KEY (mac, timestamp, source));
                INSERT INTO readings ({','.join(old)}, source)
                  SELECT {','.join(old)}, 'cloud' FROM readings_v1;
                DROP TABLE readings_v1;""")
            self.db.commit()

    def _migrate_csv(self) -> None:
        if not self.csv_path.exists():
            return
        with self.csv_path.open() as f:
            rows = list(csv.DictReader(f))
            header = rows[0].keys() if rows else []
        if rows and "source" in header:
            return
        tmp = self.csv_path.with_suffix(".tmp")
        with tmp.open("w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=COLUMNS)
            w.writeheader()
            for r in rows:
                r["source"] = "cloud"
                w.writerow(r)
        tmp.replace(self.csv_path)

    # state: last saved timestamp per device
    def state(self) -> dict:
        return json.loads(self.state_path.read_text()) if self.state_path.exists() else {}

    def save_state(self, st: dict) -> None:
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(st, indent=2))
        tmp.replace(self.state_path)

    # places
    def places(self) -> list[tuple[int, str]]:
        if not self.places_path.exists():
            return []
        with self.places_path.open() as f:
            rows = [(int(r["timestamp"]), r["place"]) for r in csv.DictReader(f)]
        return sorted(rows)

    def add_place(self, ts: int, name: str) -> None:
        new = not self.places_path.exists()
        with self.places_path.open("a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["timestamp", "time_local", "place"])
            w.writerow([ts, fmt_local(ts), name])

    def place_at(self, ts: int, places: list[tuple[int, str]]) -> str:
        label = ""
        for start, name in places:
            if start <= ts:
                label = name
            else:
                break
        return label

    def known(self, mac: str, since: int) -> set[int]:
        """Timestamps already saved for this monitor at or after `since`."""
        if self.db is not None:
            cur = self.db.execute(
                "SELECT timestamp FROM readings WHERE mac=? AND timestamp>=? AND source='cloud'",
                (mac, since))
            return {r[0] for r in cur}
        if not self.csv_path.exists():
            return set()
        with self.csv_path.open() as f:
            return {int(r["timestamp"]) for r in csv.DictReader(f)
                    if r["mac"] == mac and int(r["timestamp"]) >= since
                    and r.get("source", "cloud") == "cloud"}

    def write(self, rows: list[dict]) -> int:
        if not rows:
            return 0
        if self.db is not None:
            self.db.executemany(
                f"INSERT OR IGNORE INTO readings ({','.join(COLUMNS)}) "
                f"VALUES ({','.join('?' * len(COLUMNS))})",
                [[r[c] for c in COLUMNS] for r in rows])
            self.db.commit()
        if self.fmt in ("csv", "both"):
            new = not self.csv_path.exists()
            with self.csv_path.open("a", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUMNS)
                if new:
                    w.writeheader()
                w.writerows(rows)
        return len(rows)

    def readings(self, since: int, until: int) -> list[dict]:
        """Saved readings between two times, oldest first."""
        if self.db is not None:
            cur = self.db.execute(
                f"SELECT {','.join(COLUMNS)} FROM readings WHERE timestamp BETWEEN ? AND ? "
                "ORDER BY timestamp", (since, until))
            return [dict(zip(COLUMNS, r)) for r in cur.fetchall()]
        if not self.csv_path.exists():
            return []
        with self.csv_path.open() as f:
            rows = [r for r in csv.DictReader(f) if since <= int(r["timestamp"]) <= until]
        return sorted(rows, key=lambda r: int(r["timestamp"]))

    def latest(self, n: int) -> list[dict]:
        if self.db is not None:
            cur = self.db.execute(
                f"SELECT {','.join(COLUMNS)} FROM readings ORDER BY timestamp DESC LIMIT ?", (n,))
            return [dict(zip(COLUMNS, r)) for r in cur.fetchall()]
        if self.csv_path.exists():
            with self.csv_path.open() as f:
                return list(csv.DictReader(f))[-n:][::-1]
        return []


# ---------------------------------------------------------------- helpers
def fmt_local(ts: int) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def val(item: dict, key: str):
    v = item.get(key)
    return v.get("value") if isinstance(v, dict) else v


def to_row(item: dict, mac: str, device: str, place: str) -> dict:
    ts = int(val(item, "timestamp"))
    temp = val(item, "temperature")
    return {
        "timestamp": ts,
        "time_local": fmt_local(ts),
        "time_utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "mac": mac, "device": device, "place": place,
        "pm25_ugm3": val(item, "pm25"), "pm10_ugm3": val(item, "pm10"),
        "co2_ppm": val(item, "co2"),
        "temp_c": temp,
        "temp_f": round(temp * 9 / 5 + 32, 1) if isinstance(temp, (int, float)) else None,
        "humidity_pct": val(item, "humidity"), "battery_pct": val(item, "battery"),
        "source": "cloud",
    }


def parse_time(text: str) -> int:
    for f in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%H:%M"):
        try:
            dt = datetime.strptime(text, f)
            if f == "%H:%M":
                now = datetime.now()
                dt = dt.replace(year=now.year, month=now.month, day=now.day)
            return int(dt.timestamp())
        except ValueError:
            pass
    raise SystemExit(f"Couldn't read time '{text}'. Use 'YYYY-MM-DD HH:MM' or 'HH:MM'.")


# ---------------------------------------------------------------- experiments
EXP_FIELDS = ["id", "name", "place", "start", "start_local", "stop", "stop_local", "fast"]
MARK_FIELDS = ["experiment_id", "timestamp", "time_local", "note"]
METRICS = [("pm25_ugm3", "PM2.5", "µg/m³"), ("pm10_ugm3", "PM10", "µg/m³"),
           ("co2_ppm", "CO2", "ppm"), ("temp_f", "Temp", "°F"), ("humidity_pct", "Humidity", "%")]
BASELINE_WINDOW = 30 * 60     # readings before start used as the baseline
AFTER_WINDOW = 3 * 3600       # how long after stop we look for recovery


class Experiments:
    """Experiment log kept as experiments.csv + marks.csv (and SQLite tables)."""

    def __init__(self, store: Store):
        self.store = store
        self.exp_path = store.dir / "experiments.csv"
        self.mark_path = store.dir / "marks.csv"
        if store.db is not None:
            store.db.execute(f"CREATE TABLE IF NOT EXISTS experiments ("
                             f"{', '.join(EXP_FIELDS)}, PRIMARY KEY (id))")
            store.db.execute(f"CREATE TABLE IF NOT EXISTS marks ({', '.join(MARK_FIELDS)})")

    def _read(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        with path.open() as f:
            return list(csv.DictReader(f))

    def all(self) -> list[dict]:
        return self._read(self.exp_path)

    def marks(self, exp_id: str) -> list[dict]:
        return [m for m in self._read(self.mark_path) if m["experiment_id"] == exp_id]

    def _save(self, exps: list[dict], marks: list[dict] | None = None) -> None:
        if marks is None:
            marks = self._read(self.mark_path)
        for path, fields, rows in ((self.exp_path, EXP_FIELDS, exps),
                                   (self.mark_path, MARK_FIELDS, marks)):
            tmp = path.with_suffix(".tmp")
            with tmp.open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=fields)
                w.writeheader()
                w.writerows(rows)
            tmp.replace(path)
        db = self.store.db
        if db is not None:
            db.execute("DELETE FROM experiments")
            db.executemany(f"INSERT INTO experiments VALUES ({','.join('?' * len(EXP_FIELDS))})",
                           [[e.get(k, "") for k in EXP_FIELDS] for e in exps])
            db.execute("DELETE FROM marks")
            db.executemany(f"INSERT INTO marks VALUES ({','.join('?' * len(MARK_FIELDS))})",
                           [[m.get(k, "") for k in MARK_FIELDS] for m in marks])
            db.commit()

    def open_one(self) -> dict | None:
        for e in reversed(self.all()):
            if not e["stop"]:
                return e
        return None

    def get(self, exp_id: str | None) -> dict:
        exps = self.all()
        if not exps:
            raise SystemExit("No experiments yet. Start one with: experiment start \"name\"")
        if not exp_id:
            return exps[-1]
        hits = [e for e in exps if e["id"] == exp_id or e["id"].startswith(exp_id)
                or e["name"] == exp_id]
        if not hits:
            raise SystemExit(f"No experiment matches '{exp_id}'. See: experiment list")
        return hits[-1]

    def start(self, name: str, ts: int, place: str, fast: bool) -> dict:
        if self.open_one():
            raise SystemExit(f"'{self.open_one()['name']}' is still running. "
                             "Stop it first: experiment stop")
        slug = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")[:30]
        exp = {"id": datetime.fromtimestamp(ts).strftime("%Y%m%d-%H%M") + "-" + slug,
               "name": name, "place": place, "start": ts, "start_local": fmt_local(ts),
               "stop": "", "stop_local": "", "fast": "yes" if fast else ""}
        self._save(self.all() + [exp])
        if place:
            self.store.add_place(ts, place)
        return exp

    def stop(self, ts: int) -> dict:
        exps = self.all()
        for e in reversed(exps):
            if not e["stop"]:
                if ts < int(e["start"]):
                    raise SystemExit("Stop time is before the start time.")
                e["stop"], e["stop_local"] = ts, fmt_local(ts)
                self._save(exps)
                return e
        raise SystemExit("No experiment is running.")

    def add(self, name: str, start: int, stop: int, place: str) -> dict:
        if stop < start:
            raise SystemExit("Stop time is before the start time.")
        if self.open_one():
            raise SystemExit("Another experiment is still running. Stop it first.")
        self.start(name, start, place, False)
        return self.stop(stop)

    def mark(self, note: str, ts: int, exp_id: str | None) -> dict:
        exp = self.open_one() if not exp_id else self.get(exp_id)
        if exp is None:
            exp = self.get(None)
        m = {"experiment_id": exp["id"], "timestamp": ts, "time_local": fmt_local(ts), "note": note}
        self._save(self.all(), self._read(self.mark_path) + [m])
        return m


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def summarize(exp: dict, rows: list[dict]) -> dict:
    """Baseline before, peak during/after, and time back to baseline, per metric."""
    start = int(exp["start"])
    stop = int(exp["stop"]) if exp["stop"] else int(time.time())
    out = {"readings_before": 0, "readings_during": 0, "metrics": {}}
    before = [r for r in rows if start - BASELINE_WINDOW <= int(r["timestamp"]) < start]
    if not before:  # fall back to the last reading before the start
        earlier = [r for r in rows if int(r["timestamp"]) < start]
        before = earlier[-1:]
    during = [r for r in rows if start <= int(r["timestamp"]) <= stop]
    after = [r for r in rows if stop < int(r["timestamp"]) <= stop + AFTER_WINDOW]
    out["readings_before"], out["readings_during"] = len(before), len(during)
    for key, label, unit in METRICS:
        b = sorted(x for x in (_num(r[key]) for r in before) if x is not None)
        window = [(int(r["timestamp"]), _num(r[key])) for r in during + after
                  if _num(r[key]) is not None]
        m = {"label": label, "unit": unit, "baseline": None, "peak": None,
             "peak_time": None, "rise": None, "back_to_baseline_min": None}
        if b:
            m["baseline"] = b[len(b) // 2] if len(b) % 2 else (b[len(b)//2 - 1] + b[len(b)//2]) / 2
        if window:
            pt, pv = max(window, key=lambda t: t[1])
            m["peak"], m["peak_time"] = pv, pt
            if m["baseline"] is not None:
                m["rise"] = pv - m["baseline"]
                if m["rise"] > 0:
                    target = m["baseline"] + 0.1 * m["rise"]
                    for t, v in window:
                        if t > pt and t >= stop and v <= target:
                            m["back_to_baseline_min"] = round((t - stop) / 60)
                            break
        out["metrics"][key] = m
    return out


def print_summary(exp: dict, s: dict) -> None:
    span = (f"{exp['start_local']} to {exp['stop_local']}" if exp["stop"]
            else f"{exp['start_local']} (still running)")
    print(f"{exp['name']}  [{exp['id']}]  {span}  place={exp['place'] or '-'}")
    print(f"  readings: {s['readings_before']} before, {s['readings_during']} during")
    for key in ("pm25_ugm3", "pm10_ugm3", "co2_ppm"):
        m = s["metrics"][key]
        if m["peak"] is None:
            print(f"  {m['label']:6} no readings during or after yet")
            continue
        base = "-" if m["baseline"] is None else f"{m['baseline']:g}"
        back = ("no rise" if not m["rise"] or m["rise"] <= 0 else "not yet"
                if m["back_to_baseline_min"] is None
                else f"{m['back_to_baseline_min']} min after stop")
        print(f"  {m['label']:6} baseline {base}  peak {m['peak']:g} at "
              f"{fmt_local(m['peak_time'])[11:16]}  back to baseline: {back}")
    if s["readings_during"] < 3:
        print("  Note: few readings during the run. Try 'fast on' before the next one.")


# ---------------------------------------------------------------- HTML report
def _esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def _chart(rows, key, label, unit, exp, marks, t0, t1) -> str:
    pts = [(int(r["timestamp"]), _num(r[key])) for r in rows]
    pts = [(t, v) for t, v in pts if v is not None and t0 <= t <= t1]
    W, H, L, R, T, B = 720, 200, 48, 12, 14, 26
    if not pts:
        return f"<h3>{_esc(label)}</h3><p class=muted>No readings in this window.</p>"
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    if hi == lo:
        hi, lo = hi + 1, max(0, lo - 1)
    lo = min(lo, 0) if key != "temp_f" else lo
    x = lambda t: L + (t - t0) / max(1, t1 - t0) * (W - L - R)
    y = lambda v: T + (hi - v) / (hi - lo) * (H - T - B)
    s, e = int(exp["start"]), int(exp["stop"] or t1)
    parts = [f'<rect class=run x="{x(s):.1f}" y="{T}" width="{max(1, x(e) - x(s)):.1f}" '
             f'height="{H - T - B}"/>']
    for frac in (0, 0.5, 1):
        v = lo + (hi - lo) * frac
        parts.append(f'<line class=grid x1="{L}" x2="{W - R}" y1="{y(v):.1f}" y2="{y(v):.1f}"/>'
                     f'<text class=ax x="{L - 6}" y="{y(v) + 4:.1f}" text-anchor=end>{v:.0f}</text>')
    for m in marks:
        mt = int(m["timestamp"])
        if t0 <= mt <= t1:
            parts.append(f'<line class=mark x1="{x(mt):.1f}" x2="{x(mt):.1f}" y1="{T}" '
                         f'y2="{H - B}"><title>{_esc(m["time_local"][11:16])} {_esc(m["note"])}'
                         f'</title></line>')
    n = 6
    for i in range(n + 1):
        t = t0 + (t1 - t0) * i // n
        parts.append(f'<text class=ax x="{x(t):.1f}" y="{H - 8}" text-anchor=middle>'
                     f'{datetime.fromtimestamp(t).strftime("%H:%M")}</text>')
    line = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in pts)
    parts.append(f'<polyline class=ln points="{line}"/>')
    parts += [f'<circle class=pt cx="{x(t):.1f}" cy="{y(v):.1f}" r="2.5"><title>'
              f'{datetime.fromtimestamp(t).strftime("%H:%M")}  {v:g} {_esc(unit)}</title></circle>'
              for t, v in pts]
    return (f"<h3>{_esc(label)} <span class=muted>({_esc(unit)})</span></h3>"
            f'<svg viewBox="0 0 {W} {H}" role=img aria-label="{_esc(label)} over time">'
            + "".join(parts) + "</svg>")


CSS = """
:root{color-scheme:light dark;--fg:#1d1d1f;--muted:#6e6e73;--line:#0a66c2;--run:#f5a62333;
--grid:#8884;--mark:#d33}
@media(prefers-color-scheme:dark){:root{--fg:#f2f2f2;--muted:#a1a1a6;--line:#6cb4ff;--run:#f5a62333}}
body{font:15px/1.45 -apple-system,system-ui,sans-serif;color:var(--fg);max-width:780px;
margin:24px auto;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}h3{font-size:15px;margin:20px 0 4px}
.muted{color:var(--muted);font-weight:normal}table{border-collapse:collapse;width:100%}
td,th{text-align:left;padding:6px 8px;border-bottom:1px solid var(--grid)}
svg{width:100%;height:auto}.ln{fill:none;stroke:var(--line);stroke-width:2}
.pt{fill:var(--line)}.run{fill:var(--run)}.grid{stroke:var(--grid)}
.mark{stroke:var(--mark);stroke-dasharray:4 3}.ax{font-size:11px;fill:var(--muted)}
a{color:var(--line)}
"""


def write_report(store: Store, ex: Experiments, exp: dict) -> Path:
    start = int(exp["start"])
    stop = int(exp["stop"]) if exp["stop"] else int(time.time())
    t0, t1 = start - BASELINE_WINDOW - 15 * 60, stop + 2 * 3600
    rows = store.readings(t0, t1)
    t1 = min(t1, max([int(r["timestamp"]) for r in rows] + [stop]) + 5 * 60)
    s = summarize(exp, rows)
    marks = ex.marks(exp["id"])
    trs = []
    for key, label, unit in METRICS:
        m = s["metrics"][key]
        f = lambda v: "-" if v is None else f"{v:g}"
        back = ("-" if m["rise"] is None or m["rise"] <= 0 else "not yet"
                if m["back_to_baseline_min"] is None else f"{m['back_to_baseline_min']} min")
        pt = "" if m["peak_time"] is None else fmt_local(m["peak_time"])[11:16]
        trs.append(f"<tr><td>{label}</td><td>{f(m['baseline'])}</td><td>{f(m['peak'])} "
                   f"<span class=muted>{pt}</span></td><td>{back}</td></tr>")
    mark_html = "".join(f"<li>{_esc(m['time_local'][11:16])} {_esc(m['note'])}</li>" for m in marks)
    note = ("<p class=muted>Few readings during this run, so the peak may be missed. "
            "Fast mode gives a reading every minute.</p>" if s["readings_during"] < 3 else "")
    charts = "".join(_chart(rows, k, l, u, exp, marks, t0, t1) for k, l, u in METRICS[:3])
    html = f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1">
{'' if exp['stop'] else '<meta http-equiv=refresh content=30>'}
<title>{_esc(exp['name'])}</title><style>{CSS}</style></head><body>
<p><a href="index.html">All experiments</a></p>
<h1>{_esc(exp['name'])}</h1>
<p class=muted>{_esc(exp['start_local'])} to {_esc(exp['stop_local'] or 'still running')}
{' · ' + _esc(exp['place']) if exp['place'] else ''} · {s['readings_before']} readings before,
{s['readings_during']} during</p>{note}
<table><tr><th></th><th>Baseline (30 min before)</th><th>Peak</th><th>Back to baseline after stop</th></tr>
{''.join(trs)}</table>
{'<h3>Notes</h3><ul>' + mark_html + '</ul>' if marks else ''}
{charts}
<p class=muted>Shaded band is the experiment. Dashed lines are notes. Made by qingping_logger.py
on {fmt_local(int(time.time()))}.</p></body></html>"""
    out_dir = store.dir / "reports"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / f"{exp['id']}.html"
    path.write_text(html)
    write_index(store, ex)
    return path


def write_index(store: Store, ex: Experiments) -> Path:
    out_dir = store.dir / "reports"
    out_dir.mkdir(exist_ok=True)
    items = []
    for e in reversed(ex.all()):
        link = f"{e['id']}.html"
        name = _esc(e["name"])
        name = f'<a href="{link}">{name}</a>' if (out_dir / link).exists() else name
        items.append(f"<tr><td>{name}</td><td>{_esc(e['start_local'])}</td>"
                     f"<td>{_esc(e['stop_local'][11:16] or 'running')}</td>"
                     f"<td>{_esc(e['place'])}</td></tr>")
    path = out_dir / "index.html"
    path.write_text(f"""<!doctype html><html><head><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Air experiments</title>
<style>{CSS}</style></head><body><h1>Air experiments</h1>
<table><tr><th>Experiment</th><th>Start</th><th>Stop</th><th>Place</th></tr>{''.join(items)}
</table></body></html>""")
    return path


# ---------------------------------------------------------------- fast mode
FAST_SECONDS = 60
NORMAL_DEFAULT = 900


def fast_mode(api: QingpingAPI, store: Store, on: bool, seconds: int, mac: str | None) -> None:
    path = store.dir / "fast_mode.json"
    saved = json.loads(path.read_text()) if path.exists() else {}
    devs = [d for d in api.devices() if not mac or d["info"].get("mac") == mac]
    for d in devs:
        m = d["info"]["mac"]
        s = d["info"].get("setting", {})
        if on:
            if m not in saved:  # remember what to go back to
                saved[m] = {"report": s.get("report_interval") or NORMAL_DEFAULT,
                            "collect": s.get("collect_interval") or NORMAL_DEFAULT}
            api.set_interval([m], seconds, seconds)
            print(f"{d['info'].get('name')}: asked for a reading every {seconds}s "
                  f"(was report {saved[m]['report']}s, measure {saved[m]['collect']}s).")
        else:
            back = saved.pop(m, {"report": NORMAL_DEFAULT, "collect": NORMAL_DEFAULT})
            api.set_interval([m], int(back["report"]), int(back["collect"]))
            print(f"{d['info'].get('name')}: back to report {back['report']}s, "
                  f"measure {back['collect']}s.")
    path.write_text(json.dumps(saved, indent=2))
    if on:
        print("The monitor picks up the new setting the next time it checks in, which can take "
              "up to one old interval. Run 'devices' to confirm. Keep it plugged in while fast.")


# ---------------------------------------------------------------- Bluetooth (live)
# The Air Monitor Lite also broadcasts its readings over Bluetooth every few seconds
# (service data 0xFDCD). Reading those needs the 'bleak' package, installed in a
# venv (see README). Format from the MIT-licensed qingping-ble / bleparser code.
QP_UUID = "0000fdcd-0000-1000-8000-00805f9b34fb"
QP_MODELS = {0x0E: "Air Monitor Lite", 0x24: "Air Monitor Lite"}


def parse_qingping_adv(data: bytes) -> dict | None:
    """Decode one 0xFDCD service-data payload. Returns {} fields or None."""
    if len(data) < 10:
        return None
    out = {"model_id": data[1], "mac": data[2:8][::-1].hex().upper()}
    i = 8
    while i + 2 <= len(data):
        tid, size = data[i], data[i + 1]
        v = data[i + 2:i + 2 + size]
        if len(v) < size:
            break
        if tid == 0x01 and size == 4:
            t, h = int.from_bytes(v[:2], "little", signed=True), int.from_bytes(v[2:], "little")
            out["temp_c"], out["humidity_pct"] = t / 10, h / 10
        elif tid == 0x02 and size == 1:
            out["battery_pct"] = 100 if v[0] == 0xFF else v[0]
        elif tid == 0x12 and size == 4:
            out["pm25_ugm3"] = int.from_bytes(v[:2], "little")
            out["pm10_ugm3"] = int.from_bytes(v[2:], "little")
        elif tid == 0x13 and size == 2:
            out["co2_ppm"] = int.from_bytes(v, "little")
        i += 2 + size
    return out


def _bleak():
    try:
        from bleak import BleakScanner  # type: ignore
        return BleakScanner
    except ImportError:
        raise SystemExit(
            "Bluetooth needs the 'bleak' package. From the qingping-logger folder run:\n"
            "  python3 -m venv .venv && .venv/bin/pip install bleak\n"
            "then use .venv/bin/python instead of python3.")


def ble_scan(seconds: int) -> None:
    import asyncio
    Scanner = _bleak()
    heard: dict[str, dict] = {}

    def cb(device, adv):
        raw = adv.service_data.get(QP_UUID)
        if raw is None:
            return
        d = parse_qingping_adv(raw)
        if d:
            rec = heard.setdefault(d["mac"], {"count": 0, "name": device.name or ""})
            rec["count"] += 1
            rec.update({k: v for k, v in d.items() if k not in ("mac",)})

    async def go():
        async with Scanner(cb):
            await asyncio.sleep(seconds)

    print(f"Listening for Qingping monitors for {seconds}s...")
    asyncio.run(go())
    if not heard:
        print("Heard nothing. Check that Terminal is allowed under System Settings > "
              "Privacy & Security > Bluetooth, and that the monitor is within a few metres.")
    for mac, d in heard.items():
        model = QP_MODELS.get(d.get("model_id"), f"type 0x{d.get('model_id', 0):02X}")
        vals = {k: d[k] for k in ("pm25_ugm3", "pm10_ugm3", "co2_ppm", "temp_c",
                                  "humidity_pct", "battery_pct") if k in d}
        print(f"{mac}  {model}  {d['count']} broadcasts  {vals or 'no readings in them'}")


def ble_log(store: Store, every: int, mac_filter: str | None, page_every: int) -> None:
    """Save live Bluetooth readings (source=ble) every `every` seconds, with a live line."""
    import asyncio
    Scanner = _bleak()
    want = mac_filter.replace(":", "").upper() if mac_filter else None
    current: dict[str, dict] = {}   # newest merged values per monitor
    ex = Experiments(store)

    def cb(device, adv):
        raw = adv.service_data.get(QP_UUID)
        if raw is None:
            return
        d = parse_qingping_adv(raw)
        if not d or d["model_id"] not in QP_MODELS or (want and d["mac"] != want):
            return
        cur = current.setdefault(d["mac"], {"name": device.name or "Air Monitor Lite"})
        cur.update(d)
        cur["heard"] = int(time.time())

    def row_for(mac: str, cur: dict, ts: int, place: str) -> dict:
        t = cur.get("temp_c")
        return {"timestamp": ts, "time_local": fmt_local(ts),
                "time_utc": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "mac": mac, "device": cur.get("name", ""), "place": place,
                "pm25_ugm3": cur.get("pm25_ugm3"), "pm10_ugm3": cur.get("pm10_ugm3"),
                "co2_ppm": cur.get("co2_ppm"), "temp_c": t,
                "temp_f": round(t * 9 / 5 + 32, 1) if t is not None else None,
                "humidity_pct": cur.get("humidity_pct"), "battery_pct": cur.get("battery_pct"),
                "source": "ble"}

    status = {"last_tick": None, "last_heard": None, "rows": 0, "restarts": 0, "error": None, "since": int(time.time())}

    def tick(last_page: int) -> int:
        now = int(time.time())
        places = store.places()
        rows = [row_for(m, c, now, store.place_at(now, places))
                for m, c in current.items() if now - c.get("heard", 0) <= 60]
        store.write(rows)
        heard = max((c.get("heard", 0) for c in current.values()), default=0)
        status.update(last_tick=now, last_heard=heard or None, rows=len(rows))
        write_live_json(store, {"ble": dict(status)})
        exp = ex.open_one()
        tag = f"  [{exp['name']}, {(now - int(exp['start'])) // 60} min]" if exp else ""
        if rows:
            r = rows[0]
            line = (f"{fmt_local(now)[11:]}  PM2.5 {r['pm25_ugm3']}  PM10 {r['pm10_ugm3']}"
                    f"  CO2 {r['co2_ppm']}  {r['temp_f']}F  RH {r['humidity_pct']}%{tag}")
        else:
            since = now - heard if heard else now - status["since"]
            line = (f"{fmt_local(now)[11:]}  no broadcast heard for {since // 60} min {since % 60} s."
                    f" Is the monitor within Bluetooth range of this Mac?{tag}")
        print("\r" + line.ljust(100), end="", flush=True)
        if exp and now - last_page >= page_every:
            write_report(store, ex, exp)
            last_page = now
        return last_page

    async def go():
        last_page = 0
        while True:
            started = int(time.time())
            async with Scanner(cb):
                while True:
                    await asyncio.sleep(every)
                    try:
                        last_page = tick(last_page)
                        status["error"] = None
                    except Exception as e:  # keep logging whatever happens
                        status["error"] = f"{type(e).__name__}: {e}"
                        print(f"\n(problem saving this reading, will keep going: {status['error']})", flush=True)
                    heard = status["last_heard"] or started
                    if int(time.time()) - max(heard, started) > 45:
                        break   # nothing heard for 45 s: restart the Bluetooth scan
            status["restarts"] += 1
            if status["restarts"] == 1:
                print("\n(no broadcast heard for 45 s, restarting the Bluetooth scan; it keeps trying)", flush=True)
            await asyncio.sleep(1)

    print(f"Saving live Bluetooth readings to {store.dir} every {every}s. Ctrl+C to stop.")
    print(f"Live page during an experiment: {store.dir / 'reports' / 'index.html'}")
    asyncio.run(go())


# ---------------------------------------------------------------- live.json (for the viewer app)
LIVE_WINDOW = 24 * 3600


def write_live_json(store: Store, extra: dict | None = None) -> None:
    """A small file the Air Lab desktop app reads: last 24 h of readings plus experiments."""
    try:
        now = int(time.time())
        rows = store.readings(now - LIVE_WINDOW, now + 60)
        ex = Experiments(store)
        marks = ex._read(ex.mark_path)
        num = lambda v: None if v in (None, "") else float(v)
        data = {
            "updated": now,
            "readings": [[int(r["timestamp"]), num(r["pm25_ugm3"]), num(r["pm10_ugm3"]),
                          num(r["co2_ppm"]), num(r["temp_c"]), num(r["humidity_pct"]),
                          r.get("source") or "cloud"] for r in rows],
            "experiments": [{"id": e["id"], "name": e["name"], "place": e["place"],
                             "start": int(e["start"]),
                             "stop": int(e["stop"]) if e["stop"] else None,
                             "marks": [{"t": int(m["timestamp"]), "note": m["note"]}
                                       for m in marks if m["experiment_id"] == e["id"]]}
                            for e in ex.all()],
        }
        if extra:
            data.update(extra)
        elif (store.dir / "live.json").exists():
            try:  # keep the Bluetooth logger's status when another command rewrites the file
                old = json.loads((store.dir / "live.json").read_text())
                if "ble" in old:
                    data["ble"] = old["ble"]
            except Exception:
                pass
        tmp = store.dir / "live.json.tmp"
        tmp.write_text(json.dumps(data, separators=(",", ":")))
        tmp.replace(store.dir / "live.json")
    except Exception as e:  # never let the viewer file stop logging
        print(f"\n(couldn't write live.json: {e})", file=sys.stderr)


# ---------------------------------------------------------------- commands
def sync(api: QingpingAPI, store: Store, quiet: bool = False) -> int:
    st = store.state()
    places = store.places()
    now = int(time.time())
    total = 0
    for dev in api.devices():
        info = dev.get("info", {})
        mac, name = info.get("mac"), info.get("name", "")
        if not mac:
            continue
        last = int(st.get(mac, now - FIRST_SYNC_DAYS * 86400))
        start = last - OVERLAP if mac in st else last
        seen = store.known(mac, start)
        newest = last
        rows: dict[int, dict] = {}
        t = start
        while t <= now:
            end = min(t + WINDOW - 1, now)
            for item in api.history(mac, t, end):
                ts = val(item, "timestamp")
                if ts is None:
                    continue
                ts = int(ts)
                if ts < start or ts in seen:
                    continue
                rows[ts] = to_row(item, mac, name, store.place_at(ts, places))
                newest = max(newest, ts)
            t = end + 1
        written = store.write([rows[k] for k in sorted(rows)])
        total += written
        st[mac] = newest
        if not quiet or written:
            print(f"{fmt_local(now)}  {name or mac}: {written} new reading(s), "
                  f"newest {fmt_local(newest)}")
    store.save_state(st)
    write_live_json(store)
    return total


def cmd_devices(api: QingpingAPI) -> None:
    devs = api.devices()
    if not devs:
        print("No devices on this account. Check that the monitor is added in the "
              "Qingping app with the same account you used on the developer site.")
    for d in devs:
        i, data = d.get("info", {}), d.get("data", {})
        s = i.get("setting", {})
        print(f"{i.get('name')}  mac={i.get('mac')}  model={i.get('product', {}).get('en_name')}  "
              f"offline={i.get('status', {}).get('offline')}  "
              f"report every {s.get('report_interval')}s, measure every {s.get('collect_interval')}s")
        print("  latest:", {k: val(data, k) for k in FIELDS + ['timestamp'] if k in data})


def experiment_cmd(a, store: Store) -> None:
    try:
        _experiment_cmd(a, store)
    finally:
        write_live_json(store)


def _experiment_cmd(a, store: Store) -> None:
    ex = Experiments(store)
    when = lambda t: parse_time(t) if t else int(time.time())
    if a.ecmd == "start":
        exp = ex.start(a.name, when(a.at), a.place, a.fast)
        print(f"Started '{exp['name']}' at {exp['start_local']}  [{exp['id']}]")
        if a.fast:
            fast_mode(QingpingAPI(*load_credentials()), store, True, FAST_SECONDS, None)
        print("Add notes with: experiment mark \"...\"   End with: experiment stop")
    elif a.ecmd == "stop":
        exp = ex.stop(when(a.at))
        print(f"Stopped '{exp['name']}' at {exp['stop_local']}.")
        if exp["fast"]:
            print("Fast mode stays on for a while so you catch the air settling. "
                  "Turn it off later with: fast off")
        print("For the page: experiment report   (readings can take a few minutes to arrive)")
    elif a.ecmd == "add":
        exp = ex.add(a.name, parse_time(a.start), parse_time(a.stop), a.place)
        print(f"Recorded '{exp['name']}' {exp['start_local']} to {exp['stop_local']}  "
              f"[{exp['id']}]")
    elif a.ecmd == "mark":
        m = ex.mark(a.note, when(a.at), a.id)
        print(f"Noted at {m['time_local']}: {m['note']}")
    elif a.ecmd == "list":
        for e in ex.all():
            print(f"{e['id']:40} {e['start_local']}  to {e['stop_local'][11:] or 'running':8}  "
                  f"{e['place'] or '-':10} {e['name']}")
    elif a.ecmd == "report":
        exp = ex.get(a.id)
        if not a.no_sync:
            try:
                sync(QingpingAPI(*load_credentials()), store, quiet=True)
            except (RuntimeError, urllib.error.URLError, OSError) as e:
                print(f"Couldn't sync first, using saved readings: {e}", file=sys.stderr)
        start = int(exp["start"])
        stop = int(exp["stop"]) if exp["stop"] else int(time.time())
        rows = store.readings(start - BASELINE_WINDOW - 3600, stop + AFTER_WINDOW)
        print_summary(exp, summarize(exp, rows))
        path = write_report(store, ex, exp)
        print(f"Page: {path}")
        if a.open and sys.platform == "darwin":
            os.system(f"open '{path}'")


def main() -> None:
    p = argparse.ArgumentParser(description="Save Qingping air monitor readings.")
    p.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    p.add_argument("--format", choices=["csv", "sqlite", "both"], default=DEFAULT_FORMAT)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("devices")
    sub.add_parser("sync")
    r = sub.add_parser("run")
    r.add_argument("--every", type=int, default=300, help="seconds between syncs")
    pl = sub.add_parser("place")
    pl.add_argument("name")
    pl.add_argument("--at", help="'YYYY-MM-DD HH:MM' or 'HH:MM' (default now)")
    sub.add_parser("places")
    lt = sub.add_parser("latest")
    lt.add_argument("-n", type=int, default=10)
    si = sub.add_parser("set-interval")
    si.add_argument("--report", type=int, required=True, help="seconds, at least 60")
    si.add_argument("--collect", type=int, required=True, help="seconds; report must be a multiple")
    si.add_argument("--mac", help="only this monitor (default: all)")
    fm = sub.add_parser("fast")
    fm.add_argument("state", choices=["on", "off"])
    fm.add_argument("--seconds", type=int, default=FAST_SECONDS, help="at least 60")
    fm.add_argument("--mac", help="only this monitor (default: all)")
    bl = sub.add_parser("ble")
    bls = bl.add_subparsers(dest="bcmd", required=True)
    b1 = bls.add_parser("scan")
    b1.add_argument("--seconds", type=int, default=20)
    b2 = bls.add_parser("log")
    b2.add_argument("--every", type=int, default=5, help="seconds between saved readings")
    b2.add_argument("--mac", help="only this monitor, e.g. EC4D3E7DB062")
    b2.add_argument("--page-every", type=int, default=30,
                    help="seconds between refreshes of the experiment page")
    ex = sub.add_parser("experiment")
    exs = ex.add_subparsers(dest="ecmd", required=True)
    e1 = exs.add_parser("start")
    e1.add_argument("name")
    e1.add_argument("--place", default="")
    e1.add_argument("--at")
    e1.add_argument("--fast", action="store_true", help="turn fast mode on now")
    e2 = exs.add_parser("stop")
    e2.add_argument("--at")
    e3 = exs.add_parser("mark")
    e3.add_argument("note")
    e3.add_argument("--at")
    e3.add_argument("--id", help="experiment id (default: the running or latest one)")
    e4 = exs.add_parser("add")
    e4.add_argument("name")
    e4.add_argument("--start", required=True)
    e4.add_argument("--stop", required=True)
    e4.add_argument("--place", default="")
    exs.add_parser("list")
    e5 = exs.add_parser("report")
    e5.add_argument("id", nargs="?")
    e5.add_argument("--open", action="store_true", help="open the page when done")
    e5.add_argument("--no-sync", action="store_true")
    a = p.parse_args()

    store = Store(a.data_dir, a.format)

    if a.cmd == "place":
        ts = parse_time(a.at) if a.at else int(time.time())
        store.add_place(ts, a.name)
        print(f"Readings from {fmt_local(ts)} on will be labeled '{a.name}'.")
        return
    if a.cmd == "places":
        for ts, name in store.places():
            print(f"{fmt_local(ts)}  {name}")
        return
    if a.cmd == "latest":
        for row in store.latest(a.n):
            print(f"{row['time_local']}  {row.get('source') or 'cloud':5} "
                  f"{row['place'] or '-':10} PM2.5 {row['pm25_ugm3']}  "
                  f"PM10 {row['pm10_ugm3']}  CO2 {row['co2_ppm']}  "
                  f"{row['temp_f']}F  RH {row['humidity_pct']}%")
        return

    if a.cmd == "experiment":
        experiment_cmd(a, store)
        return
    if a.cmd == "ble":
        if a.bcmd == "scan":
            ble_scan(a.seconds)
        else:
            ble_log(store, max(1, a.every), a.mac, a.page_every)
        return

    api = QingpingAPI(*load_credentials())
    if a.cmd == "fast":
        if a.seconds < 60:
            sys.exit("Qingping needs at least 60 seconds.")
        fast_mode(api, store, a.state == "on", a.seconds, a.mac)
    elif a.cmd == "devices":
        cmd_devices(api)
    elif a.cmd == "sync":
        sync(api, store)
    elif a.cmd == "run":
        print(f"Saving to {store.dir} every {a.every}s. Ctrl+C to stop.")
        while True:
            try:
                sync(api, store, quiet=True)
            except (RuntimeError, urllib.error.URLError, OSError) as e:
                print(f"{fmt_local(int(time.time()))}  sync failed, will retry: {e}",
                      file=sys.stderr)
            time.sleep(a.every)
    elif a.cmd == "set-interval":
        if a.report < 60 or a.report % a.collect:
            sys.exit("report must be at least 60 and a whole multiple of collect.")
        macs = [a.mac] if a.mac else [d["info"]["mac"] for d in api.devices()]
        api.set_interval(macs, a.report, a.collect)
        print(f"Asked Qingping to set report={a.report}s collect={a.collect}s for {macs}.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
    except (urllib.error.URLError, RuntimeError) as e:
        sys.exit(f"Couldn't reach Qingping's cloud: {e}")
