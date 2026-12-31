#!/usr/bin/env python3
"""CLI helper to mark a component as ordered, received, or back to watching.

Automatically computes retraction deadline (30d for Amazon/Alternate, 14d default),
updates components.json, re-renders rapport.html + offline index.html embed, and runs validate.py.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

PARIS_TZ = ZoneInfo("Europe/Paris")


def default_return_days(merchant: str) -> int:
    low = (merchant or "").lower()
    if "amazon" in low or "alternate" in low:
        return 30
    return 14


def resolve_component(components: list[dict], query: str) -> dict:
    q = query.strip().lower()
    exact = [c for c in components if c["name"].lower() == q]
    if len(exact) == 1:
        return exact[0]
    partial = [c for c in components if q in c["name"].lower()]
    if len(partial) == 1:
        return partial[0]
    if len(partial) > 1:
        names = ", ".join(c["name"] for c in partial)
        raise SystemExit(f"Ambiguous component '{query}'. Matches: {names}")
    raise SystemExit(f"Component not found: '{query}'. Use --list to see valid names.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mark a PC component as ordered, received, or watching.")
    parser.add_argument("component", nargs="?", help="Component name (exact or unique substring)")
    parser.add_argument("--list", action="store_true", help="List all components and current statuses")
    parser.add_argument("--status", choices=["watching", "ordered", "received"], default="ordered")
    parser.add_argument("--price", type=float, default=None, help="Paid TTC price in EUR (shipping included)")
    parser.add_argument("--merchant", default=None, help="Merchant name (e.g. Amazon.fr, Alternate.fr)")
    parser.add_argument("--variant", default="", help="Exact purchased variant / SKU")
    parser.add_argument("--date", default=None, help="Purchase date YYYY-MM-DD (default: today Europe/Paris)")
    parser.add_argument("--return-days", type=int, default=None, help="Retraction window in days (default: 30 Amazon/Alternate, 14 others)")
    parser.add_argument("--url", default="", help="Product/order URL")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--html", default="rapport.html")
    parser.add_argument("--no-render", action="store_true", help="Skip re-rendering rapport.html and validation")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    if args.list:
        for c in cfg["components"]:
            pur = c.get("purchased")
            pur_txt = f" | acheté {pur['price_eur']} € chez {pur['merchant']} (rétract. {pur.get('return_deadline', '—')})" if pur else ""
            opt_txt = " [OPTION]" if c.get("optional") else ""
            print(f"- {c['name']}{opt_txt} | status={c.get('status', 'watching')} | lot={c.get('buy_group', 'passif')} | cible={c['target_price_eur']} €{pur_txt}")
        return 0

    if not args.component:
        parser.error("Provide a component name or use --list.")

    comp = resolve_component(cfg["components"], args.component)
    if args.status == "watching":
        comp["status"] = "watching"
        comp["purchased"] = None
        action_msg = f"{comp['name']} remis en suivi (watching)."
    else:
        existing = comp.get("purchased") or {}
        price = args.price if args.price is not None else existing.get("price_eur")
        merchant = args.merchant if args.merchant is not None else existing.get("merchant")
        if price is None or not merchant:
            raise SystemExit("--price and --merchant are required when marking ordered or received.")
        date_str = args.date or existing.get("date") or datetime.now(PARIS_TZ).strftime("%Y-%m-%d")
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        ret_days = args.return_days if args.return_days is not None else existing.get("return_days") or default_return_days(merchant)
        deadline = (dt + timedelta(days=int(ret_days))).strftime("%Y-%m-%d")
        comp["status"] = args.status
        comp["purchased"] = {
            "price_eur": round(float(price), 2),
            "date": date_str,
            "merchant": merchant,
            "variant": args.variant or existing.get("variant", ""),
            "url": args.url or existing.get("url", ""),
            "return_days": int(ret_days),
            "return_deadline": deadline,
        }
        action_msg = (
            f"{comp['name']} -> {args.status} ({price:.2f} € chez {merchant}, "
            f"rétractation {ret_days}j jusqu'au {deadline})."
        )

    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(action_msg)

    if not args.no_render:
        scripts_dir = Path(__file__).resolve().parent
        subprocess.run(
            [
                sys.executable,
                str(scripts_dir / "update_and_render.py"),
                "--config",
                str(cfg_path),
                "--csv",
                args.csv,
                "--out",
                args.html,
                "--mode",
                "morning",
                "--render-only",
            ],
            check=True,
        )
        subprocess.run(
            [
                sys.executable,
                str(scripts_dir / "validate.py"),
                "--config",
                str(cfg_path),
                "--csv",
                args.csv,
                "--html",
                args.html,
            ],
            check=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
