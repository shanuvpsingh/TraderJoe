#!/usr/bin/env python3
"""NSE equity intraday statutory & brokerage charges calculator. Standard library only."""

# Default 2026 NSE Equity Intraday rates (Fyers / Zerodha discount-broker structure):
# - Brokerage: min(Rs 20, 0.03%) per executed order (buy leg + sell leg)
# - STT: 0.025% on sell value only
# - NSE Exchange Transaction Charge: 0.00297% on total turnover (buy + sell)
# - SEBI Turnover Fee: 0.0001% (Rs 10 per crore) on total turnover
# - Stamp Duty: 0.003% on buy value only
# - GST: 18% on (Brokerage + Exchange Transaction Charge + SEBI Turnover Fee)

DEFAULT_RATES = {
    "brokerage_flat": 20.0,
    "brokerage_pct": 0.0003,
    "stt_sell_pct": 0.00025,
    "exchange_pct": 0.0000297,
    "sebi_pct": 0.000001,
    "stamp_buy_pct": 0.00003,
    "gst_pct": 0.18,
}


def compute_intraday_charges(qty, buy_price, sell_price, rates=None):
    """Compute itemized NSE equity intraday charges and gross/net P&L for a round trip."""
    q = float(qty)
    if q <= 0 or buy_price <= 0 or sell_price <= 0:
        raise ValueError("qty, buy_price, and sell_price must be positive")
    r = dict(DEFAULT_RATES)
    if rates:
        r.update(rates)
    buy_val = q * float(buy_price)
    sell_val = q * float(sell_price)
    turnover = buy_val + sell_val

    brok_buy = min(r["brokerage_flat"], buy_val * r["brokerage_pct"])
    brok_sell = min(r["brokerage_flat"], sell_val * r["brokerage_pct"])
    brokerage = brok_buy + brok_sell

    stt = sell_val * r["stt_sell_pct"]
    exchange = turnover * r["exchange_pct"]
    sebi = turnover * r["sebi_pct"]
    stamp_duty = buy_val * r["stamp_buy_pct"]
    gst = (brokerage + exchange + sebi) * r["gst_pct"]

    total = brokerage + stt + exchange + sebi + stamp_duty + gst
    gross_pnl = sell_val - buy_val
    net_pnl = gross_pnl - total
    return {
        "buy_value": round(buy_val, 2),
        "sell_value": round(sell_val, 2),
        "turnover": round(turnover, 2),
        "brokerage": round(brokerage, 2),
        "stt": round(stt, 2),
        "exchange": round(exchange, 2),
        "sebi": round(sebi, 2),
        "stamp_duty": round(stamp_duty, 2),
        "gst": round(gst, 2),
        "total": round(total, 2),
        "gross_pnl": round(gross_pnl, 2),
        "net_pnl": round(net_pnl, 2),
    }
