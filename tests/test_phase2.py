import datetime
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout

from _load import ROOT

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nse_paper import backtest, charges, dashboard, ledger


def _sample_dossier(did, day, sym, decision="TAKE", rules_take=True, exit_reason="target",
                    entry=1010.0, stop=1000.0, target=1030.0, qty=100, p_target=0.45):
    doc = {
        "dossier_id": did,
        "date": day,
        "symbol": sym,
        "setup": "orb",
        "data_source": "fyers",
        "decision": decision,
        "rules_would_take": rules_take,
        "evidence": {
            "opening_range": {"high": 1005.0, "low": 995.0, "minutes": 15},
            "bars": [
                {"t": 1792381500, "o": 1000.0, "h": 1005.0, "l": 995.0, "c": 1002.0, "v": 10000},
                {"t": 1792381800, "o": 1002.0, "h": 1011.0, "l": 1001.0, "c": entry, "v": 20000},
            ],
        },
        "timemachine": {"p_target": p_target, "p_stop": 0.30, "p_neither": 0.25, "seed": 19},
        "plan": {"entry": entry, "stop": stop, "target": target, "target_r": 2.0,
                 "qty": qty, "risk_rs": qty * (entry - stop), "bound_by": "max loss"},
        "risk": {"verdict": "PASS", "reasons": []},
        "ai_review": {
            "decision": decision,
            "confidence": 4 if decision == "TAKE" else 2,
            "reasons": ["Clean ORB", "Strong volume", "No adverse headline"],
            "proves_wrong": "Breaks back below OR mid",
            "model": "test-reviewer",
            "prompt_hash": "abc123",
        },
    }
    return doc


class LedgerTests(unittest.TestCase):
    def test_append_only_hash_chain_tamper_detection_and_markdown(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "ledger.sqlite")
            led = ledger.DossierLedger(db)
            d1 = _sample_dossier("2026-12-09-RELIANCE-1", "2026-12-09", "RELIANCE.NS")
            led.record_candidate(d1, ts_ist="2026-12-09 09:40:00")
            led.record_fill(d1["dossier_id"], {"entry_time": "09:40", "entry_price": 1010.0, "qty": 100},
                            ts_ist="2026-12-09 09:40:01")
            chg = charges.compute_intraday_charges(100, 1010.0, 1030.0)
            led.record_exit(d1["dossier_id"], {
                "exit_time": "10:15", "exit_price": 1030.0, "exit_reason": "target",
                "gross_pnl": chg["gross_pnl"], "charges": chg["total"], "charges_detail": chg,
                "net_pnl": chg["net_pnl"], "r_multiple": 2.0,
            }, ts_ist="2026-12-09 10:15:00")
            led.record_correction(d1["dossier_id"], 3, "note", {"note": "verified"}, ts_ist="2026-12-09 15:35:00")

            v = led.verify_chain()
            self.assertTrue(v["ok"])
            self.assertEqual(v["count"], 4)

            got = led.get_dossier(d1["dossier_id"])
            self.assertEqual(got["exit"]["exit_reason"], "target")
            self.assertEqual(got["note"], "verified")

            md_path = ledger.write_dossier_markdown(got, out_dir=os.path.join(d, "md"))
            self.assertTrue(os.path.exists(md_path))
            with open(md_path, encoding="utf-8") as fh:
                md = fh.read()
            self.assertIn("RELIANCE.NS", md)
            self.assertIn("Paper Result", md)

            # Tamper with row 2 in SQLite and verify hash chain catches it
            led.conn.execute("UPDATE ledger_events SET payload_json = '{}' WHERE seq = 2")
            led.conn.commit()
            broken = led.verify_chain()
            self.assertFalse(broken["ok"])
            self.assertEqual(broken["broken_at"], 2)
            led.close()


class DashboardTests(unittest.TestCase):
    def test_snapshot_http_endpoints_kill_switch_and_backtest_save(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "ledger.sqlite")
            stop_file = os.path.join(d, "STOP")
            cfg_path = os.path.join(ROOT, "trader", "config.json")

            led = ledger.DossierLedger(db)
            d1 = _sample_dossier("2026-12-09-RELIANCE-1", "2026-12-09", "RELIANCE.NS", decision="TAKE")
            led.record_candidate(d1, ts_ist="2026-12-09 09:40:00")
            led.record_fill(d1["dossier_id"], {"entry_time": "09:40", "entry_price": 1010.0, "qty": 100})
            c1 = charges.compute_intraday_charges(100, 1010.0, 1030.0)
            led.record_exit(d1["dossier_id"], {
                "exit_time": "10:15", "exit_price": 1030.0, "exit_reason": "target",
                "gross_pnl": c1["gross_pnl"], "charges": c1["total"], "charges_detail": c1,
                "net_pnl": c1["net_pnl"], "r_multiple": 2.0,
            })

            d2 = _sample_dossier("2026-12-09-TCS-2", "2026-12-09", "TCS.NS", decision="SKIP", rules_take=True)
            d2["shadow_exit"] = {"exit_reason": "stop", "gross_pnl": -1000.0, "charges": 60.0,
                                 "net_pnl": -1060.0, "r_multiple": -1.0}
            led.record_candidate(d2, ts_ist="2026-12-09 10:00:00")
            led.record_crosscheck("2026-12-09", "RELIANCE.NS", 0, {"bars_checked": 75})
            led.close()

            # Save a real backtest run via backtest.py --save
            bt_bars = {"RELIANCE.NS": []}
            day1 = datetime.date(2026, 9, 1)
            day2 = datetime.date(2026, 10, 1)
            for day in (day1, day2):
                for slot in range(75):
                    mins = 9 * 60 + 15 + 5 * slot
                    hh, mm = divmod(mins, 60)
                    ts = int((datetime.datetime.combine(day, datetime.time(hh, mm))
                              - datetime.timedelta(hours=5, minutes=30)
                              - datetime.datetime(1970, 1, 1)).total_seconds())
                    if slot < 3:
                        o, h, l, c = 1000.0, 1005.0, 995.0, 1001.0
                    elif slot == 3:
                        o, h, l, c = 1002.0, 1011.0, 1001.0, 1010.0
                    elif slot == 6:
                        o, h, l, c = 1010.0, 1032.0, 1009.0, 1028.0
                    else:
                        o, h, l, c = 1010.0, 1013.0, 1007.0, 1011.0
                    bt_bars["RELIANCE.NS"].append({"t": ts, "o": o, "h": h, "l": l, "c": c, "v": 20000})
            bp = os.path.join(d, "bars.json")
            wl = os.path.join(d, "wl.txt")
            with open(bp, "w", encoding="utf-8") as fh:
                json.dump(bt_bars, fh)
            with open(wl, "w", encoding="utf-8") as fh:
                fh.write("RELIANCE.NS\n")
            with redirect_stdout(io.StringIO()):
                rc = backtest.main(["--offline", bp, "--watchlist", wl, "--train-months", "1",
                                    "--save", "--ledger", db, "--json"])
            self.assertEqual(rc, 0)

            snap = dashboard.build_snapshot(ledger_db=db, config_path=cfg_path, stop_file=stop_file,
                                            today_override="2026-12-09")
            self.assertTrue(snap["audit"]["chain"]["ok"])
            self.assertEqual(snap["today"]["trades_taken"], 1)
            self.assertEqual(snap["today"]["trades_remaining"], 2)
            self.assertIsNotNone(snap["backtest"])
            self.assertEqual(snap["metrics"]["ai_vs_rules"]["rules_plus_ai"]["trades"], 1)
            self.assertEqual(snap["metrics"]["ai_vs_rules"]["rules_only"]["trades"], 2)

            # Live HTTP server round-trip
            srv = dashboard.make_server("127.0.0.1", 0, ledger_db=db, config_path=cfg_path, stop_file=stop_file)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=5) as r:
                    html = r.read().decode("utf-8")
                    self.assertIn("NSE AI Paper Trading Dashboard", html)
                with urllib.request.urlopen("http://127.0.0.1:%d/api/snapshot" % port, timeout=5) as r:
                    api_snap = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(api_snap["audit"]["total_dossiers"], 2)
                with urllib.request.urlopen("http://127.0.0.1:%d/api/dossier/2026-12-09-RELIANCE-1" % port,
                                            timeout=5) as r:
                    d_doc = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(d_doc["symbol"], "RELIANCE.NS")
                req = urllib.request.Request("http://127.0.0.1:%d/api/kill-switch" % port,
                                             data=json.dumps({"active": True}).encode("utf-8"),
                                             headers={"Content-Type": "application/json"}, method="POST")
                with urllib.request.urlopen(req, timeout=5) as r:
                    ks = json.loads(r.read().decode("utf-8"))
                    self.assertTrue(ks["active"])
                self.assertTrue(os.path.exists(stop_file))
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen("http://127.0.0.1:%d/api/dossier/nope" % port, timeout=5)
                self.assertEqual(ctx.exception.code, 404)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
