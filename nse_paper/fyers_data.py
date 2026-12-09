#!/usr/bin/env python3
"""Read-only Fyers v3 market data client and SQLite 5-minute bar store.

Standard library only. Contains NO order endpoints and NO order code.

    python3 -m nse_paper.fyers_data login --open
    python3 -m nse_paper.fyers_data status
    python3 -m nse_paper.fyers_data backfill --watchlist trader/nifty50.txt --days 365
"""

import argparse
import datetime
import hashlib
import json
import os
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

UA = "Mozilla/5.0 (compatible; day-trader-skill-india/1.0)"
AUTH_URL = "https://api-t1.fyers.in/api/v3/generate-authcode"
TOKEN_URL = "https://api-t1.fyers.in/api/v3/validate-authcode"
HISTORY_URL = "https://api-t1.fyers.in/data/history"

DEFAULT_SECRET_PATH = "trader/fyers.secret.json"
DEFAULT_TOKEN_PATH = "trader/fyers.token.json"
DEFAULT_DB_PATH = "trader/data/bars.sqlite"
IST_OFFSET = datetime.timedelta(hours=5, minutes=30)
MAX_DAYS_PER_CHUNK = 95
DEFAULT_PAUSE = 0.25
BACKOFF_429 = 2.0


class FyersDataError(Exception):
    pass


def ist_now():
    utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    return utc + IST_OFFSET


def ist_today():
    return ist_now().date()


def to_fyers_symbol(sym):
    """Convert RELIANCE.NS -> NSE:RELIANCE-EQ. Passes through already-qualified symbols."""
    s = str(sym or "").strip().upper()
    if not s:
        raise FyersDataError("empty symbol")
    if ":" in s:
        return s
    if s.endswith(".NS"):
        return "NSE:%s-EQ" % s[:-3]
    if s.endswith(".BO"):
        return "BSE:%s-A" % s[:-3]
    return "NSE:%s-EQ" % s


def from_fyers_symbol(fsym):
    """Convert NSE:RELIANCE-EQ -> RELIANCE.NS."""
    s = str(fsym or "").strip().upper()
    if s.startswith("NSE:") and s.endswith("-EQ"):
        return s[4:-3] + ".NS"
    if s.startswith("BSE:") and s.endswith("-A"):
        return s[4:-2] + ".BO"
    return s


def load_secret(path=DEFAULT_SECRET_PATH):
    if not os.path.exists(path):
        raise FyersDataError("missing %s (copy trader/fyers.secret.example.json and fill app_id, secret_key, redirect_uri)" % path)
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except ValueError as e:
        raise FyersDataError("%s is not valid JSON: %s" % (path, e))
    for k in ("app_id", "secret_key", "redirect_uri"):
        v = str(doc.get(k) or "").strip()
        if not v or v.startswith("YOUR_"):
            raise FyersDataError("%s is missing a real %s" % (path, k))
    return {"app_id": doc["app_id"].strip(), "secret_key": doc["secret_key"].strip(),
            "redirect_uri": doc["redirect_uri"].strip()}


def app_id_hash(app_id, secret_key):
    raw = "%s:%s" % (app_id, secret_key)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def build_auth_url(secret, state=None):
    st = state or secrets.token_urlsafe(12)
    params = urllib.parse.urlencode({
        "client_id": secret["app_id"],
        "redirect_uri": secret["redirect_uri"],
        "response_type": "code",
        "state": st,
    })
    return "%s?%s" % (AUTH_URL, params), st


def extract_auth_code(text):
    """Accept either the full redirect URL (?auth_code=...) or a raw auth_code."""
    s = str(text or "").strip()
    if not s:
        raise FyersDataError("empty auth_code")
    if s.startswith(("http://", "https://")) or "auth_code=" in s:
        q = urllib.parse.urlparse(s).query if "://" in s else s.lstrip("?")
        params = urllib.parse.parse_qs(q)
        code = (params.get("auth_code") or params.get("code") or [None])[0]
        if not code:
            raise FyersDataError("no auth_code parameter found in redirect URL")
        return code.strip()
    return s


def _http_json(url, method="GET", headers=None, body=None, timeout=20):
    hdrs = {"User-Agent": UA, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    if data is not None:
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raw = ""
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:
            pass
        finally:
            e.close()
        if e.code == 429:
            raise FyersDataError("HTTP 429 rate limited")
        raise FyersDataError("Fyers HTTP %d: %s" % (e.code, raw[:200]))
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise FyersDataError("Fyers request failed: %s" % e)


def exchange_auth_code(secret, auth_code, http_fn=_http_json):
    code = extract_auth_code(auth_code)
    payload = {
        "grant_type": "authorization_code",
        "appIdHash": app_id_hash(secret["app_id"], secret["secret_key"]),
        "code": code,
    }
    res = http_fn(TOKEN_URL, method="POST", body=payload)
    if res.get("s") != "ok" or not res.get("access_token"):
        raise FyersDataError("Fyers auth failed: %s" % (res.get("message") or res))
    return res["access_token"]


def save_token(token_path, app_id, access_token, day=None):
    d = os.path.dirname(token_path)
    if d:
        os.makedirs(d, exist_ok=True)
    doc = {
        "date": (day or ist_today()).isoformat(),
        "app_id": app_id,
        "access_token": access_token,
        "saved_at_ist": ist_now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    tmp = token_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, token_path)
    return doc


def load_token(token_path=DEFAULT_TOKEN_PATH, today=None):
    if not os.path.exists(token_path):
        return None
    try:
        with open(token_path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (ValueError, OSError):
        return None
    day_s = (today or ist_today()).isoformat()
    if doc.get("date") != day_s or not doc.get("access_token") or not doc.get("app_id"):
        return None
    return doc


def date_chunks(start_date, end_date, max_days=MAX_DAYS_PER_CHUNK):
    if start_date > end_date:
        return []
    out = []
    cur = start_date
    while cur <= end_date:
        nxt = min(end_date, cur + datetime.timedelta(days=max_days - 1))
        out.append((cur, nxt))
        cur = nxt + datetime.timedelta(days=1)
    return out


def normalize_candles(candles):
    """Fyers [[ts, o, h, l, c, v], ...] -> sorted deduped list of dicts."""
    by_ts = {}
    for row in candles or []:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts, o, h, lo, c, v = row[:6]
        if ts is None or None in (o, h, lo, c):
            continue
        by_ts[int(ts)] = {
            "t": int(ts), "o": float(o), "h": float(h), "l": float(lo), "c": float(c), "v": int(v or 0)
        }
    return [by_ts[k] for k in sorted(by_ts)]


def fetch_history_chunk(app_id, access_token, symbol, start_date, end_date, resolution="5",
                        http_fn=_http_json, sleep_fn=time.sleep):
    fsym = to_fyers_symbol(symbol)
    params = urllib.parse.urlencode({
        "symbol": fsym,
        "resolution": str(resolution),
        "date_format": "1",
        "range_from": start_date.isoformat(),
        "range_to": end_date.isoformat(),
        "cont_flag": "1",
    })
    url = "%s?%s" % (HISTORY_URL, params)
    headers = {"Authorization": "%s:%s" % (app_id, access_token)}
    for attempt in (0, 1):
        try:
            res = http_fn(url, method="GET", headers=headers)
            break
        except FyersDataError as e:
            if "429" in str(e) and attempt == 0:
                sleep_fn(BACKOFF_429)
                continue
            raise
    status = res.get("s")
    if status == "no_data":
        return []
    if status != "ok":
        raise FyersDataError("Fyers history error for %s (%s to %s): %s" % (
            fsym, start_date, end_date, res.get("message") or res))
    return normalize_candles(res.get("candles") or [])


def fetch_history(app_id, access_token, symbol, start_date, end_date, resolution="5",
                  pause=DEFAULT_PAUSE, http_fn=_http_json, sleep_fn=time.sleep):
    all_bars = {}
    chunks = date_chunks(start_date, end_date)
    for i, (d1, d2) in enumerate(chunks):
        if i and pause:
            sleep_fn(pause)
        bars = fetch_history_chunk(app_id, access_token, symbol, d1, d2, resolution,
                                   http_fn=http_fn, sleep_fn=sleep_fn)
        for b in bars:
            all_bars[b["t"]] = b
    return [all_bars[k] for k in sorted(all_bars)]


class BarStore(object):
    """Local SQLite store for 5-minute OHLCV bars."""

    def __init__(self, db_path=DEFAULT_DB_PATH):
        self.db_path = db_path
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS bars ("
            "symbol TEXT NOT NULL, resolution TEXT NOT NULL, ts INTEGER NOT NULL, "
            "o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL, c REAL NOT NULL, v INTEGER NOT NULL, "
            "source TEXT NOT NULL, PRIMARY KEY (symbol, resolution, ts))"
        )
        self.conn.commit()

    def close(self):
        self.conn.close()

    def upsert_bars(self, symbol, bars, resolution="5", source="fyers"):
        sym = str(symbol).strip().upper()
        rows = [(sym, str(resolution), int(b["t"]), float(b["o"]), float(b["h"]), float(b["l"]),
                 float(b["c"]), int(b.get("v") or 0), source) for b in bars]
        self.conn.executemany(
            "INSERT OR REPLACE INTO bars (symbol, resolution, ts, o, h, l, c, v, source) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
        self.conn.commit()
        return len(rows)

    def get_bars(self, symbol, start_date=None, end_date=None, resolution="5"):
        sym = str(symbol).strip().upper()
        sql = "SELECT ts, o, h, l, c, v FROM bars WHERE symbol = ? AND resolution = ?"
        args = [sym, str(resolution)]
        if start_date is not None:
            start_utc = datetime.datetime.combine(start_date, datetime.time(0, 0)) - IST_OFFSET
            args.append(int((start_utc - datetime.datetime(1970, 1, 1)).total_seconds()))
            sql += " AND ts >= ?"
        if end_date is not None:
            end_utc = datetime.datetime.combine(end_date + datetime.timedelta(days=1), datetime.time(0, 0)) - IST_OFFSET
            args.append(int((end_utc - datetime.datetime(1970, 1, 1)).total_seconds()))
            sql += " AND ts < ?"
        sql += " ORDER BY ts ASC"
        cur = self.conn.execute(sql, args)
        return [{"t": r[0], "o": r[1], "h": r[2], "l": r[3], "c": r[4], "v": r[5]} for r in cur.fetchall()]

    def symbols(self, resolution="5"):
        cur = self.conn.execute("SELECT DISTINCT symbol FROM bars WHERE resolution = ? ORDER BY symbol",
                                (str(resolution),))
        return [r[0] for r in cur.fetchall()]


def to_yahoo_chart_json(symbol, bars):
    """Format stored bars into Yahoo v8 chart JSON so Time Machine / entry / scanner can read them."""
    gran = "5m"
    rmt = (bars[-1]["t"] + 300) if bars else None
    return json.dumps({
        "chart": {
            "result": [{
                "meta": {
                    "symbol": symbol.upper(),
                    "currency": "INR",
                    "dataGranularity": gran,
                    "regularMarketTime": rmt,
                },
                "timestamp": [b["t"] for b in bars],
                "indicators": {
                    "quote": [{
                        "open": [b["o"] for b in bars],
                        "high": [b["h"] for b in bars],
                        "low": [b["l"] for b in bars],
                        "close": [b["c"] for b in bars],
                        "volume": [b["v"] for b in bars],
                    }]
                },
            }],
            "error": None,
        }
    })


def _read_watchlist(path):
    with open(path, encoding="utf-8") as fh:
        return [ln.strip().upper() for ln in fh if ln.strip() and not ln.strip().startswith("#")]


def cmd_login(a):
    secret = load_secret(a.secret)
    url, state = build_auth_url(secret)
    print("Open this Fyers login URL (read-only data app):")
    print(url)
    if a.open:
        webbrowser.open(url)
    code_input = a.code
    if not code_input:
        code_input = input("Paste the redirect URL (or auth_code): ").strip()
    token = exchange_auth_code(secret, code_input)
    doc = save_token(a.token, secret["app_id"], token)
    print("Saved today's Fyers token for %s (%s IST)." % (doc["date"], doc["saved_at_ist"]))
    return 0


def cmd_status(a):
    tok = load_token(a.token)
    if not tok:
        print("No valid Fyers token for today (%s IST). Run: python -m nse_paper.fyers_data login --open"
              % ist_today().isoformat())
        return 1
    print("Fyers token ready for %s (saved %s IST)." % (tok["date"], tok["saved_at_ist"]))
    return 0


def cmd_backfill(a):
    tok = load_token(a.token)
    if not tok:
        raise FyersDataError("no Fyers token for today (%s IST); run login first" % ist_today().isoformat())
    syms = [s.strip().upper() for s in a.symbols.split(",") if s.strip()] if a.symbols else _read_watchlist(a.watchlist)
    end_d = datetime.date.fromisoformat(a.to_date) if a.to_date else ist_today()
    start_d = datetime.date.fromisoformat(a.from_date) if a.from_date else (end_d - datetime.timedelta(days=a.days))
    store = BarStore(a.db)
    total = 0
    try:
        for i, sym in enumerate(syms):
            if i and a.pause:
                time.sleep(a.pause)
            bars = fetch_history(tok["app_id"], tok["access_token"], sym, start_d, end_d,
                                 resolution=a.resolution, pause=a.pause)
            n = store.upsert_bars(sym, bars, resolution=a.resolution, source="fyers")
            total += n
            print("%-15s %6d bars (%s to %s)" % (sym, n, start_d.isoformat(), end_d.isoformat()))
    finally:
        store.close()
    print("Saved %d total bars to %s." % (total, a.db))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Read-only Fyers v3 market data client (no order endpoints).")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("login", help="complete daily Fyers 2FA login and save today's token")
    p.add_argument("--secret", default=DEFAULT_SECRET_PATH)
    p.add_argument("--token", default=DEFAULT_TOKEN_PATH)
    p.add_argument("--code", help="redirect URL or auth_code (optional; prompts if omitted)")
    p.add_argument("--open", action="store_true", help="open the Fyers login page in your browser")

    p = sub.add_parser("status", help="check if today's Fyers token is present")
    p.add_argument("--token", default=DEFAULT_TOKEN_PATH)

    p = sub.add_parser("backfill", help="backfill 5-minute historical bars into SQLite")
    p.add_argument("--watchlist", default="trader/nifty50.txt")
    p.add_argument("--symbols", help="comma-separated .NS symbols instead of watchlist")
    p.add_argument("--days", type=int, default=365)
    p.add_argument("--from", dest="from_date", help="start YYYY-MM-DD")
    p.add_argument("--to", dest="to_date", help="end YYYY-MM-DD")
    p.add_argument("--resolution", default="5")
    p.add_argument("--pause", type=float, default=DEFAULT_PAUSE)
    p.add_argument("--token", default=DEFAULT_TOKEN_PATH)
    p.add_argument("--db", default=DEFAULT_DB_PATH)

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        return {"login": cmd_login, "status": cmd_status, "backfill": cmd_backfill}[a.cmd](a)
    except FyersDataError as e:
        print("fyers_data.py: %s" % e, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
