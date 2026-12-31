#!/usr/bin/env python3
"""CLI helper to mark a component as ordered, received, or back to watching.

Supports matching by name, alternatives, SKU labels, MPN, or category.
Tracks order_date vs received_date separately so legal retraction deadlines (14d/30d)
recalculate accurately on receipt, preserves last_run_state.json for remaining components,
re-renders rapport.html + offline index.html embed, and runs validate.py.
"""

from __future__ import annotations

import argparse
import csv
import json
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import PARIS_TZ, is_valid_iso_date, normalize_merchant  # noqa: E402


def default_return_days(merchant: str) -> int:
    low = (merchant or "").lower()
    if "amazon" in low or "alternate" in low:
        return 30
    return 14


def resolve_component(components: list[dict], query: str) -> dict:
    q = query.strip().lower()
    if not q:
        raise SystemExit("Component query cannot be empty.")

    exact = [c for c in components if c["name"].lower() == q]
    if len(exact) == 1:
        return exact[0]

    partial_name = [c for c in components if q in c["name"].lower()]
    if len(partial_name) == 1:
        return partial_name[0]
    if len(partial_name) > 1:
        names = ", ".join(c["name"] for c in partial_name)
        raise SystemExit(f"Ambiguous component '{query}'. Matches: {names}")

    # Search alternatives, tracked_skus[].label/mpn, and category
    alias_matches: list[dict] = []
    for c in components:
        hay_parts = [c.get("category", "")]
        hay_parts.extend(c.get("alternatives") or [])
        for sku in c.get("tracked_skus") or []:
            hay_parts.append(sku.get("label", ""))
            hay_parts.append(sku.get("mpn", ""))
            hay_parts.append(sku.get("ean", ""))
        if any(q in str(h).lower() for h in hay_parts if h):
            alias_matches.append(c)

    if len(alias_matches) == 1:
        return alias_matches[0]
    if len(alias_matches) > 1:
        names = ", ".join(c["name"] for c in alias_matches)
        raise SystemExit(f"Ambiguous component '{query}'. Matches: {names}")
    raise SystemExit(f"Component not found: '{query}'. Use --list to see valid names.")


def _latest_csv_variant(csv_path: Path, comp_name: str) -> str:
    if not csv_path.exists():
        return ""
    rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            if r.get("component") == comp_name:
                rows.append(r)
    if not rows:
        return ""
    latest = max(rows, key=lambda r: r.get("date", ""))
    return latest.get("variant", "")


def _is_git_repo_with_head(repo_dir: Path) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Mark a PC component as ordered, received, or watching.")
    parser.add_argument("component", nargs="?", help="Component name, alternative, SKU label, or MPN")
    parser.add_argument("--list", action="store_true", help="List all components and current statuses")
    parser.add_argument("--status", choices=["watching", "ordered", "received"], default="ordered")
    parser.add_argument("--price", type=float, default=None, help="Paid TTC price in EUR (shipping included)")
    parser.add_argument("--merchant", default=None, help="Merchant name (e.g. Amazon.fr, Alternate.fr)")
    parser.add_argument("--variant", default="", help="Exact purchased variant / SKU")
    parser.add_argument("--date", default=None, help="Order or receipt date YYYY-MM-DD (default: today Europe/Paris)")
    parser.add_argument("--return-days", type=int, default=None, help="Retraction window in days (default: 30 Amazon/Alternate, 14 others)")
    parser.add_argument("--url", default="", help="Product/order URL")
    parser.add_argument("--warranty-months", type=int, default=None, help="Warranty duration in months")
    parser.add_argument("--invoice-ref", default=None, help="Optional invoice / order reference")
    parser.add_argument("--odr-claimed", action="store_true", help="Mark manufacturer cashback (ODR) as claimed")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--html", default="rapport.html")
    parser.add_argument("--no-render", action="store_true", help="Skip re-rendering rapport.html and validation")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    csv_path = Path(args.csv)
    base_dir = cfg_path.resolve().parent
    state_path = base_dir / "last_run_state.json"
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))

    if args.list:
        for c in cfg["components"]:
            pur = c.get("purchased")
            pur_txt = (
                f" | acheté {pur['price_eur']} € chez {pur['merchant']} "
                f"(rétract. {pur.get('return_deadline', '—')})"
                if pur
                else ""
            )
            opt_txt = " [OPTION]" if c.get("optional") else ""
            print(
                f"- {c['name']}{opt_txt} | status={c.get('status', 'watching')} | "
                f"lot={c.get('buy_group', 'passif')} | cible={c['target_price_eur']} €{pur_txt}"
            )
        return 0

    if not args.component:
        parser.error("Provide a component name or use --list.")

    if args.price is not None and args.price <= 0:
        raise SystemExit("--price must be strictly positive (> 0).")
    if args.return_days is not None and args.return_days < 0:
        raise SystemExit("--return-days must be >= 0.")
    if args.date is not None and not is_valid_iso_date(args.date):
        raise SystemExit(f"Invalid --date '{args.date}' (expected valid YYYY-MM-DD).")

    comp = resolve_component(cfg["components"], args.component)
    prev_status = comp.get("status", "watching")
    today_str = datetime.now(PARIS_TZ).strftime("%Y-%m-%d")

    if args.status == "watching":
        comp["status"] = "watching"
        comp["purchased"] = None
        action_msg = f"{comp['name']} remis en suivi (watching)."
    else:
        existing = comp.get("purchased") or {}
        price = args.price if args.price is not None else existing.get("price_eur")
        merchant_raw = args.merchant if args.merchant is not None else existing.get("merchant")
        if price is None or not merchant_raw:
            raise SystemExit("--price and --merchant are required when marking ordered or received.")
        if float(price) <= 0:
            raise SystemExit("Paid price must be strictly positive (> 0).")

        merchant = normalize_merchant(merchant_raw)
        merchant_changed = bool(
            args.merchant is not None
            and existing.get("merchant")
            and normalize_merchant(existing["merchant"]).lower() != merchant.lower()
        )

        if args.status == "ordered":
            order_date = args.date or existing.get("order_date") or existing.get("date") or today_str
            received_date = existing.get("received_date")
            ref_date = order_date
            deadline_estimated = True
        else:  # received
            order_date = existing.get("order_date") or existing.get("date") or args.date or today_str
            if args.date:
                received_date = args.date
            elif prev_status == "ordered" or not existing.get("received_date"):
                received_date = today_str
            else:
                received_date = existing["received_date"]
            ref_date = received_date
            deadline_estimated = False

        dt = datetime.strptime(ref_date, "%Y-%m-%d")
        if args.return_days is not None:
            ret_days = int(args.return_days)
        elif merchant_changed or existing.get("return_days") is None:
            ret_days = default_return_days(merchant)
        else:
            ret_days = int(existing["return_days"])

        deadline = (dt + timedelta(days=ret_days)).strftime("%Y-%m-%d")
        variant = args.variant or existing.get("variant") or _latest_csv_variant(csv_path, comp["name"])
        warranty_months = args.warranty_months if args.warranty_months is not None else existing.get("warranty_months")
        invoice_ref = args.invoice_ref if args.invoice_ref is not None else existing.get("invoice_ref")
        odr_claimed = bool(args.odr_claimed or existing.get("odr_claimed", False))

        purchased_obj = {
            "price_eur": round(float(price), 2),
            "date": ref_date,
            "order_date": order_date,
            "received_date": received_date,
            "merchant": merchant,
            "variant": variant,
            "url": args.url or existing.get("url", ""),
            "return_days": ret_days,
            "return_deadline": deadline,
            "return_deadline_estimated": deadline_estimated,
        }
        if warranty_months is not None:
            purchased_obj["warranty_months"] = int(warranty_months)
        if invoice_ref:
            purchased_obj["invoice_ref"] = invoice_ref
        if odr_claimed:
            purchased_obj["odr_claimed"] = True

        comp["status"] = args.status
        comp["purchased"] = purchased_obj
        est_txt = " estim." if deadline_estimated else ""
        action_msg = (
            f"{comp['name']} -> {args.status} ({float(price):.2f} € chez {merchant}, "
            f"rétractation{est_txt} {ret_days}j jusqu'au {deadline})."
        )

    cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(action_msg)

    # Preserve remaining components' state while removing newly purchased component from critical tracking
    preserved_meta: dict = {}
    if state_path.exists():
        try:
            st = json.loads(state_path.read_text(encoding="utf-8"))
            if args.status != "watching":
                st["critical_stock_components"] = [
                    n for n in (st.get("critical_stock_components") or []) if n != comp["name"]
                ]
                for key in ("reliable_in_stock_counts", "stock_units", "best_prices_eur"):
                    if isinstance(st.get(key), dict):
                        st[key].pop(comp["name"], None)
                state_path.write_text(json.dumps(st, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            if isinstance(st.get("stock_units"), dict) and st["stock_units"]:
                preserved_meta["stock_units"] = st["stock_units"]
            if isinstance(st.get("reliable_in_stock_counts"), dict) and st["reliable_in_stock_counts"]:
                preserved_meta["reliable_in_stock_counts"] = st["reliable_in_stock_counts"]
        except json.JSONDecodeError:
            pass

    if not args.no_render:
        scripts_dir = Path(__file__).resolve().parent
        tmp_meta_path: Path | None = None
        try:
            render_cmd = [
                sys.executable,
                str(scripts_dir / "update_and_render.py"),
                "--config",
                str(cfg_path),
                "--csv",
                str(csv_path),
                "--out",
                args.html,
                "--mode",
                "morning",
                "--render-only",
            ]
            if preserved_meta:
                with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
                    json.dump(preserved_meta, tf, ensure_ascii=False)
                    tmp_meta_path = Path(tf.name)
                render_cmd.extend(["--meta", str(tmp_meta_path)])
            subprocess.run(render_cmd, check=True)
        finally:
            if tmp_meta_path and tmp_meta_path.exists():
                tmp_meta_path.unlink(missing_ok=True)

        val_cmd = [
            sys.executable,
            str(scripts_dir / "validate.py"),
            "--config",
            str(cfg_path),
            "--csv",
            str(csv_path),
            "--html",
            args.html,
        ]
        if _is_git_repo_with_head(base_dir):
            val_cmd.extend(["--check-targets-ref", "HEAD"])
        subprocess.run(val_cmd, check=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
