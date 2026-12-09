#!/usr/bin/env python3
"""Local live dashboard for the NSE AI Paper Trading System (http://127.0.0.1:8501).

Standard library only. Contains NO order endpoints and NO order code.

    python3 -m nse_paper.dashboard
    python3 -m nse_paper.dashboard --host 0.0.0.0 --port 8501
"""

import argparse
import datetime
import json
import os
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from nse_paper.fyers_data import IST_OFFSET, load_token
from nse_paper.ledger import (
    DEFAULT_LEDGER_DB,
    DEFAULT_STOP_FILE,
    DossierLedger,
    compute_dashboard_metrics,
    is_kill_switch_active,
    set_kill_switch,
)

DEFAULT_CONFIG_PATH = "trader/config.json"


def _ist_now():
    utc = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    return utc + IST_OFFSET


def _load_cfg(path=DEFAULT_CONFIG_PATH):
    cfg = {"budget": 200000, "max_loss_per_trade_usd": 2000, "max_daily_loss_usd": 10000,
           "max_trades_per_day": 3, "no_entries_before": "09:30", "no_entries_after": "14:45",
           "flat_by": "15:15"}
    if path and os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                cfg.update(json.load(fh))
        except (ValueError, OSError):
            pass
    return cfg


def build_snapshot(ledger_db=DEFAULT_LEDGER_DB, config_path=DEFAULT_CONFIG_PATH,
                   stop_file=DEFAULT_STOP_FILE, today_override=None):
    cfg = _load_cfg(config_path)
    budget = float(cfg.get("budget") or 200000)
    max_daily_loss = float(cfg.get("max_daily_loss_usd") or 10000)
    max_trades = int(cfg.get("max_trades_per_day") or 3)
    now_ist = _ist_now()
    today_str = today_override or now_ist.date().isoformat()

    led = DossierLedger(ledger_db)
    try:
        dossiers = led.list_dossiers()
        chain = led.verify_chain()
        bt = led.latest_backtest()
        crosschecks = led.list_crosschecks(limit=50)
    finally:
        led.close()

    metrics = compute_dashboard_metrics(dossiers, start_budget=budget, today_str=today_str)
    today_list = [d for d in dossiers if d.get("date") == today_str]
    open_pos = [d for d in today_list if d.get("decision") == "TAKE" and d.get("fill") and not d.get("exit")]
    taken_today = [d for d in today_list if d.get("decision") == "TAKE"]
    skipped_today = [d for d in today_list if d.get("decision") != "TAKE"]

    realised_loss = sum(max(0.0, -float(d["exit"].get("net_pnl") or 0)) for d in taken_today if d.get("exit"))
    open_risk = sum(float((d.get("plan") or {}).get("risk_rs") or 0) for d in open_pos)
    daily_loss_used = round(realised_loss + open_risk, 2)

    # Compact dossier index for UI table & selector
    dossier_index = []
    for d in reversed(dossiers):
        plan = d.get("plan") or {}
        ex = d.get("exit") or {}
        ai = d.get("ai_review") or {}
        tm_res = d.get("timemachine") or {}
        dossier_index.append({
            "dossier_id": d.get("dossier_id"),
            "date": d.get("date"),
            "symbol": d.get("symbol"),
            "setup": d.get("setup", "orb"),
            "data_source": d.get("data_source", "fyers"),
            "decision": d.get("decision"),
            "rules_would_take": d.get("rules_would_take"),
            "entry": plan.get("entry"),
            "stop": plan.get("stop"),
            "target": plan.get("target"),
            "qty": plan.get("qty"),
            "risk_rs": plan.get("risk_rs"),
            "p_target": tm_res.get("p_target"),
            "ai_confidence": ai.get("confidence"),
            "ai_model": ai.get("model"),
            "exit_reason": ex.get("exit_reason"),
            "exit_price": ex.get("exit_price"),
            "gross_pnl": ex.get("gross_pnl"),
            "charges": ex.get("charges"),
            "net_pnl": ex.get("net_pnl"),
            "r_multiple": ex.get("r_multiple"),
            "has_bars": bool((d.get("evidence") or {}).get("bars")),
            "status": "CLOSED" if ex else ("OPEN" if (d.get("decision") == "TAKE" and d.get("fill")) else d.get("decision")),
        })

    bt_summary = None
    if bt:
        eq = budget
        bt_curve = []
        for idx, tr in enumerate(bt.get("trades") or []):
            eq = round(eq + float(tr.get("net_pnl") or 0), 2)
            bt_curve.append({"idx": idx + 1, "date": tr.get("date"), "equity": eq})
        bt_summary = {
            "run_id": bt["run_id"],
            "created_at_ist": bt["created_at_ist"],
            "chosen_target_r": bt["chosen_target_r"],
            "stop_rule": bt["stop_rule"],
            "train_days": bt["train_days"],
            "test_days": bt["test_days"],
            "train_metrics": bt["train_metrics"],
            "test_metrics": bt["test_metrics"],
            "stress_metrics": bt["stress_metrics"],
            "gate_a": bt["gate_a"],
            "equity_curve": bt_curve[-300:],
        }

    fallback_days = sorted({d["date"] for d in dossiers if d.get("data_source") == "yahoo" and d.get("date")})

    return {
        "now_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S"),
        "today_date": today_str,
        "config": {
            "budget": budget,
            "max_loss_per_trade": float(cfg.get("max_loss_per_trade_usd") or 2000),
            "max_daily_loss": max_daily_loss,
            "max_trades_per_day": max_trades,
            "entry_window": "%s to %s" % (cfg.get("no_entries_before", "09:30"),
                                          cfg.get("no_entries_after", "14:45")),
            "flat_by": cfg.get("flat_by", "15:15"),
        },
        "kill_switch": is_kill_switch_active(stop_file),
        "fyers_token": bool(load_token()),
        "today": {
            "open_positions": [d for d in dossier_index if d["date"] == today_str and d["status"] == "OPEN"],
            "taken": [d for d in dossier_index if d["date"] == today_str and d["decision"] == "TAKE"],
            "skipped": [d for d in dossier_index if d["date"] == today_str and d["decision"] != "TAKE"],
            "trades_taken": len(taken_today),
            "trades_remaining": max(0, max_trades - len(taken_today)),
            "daily_loss_used": daily_loss_used,
            "daily_loss_remaining": round(max(0.0, max_daily_loss - daily_loss_used), 2),
        },
        "metrics": metrics,
        "dossiers": dossier_index,
        "backtest": bt_summary,
        "audit": {
            "chain": chain,
            "crosschecks": crosschecks,
            "fallback_days": fallback_days,
            "total_dossiers": len(dossiers),
        },
    }


DASHBOARD_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>NSE AI Paper Trading Dashboard</title>
<style>
:root {
  --bg: #0b1017; --card: #131b26; --border: #233042; --text: #e6edf3;
  --muted: #8b9bb0; --green: #2ea043; --red: #f85149; --amber: #d29922; --blue: #58a6ff;
}
* { box-sizing: border-box; }
body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
header { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; padding: 14px 20px; border-bottom: 1px solid var(--border); background: #0f151f; }
.title { font-size: 18px; font-weight: 700; }
.badges { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 12px; }
.badge { padding: 4px 10px; border-radius: 999px; border: 1px solid var(--border); background: var(--card); }
.badge.ok { border-color: var(--green); color: #7ee787; }
.badge.bad { border-color: var(--red); color: #ffa198; }
.badge.warn { border-color: var(--amber); color: #f0c969; }
button { cursor: pointer; border: 1px solid var(--border); background: var(--card); color: var(--text); padding: 6px 12px; border-radius: 6px; font-size: 13px; }
button:hover { border-color: var(--blue); }
button.stop-btn { background: #3b1219; border-color: var(--red); color: #ffb4ad; font-weight: 600; }
button.stop-btn.active { background: var(--red); color: #fff; }
nav { display: flex; gap: 4px; padding: 10px 20px 0; border-bottom: 1px solid var(--border); overflow-x: auto; }
.tab { padding: 8px 14px; border: 1px solid transparent; border-bottom: none; border-radius: 6px 6px 0 0; color: var(--muted); background: transparent; }
.tab.active { color: var(--text); background: var(--card); border-color: var(--border); font-weight: 600; }
main { padding: 18px 20px; max-width: 1280px; margin: 0 auto; }
.grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 16px; }
.card { background: var(--card); border: 1px solid var(--border); border-radius: 8px; padding: 14px; margin-bottom: 14px; }
.kpi-label { font-size: 12px; color: var(--muted); margin-bottom: 4px; }
.kpi-val { font-size: 20px; font-weight: 700; }
.pos { color: #7ee787; } .neg { color: #ffa198; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
th { color: var(--muted); font-weight: 600; }
.row { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }
select { background: var(--bg); color: var(--text); border: 1px solid var(--border); padding: 6px 10px; border-radius: 6px; }
.muted { color: var(--muted); font-size: 13px; }
svg { width: 100%; height: auto; display: block; background: #0d131c; border-radius: 6px; border: 1px solid var(--border); }
.hidden { display: none; }
</style>
</head>
<body>
<header>
  <div>
    <div class="title">NSE AI Paper Trading Dashboard</div>
    <div class="muted" id="clockLine">Loading...</div>
  </div>
  <div class="badges">
    <span class="badge">Paper Only (Zero Order Code)</span>
    <span class="badge" id="fyersBadge">Fyers: ...</span>
    <span class="badge" id="chainBadge">Hash Chain: ...</span>
    <button onclick="refreshAll()">Refresh</button>
    <button class="stop-btn" id="killBtn" onclick="toggleKill()">Kill Switch: OFF</button>
  </div>
</header>
<nav>
  <button class="tab active" onclick="showTab('today', this)">Today</button>
  <button class="tab" onclick="showTab('trade', this)">Trade Dossier</button>
  <button class="tab" onclick="showTab('perf', this)">Performance</button>
  <button class="tab" onclick="showTab('backtest', this)">Backtest</button>
  <button class="tab" onclick="showTab('calc', this)">Calculator</button>
  <button class="tab" onclick="showTab('audit', this)">Audit</button>
</nav>
<main>
  <section id="view-today"></section>
  <section id="view-trade" class="hidden"></section>
  <section id="view-perf" class="hidden"></section>
  <section id="view-backtest" class="hidden"></section>
  <section id="view-calc" class="hidden"></section>
  <section id="view-audit" class="hidden"></section>
</main>
<script>
const STATIC_MODE = __STATIC_MODE__;
let SNAP = null;
let CUR_TAB = 'today';
let SEL_DOSSIER = null;
let PERF_PERIOD = 'all_time';
let TODAY_FILTER = '';
let DOSSIER_FILTER = '';

function rs(v) {
  if (v === null || v === undefined) return '-';
  const n = Number(v);
  const sign = n < 0 ? '-' : '';
  return sign + 'Rs ' + Math.abs(n).toLocaleString('en-IN', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
function pnlClass(v) { return Number(v || 0) > 0 ? 'pos' : (Number(v || 0) < 0 ? 'neg' : ''); }
function esc(s) { return String(s ?? '').replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

function showTab(name, btn) {
  CUR_TAB = name;
  document.querySelectorAll('nav .tab').forEach(b => b.classList.remove('active'));
  if (btn) btn.classList.add('active');
  ['today','trade','perf','backtest','calc','audit'].forEach(t => {
    document.getElementById('view-' + t).classList.toggle('hidden', t !== name);
  });
  renderCurrent();
}

function lineSvg(points, key, label, color) {
  if (!points || points.length < 2) return '<div class="muted">Need at least 2 points to plot ' + esc(label) + '.</div>';
  const W = 640, H = 180, P = 24;
  const vals = points.map(p => Number(p[key] || 0));
  let mn = Math.min(...vals), mx = Math.max(...vals);
  if (mn === mx) { mn -= 1; mx += 1; }
  const coords = vals.map((v, i) => {
    const x = P + (i / (vals.length - 1)) * (W - 2 * P);
    const y = H - P - ((v - mn) / (mx - mn)) * (H - 2 * P);
    return x.toFixed(1) + ',' + y.toFixed(1);
  }).join(' ');
  return `<svg viewBox="0 0 ${W} ${H}">
    <polyline fill="none" stroke="${color}" stroke-width="2.2" points="${coords}"/>
    <text x="${P}" y="16" fill="#8b9bb0" font-size="11">${esc(label)}: min ${rs(mn)} | max ${rs(mx)}</text>
  </svg>`;
}

function candleSvg(bars, plan) {
  if (!bars || !bars.length) return '<div class="muted">No saved 5-min bars on this dossier.</div>';
  const W = 680, H = 220, P = 24;
  const highs = bars.map(b => b.h), lows = bars.map(b => b.l);
  if (plan && plan.target) highs.push(plan.target);
  if (plan && plan.stop) lows.push(plan.stop);
  let mn = Math.min(...lows), mx = Math.max(...highs);
  if (mn === mx) { mn -= 1; mx += 1; }
  const yOf = v => H - P - ((v - mn) / (mx - mn)) * (H - 2 * P);
  const bw = Math.max(3, (W - 2 * P) / bars.length - 2);
  let shapes = '';
  bars.forEach((b, i) => {
    const x = P + i * ((W - 2 * P) / bars.length) + bw / 2;
    const col = b.c >= b.o ? '#2ea043' : '#f85149';
    shapes += `<line x1="${x}" y1="${yOf(b.h)}" x2="${x}" y2="${yOf(b.l)}" stroke="${col}" stroke-width="1"/>`;
    const top = yOf(Math.max(b.o, b.c)), bot = yOf(Math.min(b.o, b.c));
    shapes += `<rect x="${x - bw/2}" y="${top}" width="${bw}" height="${Math.max(1.5, bot - top)}" fill="${col}"/>`;
  });
  const markLine = (val, col, txt) => val ? `<line x1="${P}" y1="${yOf(val)}" x2="${W-P}" y2="${yOf(val)}" stroke="${col}" stroke-dasharray="4 3"/><text x="${W-P-110}" y="${yOf(val)-3}" fill="${col}" font-size="10">${txt} ${val}</text>` : '';
  shapes += markLine(plan && plan.entry, '#58a6ff', 'Entry');
  shapes += markLine(plan && plan.stop, '#f85149', 'Stop');
  shapes += markLine(plan && plan.target, '#2ea043', 'Target');
  return `<svg viewBox="0 0 ${W} ${H}">${shapes}</svg>`;
}

function renderToday() {
  const s = SNAP.today, tm = SNAP.metrics.today, cfg = SNAP.config;
  const q = TODAY_FILTER.trim().toUpperCase();
  const match = d => !q || String(d.symbol || '').toUpperCase().includes(q) || String(d.status || '').toUpperCase().includes(q);
  const rows = list => {
    const fl = list.filter(match);
    return fl.length ? fl.map(d => `<tr>
    <td><a href="#" style="color:#58a6ff" onclick="openDossier('${esc(d.dossier_id)}');return false">${esc(d.symbol)}</a></td>
    <td>${esc(d.status)}</td><td>${d.entry ?? '-'}</td><td>${d.stop ?? '-'}</td><td>${d.target ?? '-'}</td>
    <td>${d.qty ?? '-'}</td><td>${d.p_target != null ? (d.p_target*100).toFixed(1)+'%' : '-'}</td>
    <td class="${pnlClass(d.net_pnl)}">${rs(d.net_pnl)}</td><td>${esc(d.exit_reason || '-')}</td>
  </tr>`).join('') : '<tr><td colspan="9" class="muted">None matching filter today.</td></tr>';
  };

  document.getElementById('view-today').innerHTML = `
    <div class="grid">
      <div class="card"><div class="kpi-label">Today Net P&L (${esc(SNAP.today_date)})</div><div class="kpi-val ${pnlClass(tm.net_pnl)}">${rs(tm.net_pnl)}</div></div>
      <div class="card"><div class="kpi-label">Daily Loss Remaining</div><div class="kpi-val">${rs(s.daily_loss_remaining)} / ${rs(cfg.max_daily_loss)}</div></div>
      <div class="card"><div class="kpi-label">Trades Remaining</div><div class="kpi-val">${s.trades_remaining} / ${cfg.max_trades_per_day}</div></div>
      <div class="card"><div class="kpi-label">Open Paper Positions</div><div class="kpi-val">${s.open_positions.length}</div></div>
    </div>
    <div class="card"><label>Filter today's candidates: <input type="text" value="${esc(TODAY_FILTER)}" placeholder="Symbol or status..." oninput="TODAY_FILTER=this.value;renderToday()" style="background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:5px 9px;border-radius:6px"></label></div>
    <div class="card"><h3>Taken & Open Today</h3><table><thead><tr><th>Symbol</th><th>Status</th><th>Entry</th><th>Stop</th><th>Target</th><th>Qty</th><th>TM Target%</th><th>Net P&L</th><th>Exit</th></tr></thead><tbody>${rows(s.taken)}</tbody></table></div>
    <div class="card"><h3>Skipped Candidates Today</h3><table><thead><tr><th>Symbol</th><th>Status</th><th>Entry</th><th>Stop</th><th>Target</th><th>Qty</th><th>TM Target%</th><th>Net P&L</th><th>Note</th></tr></thead><tbody>${rows(s.skipped)}</tbody></table></div>`;
}

async function openDossier(id) {
  SEL_DOSSIER = id;
  showTab('trade', document.querySelectorAll('nav .tab')[1]);
}

async function renderTrade() {
  const el = document.getElementById('view-trade');
  const fq = DOSSIER_FILTER.trim().toUpperCase();
  const list = SNAP.dossiers.filter(x => !fq || String(x.symbol||'').toUpperCase().includes(fq) || String(x.date||'').includes(fq) || String(x.status||'').toUpperCase().includes(fq));
  if (!SNAP.dossiers.length) { el.innerHTML = '<div class="card muted">No dossiers recorded yet.</div>'; return; }
  if (!list.length) {
    el.innerHTML = `<div class="card"><label>Filter: <input type="text" value="${esc(DOSSIER_FILTER)}" oninput="DOSSIER_FILTER=this.value;renderTrade()" placeholder="Symbol / date / status..." style="background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:5px 9px;border-radius:6px"></label> <span class="muted">No matches.</span></div>`;
    return;
  }
  if (!SEL_DOSSIER || !list.some(x => x.dossier_id === SEL_DOSSIER)) SEL_DOSSIER = list[0].dossier_id;
  const dUrl = STATIC_MODE ? ('./data/dossiers/' + encodeURIComponent(SEL_DOSSIER) + '.json') : ('/api/dossier/' + encodeURIComponent(SEL_DOSSIER));
  const res = await fetch(dUrl);
  const d = await res.json();
  const opts = list.map(x => `<option value="${esc(x.dossier_id)}" ${x.dossier_id === SEL_DOSSIER ? 'selected' : ''}>${esc(x.date)} | ${esc(x.symbol)} | ${esc(x.status)} (${esc(x.dossier_id)})</option>`).join('');
  const plan = d.plan || {}, tm = d.timemachine || {}, ai = d.ai_review || {}, ex = d.exit || {}, chg = ex.charges_detail || {};
  el.innerHTML = `
    <div class="card" style="display:flex;flex-wrap:wrap;gap:12px;align-items:center">
      <label>Filter: <input type="text" value="${esc(DOSSIER_FILTER)}" oninput="DOSSIER_FILTER=this.value;renderTrade()" placeholder="Symbol / date / status..." style="background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:5px 9px;border-radius:6px"></label>
      <label>Dossier (${list.length}): <select onchange="SEL_DOSSIER=this.value;renderTrade()">${opts}</select></label>
    </div>
    <div class="row">
      <div class="card"><h3>Chart & Levels (${esc(d.symbol)})</h3>${candleSvg((d.evidence||{}).bars || [], plan)}</div>
      <div class="card">
        <h3>Plan, Time Machine & AI Review</h3>
        <p><b>Decision:</b> ${esc(d.decision)} (Source: ${esc(d.data_source)} | Rules would take: ${esc(d.rules_would_take)})</p>
        <p><b>Plan:</b> Entry ${plan.entry ?? '-'} | Stop ${plan.stop ?? '-'} | Target ${plan.target ?? '-'} (${plan.target_r ?? '-'}R) | Qty ${plan.qty ?? '-'} | Risk ${rs(plan.risk_rs)}</p>
        <p><b>Time Machine (seed ${esc(tm.seed)}):</b> Target ${tm.p_target != null ? (tm.p_target*100).toFixed(1)+'%' : '-'} | Stop ${tm.p_stop != null ? (tm.p_stop*100).toFixed(1)+'%' : '-'} | Neither ${tm.p_neither != null ? (tm.p_neither*100).toFixed(1)+'%' : '-'}</p>
        <p><b>AI (${esc(ai.model || 'rules-only')}):</b> ${esc(ai.decision || '-')} (conf ${esc(ai.confidence || '-')}/5)</p>
        <ul>${(ai.reasons || []).map(r => '<li>'+esc(r)+'</li>').join('')}</ul>
        <p class="muted">Proves wrong: ${esc(ai.proves_wrong || '-')}</p>
      </div>
    </div>
    <div class="card">
      <h3>Paper Fill & Indian Charges</h3>
      ${ex.exit_reason ? `<p>Exit: <b>${esc(ex.exit_reason)}</b> at ${ex.exit_price} (${esc(ex.exit_time)}) | Gross <span class="${pnlClass(ex.gross_pnl)}">${rs(ex.gross_pnl)}</span> | Charges ${rs(ex.charges)} | <b>Net <span class="${pnlClass(ex.net_pnl)}">${rs(ex.net_pnl)}</span></b> (${ex.r_multiple}R)</p>
      <p class="muted">Brokerage ${rs(chg.brokerage)} | STT ${rs(chg.stt)} | Exchange ${rs(chg.exchange)} | SEBI ${rs(chg.sebi)} | Stamp ${rs(chg.stamp_duty)} | GST ${rs(chg.gst)}</p>` : '<div class="muted">No exit recorded.</div>'}
    </div>`;
}

function renderPerf() {
  const m = SNAP.metrics, a = m[PERF_PERIOD] || m.all_time, ab = m.ai_vs_rules;
  const periodBtn = (k, lbl) => `<button onclick="PERF_PERIOD='${k}';renderPerf()" style="${PERF_PERIOD===k?'border-color:#58a6ff;color:#58a6ff':''}">${lbl}</button>`;
  document.getElementById('view-perf').innerHTML = `
    <div class="card" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
      <span class="muted">Window:</span>
      ${periodBtn('all_time','All Time')} ${periodBtn('month','This Month')} ${periodBtn('week','This Week')} ${periodBtn('today','Today')}
    </div>
    <div class="grid">
      <div class="card"><div class="kpi-label">Net P&L (${a.trades} trades)</div><div class="kpi-val ${pnlClass(a.net_pnl)}">${rs(a.net_pnl)}</div></div>
      <div class="card"><div class="kpi-label">Gross P&L / Charges</div><div class="kpi-val">${rs(a.gross_pnl)} / ${rs(a.charges)} (${a.charges_pct_of_gross}%)</div></div>
      <div class="card"><div class="kpi-label">Win Rate / Hit Rate</div><div class="kpi-val">${a.win_rate_pct}% / ${a.hit_rate_pct}%</div></div>
      <div class="card"><div class="kpi-label">Profit Factor / Avg R</div><div class="kpi-val">${a.profit_factor} / ${a.avg_r}R</div></div>
      <div class="card"><div class="kpi-label">Max Drawdown</div><div class="kpi-val neg">${rs(a.max_drawdown_rs)} (${a.max_drawdown_pct}%)</div></div>
      <div class="card"><div class="kpi-label">Streaks (W / L)</div><div class="kpi-val">${a.max_win_streak} / ${a.max_loss_streak}</div></div>
    </div>
    <div class="row">
      <div class="card"><h3>Equity Curve</h3>${lineSvg(a.equity_curve, 'equity', 'Equity', '#58a6ff')}</div>
      <div class="card"><h3>Drawdown</h3>${lineSvg(a.equity_curve, 'drawdown', 'Drawdown', '#f85149')}</div>
    </div>
    <div class="row">
      <div class="card"><h3>AI Value (Rules + AI vs Rules Only)</h3>
        <table><thead><tr><th>Mode</th><th>Trades</th><th>Net P&L</th><th>Win %</th><th>Max DD</th></tr></thead><tbody>
          <tr><td>Rules + AI</td><td>${ab.rules_plus_ai.trades}</td><td class="${pnlClass(ab.rules_plus_ai.net_pnl)}">${rs(ab.rules_plus_ai.net_pnl)}</td><td>${ab.rules_plus_ai.win_rate_pct}%</td><td>${rs(ab.rules_plus_ai.max_drawdown_rs)}</td></tr>
          <tr><td>Rules Only</td><td>${ab.rules_only.trades}</td><td class="${pnlClass(ab.rules_only.net_pnl)}">${rs(ab.rules_only.net_pnl)}</td><td>${ab.rules_only.win_rate_pct}%</td><td>${rs(ab.rules_only.max_drawdown_rs)}</td></tr>
        </tbody></table>
      </div>
      <div class="card"><h3>Time Machine Calibration</h3>
        <table><thead><tr><th>Band</th><th>Count</th><th>Predicted</th><th>Actual</th></tr></thead><tbody>
          ${m.calibration.map(c => `<tr><td>${esc(c.band)}</td><td>${c.count}</td><td>${c.predicted_pct}%</td><td>${c.actual_pct}%</td></tr>`).join('')}
        </tbody></table>
      </div>
    </div>
    <div class="row">
      <div class="card"><h3>Top Stocks by Net P&L</h3>
        <table><thead><tr><th>Symbol</th><th>Trades</th><th>Net P&L</th></tr></thead><tbody>
          ${(m.by_stock||[]).slice(0,15).map(s => `<tr><td>${esc(s.symbol)}</td><td>${s.trades}</td><td class="${pnlClass(s.net_pnl)}">${rs(s.net_pnl)}</td></tr>`).join('') || '<tr><td colspan="3" class="muted">No closed trades.</td></tr>'}
        </tbody></table>
      </div>
      <div class="card"><h3>By Exit Reason</h3>
        <table><thead><tr><th>Reason</th><th>Trades</th><th>Net P&L</th></tr></thead><tbody>
          ${(m.by_reason||[]).map(r => `<tr><td>${esc(r.reason)}</td><td>${r.trades}</td><td class="${pnlClass(r.net_pnl)}">${rs(r.net_pnl)}</td></tr>`).join('') || '<tr><td colspan="3" class="muted">No closed trades.</td></tr>'}
        </tbody></table>
      </div>
    </div>`;
}

function nseCharges(qty, buy, sell) {
  const bv = qty * buy, sv = qty * sell, tv = bv + sv;
  const brok = Math.min(20, bv * 0.0003) + Math.min(20, sv * 0.0003);
  const stt = sv * 0.00025;
  const exch = tv * 0.0000297;
  const sebi = tv * 0.000001;
  const stamp = bv * 0.00003;
  const gst = (brok + exch + sebi) * 0.18;
  const total = brok + stt + exch + sebi + stamp + gst;
  return {brok, stt, exch, sebi, stamp, gst, total, gross: sv - bv, net: (sv - bv) - total};
}

function renderCalc() {
  const el = document.getElementById('view-calc');
  if (!el.dataset.init) {
    el.dataset.init = '1';
    const cfg = SNAP ? SNAP.config : {budget:200000, max_loss_per_trade:2000};
    el.innerHTML = `<div class="card"><h3>Interactive NSE Position Sizing & Charges Calculator</h3>
      <div class="grid">
        <label class="kpi-label">Pool (Rs)<br><input id="c_budget" type="number" value="${cfg.budget}" oninput="updateCalc()" style="width:100%;margin-top:4px;background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:6px;border-radius:6px"></label>
        <label class="kpi-label">Max Loss / Trade (Rs)<br><input id="c_maxloss" type="number" value="${cfg.max_loss_per_trade}" oninput="updateCalc()" style="width:100%;margin-top:4px;background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:6px;border-radius:6px"></label>
        <label class="kpi-label">Entry Price (Rs)<br><input id="c_entry" type="number" step="0.05" value="1500" oninput="updateCalc()" style="width:100%;margin-top:4px;background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:6px;border-radius:6px"></label>
        <label class="kpi-label">Stop Price (Rs)<br><input id="c_stop" type="number" step="0.05" value="1485" oninput="updateCalc()" style="width:100%;margin-top:4px;background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:6px;border-radius:6px"></label>
        <label class="kpi-label">Target R Multiple<br><input id="c_r" type="number" step="0.5" value="2" oninput="updateCalc()" style="width:100%;margin-top:4px;background:#0b1017;color:#e6edf3;border:1px solid #233042;padding:6px;border-radius:6px"></label>
      </div>
      <div id="calc_out"></div></div>`;
  }
  updateCalc();
}

function updateCalc() {
  const b = Number(document.getElementById('c_budget')?.value || 0);
  const ml = Number(document.getElementById('c_maxloss')?.value || 0);
  const e = Number(document.getElementById('c_entry')?.value || 0);
  const s = Number(document.getElementById('c_stop')?.value || 0);
  const r = Number(document.getElementById('c_r')?.value || 2);
  const out = document.getElementById('calc_out');
  if (!out) return;
  const risk = e - s;
  if (e <= 0 || risk <= 0 || b <= 0) { out.innerHTML = '<div class="neg">Enter valid positive prices with Entry > Stop.</div>'; return; }
  const target = e + r * risk;
  const limLoss = Math.floor(ml / risk);
  const limCap = Math.floor((b * 0.75) / e);
  const limCash = Math.floor((b * 0.90) / e);
  const qty = Math.max(0, Math.min(limLoss, limCap, limCash));
  const winC = qty ? nseCharges(qty, e, target) : null;
  const losC = qty ? nseCharges(qty, e, s) : null;
  out.innerHTML = qty ? `<p><b>Qty:</b> ${qty} shares | <b>Target:</b> Rs ${target.toFixed(2)} | <b>Capital Used:</b> ${rs(qty*e)} | <b>Risk at Stop:</b> ${rs(qty*risk)}</p>
    <table><thead><tr><th>Outcome</th><th>Gross P&L</th><th>Brokerage</th><th>STT</th><th>Exch+SEBI+Stamp</th><th>GST</th><th>Total Charges</th><th>Net P&L</th></tr></thead><tbody>
      <tr><td class="pos">Target (${r}R)</td><td class="pos">${rs(winC.gross)}</td><td>${rs(winC.brok)}</td><td>${rs(winC.stt)}</td><td>${rs(winC.exch+winC.sebi+winC.stamp)}</td><td>${rs(winC.gst)}</td><td>${rs(winC.total)}</td><td class="pos"><b>${rs(winC.net)}</b></td></tr>
      <tr><td class="neg">Stop (-1R)</td><td class="neg">${rs(losC.gross)}</td><td>${rs(losC.brok)}</td><td>${rs(losC.stt)}</td><td>${rs(losC.exch+losC.sebi+losC.stamp)}</td><td>${rs(losC.gst)}</td><td>${rs(losC.total)}</td><td class="neg"><b>${rs(losC.net)}</b></td></tr>
    </tbody></table>` : '<div class="neg">0 shares fit within budget / max loss limits.</div>';
}

function renderBacktest() {
  const el = document.getElementById('view-backtest'), b = SNAP.backtest;
  if (!b) { el.innerHTML = '<div class="card muted">No saved backtest yet. Run: <code>python -m nse_paper.backtest --save</code></div>'; return; }
  const row = (lbl, m) => m ? `<tr><td>${lbl}</td><td>${m.trades}</td><td>${rs(m.gross_pnl)}</td><td>${rs(m.charges)}</td><td class="${pnlClass(m.net_pnl)}">${rs(m.net_pnl)}</td><td>${m.win_rate_pct}%</td><td>${m.profit_factor}</td><td>${rs(m.max_drawdown_rs)} (${m.max_drawdown_pct}%)</td></tr>` : '';
  el.innerHTML = `
    <div class="card">
      <h3>Latest 1-Year Walk-Forward Backtest (${esc(b.run_id)}, target ${b.chosen_target_r}R, stop ${esc(b.stop_rule)})</h3>
      <p>Gate A: <b class="${b.gate_a.passed ? 'pos' : 'neg'}">${b.gate_a.passed ? 'PASS' : 'FAIL'}</b> | Train days: ${b.train_days} | Test days: ${b.test_days}</p>
      <table><thead><tr><th>Split</th><th>Trades</th><th>Gross</th><th>Charges</th><th>Net P&L</th><th>Win %</th><th>PF</th><th>Max DD</th></tr></thead><tbody>
        ${row('Train (in-sample)', b.train_metrics)}
        ${row('Test (out-of-sample)', b.test_metrics)}
        ${row('Stress (0.05% stop slip)', b.stress_metrics)}
      </tbody></table>
    </div>
    <div class="card"><h3>Backtest Equity Curve</h3>${lineSvg(b.equity_curve, 'equity', 'Backtest Equity', '#2ea043')}</div>`;
}

function renderAudit() {
  const a = SNAP.audit, ch = a.chain;
  document.getElementById('view-audit').innerHTML = `
    <div class="grid">
      <div class="card"><div class="kpi-label">Hash Chain Status</div><div class="kpi-val ${ch.ok ? 'pos' : 'neg'}">${ch.ok ? 'VALID' : 'BROKEN'}</div></div>
      <div class="card"><div class="kpi-label">Ledger Events</div><div class="kpi-val">${ch.count}</div></div>
      <div class="card"><div class="kpi-label">Total Dossiers</div><div class="kpi-val">${a.total_dossiers}</div></div>
      <div class="card"><div class="kpi-label">Yahoo Fallback Days</div><div class="kpi-val">${a.fallback_days.length}</div></div>
    </div>
    <div class="card"><h3>Integrity & Feed Health</h3>
      <p>Head SHA-256: <code>${esc(ch.head_hash)}</code></p>
      <p class="muted">Reason: ${esc(ch.reason)} | Fallback dates: ${esc(a.fallback_days.join(', ') || 'None')}</p>
    </div>
    <div class="card"><h3>Post-Close Fyers Candle Cross-Checks</h3>
      <table><thead><tr><th>Date</th><th>Symbol</th><th>Mismatches</th><th>Checked At (IST)</th></tr></thead><tbody>
      ${a.crosschecks.length ? a.crosschecks.map(c => `<tr><td>${esc(c.date)}</td><td>${esc(c.symbol)}</td><td>${c.mismatches}</td><td>${esc(c.checked_at_ist)}</td></tr>`).join('') : '<tr><td colspan="4" class="muted">No cross-checks recorded yet.</td></tr>'}
      </tbody></table>
    </div>`;
}

function renderCurrent() {
  if (!SNAP) return;
  if (CUR_TAB === 'today') renderToday();
  else if (CUR_TAB === 'trade') renderTrade();
  else if (CUR_TAB === 'perf') renderPerf();
  else if (CUR_TAB === 'backtest') renderBacktest();
  else if (CUR_TAB === 'calc') renderCalc();
  else if (CUR_TAB === 'audit') renderAudit();
}

async function refreshAll() {
  const sUrl = STATIC_MODE ? './data/snapshot.json?t=' + Date.now() : '/api/snapshot';
  const res = await fetch(sUrl);
  SNAP = await res.json();
  document.getElementById('clockLine').textContent = 'IST ' + SNAP.now_ist + ' | Entry window ' + SNAP.config.entry_window + ' | Flat by ' + SNAP.config.flat_by + (STATIC_MODE ? ' | GitHub Delayed Feed' : '');
  const fb = document.getElementById('fyersBadge');
  fb.textContent = STATIC_MODE ? 'Feed: Delayed Yahoo (Static)' : ('Fyers Token: ' + (SNAP.fyers_token ? 'READY' : 'MISSING'));
  fb.className = 'badge ' + (STATIC_MODE ? 'warn' : (SNAP.fyers_token ? 'ok' : 'warn'));
  const cb = document.getElementById('chainBadge');
  cb.textContent = 'Hash Chain: ' + (SNAP.audit.chain.ok ? 'VALID (' + SNAP.audit.chain.count + ')' : 'BROKEN');
  cb.className = 'badge ' + (SNAP.audit.chain.ok ? 'ok' : 'bad');
  const kb = document.getElementById('killBtn');
  if (STATIC_MODE) {
    kb.textContent = 'Static Read-Only';
    kb.disabled = true;
    kb.style.opacity = '0.5';
  } else {
    kb.textContent = 'Kill Switch: ' + (SNAP.kill_switch ? 'ACTIVE (STOPPED)' : 'OFF');
    kb.classList.toggle('active', SNAP.kill_switch);
  }
  renderCurrent();
}

async function toggleKill() {
  if (STATIC_MODE) return;
  const next = !(SNAP && SNAP.kill_switch);
  await fetch('/api/kill-switch', {method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify({active: next})});
  await refreshAll();
}

refreshAll();
if (!STATIC_MODE) setInterval(refreshAll, 30000);
</script>
</body>
</html>
"""


def render_dashboard_html(static_mode=False):
    return DASHBOARD_HTML.replace("__STATIC_MODE__", "true" if static_mode else "false")


def make_handler(ledger_db=DEFAULT_LEDGER_DB, config_path=DEFAULT_CONFIG_PATH, stop_file=DEFAULT_STOP_FILE):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype="application/json"):
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, fmt, *args):
            return

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path in ("/", "/index.html"):
                return self._send(200, render_dashboard_html(static_mode=False), "text/html; charset=utf-8")
            if path == "/api/snapshot":
                snap = build_snapshot(ledger_db=ledger_db, config_path=config_path, stop_file=stop_file)
                return self._send(200, json.dumps(snap))
            if path.startswith("/api/dossier/"):
                did = urllib.parse.unquote(path[len("/api/dossier/"):])
                led = DossierLedger(ledger_db)
                try:
                    doc = led.get_dossier(did)
                finally:
                    led.close()
                if doc is None:
                    return self._send(404, json.dumps({"error": "dossier not found"}))
                return self._send(200, json.dumps(doc))
            return self._send(404, json.dumps({"error": "not found"}))

        def do_POST(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/kill-switch":
                ln = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(ln) if ln > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {}
                active = bool(body.get("active", not is_kill_switch_active(stop_file)))
                state = set_kill_switch(active, stop_file=stop_file)
                return self._send(200, json.dumps({"active": state}))
            return self._send(404, json.dumps({"error": "not found"}))

    return Handler


def make_server(host="127.0.0.1", port=8501, ledger_db=DEFAULT_LEDGER_DB,
                config_path=DEFAULT_CONFIG_PATH, stop_file=DEFAULT_STOP_FILE):
    return ThreadingHTTPServer((host, int(port)), make_handler(ledger_db, config_path, stop_file))


def main(argv=None):
    ap = argparse.ArgumentParser(description="Local live dashboard for NSE AI Paper Trading.")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8501)
    ap.add_argument("--ledger", default=DEFAULT_LEDGER_DB)
    ap.add_argument("--config", default=DEFAULT_CONFIG_PATH)
    ap.add_argument("--stop-file", default=DEFAULT_STOP_FILE)
    a = ap.parse_args(argv)
    srv = make_server(a.host, a.port, a.ledger, a.config, a.stop_file)
    print("Dashboard running at http://%s:%d/ (Ctrl+C to stop)" % (a.host, a.port), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nDashboard stopped.")
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
