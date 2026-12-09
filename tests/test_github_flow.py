import datetime
import json
import os
import sys
import tempfile
import unittest

from _load import ROOT

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nse_paper import export_site, github_pipeline, ledger

IST = datetime.timedelta(hours=5, minutes=30)


def _ts(day, hh, mm):
    utc = datetime.datetime.combine(day, datetime.time(hh, mm)) - IST
    return int((utc - datetime.datetime(1970, 1, 1)).total_seconds())


def _session_bars(day, base=1200.0):
    bars = []
    for slot in range(75):
        mins = 9 * 60 + 15 + 5 * slot
        hh, mm = divmod(mins, 60)
        if slot < 3:
            o, h, l, c = base, base + 5.0, base - 5.0, base + 1.0
        elif slot == 3:
            o, h, l, c = base + 2.0, base + 11.0, base + 1.0, base + 10.0
        elif slot == 6:
            o, h, l, c = base + 10.0, base + 32.0, base + 9.0, base + 26.0
        else:
            o, h, l, c = base + 10.0, base + 13.0, base + 7.0, base + 11.0
        bars.append({"t": _ts(day, hh, mm), "o": o, "h": h, "l": l, "c": c, "v": 20000})
    return bars


class GitHubFlowTests(unittest.TestCase):
    def test_holidays_and_yahoo_urls(self):
        self.assertTrue(github_pipeline.is_nse_trading_day(datetime.date(2026, 10, 19)))
        self.assertFalse(github_pipeline.is_nse_trading_day(datetime.date(2026, 10, 20)))
        self.assertFalse(github_pipeline.is_nse_trading_day(datetime.date(2026, 10, 17)))
        self.assertIn("/M%26M.NS?", github_pipeline.yahoo_url("M&M.NS"))
        self.assertIn("/BAJAJ-AUTO.NS?", github_pipeline.yahoo_url("BAJAJ-AUTO.NS"))

        calls = []

        def fake_http(u):
            calls.append(u)
            return json.dumps({
                "chart": {
                    "result": [{
                        "timestamp": [_ts(datetime.date(2026, 10, 19), 9, 15)],
                        "indicators": {"quote": [{"open": [100], "high": [105], "low": [99], "close": [104], "volume": [5000]}]},
                    }]
                }
            })

        bars = github_pipeline.fetch_yahoo_60d_bars("M&M.NS", pause=0, http_fn=fake_http, sleep_fn=lambda s: None)
        self.assertEqual(len(bars), 1)
        self.assertEqual(bars[0]["c"], 104.0)

    def test_pipeline_dedupe_and_static_export(self):
        with tempfile.TemporaryDirectory() as d:
            wl = os.path.join(d, "wl.txt")
            with open(wl, "w", encoding="utf-8") as fh:
                fh.write("RELIANCE.NS\nM&M.NS\n")
            bars = {"RELIANCE.NS": [], "M&M.NS": []}
            for day in (datetime.date(2026, 9, 1), datetime.date(2026, 10, 1)):
                for sym in bars:
                    bars[sym].extend(_session_bars(day))
            off = os.path.join(d, "offline.json")
            with open(off, "w", encoding="utf-8") as fh:
                json.dump(bars, fh)

            bars_db = os.path.join(d, "bars.sqlite")
            led_db = os.path.join(d, "ledger.sqlite")
            cfg_p = os.path.join(ROOT, "trader", "config.json")

            r1 = github_pipeline.run_pipeline(wl, cfg_p, bars_db, led_db, offline=off)
            self.assertEqual(r1["symbols_loaded"], 2)
            self.assertEqual(r1["dossiers_added"], 2)
            self.assertTrue(r1["chain_ok"])

            # Running again on the same day must NOT duplicate dossiers
            r2 = github_pipeline.run_pipeline(wl, cfg_p, bars_db, led_db, offline=off)
            self.assertEqual(r2["dossiers_added"], 0)
            self.assertTrue(r2["chain_ok"])

            out_dir = os.path.join(d, "dist")
            exp = export_site.export_static_site(out_dir, ledger_db=led_db, config_path=cfg_p,
                                                 today_override="2026-10-01")
            self.assertEqual(exp["dossiers_exported"], 2)
            self.assertTrue(exp["backtest_present"])
            self.assertTrue(os.path.exists(os.path.join(out_dir, ".nojekyll")))
            with open(os.path.join(out_dir, "index.html"), encoding="utf-8") as fh:
                html = fh.read()
                self.assertIn("const STATIC_MODE = true;", html)
                self.assertIn("Calculator", html)
            with open(os.path.join(out_dir, "data", "snapshot.json"), encoding="utf-8") as fh:
                snap = json.load(fh)
                self.assertEqual(snap["today"]["trades_taken"], 2)
                self.assertTrue(snap["audit"]["chain"]["ok"])
            dossiers_dir = os.path.join(out_dir, "data", "dossiers")
            self.assertEqual(len(os.listdir(dossiers_dir)), 2)


if __name__ == "__main__":
    unittest.main()
