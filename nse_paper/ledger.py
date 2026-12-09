#!/usr/bin/env python3
"""Append-only SQLite trade dossier ledger with SHA-256 hash chain. Standard library only.

Contains NO order endpoints and NO order code.

    python3 -m nse_paper.ledger verify
    python3 -m nse_paper.ledger list
"""

import argparse
import datetime
import hashlib
import json
import os
import sqlite3
import sys

from nse_paper.fyers_data import IST_OFFSET, load_token

DEFAULT_LEDGER_DB = "trader/data/ledger.sqlite"
DEFAULT_DOSSIER_DIR = "trader/dossiers"
DEFAULT_STOP_FILE = "STOP"
GENESIS_HASH = "0" * 64


class LedgerError(Exception):
    pass


def _ist_now_str():
    utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    return (utc + IST_OFFSET).strftime("%Y-%m-%d %H:%M:%S")


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def compute_entry_hash(dossier_id, event_type, ts_ist, payload_json, prev_hash):
    blob = "%s|%s|%s|%s|%s" % (dossier_id, event_type, ts_ist, payload_json, prev_hash)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def is_kill_switch_active(stop_file=DEFAULT_STOP_FILE):
    return os.path.exists(stop_file)


def set_kill_switch(active, stop_file=DEFAULT_STOP_FILE):
    if active:
        d = os.path.dirname(stop_file)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(stop_file, "w", encoding="utf-8") as fh:
            fh.write("STOPPED %s IST\n" % _ist_now_str())
    else:
        if os.path.exists(stop_file):
            os.remove(stop_file)
    return is_kill_switch_active(stop_file)


class DossierLedger(object):
    """Append-only SQLite ledger with SHA-256 hash chaining."""

    def __init__(self, db_path=DEFAULT_LEDGER_DB):
        self.db_path = db_path
        d = os.path.dirname(db_path)
        if d:
            os.makedirs(d, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS ledger_events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                dossier_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                ts_ist TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                entry_hash TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS backtest_runs (
                run_id TEXT PRIMARY KEY,
                created_at_ist TEXT NOT NULL,
                chosen_target_r REAL NOT NULL,
                stop_rule TEXT NOT NULL,
                train_days INTEGER NOT NULL,
                test_days INTEGER NOT NULL,
                train_metrics_json TEXT NOT NULL,
                test_metrics_json TEXT NOT NULL,
                stress_metrics_json TEXT,
                gate_a_json TEXT NOT NULL,
                trades_json TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bar_crosschecks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                symbol TEXT NOT NULL,
                mismatches INTEGER NOT NULL,
                detail_json TEXT NOT NULL,
                checked_at_ist TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self):
        self.conn.close()

    def _head_hash(self):
        row = self.conn.execute(
            "SELECT entry_hash FROM ledger_events ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return row["entry_hash"] if row else GENESIS_HASH

    def append_event(self, dossier_id, event_type, payload, ts_ist=None):
        ts = ts_ist or _ist_now_str()
        pjson = _canon(payload)
        prev = self._head_hash()
        ehash = compute_entry_hash(dossier_id, event_type, ts, pjson, prev)
        cur = self.conn.execute(
            "INSERT INTO ledger_events (dossier_id, event_type, ts_ist, payload_json, prev_hash, entry_hash) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (dossier_id, event_type, ts, pjson, prev, ehash),
        )
        self.conn.commit()
        return {"seq": cur.lastrowid, "dossier_id": dossier_id, "event_type": event_type,
                "ts_ist": ts, "prev_hash": prev, "entry_hash": ehash}

    def verify_chain(self):
        rows = self.conn.execute(
            "SELECT seq, dossier_id, event_type, ts_ist, payload_json, prev_hash, entry_hash "
            "FROM ledger_events ORDER BY seq ASC"
        ).fetchall()
        expected_prev = GENESIS_HASH
        for r in rows:
            if r["prev_hash"] != expected_prev:
                return {"ok": False, "count": len(rows), "broken_at": r["seq"],
                        "reason": "prev_hash mismatch at seq %d" % r["seq"],
                        "head_hash": expected_prev}
            expected_hash = compute_entry_hash(
                r["dossier_id"], r["event_type"], r["ts_ist"], r["payload_json"], r["prev_hash"]
            )
            if r["entry_hash"] != expected_hash:
                return {"ok": False, "count": len(rows), "broken_at": r["seq"],
                        "reason": "entry_hash mismatch at seq %d" % r["seq"],
                        "head_hash": expected_prev}
            expected_prev = r["entry_hash"]
        return {"ok": True, "count": len(rows), "broken_at": None, "reason": "ok",
                "head_hash": expected_prev}

    def record_candidate(self, dossier, ts_ist=None):
        """Append a full candidate OPEN event (identity, evidence, odds, plan, risk, ai_review, decision)."""
        did = dossier["dossier_id"]
        return self.append_event(did, "CANDIDATE", dossier, ts_ist=ts_ist)

    def record_fill(self, dossier_id, fill_info, ts_ist=None):
        return self.append_event(dossier_id, "PAPER_FILL", fill_info, ts_ist=ts_ist)

    def record_exit(self, dossier_id, exit_info, ts_ist=None):
        return self.append_event(dossier_id, "PAPER_EXIT", exit_info, ts_ist=ts_ist)

    def record_correction(self, dossier_id, target_seq, note, patch, ts_ist=None):
        return self.append_event(dossier_id, "CORRECTION", {
            "target_seq": target_seq, "note": note, "patch": patch
        }, ts_ist=ts_ist)

    def _assemble_dossier(self, events):
        doc = {"events": [], "corrections": []}
        for ev in events:
            payload = json.loads(ev["payload_json"])
            etype = ev["event_type"]
            doc["events"].append({"seq": ev["seq"], "event_type": etype, "ts_ist": ev["ts_ist"],
                                  "entry_hash": ev["entry_hash"]})
            if etype == "CANDIDATE":
                doc.update(payload)
            elif etype == "PAPER_FILL":
                doc["fill"] = payload
            elif etype == "PAPER_EXIT":
                doc["exit"] = payload
            elif etype == "CORRECTION":
                doc["corrections"].append({"seq": ev["seq"], "ts_ist": ev["ts_ist"], **payload})
                if isinstance(payload.get("patch"), dict):
                    doc.update(payload["patch"])
        return doc

    def get_dossier(self, dossier_id):
        rows = self.conn.execute(
            "SELECT seq, dossier_id, event_type, ts_ist, payload_json, prev_hash, entry_hash "
            "FROM ledger_events WHERE dossier_id = ? ORDER BY seq ASC",
            (dossier_id,),
        ).fetchall()
        if not rows:
            return None
        return self._assemble_dossier(rows)

    def list_dossiers(self, date=None):
        rows = self.conn.execute(
            "SELECT seq, dossier_id, event_type, ts_ist, payload_json, prev_hash, entry_hash "
            "FROM ledger_events ORDER BY seq ASC"
        ).fetchall()
        grouped = {}
        order = []
        for r in rows:
            did = r["dossier_id"]
            if did not in grouped:
                grouped[did] = []
                order.append(did)
            grouped[did].append(r)
        out = [self._assemble_dossier(grouped[did]) for did in order]
        if date:
            out = [d for d in out if d.get("date") == date]
        return out

    def save_backtest_run(self, wf, stop_rule="or_mid", stress_wf=None, run_id=None):
        rid = run_id or ("bt-" + _ist_now_str().replace(" ", "T").replace(":", ""))
        all_trades = wf["train"]["trades"] + wf["test"]["trades"]
        self.conn.execute(
            "INSERT OR REPLACE INTO backtest_runs "
            "(run_id, created_at_ist, chosen_target_r, stop_rule, train_days, test_days, "
            "train_metrics_json, test_metrics_json, stress_metrics_json, gate_a_json, trades_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rid,
                _ist_now_str(),
                float(wf["chosen_target_r"]),
                str(stop_rule),
                int(wf["train_days"]),
                int(wf["test_days"]),
                _canon(wf["train"]["metrics"]),
                _canon(wf["test"]["metrics"]),
                _canon(stress_wf["test"]["metrics"]) if stress_wf else None,
                _canon(wf["gate_a"]),
                _canon(all_trades),
            ),
        )
        self.conn.commit()
        return rid

    def latest_backtest(self):
        row = self.conn.execute(
            "SELECT * FROM backtest_runs ORDER BY created_at_ist DESC LIMIT 1"
        ).fetchone()
        if not row:
            return None
        return {
            "run_id": row["run_id"],
            "created_at_ist": row["created_at_ist"],
            "chosen_target_r": row["chosen_target_r"],
            "stop_rule": row["stop_rule"],
            "train_days": row["train_days"],
            "test_days": row["test_days"],
            "train_metrics": json.loads(row["train_metrics_json"]),
            "test_metrics": json.loads(row["test_metrics_json"]),
            "stress_metrics": json.loads(row["stress_metrics_json"]) if row["stress_metrics_json"] else None,
            "gate_a": json.loads(row["gate_a_json"]),
            "trades": json.loads(row["trades_json"]),
        }

    def record_crosscheck(self, date, symbol, mismatches, detail):
        self.conn.execute(
            "INSERT INTO bar_crosschecks (date, symbol, mismatches, detail_json, checked_at_ist) "
            "VALUES (?, ?, ?, ?, ?)",
            (date, symbol.upper(), int(mismatches), _canon(detail), _ist_now_str()),
        )
        self.conn.commit()

    def list_crosschecks(self, limit=50):
        rows = self.conn.execute(
            "SELECT * FROM bar_crosschecks ORDER BY id DESC LIMIT ?", (int(limit),)
        ).fetchall()
        return [{
            "id": r["id"], "date": r["date"], "symbol": r["symbol"],
            "mismatches": r["mismatches"], "detail": json.loads(r["detail_json"]),
            "checked_at_ist": r["checked_at_ist"],
        } for r in rows]


def write_dossier_markdown(dossier, out_dir=DEFAULT_DOSSIER_DIR):
    os.makedirs(out_dir, exist_ok=True)
    did = dossier["dossier_id"]
    path = os.path.join(out_dir, "%s.md" % did)
    plan = dossier.get("plan") or {}
    ai = dossier.get("ai_review") or {}
    tm_res = dossier.get("timemachine") or {}
    ex = dossier.get("exit") or {}
    chg = ex.get("charges_detail") or {}
    lines = [
        "# Trade Dossier: %s" % did,
        "",
        "- **Date**: %s" % dossier.get("date", ""),
        "- **Symbol**: %s" % dossier.get("symbol", ""),
        "- **Setup**: %s" % dossier.get("setup", "orb"),
        "- **Data Source**: %s" % dossier.get("data_source", "fyers"),
        "- **Decision**: %s (rules_would_take=%s)" % (dossier.get("decision", ""), dossier.get("rules_would_take")),
        "",
        "## Plan",
        "- Entry: %.2f | Stop: %.2f | Target: %.2f (%sR)" % (
            float(plan.get("entry") or 0), float(plan.get("stop") or 0),
            float(plan.get("target") or 0), plan.get("target_r", "")),
        "- Qty: %s | Risk: Rs %.2f | Bound by: %s" % (
            plan.get("qty", 0), float(plan.get("risk_rs") or 0), plan.get("bound_by", "")),
        "",
        "## Time Machine",
        "- Target first: %.1f%% | Stop first: %.1f%% | Neither at 15:15: %.1f%% (seed %s)" % (
            100.0 * float(tm_res.get("p_target") or 0),
            100.0 * float(tm_res.get("p_stop") or 0),
            100.0 * float(tm_res.get("p_neither") or 0),
            tm_res.get("seed", "")),
        "",
        "## AI Review",
        "- Decision: %s | Confidence: %s/5 | Model: %s" % (
            ai.get("decision", "N/A"), ai.get("confidence", "-"), ai.get("model", "rules-only")),
        "- Proves wrong: %s" % ai.get("proves_wrong", ""),
    ]
    for r in ai.get("reasons") or []:
        lines.append("  - %s" % r)
    if ex:
        lines += [
            "",
            "## Paper Result",
            "- Exit: %s at %.2f (%s)" % (ex.get("exit_time", ""), float(ex.get("exit_price") or 0),
                                          ex.get("exit_reason", "")),
            "- Gross P&L: Rs %.2f | Charges: Rs %.2f | Net P&L: Rs %.2f | R: %+.2f" % (
                float(ex.get("gross_pnl") or 0), float(ex.get("charges") or 0),
                float(ex.get("net_pnl") or 0), float(ex.get("r_multiple") or 0)),
            "- Charge breakdown: brokerage %.2f, STT %.2f, exchange %.2f, SEBI %.2f, stamp %.2f, GST %.2f" % (
                float(chg.get("brokerage") or 0), float(chg.get("stt") or 0),
                float(chg.get("exchange") or 0), float(chg.get("sebi") or 0),
                float(chg.get("stamp_duty") or 0), float(chg.get("gst") or 0)),
        ]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def compute_dashboard_metrics(dossiers, start_budget=200000.0, today_str=None):
    """Aggregate live paper metrics, Time Machine calibration, and AI A/B comparison."""
    closed = [d for d in dossiers if d.get("exit")]
    open_trades = [d for d in dossiers if d.get("decision") == "TAKE" and d.get("fill") and not d.get("exit")]

    def _stats(subset):
        n = len(subset)
        gross = round(sum(float(d["exit"].get("gross_pnl") or 0) for d in subset), 2)
        chg = round(sum(float(d["exit"].get("charges") or 0) for d in subset), 2)
        net = round(sum(float(d["exit"].get("net_pnl") or 0) for d in subset), 2)
        wins = [d for d in subset if float(d["exit"].get("net_pnl") or 0) > 0]
        losses = [d for d in subset if float(d["exit"].get("net_pnl") or 0) <= 0]
        hits = [d for d in subset if d["exit"].get("exit_reason") == "target"]
        wsum = sum(float(d["exit"]["net_pnl"]) for d in wins)
        lsum = abs(sum(float(d["exit"]["net_pnl"]) for d in losses))
        pf = round(wsum / lsum, 3) if lsum > 0 else (999.0 if wsum > 0 else 0.0)

        peak = start_budget
        eq = start_budget
        max_dd = 0.0
        max_dd_pct = 0.0
        curve = []
        cw = cl = mw = ml = 0
        for d in subset:
            pnl = float(d["exit"].get("net_pnl") or 0)
            eq = round(eq + pnl, 2)
            if eq > peak:
                peak = eq
            dd = round(peak - eq, 2)
            if dd > max_dd:
                max_dd = dd
                max_dd_pct = round(100.0 * dd / peak, 2) if peak > 0 else 0.0
            curve.append({"date": d.get("date"), "dossier_id": d.get("dossier_id"),
                          "equity": eq, "drawdown": dd})
            if pnl > 0:
                cw += 1
                cl = 0
                mw = max(mw, cw)
            else:
                cl += 1
                cw = 0
                ml = max(ml, cl)
        return {
            "trades": n,
            "gross_pnl": gross,
            "charges": chg,
            "charges_pct_of_gross": round(100.0 * chg / abs(gross), 2) if gross else 0.0,
            "net_pnl": net,
            "win_rate_pct": round(100.0 * len(wins) / n, 2) if n else 0.0,
            "hit_rate_pct": round(100.0 * len(hits) / n, 2) if n else 0.0,
            "avg_r": round(sum(float(d["exit"].get("r_multiple") or 0) for d in subset) / n, 3) if n else 0.0,
            "expectancy_rs": round(net / n, 2) if n else 0.0,
            "profit_factor": pf,
            "max_drawdown_rs": round(max_dd, 2),
            "max_drawdown_pct": round(max_dd_pct, 2),
            "max_win_streak": mw,
            "max_loss_streak": ml,
            "equity_curve": curve,
        }

    today_date = datetime.date.fromisoformat(today_str) if today_str else None
    today_closed = [d for d in closed if d.get("date") == today_str] if today_str else []
    week_closed = []
    month_closed = []
    if today_date:
        wk_start = today_date - datetime.timedelta(days=today_date.weekday())
        mo_prefix = today_date.strftime("%Y-%m")
        for d in closed:
            try:
                dd = datetime.date.fromisoformat(d["date"])
            except (KeyError, ValueError, TypeError):
                continue
            if dd >= wk_start:
                week_closed.append(d)
            if d["date"].startswith(mo_prefix):
                month_closed.append(d)

    # Time Machine calibration bands
    bands = [(0.0, 0.2), (0.2, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 1.01)]
    calibration = []
    for lo, hi in bands:
        grp = [d for d in closed if d.get("timemachine") and lo <= float(d["timemachine"].get("p_target") or 0) < hi]
        if grp:
            pred = round(100.0 * sum(float(d["timemachine"]["p_target"]) for d in grp) / len(grp), 1)
            act = round(100.0 * sum(1 for d in grp if d["exit"].get("exit_reason") == "target") / len(grp), 1)
        else:
            pred = act = 0.0
        calibration.append({
            "band": "%d-%d%%" % (int(lo * 100), min(100, int(hi * 100))),
            "count": len(grp),
            "predicted_pct": pred,
            "actual_pct": act,
        })

    # AI A/B comparison: taken (rules + AI) vs rules_would_take baseline (including simulated outcomes if recorded)
    rules_ai = _stats([d for d in closed if d.get("decision") == "TAKE"])
    rules_only_trades = [d for d in dossiers if d.get("rules_would_take") and (d.get("exit") or d.get("shadow_exit"))]
    rules_only_wrapped = []
    for d in rules_only_trades:
        ex = d.get("exit") or d.get("shadow_exit")
        rules_only_wrapped.append({"date": d.get("date"), "dossier_id": d.get("dossier_id"), "exit": ex})
    rules_only = _stats(rules_only_wrapped)

    # Breakdowns by stock and exit reason
    by_stock = {}
    by_reason = {}
    for d in closed:
        sym = d.get("symbol", "?")
        rsn = d["exit"].get("exit_reason", "?")
        pnl = float(d["exit"].get("net_pnl") or 0)
        by_stock.setdefault(sym, {"symbol": sym, "trades": 0, "net_pnl": 0.0})
        by_stock[sym]["trades"] += 1
        by_stock[sym]["net_pnl"] = round(by_stock[sym]["net_pnl"] + pnl, 2)
        by_reason.setdefault(rsn, {"reason": rsn, "trades": 0, "net_pnl": 0.0})
        by_reason[rsn]["trades"] += 1
        by_reason[rsn]["net_pnl"] = round(by_reason[rsn]["net_pnl"] + pnl, 2)

    return {
        "all_time": _stats(closed),
        "today": _stats(today_closed),
        "week": _stats(week_closed),
        "month": _stats(month_closed),
        "open_count": len(open_trades),
        "calibration": calibration,
        "ai_vs_rules": {"rules_plus_ai": rules_ai, "rules_only": rules_only},
        "by_stock": sorted(by_stock.values(), key=lambda x: -x["net_pnl"]),
        "by_reason": sorted(by_reason.values(), key=lambda x: -x["trades"]),
        "fyers_token_ready": bool(load_token()),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="Append-only dossier ledger CLI.")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("verify", help="verify SHA-256 hash chain")
    p.add_argument("--db", default=DEFAULT_LEDGER_DB)
    p = sub.add_parser("list", help="list dossiers")
    p.add_argument("--db", default=DEFAULT_LEDGER_DB)
    p.add_argument("--date")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    led = DossierLedger(a.db)
    try:
        if a.cmd == "verify":
            res = led.verify_chain()
            print(json.dumps(res, indent=2))
            return 0 if res["ok"] else 1
        if a.cmd == "list":
            ds = led.list_dossiers(date=a.date)
            print("%d dossier(s)." % len(ds))
            for d in ds:
                print("%s  %-14s %-5s %s" % (d.get("date"), d.get("symbol"), d.get("decision"), d.get("dossier_id")))
            return 0
    finally:
        led.close()


if __name__ == "__main__":
    sys.exit(main())
