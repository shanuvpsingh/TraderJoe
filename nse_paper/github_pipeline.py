#!/usr/bin/env python3
"""Delayed Yahoo Finance NSE pipeline for GitHub Actions & local static updates.

Standard library only. Contains NO order endpoints and NO order code.

    python3 -m nse_paper.github_pipeline --watchlist trader/nifty50.txt
    python3 -m nse_paper.github_pipeline --check-holiday
"""

import argparse
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

from nse_paper import backtest, charges, fyers_data, ledger

UA = "Mozilla/5.0 (compatible; day-trader-skill-india/1.0)"
HOSTS = ("query2.finance.yahoo.com", "query1.finance.yahoo.com")
NSE_HOLIDAYS_2026 = {
    "2026-01-15", "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03",
    "2026-04-14", "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02",
    "2026-10-20", "2026-11-10", "2026-11-24", "2026-12-25",
}


def is_nse_trading_day(day):
    if day.weekday() >= 5:
        return False
    return day.isoformat() not in NSE_HOLIDAYS_2026


def yahoo_url(sym, host=HOSTS[0]):
    s = sym.upper()
    ysym = s if s.endswith((".NS", ".BO")) else s.replace(".", "-")
    return "https://%s/v8/finance/chart/%s?range=60d&interval=5m" % (
        host, urllib.parse.quote(ysym))


def _http_text(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def fetch_yahoo_60d_bars(sym, pause=0.3, http_fn=_http_text, sleep_fn=time.sleep):
    """Fetch 60d of 5-minute Yahoo bars with query2->query1 fallback and 1 retry on 429."""
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in HOSTS:
            try:
                raw = http_fn(yahoo_url(sym, host))
                doc = json.loads(raw)
                res = (doc.get("chart") or {}).get("result") or []
                if not res:
                    return []
                r = res[0]
                ts = r.get("timestamp") or []
                q = ((r.get("indicators") or {}).get("quote") or [{}])[0] or {}
                opens = q.get("open") or []
                highs = q.get("high") or []
                lows = q.get("low") or []
                closes = q.get("close") or []
                vols = q.get("volume") or []
                bars = []
                for i, t in enumerate(ts):
                    c = closes[i] if i < len(closes) else None
                    if t is None or c is None:
                        continue
                    o = opens[i] if i < len(opens) and opens[i] is not None else c
                    h = highs[i] if i < len(highs) and highs[i] is not None else c
                    lo = lows[i] if i < len(lows) and lows[i] is not None else c
                    v = vols[i] if i < len(vols) and vols[i] is not None else 0
                    bars.append({"t": int(t), "o": float(o), "h": float(h), "l": float(lo),
                                 "c": float(c), "v": int(v)})
                return bars
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    e.close()
                except Exception:
                    pass
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                return []
            except (urllib.error.URLError, OSError, ValueError) as e:
                last = str(e)
                continue
        if attempt == 0 and saw_429:
            sleep_fn(2.0)
            continue
        break
    return []


def _latest_session_dossiers(bars_by_sym, cfg, target_r, led, target_day=None):
    """Evaluate ORB rules on the latest session in bars_by_sym and append new dossiers."""
    days_map = backtest._group_bars_by_day(bars_by_sym)
    if not days_map:
        return 0
    day_str = target_day or max(days_map)
    res = backtest.run_backtest(bars_by_sym, cfg, target_r=target_r, day_list=[day_str])
    existing = {d.get("dossier_id") for d in led.list_dossiers(date=day_str)}
    added = 0
    for idx, tr in enumerate(res["trades"], 1):
        did = "%s-%s-%s" % (day_str, tr["symbol"], tr["entry_time"].replace(":", ""))
        if did in existing:
            continue
        sym_slots = days_map[day_str].get(tr["symbol"], {})
        day_bars = [sym_slots[k] for k in sorted(sym_slots)]
        or_bars = [sym_slots[k] for k in range(3) if k in sym_slots]
        or_high = max(b["h"] for b in or_bars) if or_bars else tr["entry"]
        or_low = min(b["l"] for b in or_bars) if or_bars else tr["stop"]
        dossier = {
            "dossier_id": did,
            "date": day_str,
            "symbol": tr["symbol"],
            "setup": "orb",
            "data_source": "yahoo",
            "decision": "TAKE",
            "rules_would_take": True,
            "evidence": {
                "opening_range": {"high": round(or_high, 2), "low": round(or_low, 2), "minutes": 15},
                "bars": day_bars,
            },
            "timemachine": None,
            "plan": {
                "entry": tr["entry"],
                "stop": tr["stop"],
                "target": tr["target"],
                "target_r": target_r,
                "qty": tr["qty"],
                "risk_rs": round(tr["qty"] * (tr["entry"] - tr["stop"]), 2),
                "bound_by": "rules",
            },
            "risk": {"verdict": "PASS", "reasons": []},
            "ai_review": {
                "decision": "TAKE",
                "confidence": 3,
                "reasons": ["Delayed Yahoo rules-only ORB signal", "Passed budget & daily risk caps",
                            "Automated GitHub scheduled run"],
                "proves_wrong": "Stop hit at %.2f" % tr["stop"],
                "model": "rules-only",
                "prompt_hash": "rules-only",
            },
        }
        led.record_candidate(dossier, ts_ist="%s %s:00" % (day_str, tr["entry_time"]))
        led.record_fill(did, {"entry_time": tr["entry_time"], "entry_price": tr["entry"], "qty": tr["qty"]},
                        ts_ist="%s %s:01" % (day_str, tr["entry_time"]))
        led.record_exit(did, {
            "exit_time": tr["exit_time"],
            "exit_price": tr["exit_price"],
            "exit_reason": tr["exit_reason"],
            "gross_pnl": tr["gross_pnl"],
            "charges": tr["charges"],
            "charges_detail": tr["charges_detail"],
            "net_pnl": tr["net_pnl"],
            "r_multiple": tr["r_multiple"],
        }, ts_ist="%s %s:00" % (day_str, tr["exit_time"]))
        existing.add(did)
        added += 1
    return added


def run_pipeline(watchlist_path="trader/nifty50.txt", config_path="trader/config.json",
                 bars_db="trader/data/bars.sqlite", ledger_db="trader/data/ledger.sqlite",
                 offline=None, pause=0.25, http_fn=_http_text, sleep_fn=time.sleep):
    with open(watchlist_path, encoding="utf-8") as fh:
        syms = [ln.strip().upper() for ln in fh if ln.strip() and not ln.strip().startswith("#")]
    with open(config_path, encoding="utf-8") as fh:
        cfg = json.load(fh)

    store = fyers_data.BarStore(bars_db)
    try:
        if offline:
            raw = backtest.load_bars_from_offline(offline)
            for s in syms:
                if s in raw and raw[s]:
                    store.upsert_bars(s, raw[s], resolution="5", source="yahoo")
        else:
            for i, s in enumerate(syms):
                if i and pause:
                    sleep_fn(pause)
                bars = fetch_yahoo_60d_bars(s, pause=pause, http_fn=http_fn, sleep_fn=sleep_fn)
                if bars:
                    store.upsert_bars(s, bars, resolution="5", source="yahoo")
        bars_by_sym = {s: store.get_bars(s) for s in syms}
        bars_by_sym = {s: b for s, b in bars_by_sym.items() if b}
    finally:
        store.close()

    if not bars_by_sym:
        raise RuntimeError("no 5-minute bars available for %s" % watchlist_path)

    wf = backtest.walk_forward_backtest(bars_by_sym, cfg, target_r="auto", train_months=1)
    stress_wf = backtest.walk_forward_backtest(
        bars_by_sym, cfg, target_r=wf["chosen_target_r"], train_months=1, stop_slippage_pct=0.05
    )

    led = ledger.DossierLedger(ledger_db)
    try:
        run_id = led.save_backtest_run(wf, stop_rule="or_mid", stress_wf=stress_wf)
        added = _latest_session_dossiers(bars_by_sym, cfg, wf["chosen_target_r"], led)
        chain = led.verify_chain()
    finally:
        led.close()

    return {
        "symbols_loaded": len(bars_by_sym),
        "backtest_run_id": run_id,
        "chosen_target_r": wf["chosen_target_r"],
        "dossiers_added": added,
        "chain_ok": chain["ok"],
        "chain_count": chain["count"],
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Delayed Yahoo NSE pipeline for GitHub dashboard.")
    ap.add_argument("--watchlist", default="trader/nifty50.txt")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--bars-db", default="trader/data/bars.sqlite")
    ap.add_argument("--ledger", default="trader/data/ledger.sqlite")
    ap.add_argument("--offline", help="JSON file {symbol: bars} instead of fetching Yahoo")
    ap.add_argument("--pause", type=float, default=0.25)
    ap.add_argument("--check-holiday", action="store_true", help="skip run cleanly if today IST is NSE holiday/weekend")
    a = ap.parse_args(argv)

    if a.check_holiday:
        today = fyers_data.ist_today()
        if not is_nse_trading_day(today):
            print("NSE closed on %s (weekend or holiday): skipping data fetch." % today.isoformat())
            return 0

    res = run_pipeline(a.watchlist, a.config, a.bars_db, a.ledger, offline=a.offline, pause=a.pause)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
