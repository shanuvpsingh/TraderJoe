#!/usr/bin/env python3
"""1-year walk-forward NSE intraday ORB backtest engine. Standard library only.

Replays 5-minute bars chronologically with zero look-ahead, realistic NSE
intraday statutory + brokerage charges, and optional stop-slippage stress test.

    python3 -m nse_paper.backtest --db trader/data/bars.sqlite --watchlist trader/nifty50.txt
    python3 -m nse_paper.backtest --offline tests/fixtures/nse_sample.json --target-r auto --stress
"""

import argparse
import datetime
import json
import math
import os
import sys

from nse_paper.charges import compute_intraday_charges
from nse_paper.fyers_data import BarStore, IST_OFFSET
from nse_paper.ledger import DEFAULT_LEDGER_DB, DossierLedger

OPEN_MIN = 9 * 60 + 15
CLOSE_MIN = 15 * 60 + 30
BAR_MIN = 5


class BacktestError(Exception):
    pass


def _hhmm_min(text):
    parts = str(text).strip().split(":")
    return int(parts[0]) * 60 + int(parts[1])


def _floor_cents(val):
    return math.floor(round(val * 100.0, 6)) / 100.0


def _round_cents(val):
    return round(float(val) + 1e-12, 2)


def _group_bars_by_day(bars_by_sym):
    """{sym: [bars]} -> {date_str: {sym: {slot: bar_with_ist}}}."""
    days = {}
    epoch = datetime.datetime(1970, 1, 1)
    for sym, bars in bars_by_sym.items():
        for b in bars:
            ts = int(b["t"])
            if ts % (BAR_MIN * 60):
                continue
            ist = epoch + datetime.timedelta(seconds=ts) + IST_OFFSET
            mins = ist.hour * 60 + ist.minute
            if mins < OPEN_MIN or mins >= CLOSE_MIN:
                continue
            slot = (mins - OPEN_MIN) // BAR_MIN
            d_str = ist.date().isoformat()
            days.setdefault(d_str, {}).setdefault(sym, {})[slot] = {
                "t": ts,
                "close_ts": ts + BAR_MIN * 60,
                "close_min": mins + BAR_MIN,
                "o": float(b["o"]),
                "h": float(b["h"]),
                "l": float(b["l"]),
                "c": float(b["c"]),
                "v": int(b.get("v") or 0),
                "time_str": "%02d:%02d" % divmod(mins + BAR_MIN, 60),
            }
    return days


def _size_shares(entry, stop, cash_avail, cfg):
    risk = round(entry - stop, 2)
    if risk <= 0:
        return 0
    budget = float(cfg.get("budget") or 200000)
    buf_pct = float(cfg.get("cash_buffer_pct") or 10)
    pos_pct = float(cfg.get("max_position_pct") or 75)
    max_order = float(cfg.get("max_order_usd") or 150000)
    max_loss = float(cfg.get("max_loss_per_trade_usd") or 2000)
    min_order = float(cfg.get("min_order_usd") or 5)

    usable_cash = max(0.0, cash_avail - budget * buf_pct / 100.0)
    cap_amt = budget * pos_pct / 100.0
    limits = [
        int(math.floor(max_loss / risk + 1e-9)),
        int(math.floor(cap_amt / entry + 1e-9)),
        int(math.floor(max_order / entry + 1e-9)),
        int(math.floor(usable_cash / entry + 1e-9)),
    ]
    qty = max(0, min(limits))
    if qty * entry < min_order:
        return 0
    return qty


def run_backtest(bars_by_sym, cfg, target_r=2.0, stop_rule="or_mid", or_minutes=15,
                 stop_slippage_pct=0.0, day_list=None, rates=None):
    """Run chronological NSE ORB backtest with zero look-ahead and Indian charges."""
    if or_minutes < 5 or or_minutes % 5:
        raise BacktestError("or_minutes must be a positive multiple of 5")
    if stop_rule not in ("or_mid", "or_low"):
        raise BacktestError("stop_rule must be or_mid or or_low")
    n_or = or_minutes // BAR_MIN
    before_min = _hhmm_min(cfg.get("no_entries_before") or "09:30")
    after_min = _hhmm_min(cfg.get("no_entries_after") or "14:45")
    flat_min = _hhmm_min(cfg.get("flat_by") or "15:15")
    if flat_min > CLOSE_MIN or flat_min <= OPEN_MIN + or_minutes:
        raise BacktestError("invalid flat_by %s" % cfg.get("flat_by"))
    flat_slot = (flat_min - OPEN_MIN) // BAR_MIN - 1
    max_trades = int(cfg.get("max_trades_per_day") or 3)
    max_daily_loss = float(cfg.get("max_daily_loss_usd") or 10000)
    min_rr = float(cfg.get("min_reward_risk") or 1.0)
    start_budget = float(cfg.get("budget") or 200000)

    days_map = _group_bars_by_day(bars_by_sym)
    ordered_days = sorted(day_list) if day_list is not None else sorted(days_map)
    equity = start_budget
    trades = []
    daily_records = []

    for d_str in ordered_days:
        sym_slots = days_map.get(d_str)
        if not sym_slots:
            continue
        # Prepare opening ranges per symbol (only symbols with all opening-range bars)
        or_info = {}
        for sym, sdict in sym_slots.items():
            if all(k in sdict for k in range(n_or)):
                oh = max(sdict[k]["h"] for k in range(n_or))
                ol = min(sdict[k]["l"] for k in range(n_or))
                if oh > ol:
                    or_info[sym] = {"oh": oh, "ol": ol, "or_end_ts": sdict[n_or - 1]["close_ts"]}

        open_pos = {}     # sym -> position dict
        entered_today = set()
        day_trades_n = 0
        day_risk_used = 0.0
        day_net = 0.0
        stopped_by_limit = False

        # Step bar-by-bar from the first bar after opening range through flat_slot
        for slot in range(n_or, flat_slot + 1):
            bar_close_min = OPEN_MIN + (slot + 1) * BAR_MIN

            # 1. Manage existing open positions on this bar (stop checked before target)
            for sym in sorted(list(open_pos)):
                pos = open_pos[sym]
                b = sym_slots.get(sym, {}).get(slot)
                if not b:
                    continue
                exit_px = None
                reason = None
                if b["l"] <= pos["stop"]:
                    exit_px = _round_cents(pos["stop"] * (1.0 - stop_slippage_pct / 100.0))
                    reason = "stop"
                elif b["h"] >= pos["target"]:
                    exit_px = pos["target"]
                    reason = "target"
                elif slot == flat_slot:
                    exit_px = _round_cents(b["c"])
                    reason = "flat_by"

                if exit_px is not None:
                    chg = compute_intraday_charges(pos["qty"], pos["entry"], exit_px, rates=rates)
                    r_mult = (exit_px - pos["entry"]) / pos["risk_per_share"]
                    equity = round(equity + chg["net_pnl"], 2)
                    day_net = round(day_net + chg["net_pnl"], 2)
                    trades.append({
                        "date": d_str,
                        "symbol": sym,
                        "qty": pos["qty"],
                        "entry": pos["entry"],
                        "stop": pos["stop"],
                        "target": pos["target"],
                        "exit_price": exit_px,
                        "exit_reason": reason,
                        "entry_time": pos["entry_time"],
                        "exit_time": b["time_str"],
                        "entry_bar_ts": pos["entry_bar_ts"],
                        "exit_bar_ts": b["t"],
                        "or_end_ts": pos["or_end_ts"],
                        "gross_pnl": chg["gross_pnl"],
                        "charges": chg["total"],
                        "charges_detail": chg,
                        "net_pnl": chg["net_pnl"],
                        "r_multiple": round(r_mult, 3),
                    })
                    del open_pos[sym]

            # 2. Check new entries at this bar's close (never on flat_slot, never after no_entries_after)
            if slot == flat_slot or bar_close_min < before_min or bar_close_min > after_min:
                continue
            if day_trades_n >= max_trades or day_risk_used >= max_daily_loss - 1e-9:
                stopped_by_limit = True
                continue

            # Find fresh breakouts at this exact bar (first close above oh)
            cands = []
            for sym, info in or_info.items():
                if sym in entered_today or sym in open_pos:
                    continue
                b = sym_slots.get(sym, {}).get(slot)
                if not b:
                    continue
                # Must be the FIRST completed bar after OR to close > oh (no look-ahead)
                earlier_broke = any(
                    sym_slots[sym][k]["c"] > info["oh"]
                    for k in range(n_or, slot) if k in sym_slots[sym]
                )
                if earlier_broke:
                    continue
                if b["c"] > info["oh"]:
                    cands.append((b["c"] * b["v"], sym, b, info))

            # Deterministic liquidity ranking (price * volume desc, then symbol)
            cands.sort(key=lambda x: (-x[0], x[1]))
            for _, sym, b, info in cands:
                if day_trades_n >= max_trades or day_risk_used >= max_daily_loss - 1e-9:
                    stopped_by_limit = True
                    break
                entry_px = _round_cents(b["c"])
                raw_stop = ((info["oh"] + info["ol"]) / 2.0) if stop_rule == "or_mid" else info["ol"]
                stop_px = _floor_cents(raw_stop)
                risk = round(entry_px - stop_px, 2)
                if risk <= 0 or risk < entry_px * 0.0005:
                    continue
                target_px = _round_cents(entry_px + target_r * risk)
                if (target_px - entry_px) / risk < min_rr - 1e-9:
                    continue

                deployed = sum(p["qty"] * p["entry"] for p in open_pos.values())
                cash_avail = max(0.0, equity - deployed)
                qty = _size_shares(entry_px, stop_px, cash_avail, cfg)
                if qty <= 0:
                    continue
                trade_risk = round(qty * risk, 2)
                if day_risk_used + trade_risk > max_daily_loss + 1e-9:
                    stopped_by_limit = True
                    continue

                open_pos[sym] = {
                    "qty": qty,
                    "entry": entry_px,
                    "stop": stop_px,
                    "target": target_px,
                    "risk_per_share": risk,
                    "entry_time": b["time_str"],
                    "entry_bar_ts": b["t"],
                    "or_end_ts": info["or_end_ts"],
                }
                entered_today.add(sym)
                day_trades_n += 1
                day_risk_used += trade_risk

        # Force-close safety if last bar was missing at flat_slot
        for sym in sorted(list(open_pos)):
            pos = open_pos[sym]
            sdict = sym_slots.get(sym, {})
            last_k = max((k for k in sdict if k <= flat_slot), default=None)
            if last_k is None:
                continue
            b = sdict[last_k]
            if b["t"] <= pos["entry_bar_ts"]:
                continue
            exit_px = _round_cents(b["c"])
            chg = compute_intraday_charges(pos["qty"], pos["entry"], exit_px, rates=rates)
            r_mult = (exit_px - pos["entry"]) / pos["risk_per_share"]
            equity = round(equity + chg["net_pnl"], 2)
            day_net = round(day_net + chg["net_pnl"], 2)
            trades.append({
                "date": d_str,
                "symbol": sym,
                "qty": pos["qty"],
                "entry": pos["entry"],
                "stop": pos["stop"],
                "target": pos["target"],
                "exit_price": exit_px,
                "exit_reason": "flat_by",
                "entry_time": pos["entry_time"],
                "exit_time": b["time_str"],
                "entry_bar_ts": pos["entry_bar_ts"],
                "exit_bar_ts": b["t"],
                "or_end_ts": pos["or_end_ts"],
                "gross_pnl": chg["gross_pnl"],
                "charges": chg["total"],
                "charges_detail": chg,
                "net_pnl": chg["net_pnl"],
                "r_multiple": round(r_mult, 3),
            })

        daily_records.append({
            "date": d_str,
            "trades": day_trades_n,
            "net_pnl": day_net,
            "equity": equity,
            "stopped_by_limit": stopped_by_limit,
        })

    metrics = summarize_metrics(trades, daily_records, start_budget)
    return {"trades": trades, "daily": daily_records, "metrics": metrics}


def summarize_metrics(trades, daily_records, start_budget):
    n = len(trades)
    gross = round(sum(t["gross_pnl"] for t in trades), 2)
    charges = round(sum(t["charges"] for t in trades), 2)
    net = round(sum(t["net_pnl"] for t in trades), 2)
    wins = [t for t in trades if t["net_pnl"] > 0]
    losses = [t for t in trades if t["net_pnl"] <= 0]
    targets = [t for t in trades if t["exit_reason"] == "target"]
    win_sum = sum(t["net_pnl"] for t in wins)
    loss_sum = abs(sum(t["net_pnl"] for t in losses))
    pf = round(win_sum / loss_sum, 3) if loss_sum > 0 else (999.0 if win_sum > 0 else 0.0)

    # Max drawdown from equity curve
    peak = start_budget
    max_dd = 0.0
    max_dd_pct = 0.0
    eq = start_budget
    for t in trades:
        eq += t["net_pnl"]
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd
            max_dd_pct = (dd / peak * 100.0) if peak > 0 else 0.0

    # Win / loss streaks
    cur_w = cur_l = max_w = max_l = 0
    for t in trades:
        if t["net_pnl"] > 0:
            cur_w += 1
            cur_l = 0
            max_w = max(max_w, cur_w)
        else:
            cur_l += 1
            cur_w = 0
            max_l = max(max_l, cur_l)

    return {
        "trades": n,
        "gross_pnl": gross,
        "charges": charges,
        "charges_pct_of_gross": round(100.0 * charges / abs(gross), 2) if gross else 0.0,
        "net_pnl": net,
        "win_rate_pct": round(100.0 * len(wins) / n, 2) if n else 0.0,
        "hit_rate_pct": round(100.0 * len(targets) / n, 2) if n else 0.0,
        "avg_r": round(sum(t["r_multiple"] for t in trades) / n, 3) if n else 0.0,
        "expectancy_rs": round(net / n, 2) if n else 0.0,
        "profit_factor": pf,
        "max_drawdown_rs": round(max_dd, 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "max_win_streak": max_w,
        "max_loss_streak": max_l,
        "daily_limit_days": sum(1 for d in daily_records if d["stopped_by_limit"]),
        "ending_equity": round(start_budget + net, 2),
    }


def verify_no_lookahead(trades):
    """Verify every trade entered after OR completed and exited strictly after entry bar."""
    for t in trades:
        if t["entry_bar_ts"] < t["or_end_ts"]:
            raise BacktestError("look-ahead violation on %s %s: entry before OR end" % (t["date"], t["symbol"]))
        if t["exit_bar_ts"] <= t["entry_bar_ts"]:
            raise BacktestError("look-ahead violation on %s %s: exit not after entry bar" % (t["date"], t["symbol"]))
    return True


def split_walk_forward(days, train_months=8):
    ordered = sorted(days)
    if not ordered:
        return [], []
    months = sorted({d[:7] for d in ordered})
    if len(months) <= 1:
        cut = max(1, int(len(ordered) * 2 / 3))
        return ordered[:cut], ordered[cut:]
    train_m = set(months[:min(train_months, len(months) - 1)])
    train_days = [d for d in ordered if d[:7] in train_m]
    test_days = [d for d in ordered if d[:7] not in train_m]
    return train_days, test_days


def walk_forward_backtest(bars_by_sym, cfg, target_r="auto", stop_rule="or_mid", or_minutes=15,
                          train_months=8, stop_slippage_pct=0.0, rates=None):
    all_days = sorted(_group_bars_by_day(bars_by_sym))
    train_days, test_days = split_walk_forward(all_days, train_months=train_months)
    if target_r == "auto":
        r1 = run_backtest(bars_by_sym, cfg, target_r=1.0, stop_rule=stop_rule, or_minutes=or_minutes,
                          stop_slippage_pct=stop_slippage_pct, day_list=train_days, rates=rates)
        r2 = run_backtest(bars_by_sym, cfg, target_r=2.0, stop_rule=stop_rule, or_minutes=or_minutes,
                          stop_slippage_pct=stop_slippage_pct, day_list=train_days, rates=rates)
        chosen_r = 2.0 if r2["metrics"]["net_pnl"] > r1["metrics"]["net_pnl"] else 1.0
        train_res = r2 if chosen_r == 2.0 else r1
    else:
        chosen_r = float(target_r)
        train_res = run_backtest(bars_by_sym, cfg, target_r=chosen_r, stop_rule=stop_rule, or_minutes=or_minutes,
                                 stop_slippage_pct=stop_slippage_pct, day_list=train_days, rates=rates)
    test_res = run_backtest(bars_by_sym, cfg, target_r=chosen_r, stop_rule=stop_rule, or_minutes=or_minutes,
                            stop_slippage_pct=stop_slippage_pct, day_list=test_days, rates=rates)
    verify_no_lookahead(train_res["trades"])
    verify_no_lookahead(test_res["trades"])

    budget = float(cfg.get("budget") or 200000)
    tm = test_res["metrics"]
    gate_a = {
        "net_pnl_positive": tm["net_pnl"] > 0 and train_res["metrics"]["net_pnl"] > 0,
        "profit_factor_ok": tm["profit_factor"] >= 1.2,
        "drawdown_ok": tm["max_drawdown_rs"] < 0.10 * budget,
    }
    gate_a["passed"] = all(gate_a.values())
    return {
        "chosen_target_r": chosen_r,
        "train_days": len(train_days),
        "test_days": len(test_days),
        "train": train_res,
        "test": test_res,
        "gate_a": gate_a,
    }


def load_bars_from_offline(path):
    with open(path, encoding="utf-8") as fh:
        doc = json.load(fh)
    if not isinstance(doc, dict):
        raise BacktestError("%s must be a JSON object {symbol: bars_or_chart}" % path)
    out = {}
    for sym, val in doc.items():
        if isinstance(val, list):
            out[sym.upper()] = val
        elif isinstance(val, dict) and "chart" in val:
            r = val["chart"]["result"][0]
            q = r["indicators"]["quote"][0]
            ts = r["timestamp"]
            out[sym.upper()] = [
                {"t": ts[i], "o": q["open"][i], "h": q["high"][i], "l": q["low"][i], "c": q["close"][i],
                 "v": (q["volume"][i] or 0) if q.get("volume") else 0}
                for i in range(len(ts)) if q["close"][i] is not None
            ]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description="1-year walk-forward NSE ORB backtest (Phase 1).")
    ap.add_argument("--db", default="trader/data/bars.sqlite")
    ap.add_argument("--offline", help="JSON file {symbol: bars} instead of SQLite")
    ap.add_argument("--watchlist", default="trader/nifty50.txt")
    ap.add_argument("--config", default="trader/config.json")
    ap.add_argument("--target-r", default="auto", help="1, 2, or auto (walk-forward pick)")
    ap.add_argument("--stop-rule", default="or_mid", choices=["or_mid", "or_low"])
    ap.add_argument("--or-minutes", type=int, default=15)
    ap.add_argument("--train-months", type=int, default=8)
    ap.add_argument("--stress", action="store_true", help="also test 0.05%% stop slippage")
    ap.add_argument("--save", action="store_true", help="save backtest run into the ledger DB for the dashboard")
    ap.add_argument("--ledger", default=DEFAULT_LEDGER_DB)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    with open(a.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    with open(a.watchlist, encoding="utf-8") as fh:
        syms = [ln.strip().upper() for ln in fh if ln.strip() and not ln.strip().startswith("#")]

    if a.offline:
        raw = load_bars_from_offline(a.offline)
        bars_by_sym = {s: raw[s] for s in syms if s in raw} if syms else raw
    else:
        if not os.path.exists(a.db):
            print("backtest.py: no SQLite bar store at %s (run fyers_data backfill first)" % a.db, file=sys.stderr)
            return 1
        store = BarStore(a.db)
        try:
            bars_by_sym = {s: store.get_bars(s) for s in syms}
        finally:
            store.close()
        bars_by_sym = {s: b for s, b in bars_by_sym.items() if b}

    if not bars_by_sym:
        print("backtest.py: no 5-minute bars found for the selected symbols", file=sys.stderr)
        return 1

    wf = walk_forward_backtest(bars_by_sym, cfg, target_r=a.target_r, stop_rule=a.stop_rule,
                               or_minutes=a.or_minutes, train_months=a.train_months)
    stress_wf = None
    if a.stress:
        stress_wf = walk_forward_backtest(bars_by_sym, cfg, target_r=wf["chosen_target_r"], stop_rule=a.stop_rule,
                                          or_minutes=a.or_minutes, train_months=a.train_months, stop_slippage_pct=0.05)

    saved_run_id = None
    if a.save:
        led = DossierLedger(a.ledger)
        try:
            saved_run_id = led.save_backtest_run(wf, stop_rule=a.stop_rule, stress_wf=stress_wf)
        finally:
            led.close()

    if a.json:
        out = {
            "run_id": saved_run_id,
            "chosen_target_r": wf["chosen_target_r"],
            "train_days": wf["train_days"],
            "test_days": wf["test_days"],
            "train_metrics": wf["train"]["metrics"],
            "test_metrics": wf["test"]["metrics"],
            "gate_a": wf["gate_a"],
        }
        if stress_wf:
            out["stress_test_metrics"] = stress_wf["test"]["metrics"]
        print(json.dumps(out, indent=2))
        return 0

    for label, m in (("Train", wf["train"]["metrics"]), ("Out-of-sample Test", wf["test"]["metrics"])):
        print("%s (target %gR): %d trades | Gross Rs %.2f | Charges Rs %.2f | Net Rs %.2f | Win %.1f%% | "
              "PF %.2f | MaxDD Rs %.2f (%.2f%%)" % (
                  label, wf["chosen_target_r"], m["trades"], m["gross_pnl"], m["charges"], m["net_pnl"],
                  m["win_rate_pct"], m["profit_factor"], m["max_drawdown_rs"], m["max_drawdown_pct"]))
    if stress_wf:
        sm = stress_wf["test"]["metrics"]
        print("Stress Test (0.05%% stop slip): %d trades | Net Rs %.2f | PF %.2f | MaxDD Rs %.2f"
              % (sm["trades"], sm["net_pnl"], sm["profit_factor"], sm["max_drawdown_rs"]))
    print("Gate A: %s (%s)" % ("PASS" if wf["gate_a"]["passed"] else "FAIL", wf["gate_a"]))
    if saved_run_id:
        print("Saved backtest run %s to %s." % (saved_run_id, a.ledger))
    return 0


if __name__ == "__main__":
    sys.exit(main())
