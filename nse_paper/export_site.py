#!/usr/bin/env python3
"""Static interactive dashboard exporter for GitHub Pages and Vercel.

Standard library only. Contains NO order endpoints and NO order code.

    python3 -m nse_paper.export_site --out dist
"""

import argparse
import json
import os
import sys

from nse_paper import dashboard
from nse_paper.ledger import DEFAULT_LEDGER_DB, DEFAULT_STOP_FILE, DossierLedger


def export_static_site(out_dir="dist", ledger_db=DEFAULT_LEDGER_DB,
                       config_path=dashboard.DEFAULT_CONFIG_PATH,
                       stop_file=DEFAULT_STOP_FILE, today_override=None):
    os.makedirs(out_dir, exist_ok=True)
    data_dir = os.path.join(out_dir, "data")
    dossiers_dir = os.path.join(data_dir, "dossiers")
    os.makedirs(dossiers_dir, exist_ok=True)

    snap = dashboard.build_snapshot(
        ledger_db=ledger_db, config_path=config_path, stop_file=stop_file, today_override=today_override
    )
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as fh:
        fh.write(dashboard.render_dashboard_html(static_mode=True))
    with open(os.path.join(out_dir, ".nojekyll"), "w", encoding="utf-8") as fh:
        fh.write("")
    with open(os.path.join(data_dir, "snapshot.json"), "w", encoding="utf-8") as fh:
        json.dump(snap, fh, indent=2)
        fh.write("\n")

    led = DossierLedger(ledger_db)
    try:
        all_dossiers = led.list_dossiers()
    finally:
        led.close()

    for doc in all_dossiers:
        did = doc.get("dossier_id")
        if not did:
            continue
        safe_name = did.replace("/", "_") + ".json"
        with open(os.path.join(dossiers_dir, safe_name), "w", encoding="utf-8") as fh:
            json.dump(doc, fh, indent=2)
            fh.write("\n")

    return {"out_dir": out_dir, "dossiers_exported": len(all_dossiers),
            "backtest_present": snap["backtest"] is not None}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Export static interactive dashboard to dist/ for GitHub Pages / Vercel.")
    ap.add_argument("--out", default="dist")
    ap.add_argument("--ledger", default=DEFAULT_LEDGER_DB)
    ap.add_argument("--config", default=dashboard.DEFAULT_CONFIG_PATH)
    ap.add_argument("--stop-file", default=DEFAULT_STOP_FILE)
    a = ap.parse_args(argv)
    res = export_static_site(a.out, a.ledger, a.config, a.stop_file)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
