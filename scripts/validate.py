#!/usr/bin/env python3
"""Blocking validator run before commit/push, CI, and Gmail delivery."""

from __future__ import annotations

import argparse
import csv
import json
import re
import subprocess
import sys
from pathlib import Path

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (  # noqa: E402
    CSV_COLUMNS,
    VALID_BUY_GROUPS,
    VALID_STATUSES,
    is_valid_http_url,
    is_valid_iso_date,
    normalize_ean13,
)

EXPECTED_HEADER = CSV_COLUMNS


def fail(errors: list[str], msg: str) -> None:
    errors.append(msg)


def validate_config(cfg_path: Path, errors: list[str]) -> dict | None:
    if not cfg_path.exists():
        fail(errors, f"Missing config file: {cfg_path}")
        return None
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        fail(errors, f"Invalid JSON in {cfg_path}: {exc}")
        return None

    for key in ("currency", "region", "pricing_rules", "components"):
        if key not in cfg:
            fail(errors, f"Missing top-level key in {cfg_path}: {key}")

    pr = cfg.get("pricing_rules")
    if isinstance(pr, dict) and "allow_supplier_for_buy" in pr and not isinstance(pr["allow_supplier_for_buy"], bool):
        fail(errors, "pricing_rules.allow_supplier_for_buy must be a boolean")

    names: set[str] = set()
    for i, comp in enumerate(cfg.get("components", [])):
        name = comp.get("name")
        if not name:
            fail(errors, f"Component[{i}] missing 'name'")
            continue
        if name in names:
            fail(errors, f"Duplicate component name: {name}")
        names.add(name)

        status = comp.get("status", "watching")
        if status not in VALID_STATUSES:
            fail(errors, f"Invalid status '{status}' for '{name}' (expected {sorted(VALID_STATUSES)})")

        buy_group = comp.get("buy_group", "passif")
        if buy_group not in VALID_BUY_GROUPS:
            fail(errors, f"Invalid buy_group '{buy_group}' for '{name}' (expected {sorted(VALID_BUY_GROUPS)})")

        for num_field in ("target_price_eur", "market_avg_30d_eur", "historical_low_eur"):
            val = comp.get(num_field)
            if val is None:
                if num_field == "target_price_eur":
                    fail(errors, f"Missing target_price_eur for '{name}'")
                continue
            try:
                if float(val) <= 0:
                    fail(errors, f"Component '{name}' has non-positive {num_field}={val}")
            except (TypeError, ValueError):
                fail(errors, f"Component '{name}' has invalid numeric {num_field}={val}")

        if status != "watching":
            pur = comp.get("purchased")
            if not isinstance(pur, dict) or pur.get("price_eur") is None:
                fail(errors, f"Component '{name}' has status='{status}' but missing purchased.price_eur")
            else:
                try:
                    if float(pur["price_eur"]) <= 0:
                        fail(errors, f"Component '{name}' has non-positive purchased.price_eur={pur['price_eur']}")
                except (TypeError, ValueError):
                    fail(errors, f"Component '{name}' has invalid purchased.price_eur={pur['price_eur']}")
                for d_field in ("date", "order_date", "received_date", "return_deadline"):
                    dv = pur.get(d_field)
                    if dv and not is_valid_iso_date(str(dv)):
                        fail(errors, f"Component '{name}' has invalid purchased.{d_field} '{dv}'")

        seen_eans: set[str] = set()
        for j, sku in enumerate(comp.get("tracked_skus") or []):
            ean_norm = normalize_ean13(sku.get("ean"))
            if ean_norm:
                if ean_norm in seen_eans:
                    fail(errors, f"Component '{name}' tracked_skus[{j}] has duplicate EAN {sku.get('ean')}")
                seen_eans.add(ean_norm)
            for u_key in ("comparateur_gamer", "alternate", "infomax", "compumsa", "idealo", "cybertek"):
                uv = sku.get(u_key)
                if uv and not is_valid_http_url(uv):
                    fail(errors, f"Component '{name}' tracked_skus[{j}].{u_key} invalid URL '{uv}'")

    for idx, odr in enumerate(cfg.get("active_odr", [])):
        if not isinstance(odr, dict):
            fail(errors, f"active_odr[{idx}] must be an object")
            continue
        if not odr.get("component") or odr.get("component") not in names:
            fail(errors, f"active_odr[{idx}] references unknown component '{odr.get('component')}'")
        try:
            if float(odr["amount_eur"]) <= 0:
                fail(errors, f"active_odr[{idx}] amount_eur must be > 0 (got {odr['amount_eur']})")
        except (KeyError, TypeError, ValueError):
            fail(errors, f"active_odr[{idx}] missing or invalid numeric amount_eur")
        if odr.get("valid_until") and not is_valid_iso_date(str(odr["valid_until"])):
            fail(errors, f"active_odr[{idx}] invalid valid_until '{odr['valid_until']}'")

    if "promo_pages" in cfg:
        pp = cfg["promo_pages"]
        if not isinstance(pp, dict):
            fail(errors, "promo_pages must be an object mapping merchant key to URL")
        else:
            for k, uv in pp.items():
                if uv and not is_valid_http_url(uv):
                    fail(errors, f"promo_pages['{k}'] invalid URL '{uv}'")

    return cfg


def validate_csv(csv_path: Path, cfg: dict, errors: list[str]) -> list[dict[str, str]]:
    if not csv_path.exists():
        fail(errors, f"Missing CSV file: {csv_path}")
        return []
    raw_bytes = csv_path.read_bytes()
    if b"\r\n" in raw_bytes:
        fail(errors, f"{csv_path} contains CRLF line endings (LF required)")

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.reader(f)
        try:
            header = next(reader)
        except StopIteration:
            fail(errors, f"{csv_path} is empty")
            return []
        if header != EXPECTED_HEADER:
            fail(errors, f"{csv_path} header mismatch: {header} != {EXPECTED_HEADER}")

    with csv_path.open("r", encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))

    valid_names = {c["name"] for c in cfg.get("components", [])}
    excluded_subs = [s.lower() for s in cfg.get("merchants_policy", {}).get("excluded_substrings", [])]
    seen_keys: set[tuple[str, str]] = set()
    prev_date = ""

    for idx, r in enumerate(rows, start=2):
        key = (r.get("date", ""), r.get("component", ""))
        if not is_valid_iso_date(key[0]):
            fail(errors, f"CSV line {idx}: invalid date '{key[0]}'")
        else:
            if prev_date and key[0] < prev_date:
                fail(errors, f"CSV line {idx}: out-of-order date '{key[0]}' < '{prev_date}'")
            prev_date = key[0]

        if key in seen_keys:
            fail(errors, f"CSV line {idx}: duplicate (date, component) = {key}")
        seen_keys.add(key)

        if key[1] not in valid_names:
            fail(errors, f"CSV line {idx}: unknown component '{key[1]}'")

        if not (r.get("variant") or "").strip():
            fail(errors, f"CSV line {idx}: empty variant")
        if not (r.get("merchant") or "").strip():
            fail(errors, f"CSV line {idx}: empty merchant")
        if not is_valid_http_url(r.get("url") or ""):
            fail(errors, f"CSV line {idx}: invalid URL '{r.get('url')}'")

        try:
            p = float(r["price_eur"])
            s = float(r["shipping_eur"])
            t = float(r["total_eur"])
            if p <= 0:
                fail(errors, f"CSV line {idx}: price_eur must be > 0 (got {p})")
            if s < 0:
                fail(errors, f"CSV line {idx}: shipping_eur must be >= 0 (got {s})")
            if t <= 0:
                fail(errors, f"CSV line {idx}: total_eur must be > 0 (got {t})")
            if abs((p + s) - t) > 0.02:
                fail(errors, f"CSV line {idx}: price+shipping!=total ({p}+{s}!={t})")
        except (KeyError, ValueError) as exc:
            fail(errors, f"CSV line {idx}: invalid numeric fields ({exc})")

        if str(r.get("in_stock", "")).lower() != "true":
            fail(errors, f"CSV line {idx}: in_stock must be 'true' (got '{r.get('in_stock')}')")

        merchant_low = (r.get("merchant") or "").lower()
        variant_low = (r.get("variant") or "").lower()
        for sub in excluded_subs:
            sl = sub.lower()
            if sl in merchant_low:
                fail(errors, f"CSV line {idx}: excluded merchant '{r.get('merchant')}' matched '{sub}'")
            elif sl in variant_low:
                fail(errors, f"CSV line {idx}: excluded variant '{r.get('variant')}' matched '{sub}'")

    return rows


def validate_target_lock(cfg_path: Path, cfg: dict, ref: str, errors: list[str]) -> None:
    if cfg.get("pricing_rules", {}).get("auto_update_targets", False):
        return
    repo_dir = cfg_path.resolve().parent
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), "show", f"{ref}:{cfg_path.name}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if proc.returncode != 0:
        fail(errors, f"Unable to read '{ref}:{cfg_path.name}' for target-lock check")
        return
    try:
        old_cfg = json.loads(proc.stdout)
    except json.JSONDecodeError:
        fail(errors, f"Invalid JSON in '{ref}:{cfg_path.name}'")
        return

    old_map = {c["name"]: c for c in old_cfg.get("components", [])}
    for comp in cfg.get("components", []):
        name = comp["name"]
        if name not in old_map:
            continue
        if comp.get("target_price_eur") != old_map[name].get("target_price_eur"):
            fail(
                errors,
                f"TARGET LOCK VIOLATION on '{name}': {old_map[name].get('target_price_eur')} -> {comp.get('target_price_eur')}",
            )
        if comp.get("max_price_eur") != old_map[name].get("max_price_eur"):
            fail(
                errors,
                f"MAX PRICE VIOLATION on '{name}': {old_map[name].get('max_price_eur')} -> {comp.get('max_price_eur')}",
            )


def validate_html(html_path: Path, cfg: dict, rows: list[dict[str, str]], errors: list[str]) -> None:
    if not html_path.exists():
        fail(errors, f"Missing HTML report: {html_path}")
        return
    content = html_path.read_text(encoding="utf-8")
    for tag_pat, label in (
        (r"<script\b", "<script>"),
        (r"<iframe\b", "<iframe>"),
        (r"<style\b", "<style>"),
        (r'<link[^>]+rel=["\']stylesheet["\']', "external stylesheet <link>"),
    ):
        if re.search(tag_pat, content, re.I):
            fail(errors, f"{html_path} contains disallowed {label} tag")

    for leak_pat, label in (
        (r">\s*None\s*<", "literal '>None<'"),
        (r"\bNaN\s*€", "'NaN €'"),
        (r"\bundefined\b", "'undefined'"),
    ):
        if re.search(leak_pat, content):
            fail(errors, f"{html_path} contains rendered leak {label}")

    if not rows:
        return
    latest_date = max(r["date"] for r in rows)
    if latest_date not in content:
        fail(errors, f"{html_path} is stale: missing latest CSV date '{latest_date}'")

    latest_by_comp = {r["component"]: r for r in rows if r["date"] == latest_date}
    expected_sum = 0.0
    for c in cfg.get("components", []):
        if c.get("optional", False) or c.get("status", "watching") != "watching":
            continue
        r = latest_by_comp.get(c["name"])
        if not r:
            prior = [x for x in rows if x["component"] == c["name"]]
            r = max(prior, key=lambda x: x["date"]) if prior else None
        if r:
            expected_sum += float(r["total_eur"])
    expected_int = round(expected_sum)

    m_kpi = re.search(
        r"Reste à acheter</div>\s*<div[^>]*>\s*([0-9\s\xa0\u202f]+)(?:&nbsp;)?\s*€",
        content,
        re.I,
    )
    if not m_kpi:
        fail(errors, f"Could not find 'Reste à acheter' KPI amount in {html_path}")
        return
    found_digits = re.sub(r"[^\d]", "", m_kpi.group(1))
    if not found_digits or int(found_digits) != expected_int:
        fail(
            errors,
            f"KPI 'Reste à acheter' mismatch in {html_path}: found {found_digits} €, expected {expected_int} € (sum={expected_sum:.2f} €)",
        )


def validate_auxiliary_files(base_dir: Path, cfg: dict, csv_path: Path, errors: list[str]) -> None:
    valid_names = {c["name"] for c in cfg.get("components", [])}

    st_path = base_dir / "last_run_state.json"
    if st_path.exists():
        try:
            st = json.loads(st_path.read_text(encoding="utf-8"))
            if not isinstance(st, dict):
                fail(errors, f"{st_path} must be a JSON object")
            else:
                if st.get("date") and not is_valid_iso_date(str(st["date"])):
                    fail(errors, f"{st_path} invalid date '{st['date']}'")
                for n in st.get("critical_stock_components") or []:
                    if n not in valid_names:
                        fail(errors, f"{st_path} unknown critical component '{n}'")
                for key in ("reliable_in_stock_counts", "stock_units", "best_prices_eur"):
                    if key in st and not isinstance(st[key], dict):
                        fail(errors, f"{st_path} '{key}' must be an object")
                if "seen_deal_urls" in st:
                    sdu = st["seen_deal_urls"]
                    if not isinstance(sdu, list) or not all(isinstance(u, str) for u in sdu):
                        fail(errors, f"{st_path} 'seen_deal_urls' must be a list of strings")
        except json.JSONDecodeError as exc:
            fail(errors, f"Invalid JSON in {st_path}: {exc}")

    var_path = base_dir / "variants_latest.json"
    if var_path.exists():
        try:
            vd = json.loads(var_path.read_text(encoding="utf-8"))
            if not isinstance(vd, dict) or not isinstance(vd.get("components"), dict):
                fail(errors, f"{var_path} must contain object 'components'")
            else:
                if vd.get("date") and not is_valid_iso_date(str(vd["date"])):
                    fail(errors, f"{var_path} invalid date '{vd['date']}'")
                for comp_name, entry in vd["components"].items():
                    if comp_name not in valid_names:
                        fail(errors, f"{var_path} unknown component '{comp_name}'")
                    for v in (entry.get("variants") or []):
                        if v.get("in_stock", True):
                            bt = v.get("best_total_eur")
                            if not isinstance(bt, (int, float)) or bt <= 0:
                                fail(errors, f"{var_path} invalid best_total_eur for '{comp_name}' / '{v.get('sku_label')}'")
                if "merchant_offers" in vd:
                    mo = vd["merchant_offers"]
                    if not isinstance(mo, dict):
                        fail(errors, f"{var_path} 'merchant_offers' must be an object")
                    else:
                        for merch, m_comps in mo.items():
                            if not isinstance(m_comps, dict):
                                fail(errors, f"{var_path} merchant_offers['{merch}'] must be an object")
                                continue
                            for c_name, offer_obj in m_comps.items():
                                if c_name not in valid_names:
                                    fail(errors, f"{var_path} merchant_offers['{merch}'] unknown component '{c_name}'")
                                if not isinstance(offer_obj, dict):
                                    fail(errors, f"{var_path} merchant_offers['{merch}']['{c_name}'] must be an object")
                                    continue
                                for pf in ("price_eur", "total_eur"):
                                    pv = offer_obj.get(pf)
                                    if not isinstance(pv, (int, float)) or isinstance(pv, bool) or pv <= 0:
                                        fail(errors, f"{var_path} merchant_offers['{merch}']['{c_name}'] invalid {pf}={pv}")
        except json.JSONDecodeError as exc:
            fail(errors, f"Invalid JSON in {var_path}: {exc}")

    log_path = base_dir / "runs_log.jsonl"
    if log_path.exists():
        for ln, raw in enumerate(log_path.read_text(encoding="utf-8").splitlines(), start=1):
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw)
                if not isinstance(rec, dict) or not is_valid_iso_date(str(rec.get("date", ""))) or "mode" not in rec:
                    fail(errors, f"{log_path}:{ln} missing valid 'date' or 'mode'")
            except json.JSONDecodeError as exc:
                fail(errors, f"{log_path}:{ln} invalid JSONL: {exc}")

    dash = base_dir / "index.html"
    if dash.exists():
        content = dash.read_text(encoding="utf-8")
        s_tag = "<!-- VEILLE_EMBED_START -->"
        e_tag = "<!-- VEILLE_EMBED_END -->"
        if s_tag not in content or e_tag not in content:
            fail(errors, f"{dash} missing offline embed markers ({s_tag} / {e_tag})")
        else:
            m = re.search(
                re.escape(s_tag) + r"(.*?)" + re.escape(e_tag),
                content,
                re.S,
            )
            block = m.group(1) if m else ""
            mj = re.search(r"window\.__VEILLE_EMBED__\s*=\s*(.*);\s*</script>", block, re.S)
            if not mj:
                fail(errors, f"{dash} embed block missing window.__VEILLE_EMBED__ assignment")
            else:
                raw = mj.group(1).strip().replace("<\\/", "</")
                try:
                    val = json.loads(raw)
                    if val is not None:
                        if not isinstance(val, dict) or "components" not in val:
                            fail(errors, f"{dash} embedded data must be null or object with 'components'")
                        else:
                            if val["components"] != cfg:
                                fail(errors, f"{dash} embedded 'components' is out of sync with components.json")
                            if csv_path.exists():
                                disk_csv = csv_path.read_text(encoding="utf-8").strip()
                                emb_csv = str(val.get("csv", "")).strip()
                                if emb_csv != disk_csv:
                                    fail(errors, f"{dash} embedded 'csv' is out of sync with {csv_path.name}")
                except json.JSONDecodeError as exc:
                    fail(errors, f"{dash} embedded JSON invalid: {exc}")


def check_odr_warnings(cfg: dict, rows: list[dict[str, str]], warnings: list[str]) -> None:
    if not rows:
        return
    latest_date = max(r["date"] for r in rows if is_valid_iso_date(str(r.get("date", "")))) if any(
        is_valid_iso_date(str(r.get("date", ""))) for r in rows
    ) else ""
    if not latest_date:
        return
    for idx, odr in enumerate(cfg.get("active_odr", [])):
        if not isinstance(odr, dict):
            continue
        vu = str(odr.get("valid_until") or "")
        if vu and is_valid_iso_date(vu) and vu < latest_date:
            warnings.append(
                f"Expired active_odr[{idx}] for '{odr.get('component')}' (valid_until {vu} < {latest_date}) — consider removing from components.json"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate veille-prix-config files before commit & email.")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--html", default="rapport.html")
    parser.add_argument("--check-targets-ref", default=None)
    args = parser.parse_args(argv)

    errors: list[str] = []
    warnings: list[str] = []
    cfg_path = Path(args.config)
    csv_path = Path(args.csv)
    html_path = Path(args.html)

    cfg = validate_config(cfg_path, errors)
    rows: list[dict[str, str]] = []
    if cfg is not None:
        rows = validate_csv(csv_path, cfg, errors)
        if args.check_targets_ref:
            validate_target_lock(cfg_path, cfg, args.check_targets_ref, errors)
        validate_html(html_path, cfg, rows, errors)
        validate_auxiliary_files(cfg_path.resolve().parent, cfg, csv_path, errors)
        check_odr_warnings(cfg, rows, warnings)

    for w in warnings:
        print(f"WARNING: {w}", file=sys.stderr)

    if errors:
        print("VALIDATION FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1

    print(
        f"VALIDATION OK: {len(cfg['components'])} components, {len(rows)} CSV rows, "
        f"HTML KPI, auxiliary JSON/embed & rules verified."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
