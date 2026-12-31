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

EXPECTED_HEADER = [
    "date",
    "component",
    "variant",
    "price_eur",
    "shipping_eur",
    "total_eur",
    "merchant",
    "url",
    "in_stock",
]
VALID_STATUSES = {"watching", "ordered", "received"}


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
        if comp.get("target_price_eur") is None:
            fail(errors, f"Missing target_price_eur for '{name}'")
        if status != "watching":
            pur = comp.get("purchased")
            if not isinstance(pur, dict) or pur.get("price_eur") is None:
                fail(errors, f"Component '{name}' has status='{status}' but missing purchased.price_eur")
            elif pur.get("return_deadline") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(pur["return_deadline"])):
                fail(errors, f"Component '{name}' has invalid purchased.return_deadline '{pur['return_deadline']}'")

    # Validate optional active_odr entries
    for idx, odr in enumerate(cfg.get("active_odr", [])):
        if not isinstance(odr, dict):
            fail(errors, f"active_odr[{idx}] must be an object")
            continue
        if not odr.get("component") or odr.get("component") not in names:
            fail(errors, f"active_odr[{idx}] references unknown component '{odr.get('component')}'")
        try:
            float(odr["amount_eur"])
        except (KeyError, TypeError, ValueError):
            fail(errors, f"active_odr[{idx}] missing or invalid numeric amount_eur")
        if odr.get("valid_until") and not re.match(r"^\d{4}-\d{2}-\d{2}$", str(odr["valid_until"])):
            fail(errors, f"active_odr[{idx}] invalid valid_until '{odr.get('valid_until')}'")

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

    for idx, r in enumerate(rows, start=2):
        key = (r.get("date", ""), r.get("component", ""))
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", key[0]):
            fail(errors, f"CSV line {idx}: invalid date '{key[0]}'")
        if key in seen_keys:
            fail(errors, f"CSV line {idx}: duplicate (date, component) = {key}")
        seen_keys.add(key)

        if key[1] not in valid_names:
            fail(errors, f"CSV line {idx}: unknown component '{key[1]}'")

        try:
            p = float(r["price_eur"])
            s = float(r["shipping_eur"])
            t = float(r["total_eur"])
            if abs((p + s) - t) > 0.02:
                fail(errors, f"CSV line {idx}: price+shipping!=total ({p}+{s}!={t})")
        except (KeyError, ValueError) as exc:
            fail(errors, f"CSV line {idx}: invalid numeric fields ({exc})")

        if str(r.get("in_stock", "")).lower() != "true":
            fail(errors, f"CSV line {idx}: in_stock must be 'true' (got '{r.get('in_stock')}')")

        merchant = (r.get("merchant") or "").lower()
        for sub in excluded_subs:
            if sub in merchant:
                fail(errors, f"CSV line {idx}: excluded merchant '{r.get('merchant')}' matched '{sub}'")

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
    if re.search(r"<script\b", content, re.I):
        fail(errors, f"{html_path} contains disallowed <script> tag")
    if re.search(r'<link[^>]+rel=["\']stylesheet["\']', content, re.I):
        fail(errors, f"{html_path} contains disallowed external stylesheet <link>")

    if not rows:
        return
    latest_date = max(r["date"] for r in rows)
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


def validate_auxiliary_files(base_dir: Path, errors: list[str]) -> None:
    for fname in ("last_run_state.json", "variants_latest.json"):
        p = base_dir / fname
        if p.exists():
            try:
                json.loads(p.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                fail(errors, f"Invalid JSON in {p}: {exc}")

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
                    if val is not None and (not isinstance(val, dict) or "components" not in val):
                        fail(errors, f"{dash} embedded data must be null or object with 'components'")
                except json.JSONDecodeError as exc:
                    fail(errors, f"{dash} embedded JSON invalid: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate veille-prix-config files before commit & email.")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--html", default="rapport.html")
    parser.add_argument("--check-targets-ref", default=None)
    args = parser.parse_args()

    errors: list[str] = []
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
        validate_auxiliary_files(cfg_path.resolve().parent, errors)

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
