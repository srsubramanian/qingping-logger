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
           "humidity_pct", "battery_pct"]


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
            self.db = sqlite3.connect(self.db_path)
            self.db.execute(f"""CREATE TABLE IF NOT EXISTS readings (
                {', '.join(c + (' INTEGER' if c == 'timestamp' else '') for c in COLUMNS)},
                PRIMARY KEY (mac, timestamp))""")
        else:
            self.db = None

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
                "SELECT timestamp FROM readings WHERE mac=? AND timestamp>=?", (mac, since))
            return {r[0] for r in cur}
        if not self.csv_path.exists():
            return set()
        with self.csv_path.open() as f:
            return {int(r["timestamp"]) for r in csv.DictReader(f)
                    if r["mac"] == mac and int(r["timestamp"]) >= since}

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
            print(f"{row['time_local']}  {row['place'] or '-':10} PM2.5 {row['pm25_ugm3']}  "
                  f"PM10 {row['pm10_ugm3']}  CO2 {row['co2_ppm']}  "
                  f"{row['temp_f']}F  RH {row['humidity_pct']}%")
        return

    api = QingpingAPI(*load_credentials())
    if a.cmd == "devices":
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
