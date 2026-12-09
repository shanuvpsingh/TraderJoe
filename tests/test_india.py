import datetime
import json
import os
import tempfile
import unittest

from _load import load, ROOT

alerts = load("trader-alerts", "alerts")
scan = load("trader-scanner", "scan")
entry = load("trader-entry", "entry")
exitp = load("trader-exit", "exit")
tm = load("trader-timemachine", "timemachine")
size = load("trader-budget", "size")
check = load("trader-risk", "check")
ticket = load("trader-broker", "ticket")
news = load("trader-news", "news")

DT = datetime.datetime
IST = datetime.timedelta(hours=5, minutes=30)

NSE_2026 = [
    "2026-01-15", "2026-01-26", "2026-03-03", "2026-03-26", "2026-03-31", "2026-04-03",
    "2026-04-14", "2026-05-01", "2026-05-28", "2026-06-26", "2026-09-14", "2026-10-02",
    "2026-10-20", "2026-11-10", "2026-11-24", "2026-12-25",
]


def _ist_ts(day, hh, mm):
    utc = DT.combine(day, datetime.time(hh, mm)) - IST
    return int((utc - DT(1970, 1, 1)).total_seconds())


def _nse_day_bars(day, base=1500.0, breakout_slot=None):
    ts, o, h, l, c, v = [], [], [], [], [], []
    p = base
    for slot in range(75):
        mins = 9 * 60 + 15 + 5 * slot
        hh, mm = divmod(mins, 60)
        ts.append(_ist_ts(day, hh, mm))
        op = p
        hi = p + 4.0
        lo = p - 3.0
        cl = p + 1.0
        if slot == 0:
            hi = base + 8.0
            lo = base - 5.0
        if breakout_slot is not None and slot == breakout_slot:
            hi = base + 15.0
            cl = base + 12.0
        o.append(round(op, 2))
        h.append(round(hi, 2))
        l.append(round(lo, 2))
        c.append(round(cl, 2))
        v.append(10000)
        p = cl
    return ts, o, h, l, c, v


def _nse_60d_chart(sym="RELIANCE.NS", n_days=26):
    d = datetime.date(2026, 9, 1)
    days = []
    while len(days) < n_days:
        if alerts.trading_day(d)[0]:
            days.append(d)
        d += datetime.timedelta(days=1)
    ts, o, h, l, c, v = [], [], [], [], [], []
    for i, day in enumerate(days):
        brk = 5 if i == len(days) - 1 else (4 if i % 2 == 0 else None)
        t1, o1, h1, l1, c1, v1 = _nse_day_bars(day, base=1500.0 + i * 2, breakout_slot=brk)
        ts.extend(t1)
        o.extend(o1)
        h.extend(h1)
        l.extend(l1)
        c.extend(c1)
        v.extend(v1)
    doc = {
        "chart": {
            "result": [{
                "meta": {
                    "symbol": sym,
                    "currency": "INR",
                    "dataGranularity": "5m",
                    "regularMarketTime": ts[-1] + 300,
                    "previousClose": 1500.0,
                },
                "timestamp": ts,
                "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]},
            }],
            "error": None,
        }
    }
    return days[-1], json.dumps(doc)


class WatchlistsAndConfig(unittest.TestCase):
    def test_nifty50_and_banknifty_files(self):
        nifty = scan.symbols_from_file(os.path.join(ROOT, "trader", "nifty50.txt"))
        bank = scan.symbols_from_file(os.path.join(ROOT, "trader", "banknifty.txt"))
        self.assertEqual(len(nifty), 50)
        self.assertTrue(all(s.endswith(".NS") for s in nifty))
        self.assertIn("M&M.NS", nifty)
        self.assertIn("BAJAJ-AUTO.NS", nifty)
        self.assertIn("ADANIPORTS.NS", nifty)
        self.assertEqual(bank, ["AXISBANK.NS", "HDFCBANK.NS", "ICICIBANK.NS", "KOTAKBANK.NS", "SBIN.NS"])

    def test_trader_config_defaults_india(self):
        with open(os.path.join(ROOT, "trader", "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        self.assertEqual(cfg["budget"], 200000)
        self.assertEqual(cfg["no_entries_before"], "09:30")
        self.assertEqual(cfg["no_entries_after"], "14:45")
        self.assertEqual(cfg["flat_by"], "15:15")
        self.assertEqual(cfg["max_order_usd"], 150000)
        self.assertEqual(cfg["max_loss_per_trade_usd"], 2000)
        self.assertEqual(cfg["max_daily_loss_usd"], 10000)


class AlertsIndia(unittest.TestCase):
    def test_ist_clock_nse_hours_and_holidays(self):
        self.assertEqual(alerts.parse_now("2026-10-19 09:15"), DT(2026, 10, 19, 3, 45))
        self.assertEqual(alerts.sorted(alerts.NSE_HOLIDAYS) if hasattr(alerts, "sorted") else sorted(alerts.NSE_HOLIDAYS),
                         NSE_2026)
        self.assertFalse(alerts.market_status(alerts.parse_now("2026-10-19 09:14"))["open"])
        st_open = alerts.market_status(alerts.parse_now("2026-10-19 09:15"))
        self.assertTrue(st_open["open"])
        self.assertEqual((st_open["opens"], st_open["closes"]), ("09:15", "15:30"))
        self.assertFalse(alerts.market_status(alerts.parse_now("2026-10-19 15:30"))["open"])
        # NSE holiday (Dussehra Oct 20 2026)
        dussehra = alerts.market_status(alerts.parse_now("2026-10-20 10:00"))
        self.assertFalse(dussehra["open"])
        self.assertIn("NSE holiday", dussehra["reason"])
        # US July 4th observed (Jul 3) is open in India
        self.assertTrue(alerts.market_status(alerts.parse_now("2026-07-03 10:00"))["open"])

    def test_ns_urls_and_flat_by_1515(self):
        self.assertIn("/RELIANCE.NS?", alerts.yahoo_url("RELIANCE.NS"))
        self.assertIn("/BAJAJ-AUTO.NS?", alerts.yahoo_url("BAJAJ-AUTO.NS"))
        self.assertIn("/M%26M.NS?", alerts.yahoo_url("M&M.NS"))
        rules = alerts.rules_from_plan({"symbol": "RELIANCE.NS", "stop": 1490.0, "target": 1520.0, "date": "2026-10-19"})
        time_rule = [r for r in rules if r["type"] == "time"][0]
        self.assertEqual(time_rule["at"], "15:15")


class ScannerAndEntryIndia(unittest.TestCase):
    def test_scanner_keeps_ns_and_scans_ist_orb(self):
        self.assertEqual(scan.to_yahoo("RELIANCE.NS"), "RELIANCE.NS")
        self.assertEqual(scan.to_yahoo("BAJAJ-AUTO.NS"), "BAJAJ-AUTO.NS")
        self.assertEqual(scan.to_yahoo("M&M.NS"), "M&M.NS")
        self.assertEqual(scan.spark_path(["M&M.NS", "BAJAJ-AUTO.NS"], "1d", "5m"),
                         "/v7/finance/spark?symbols=M%26M.NS,BAJAJ-AUTO.NS&range=1d&interval=5m")
        parsed = scan.parse_spark({"spark": {"result": [{"symbol": "BAJAJ-AUTO.NS", "response": [{
            "meta": {"symbol": "BAJAJ-AUTO.NS"}, "timestamp": [], "indicators": {"quote": [{}]}}]}]}})
        self.assertIn("BAJAJ-AUTO.NS", parsed)

        day = datetime.date(2026, 10, 19)
        ts, o, h, l, c, v = _nse_day_bars(day, base=1500.0, breakout_slot=4)
        chart = {"chart": {"result": [{"meta": {"symbol": "BAJAJ-AUTO.NS"}, "timestamp": ts,
                                       "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]}}]}}
        data = {"BAJAJ-AUTO.NS": scan.parse_chart(chart, "BAJAJ-AUTO.NS")}
        cutoff_day, cutoff = scan.orb_window(scan.parse_now("2026-10-19 09:45"), None, 15, datetime.time(15, 0))
        hits, counts, _ = scan.scan_orb(data, ["BAJAJ-AUTO.NS"], cutoff_day, cutoff, 15)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["symbol"], "BAJAJ-AUTO.NS")
        self.assertEqual(hits[0]["at"], "9:40 AM")
        with self.assertRaises(scan.ScanError):
            scan.orb_window(scan.parse_now("2026-10-19 09:30"), None, 15, datetime.time(15, 0))
        with self.assertRaises(scan.ScanError):
            scan.orb_window(scan.parse_now("2026-10-19 15:05"), None, 15, datetime.time(15, 0))

    def test_entry_ist_opening_range(self):
        self.assertEqual(entry.yahoo_symbol("M&M.NS"), "M&M.NS")
        self.assertEqual(entry.chart_path("M&M.NS", "1d", "5m"), "/v8/finance/chart/M%26M.NS?range=1d&interval=5m")
        day = datetime.date(2026, 10, 19)
        ts, o, h, l, c, v = _nse_day_bars(day, base=1500.0, breakout_slot=3)
        raw = json.dumps({"chart": {"result": [{"meta": {"symbol": "RELIANCE.NS", "regularMarketTime": ts[-1] + 300},
                                                "timestamp": ts,
                                                "indicators": {"quote": [{"open": o, "high": h, "low": l, "close": c, "volume": v}]}}]}})
        ch = entry.parse_chart(raw, "RELIANCE.NS")
        r = entry.evaluate(ch, entry.parse_now("2026-10-19 09:35"))
        self.assertEqual(r["status"], "triggered")
        self.assertEqual(r["trigger"]["time"], "9:35 AM")
        self.assertEqual((r["opens"], r["closes"]), ("09:15", "15:30"))
        self.assertEqual((r["no_entries_before"], r["no_entries_after"]), ("09:30", "15:00"))


class ExitTimeMachineBudgetRiskBrokerNewsIndia(unittest.TestCase):
    def test_exit_default_flat_by_1515(self):
        with tempfile.TemporaryDirectory() as d:
            cfg_p = os.path.join(d, "missing.json")
            cfg = exitp.read_config(cfg_p)
            self.assertEqual(cfg["flat_by"], "15:15")
            flat, _ = exitp.resolve_flat_by(datetime.date(2026, 10, 19), None, cfg, datetime.time(9, 40))
            self.assertEqual(flat, "15:15")
            with self.assertRaises(exitp.PlanError):
                exitp.resolve_flat_by(datetime.date(2026, 10, 19), None, cfg, datetime.time(15, 15))

    def test_timemachine_75_bars_and_all_nifty50_symbols(self):
        nifty = scan.symbols_from_file(os.path.join(ROOT, "trader", "nifty50.txt"))
        for sym in nifty:
            p = tm.normalize_plan({"symbol": sym, "date": "2026-10-19", "entry": 1510.0, "stop": 1495.0,
                                   "target": 1525.0, "entry_time": "9:45 AM"})
            self.assertEqual(p["symbol"], sym)
            self.assertEqual(p["entry_bar"], 5)
        last_day, text = _nse_60d_chart("RELIANCE.NS", n_days=26)
        now = tm.parse_now("%s 10:00" % last_day.isoformat())
        plan = tm.normalize_plan({"symbol": "RELIANCE.NS", "date": last_day.isoformat(), "entry": 1562.0,
                                  "stop": 1550.0, "target": 1574.0, "entry_time": "9:45 AM"})
        doc = tm.time_machine(text, plan, now, replays=500, seed=19, until="15:15")
        self.assertEqual(doc["mc"]["pool_sessions"], 25)
        self.assertEqual(doc["mc"]["until"], "15:15")
        self.assertEqual(doc["mc"]["bars_left"], 66)
        self.assertIn("IST", doc["data"]["last_bar"])

    def test_budget_and_risk_for_all_nifty50(self):
        nifty = scan.symbols_from_file(os.path.join(ROOT, "trader", "nifty50.txt"))
        ex_cfg = size.load_config(os.path.join(ROOT, "trader-budget", "config.example.json"))
        self.assertEqual((ex_cfg["no_entries_before"], ex_cfg["no_entries_after"], ex_cfg["flat_by"]),
                         ("09:30", "15:00", "15:15"))
        cfg = size.load_config(os.path.join(ROOT, "trader", "config.json"))
        self.assertEqual((cfg["no_entries_before"], cfg["no_entries_after"], cfg["flat_by"]),
                         ("09:30", "14:45", "15:15"))
        plan = {"symbol": "M&M.NS", "side": "buy", "date": "2026-10-19", "setup": "orb",
                "entry": 1000.0, "stop": 995.0, "target": 1010.0, "entry_time": "9:45 AM", "flat_by": "15:15"}
        s = size.size_trade(plan, ex_cfg, today="2026-10-19")
        self.assertEqual(s["qty"], 3)  # 75% of 5000 = 3750 -> 3 shares
        self.assertEqual(s["flat_by"], "15:15")
        s_cap = size.size_trade(plan, dict(ex_cfg, budget=10000), today="2026-10-19")
        self.assertEqual(s_cap["qty"], 4)  # capped by max_order_usd=4000
        self.assertEqual(s_cap["bound_by"], "max order")
        for sym in nifty:
            order = {"symbol": sym, "side": "buy", "qty": "2", "type": "market", "time_in_force": "day",
                     "order_class": "bracket", "take_profit_limit_price": "1010.00", "stop_loss_stop_price": "995.00",
                     "plan": {"entry": 1000.0, "stop": 995.0, "target": 1010.0}}
            res = check.check([order], cfg, now=check.parse_now("2026-10-19 10:00"))
            self.assertEqual(res["results"][0]["verdict"], "PASS", (sym, res["results"][0]["reasons"]))
        # Window & NSE holiday enforcement
        res_early = check.check([order], cfg, now=check.parse_now("2026-10-19 09:25"))
        self.assertEqual(res_early["results"][0]["verdict"], "BLOCK")
        res_late = check.check([order], cfg, now=check.parse_now("2026-10-19 14:50"))
        self.assertEqual(res_late["results"][0]["verdict"], "BLOCK")
        res_hol = check.check([order], cfg, now=check.parse_now("2026-10-20 10:00"))
        self.assertEqual(res_hol["results"][0]["verdict"], "BLOCK")
        self.assertIn("NSE holiday", res_hol["results"][0]["reasons"][0])

    def test_broker_ist_and_news_ns(self):
        stamp = ticket.ny_iso(ticket.parse_now("2026-10-19 15:15"))
        self.assertEqual(stamp, "2026-10-19T15:15:00+05:30")
        self.assertEqual(news.yahoo_symbol("RELIANCE.NS"), "RELIANCE.NS")
        self.assertEqual(news.yahoo_symbol("M&M.NS"), "M&M.NS")
        self.assertEqual(news.to_eastern(DT(2026, 10, 19, 3, 45)), DT(2026, 10, 19, 9, 15))


if __name__ == "__main__":
    unittest.main()
