import datetime
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

from _load import ROOT, load

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from nse_paper import backtest, charges, fyers_data

tm = load("trader-timemachine", "timemachine")
IST = datetime.timedelta(hours=5, minutes=30)


def _ts(day, hh, mm):
    utc = datetime.datetime.combine(day, datetime.time(hh, mm)) - IST
    return int((utc - datetime.datetime(1970, 1, 1)).total_seconds())


def _make_day(day, mode="target", base=1000.0):
    """Generate 75 5-min bars for an NSE session:
    OR (09:15-09:30): low=995, high=1005, mid=1000.
    Slot 3 (09:30 bar closing 09:35): breaks out at close=1010 (risk=10, 1R=1020, 2R=1030).
    """
    bars = []
    for slot in range(75):
        mins = 9 * 60 + 15 + 5 * slot
        hh, mm = divmod(mins, 60)
        ts = _ts(day, hh, mm)
        if slot < 3:
            o, h, l, c = base, base + 5.0, base - 5.0, base + 1.0
        elif slot == 3:
            o, h, l, c = base + 2.0, base + 11.0, base + 1.0, base + 10.0
        elif slot == 6:
            if mode == "target":
                o, h, l, c = base + 10.0, base + 31.0, base + 9.0, base + 25.0
            elif mode == "stop":
                o, h, l, c = base + 9.0, base + 11.0, base - 2.0, base + 1.0
            elif mode == "both":
                # Touches both stop (<=1000) and target (>=1030) in the same bar: stop must win
                o, h, l, c = base + 10.0, base + 35.0, base - 1.0, base + 25.0
            else:
                o, h, l, c = base + 10.0, base + 14.0, base + 6.0, base + 12.0
        else:
            o, h, l, c = base + 10.0, base + 13.0, base + 7.0, base + 11.0
        bars.append({"t": ts, "o": o, "h": h, "l": l, "c": c, "v": 25000})
    return bars


class SafetyNoOrderCode(unittest.TestCase):
    def test_no_order_endpoints_in_nse_paper(self):
        pkg_dir = os.path.join(ROOT, "nse_paper")
        forbidden = ("/orders", "orders-sync", "place_order", "place_stock_order",
                     "cancel_order", "modify_order", "exit_positions")
        for fn in os.listdir(pkg_dir):
            if not fn.endswith(".py"):
                continue
            with open(os.path.join(pkg_dir, fn), encoding="utf-8") as fh:
                src = fh.read().lower()
            for bad in forbidden:
                self.assertNotIn(bad, src, (fn, bad))


class FyersDataTests(unittest.TestCase):
    def test_symbol_roundtrip_for_all_nifty50(self):
        with open(os.path.join(ROOT, "trader", "nifty50.txt"), encoding="utf-8") as fh:
            syms = [ln.strip() for ln in fh if ln.strip()]
        self.assertEqual(len(syms), 50)
        for s in syms:
            fs = fyers_data.to_fyers_symbol(s)
            self.assertTrue(fs.startswith("NSE:") and fs.endswith("-EQ"), fs)
            self.assertEqual(fyers_data.from_fyers_symbol(fs), s)
        self.assertEqual(fyers_data.to_fyers_symbol("M&M.NS"), "NSE:M&M-EQ")
        self.assertEqual(fyers_data.to_fyers_symbol("BAJAJ-AUTO.NS"), "NSE:BAJAJ-AUTO-EQ")

    def test_auth_and_daily_token(self):
        sec = {"app_id": "SP1234-100", "secret_key": "mysecret", "redirect_uri": "https://127.0.0.1/"}
        url, st = fyers_data.build_auth_url(sec, state="abc")
        self.assertIn("api-t1.fyers.in/api/v3/generate-authcode", url)
        self.assertIn("client_id=SP1234-100", url)
        self.assertEqual(fyers_data.extract_auth_code("https://127.0.0.1/?s=ok&auth_code=XYZ123&state=abc"), "XYZ123")
        self.assertEqual(len(fyers_data.app_id_hash("SP1234-100", "mysecret")), 64)

        def fake_http(u, method="GET", headers=None, body=None, timeout=20):
            self.assertEqual(u, fyers_data.TOKEN_URL)
            self.assertEqual(method, "POST")
            return {"s": "ok", "code": 200, "access_token": "tok_today"}

        tok = fyers_data.exchange_auth_code(sec, "XYZ123", http_fn=fake_http)
        self.assertEqual(tok, "tok_today")
        with tempfile.TemporaryDirectory() as d:
            tp = os.path.join(d, "fyers.token.json")
            today = datetime.date(2026, 12, 9)
            fyers_data.save_token(tp, sec["app_id"], tok, day=today)
            self.assertIsNotNone(fyers_data.load_token(tp, today=today))
            self.assertIsNone(fyers_data.load_token(tp, today=today + datetime.timedelta(days=1)))

    def test_history_chunking_sqlite_store_and_timemachine_compat(self):
        chunks = fyers_data.date_chunks(datetime.date(2026, 1, 1), datetime.date(2026, 12, 31))
        self.assertEqual(len(chunks), 4)
        self.assertTrue(all((b - a).days < 95 for a, b in chunks))

        calls = []

        def fake_http(u, method="GET", headers=None, body=None, timeout=20):
            calls.append(u)
            if len(calls) == 1:
                raise fyers_data.FyersDataError("HTTP 429 rate limited")
            return {"s": "ok", "candles": [[_ts(datetime.date(2026, 10, 19), 9, 15), 100.0, 102.0, 99.0, 101.0, 500]]}

        bars = fyers_data.fetch_history("APP", "TOK", "RELIANCE.NS",
                                        datetime.date(2026, 10, 19), datetime.date(2026, 10, 19),
                                        pause=0, http_fn=fake_http, sleep_fn=lambda s: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(bars), 1)

        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "bars.sqlite")
            store = fyers_data.BarStore(db)
            day = datetime.date(2026, 10, 19)
            day_bars = _make_day(day, mode="target")
            store.upsert_bars("RELIANCE.NS", day_bars)
            got = store.get_bars("RELIANCE.NS", start_date=day, end_date=day)
            self.assertEqual(len(got), 75)
            store.close()
            chart_text = fyers_data.to_yahoo_chart_json("RELIANCE.NS", got)
            _, parsed, dropped = tm.parse_bars(tm.chart_result(chart_text, "RELIANCE.NS"),
                                             tm.parse_now("2026-10-19 15:30"))
            self.assertEqual(len(parsed), 75)
            self.assertEqual(dropped["outside_hours"], 0)


class ChargesTests(unittest.TestCase):
    def test_nse_intraday_charges_breakdown(self):
        # 100 shares bought at 500 (Rs 50,000), sold at 505 (Rs 50,500)
        res = charges.compute_intraday_charges(100, 500.0, 505.0)
        self.assertEqual(res["buy_value"], 50000.0)
        self.assertEqual(res["sell_value"], 50500.0)
        self.assertEqual(res["brokerage"], 30.15)  # 50000*0.0003=15.00 + 50500*0.0003=15.15
        self.assertEqual(res["stt"], 12.62)        # round(50500 * 0.00025, 2)
        self.assertEqual(res["exchange"], 2.98)    # 100500 * 0.0000297
        self.assertEqual(res["sebi"], 0.10)        # 100500 * 0.000001
        self.assertEqual(res["stamp_duty"], 1.50)  # 50000 * 0.00003
        self.assertEqual(res["gross_pnl"], 500.0)
        self.assertAlmostEqual(res["net_pnl"], 500.0 - res["total"], places=2)


class BacktestTests(unittest.TestCase):
    def _cfg(self):
        with open(os.path.join(ROOT, "trader", "config.json"), encoding="utf-8") as fh:
            return json.load(fh)

    def test_stop_first_no_lookahead_and_slippage(self):
        day = datetime.date(2026, 10, 19)
        bars = {"RELIANCE.NS": _make_day(day, mode="both")}
        res = backtest.run_backtest(bars, self._cfg(), target_r=2.0, stop_slippage_pct=0.05)
        self.assertEqual(len(res["trades"]), 1)
        t = res["trades"][0]
        self.assertEqual(t["exit_reason"], "stop")
        self.assertEqual(t["exit_price"], 999.5)  # 1000 * (1 - 0.0005)
        self.assertEqual(t["qty"], 148)  # min(2000/10=200, 150000/1010=148)
        backtest.verify_no_lookahead(res["trades"])

    def test_daily_caps_flat_by_and_walk_forward(self):
        # Build 12 trading days across 2026-09 and 2026-10 with 4 stocks breaking out each day
        d = datetime.date(2026, 9, 1)
        tdays = []
        while len(tdays) < 12:
            if d.weekday() < 5 and d.isoformat() != "2026-09-14":
                tdays.append(d)
            d += datetime.timedelta(days=1)
        bars = {s: [] for s in ("RELIANCE.NS", "INFY.NS", "TCS.NS", "HDFCBANK.NS")}
        for i, day in enumerate(tdays):
            mode = "flat" if i % 4 == 3 else "target"
            for sym in bars:
                bars[sym].extend(_make_day(day, mode=mode))

        wf = backtest.walk_forward_backtest(bars, self._cfg(), target_r="auto", train_months=1)
        self.assertEqual(wf["chosen_target_r"], 2.0)
        self.assertGreater(wf["train"]["metrics"]["trades"], 0)
        self.assertGreater(wf["test"]["metrics"]["trades"], 0)
        # Max 3 trades per day despite 4 stocks breaking out
        for dr in wf["train"]["daily"] + wf["test"]["daily"]:
            self.assertLessEqual(dr["trades"], 3)
        # Verify flat_by exit appears
        reasons = {t["exit_reason"] for t in wf["train"]["trades"] + wf["test"]["trades"]}
        self.assertIn("flat_by", reasons)

        # CLI --offline --json test
        with tempfile.TemporaryDirectory() as tmp:
            p = os.path.join(tmp, "bars.json")
            wl = os.path.join(tmp, "wl.txt")
            with open(p, "w", encoding="utf-8") as fh:
                json.dump(bars, fh)
            with open(wl, "w", encoding="utf-8") as fh:
                fh.write("\n".join(bars) + "\n")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = backtest.main(["--offline", p, "--watchlist", wl, "--train-months", "1", "--stress", "--json"])
            self.assertEqual(rc, 0)
            out = json.loads(buf.getvalue())
            self.assertIn("gate_a", out)
            self.assertIn("stress_test_metrics", out)


if __name__ == "__main__":
    unittest.main()
