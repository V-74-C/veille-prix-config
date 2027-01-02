#!/usr/bin/env python3
"""Update price_history.csv, components.json (strict target lock), last_run_state.json,
variants_latest.json, runs_log.jsonl, offline index.html embed, and render Gmail-safe rapport.html.
"""

from __future__ import annotations

import argparse
import copy
import csv
import json
import os
import re
import statistics
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (  # noqa: E402
    CSV_COLUMNS,
    DIRECT_MERCHANT_DOMAINS,
    PARIS_TZ,
    esc,
    evaluate_status,
    find_asin_for_component,
    fmt_date_fr,
    fmt_date_short,
    fmt_eur,
    fmt_pct,
    fmt_signed_eur,
    parse_iso_dt,
    truncate_words,
)

BUY_GROUP_LABELS = {
    "passif": ("Passif", "#f1f5f9", "#475569"),
    "noyau_14j": ("Noyau 14j", "#eef2ff", "#3730a3"),
    "gpu": ("GPU", "#faf5ff", "#6b21a8"),
}

EMBED_START = "<!-- VEILLE_EMBED_START -->"
EMBED_END = "<!-- VEILLE_EMBED_END -->"


def link_button_label(url: str) -> str:
    low = (url or "").lower()
    if any(dom in low for dom in DIRECT_MERCHANT_DOMAINS):
        return "Voir l'offre"
    return "Comparer"


def display_component_title(comp: dict[str, Any]) -> str:
    name = comp["name"]
    if comp.get("optional"):
        clean = name.replace("(optionnel)", "").replace("(Optionnel)", "").strip()
        return f"[OPTION] {clean}"
    return name


def load_csv_rows(csv_path: Path) -> list[dict[str, str]]:
    if not csv_path.exists():
        return []
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def save_csv_rows(csv_path: Path, rows: list[dict[str, str]], comp_order: list[str] | None = None) -> None:
    rank = {name: i for i, name in enumerate(comp_order or [])}
    rows_sorted = sorted(rows, key=lambda r: (r["date"], rank.get(r["component"], 9999), r["component"]))
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for r in rows_sorted:
            writer.writerow({k: r.get(k, "") for k in CSV_COLUMNS})


def match_active_odr(
    cfg: dict[str, Any], comp_name: str, variant: str, run_date: str
) -> dict[str, Any] | None:
    best = None
    for odr in cfg.get("active_odr", []):
        if odr.get("component") != comp_name:
            continue
        valid_until = str(odr.get("valid_until") or "")
        if valid_until and valid_until < run_date:
            continue
        sku_match = str(odr.get("sku_match") or "").lower().strip()
        if sku_match and sku_match not in (variant or "").lower():
            continue
        if best is None or float(odr.get("amount_eur", 0)) > float(best.get("amount_eur", 0)):
            best = odr
    return best


def embed_dashboard_data(
    dashboard_path: Path,
    cfg: dict[str, Any],
    csv_text: str,
    variants_data: dict[str, Any] | None,
    state_data: dict[str, Any] | None,
    run_date: str,
) -> bool:
    """Inject offline fallback data between VEILLE_EMBED_START/END markers in index.html."""
    if not dashboard_path.exists():
        return False
    html_src = dashboard_path.read_text(encoding="utf-8")
    if EMBED_START not in html_src or EMBED_END not in html_src:
        return False

    embed_obj = {
        "generated_date": run_date,
        "components": cfg,
        "csv": csv_text,
        "variants": variants_data,
        "state": state_data,
    }
    safe_json = json.dumps(embed_obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    replacement = f'{EMBED_START}\n  <script id="veille-embed-data">window.__VEILLE_EMBED__ = {safe_json};</script>\n  {EMBED_END}'
    updated = re.sub(
        re.escape(EMBED_START) + r".*?" + re.escape(EMBED_END),
        lambda _: replacement,
        html_src,
        count=1,
        flags=re.S,
    )
    if updated != html_src:
        dashboard_path.write_text(updated, encoding="utf-8", newline="\n")
        return True
    return False


def _build_sources_footer_from_snapshot(snapshot: dict[str, Any] | None, run_date: str) -> str:
    if not snapshot:
        return f"Relevé automatisé du {fmt_date_short(run_date)} via Comparateur-Gamer.fr et pages directes (Alternate.fr, Infomax Paris, Compumsa.eu)."
    cg_ts: list[str] = []
    seen_sources: set[str] = set()
    for sc in (snapshot.get("components") or {}).values():
        for src in sc.get("sources") or []:
            if src.get("http_status") == 200 and not src.get("error"):
                seen_sources.add(str(src.get("source", "")))
                if src.get("source") == "comparateur-gamer.fr" and src.get("timestamp_label"):
                    cg_ts.append(str(src["timestamp_label"]))
    parts = [f"Relevé du {fmt_date_short(run_date)}"]
    if cg_ts:
        parts.append(f"Comparateur-Gamer ({max(cg_ts)})")
    elif "comparateur-gamer.fr" in seen_sources or "comparateur_gamer" in seen_sources:
        parts.append("Comparateur-Gamer.fr")
    directs = [
        label
        for key, label in (("alternate", "Alternate.fr"), ("infomax", "Infomax Paris"), ("compumsa", "Compumsa.eu"))
        if key in seen_sources or any(key in s for s in seen_sources)
    ]
    if directs:
        parts.append("pages directes (" + ", ".join(directs) + ")")
    fetched_iso = snapshot.get("fetched_at_iso")
    if fetched_iso:
        dt = parse_iso_dt(fetched_iso)
        parts.append(f"collecte {dt.strftime('%Hh%M')}")
    return " · ".join(parts) + "."


def build_row_html(
    item: dict[str, Any],
    alt_bg: bool,
    watch_margin_pct: float = 7.0,
    show_equal_min: bool = False,
    run_date: str | None = None,
) -> str:
    comp = item["comp"]
    row = item["row"]
    total = float(row["total_eur"])
    ship = float(row["shipping_eur"])
    target = float(comp["target_price_eur"])
    avg30 = float(comp["market_avg_30d_eur"])
    hist_low = float(comp["historical_low_eur"])
    status = item["status"]
    critical = item["critical_stock"]
    crit_reason = item.get("critical_reason", "")
    prev_total = item.get("prev_total")
    odr = item.get("active_odr")
    stock_units = item.get("stock_units")
    rolling_max_7d = item.get("rolling_max_7d")
    is_new_low = bool(item.get("is_new_low", False))

    if status == "ACHETER":
        bg = "#f0fdf4"
        accent_border = "3px solid #16a34a"
    elif critical:
        bg = "#fffafb"
        accent_border = "3px solid #dc2626"
    elif status == "SURVEILLER":
        bg = "#fafbfc" if alt_bg else "#ffffff"
        accent_border = "3px solid #f59e0b"
    else:
        bg = "#fafbfc" if alt_bg else "#ffffff"
        accent_border = "3px solid transparent"

    g_key = comp.get("buy_group", "passif")
    g_label, g_bg, g_fg = BUY_GROUP_LABELS.get(g_key, BUY_GROUP_LABELS["passif"])
    group_pill = (
        f' <span style="display:inline-block;padding:1px 5px;border-radius:4px;'
        f'background-color:{g_bg};color:{g_fg};font-size:9px;font-weight:600;vertical-align:middle;">{esc(g_label)}</span>'
    )

    if ship == 0 and item.get("shipping_unknown"):
        ship_html = '<div style="font-size:10px;color:#b45309;font-weight:600;margin-top:2px;">Port non précisé</div>'
    else:
        ship_txt = "Port offert" if ship == 0 else f"dont {fmt_eur(ship)} port"
        ship_html = f'<div style="font-size:10px;color:#94a3b8;margin-top:2px;">{esc(ship_txt)}</div>'

    if prev_total is None:
        delta_html = '<div style="font-size:10px;color:#94a3b8;margin-top:2px;">nouveau</div>'
    else:
        diff = round(total - prev_total, 2)
        if abs(diff) < 0.01:
            delta_html = '<div style="font-size:10px;color:#94a3b8;margin-top:2px;">= J-1</div>'
        elif diff < 0:
            delta_html = f'<div style="font-size:10px;color:#15803d;font-weight:700;margin-top:2px;">▼ {esc(fmt_signed_eur(diff))}</div>'
        else:
            delta_html = f'<div style="font-size:10px;color:#b91c1c;font-weight:700;margin-top:2px;">▲ {esc(fmt_signed_eur(diff))}</div>'

    trend_7d_html = ""
    if rolling_max_7d and rolling_max_7d > 0:
        drop_7d_pct = ((total / rolling_max_7d) - 1.0) * 100.0
        if drop_7d_pct <= -1.0:
            trend_7d_html = f'<div style="font-size:9.5px;color:#15803d;margin-top:1px;">↘ {esc(fmt_pct(drop_7d_pct))} / 7j</div>'

    odr_html = ""
    if odr:
        amt = float(odr.get("amount_eur", 0))
        net_odr = round(total - amt, 2)
        until = fmt_date_short(odr["valid_until"]) if odr.get("valid_until") else ""
        until_txt = f" ({until})" if until else ""
        hit_txt = " ≤ cible !" if net_odr <= target else ""
        exp_html = ""
        if odr.get("valid_until") and run_date:
            try:
                rem_odr = (
                    datetime.strptime(str(odr["valid_until"]), "%Y-%m-%d")
                    - datetime.strptime(run_date, "%Y-%m-%d")
                ).days
                if 0 <= rem_odr <= 3:
                    exp_lbl = "⚠ expire aujourd'hui !" if rem_odr == 0 else f"⚠ expire J-{rem_odr} !"
                    exp_html = f'<span style="color:#b91c1c;font-weight:700;"> · {esc(exp_lbl)}</span>'
            except ValueError:
                pass
        odr_html = (
            f'<div style="font-size:10px;color:#15803d;font-weight:700;margin-top:2px;">'
            f'Net ODR -{fmt_eur(amt, 0)} : {esc(fmt_eur(net_odr))}{esc(until_txt)}{esc(hit_txt)}{exp_html}</div>'
        )

    gap_eur = round(total - target, 2)
    gap_pct = (gap_eur / target) * 100.0 if target > 0 else 0.0
    gap_color = "#166534" if gap_eur <= 0 else ("#92400e" if gap_pct <= watch_margin_pct else "#64748b")
    gap_html = (
        f'<div style="font-size:10px;font-weight:700;color:{gap_color};margin-top:2px;">'
        f'{esc(fmt_pct(gap_pct))} ({esc(fmt_signed_eur(gap_eur))})</div>'
    )

    min_badge_html = ""
    if is_new_low:
        min_badge_html = (
            '<div style="margin-top:3px;"><span style="display:inline-block;padding:1px 5px;border-radius:4px;'
            'background-color:#dbeafe;color:#1d4ed8;font-size:9px;font-weight:700;letter-spacing:0.2px;">NOUVEAU MIN</span></div>'
        )
    elif show_equal_min and total <= hist_low + 0.001:
        min_badge_html = (
            '<div style="margin-top:3px;"><span style="display:inline-block;padding:1px 5px;border-radius:4px;'
            'background-color:#eff6ff;color:#2563eb;font-size:9px;font-weight:600;">= MIN</span></div>'
        )

    if status == "ACHETER":
        status_pill = (
            '<span style="display:inline-block;padding:2px 8px;border-radius:12px;'
            'background-color:#166534;color:#ffffff;font-size:10px;font-weight:700;'
            'letter-spacing:0.4px;text-transform:uppercase;white-space:nowrap;">ACHETER</span>'
        )
    elif status == "SURVEILLER":
        status_pill = (
            '<span style="display:inline-block;padding:2px 8px;border-radius:12px;'
            'background-color:#fef3c7;border:1px solid #fcd34d;color:#92400e;font-size:10px;font-weight:700;'
            'letter-spacing:0.4px;text-transform:uppercase;white-space:nowrap;">SURVEILLER</span>'
        )
    else:
        status_pill = (
            '<span style="display:inline-block;padding:2px 7px;border-radius:12px;'
            'background-color:#ffffff;border:1px solid #cbd5e1;color:#64748b;font-size:9.5px;font-weight:600;'
            'letter-spacing:0.3px;text-transform:uppercase;white-space:nowrap;">ATTENDRE</span>'
        )
    badges_html = status_pill
    if critical:
        badges_html += (
            ' <span style="display:inline-block;margin-top:3px;padding:2px 7px;border-radius:12px;'
            'background-color:#fee2e2;border:1px solid #fca5a5;color:#991b1b;font-size:9.5px;font-weight:700;'
            'letter-spacing:0.3px;text-transform:uppercase;white-space:nowrap;">STOCK CRITIQUE</span>'
        )
    if item.get("variant_changed"):
        badges_html += (
            ' <span style="display:inline-block;margin-top:3px;padding:2px 6px;border-radius:12px;'
            'background-color:#eef2ff;color:#3730a3;font-size:9.5px;font-weight:700;'
            'white-space:nowrap;">⇄ autre réf.</span>'
        )

    short_note = item.get("short_note") or item["status_reason"]
    if critical and crit_reason:
        sn_low = short_note.lower()
        already_mentions_units = stock_units is not None and f"{stock_units} pièce" in sn_low
        already_mentions_merch = item.get("reliable_in_stock_count") is not None and (
            f"{item['reliable_in_stock_count']} seul marchand" in sn_low
            or f"{item['reliable_in_stock_count']} marchand" in sn_low
        )
        if crit_reason.lower() not in sn_low and not already_mentions_units and not already_mentions_merch:
            short_note = f"{crit_reason}. {short_note}".strip()

    stock_label = "En stock"
    if stock_units is not None:
        stock_label = f"{stock_units} rest."
    elif item.get("reliable_in_stock_count") is not None:
        cnt = item["reliable_in_stock_count"]
        stock_label = f"{cnt} marchand{'s' if cnt > 1 else ''}"
    stock_style = "color:#b91c1c;font-weight:700;" if critical else "color:#64748b;"

    supplier_pill = ""
    imm_line_html = ""
    if item.get("stock_tier") == "supplier":
        sup_txt = item.get("stock_text") or "Fourn. délai"
        supplier_pill = (
            f' <span style="display:inline-block;padding:1px 5px;border-radius:4px;'
            f'background-color:#fef3c7;color:#92400e;font-size:9px;font-weight:700;vertical-align:middle;">{esc(sup_txt)}</span>'
        )
        imm_off = item.get("best_immediate_offer")
        sn_low = short_note.lower()
        if imm_off and "immédiat" not in sn_low and "stock imm" not in sn_low:
            imm_line_html = (
                f'<div style="font-size:10px;color:#0f766e;margin-top:3px;">'
                f'Stock immédiat : {esc(imm_off["merchant"])} {esc(fmt_eur(float(imm_off["total_eur"])))}</div>'
            )

    outlier_line_html = ""
    outlier_offers = item.get("unverified_outlier_offers") or []
    if outlier_offers:
        o0 = outlier_offers[0]
        o_url = o0.get("url") or "#"
        o_gap = fmt_pct(float(o0.get("outlier_gap_pct", 0.0)))
        o_ref_m = o0.get("outlier_reference_merchant") or "2e"
        outlier_line_html = (
            f'<div style="font-size:10px;color:#92400e;margin-top:3px;line-height:1.35;">'
            f'⚠ Comparateur non vérifié : '
            f'<a href="{esc(o_url)}" target="_blank" rel="noopener noreferrer" style="color:#92400e;font-weight:700;text-decoration:underline;">'
            f'{esc(o0.get("merchant", ""))} {esc(fmt_eur(float(o0.get("total_eur", 0))))}</a> '
            f'({esc(o_gap)} vs {esc(o_ref_m)}) — à vérifier en direct</div>'
        )

    price_color = "#15803d" if status == "ACHETER" else "#0f172a"
    url = row.get("url", "#")
    btn_label = link_button_label(url)
    if status == "ACHETER":
        btn_style = "background-color:#166534;border:1px solid #166534;color:#ffffff;"
    elif btn_label == "Voir l'offre":
        btn_style = "background-color:#ffffff;border:1px solid #cbd5e1;color:#0f172a;"
    else:
        btn_style = "background-color:#f8fafc;border:1px solid #e2e8f0;color:#475569;"

    quick_links_html = ""
    if status in ("ACHETER", "SURVEILLER"):
        asin = find_asin_for_component(comp, row.get("variant", ""))
        if asin:
            quick_links_html = (
                f'<div style="margin-top:4px;font-size:9.5px;line-height:1.3;white-space:nowrap;">'
                f'<a href="https://keepa.com/#!product/4-{esc(asin)}" target="_blank" rel="noopener noreferrer" style="color:#64748b;text-decoration:none;">Keepa</a>'
                f' · '
                f'<a href="https://www.amazon.de/dp/{esc(asin)}" target="_blank" rel="noopener noreferrer" style="color:#64748b;text-decoration:none;">AMZ.de</a>'
                f'</div>'
            )

    return f"""                  <tr style="background-color:{bg};">
                    <td style="padding:12px 10px 12px 9px;border-left:{accent_border};border-bottom:1px solid #e2e8f0;vertical-align:top;width:32%;">
                      <div style="font-size:13px;font-weight:700;color:#0f172a;line-height:1.3;">{esc(display_component_title(comp))}</div>
                      <div style="font-size:11px;color:#475569;margin-top:2px;line-height:1.35;">{esc(row.get("variant", ""))}</div>
                      <div style="font-size:10px;color:#64748b;margin-top:4px;line-height:1.4;"><strong style="color:#334155;">{esc(row.get("merchant", ""))}</strong> · <span style="{stock_style}">{esc(stock_label)}</span>{supplier_pill}{group_pill}</div>
                    </td>
                    <td style="padding:12px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;text-align:right;white-space:nowrap;width:16%;font-variant-numeric:tabular-nums;">
                      <div style="font-size:14px;font-weight:800;color:{price_color};">{esc(fmt_eur(total))}</div>
                      {ship_html}
                      {delta_html}{trend_7d_html}{odr_html}
                    </td>
                    <td style="padding:12px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;text-align:right;white-space:nowrap;width:19%;font-variant-numeric:tabular-nums;">
                      <div style="font-size:11.5px;color:#0f172a;font-weight:700;">Cible {esc(fmt_eur(target, 0))}</div>
                      {gap_html}
                      <div style="font-size:10px;color:#94a3b8;margin-top:2px;">Moy. {esc(fmt_eur(avg30, 0))} · Min {esc(fmt_eur(hist_low))}</div>
                      {min_badge_html}
                    </td>
                    <td style="padding:12px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;width:23%;">
                      <div>{badges_html}</div>
                      <div style="font-size:11px;color:#475569;margin-top:4px;line-height:1.4;">{esc(short_note)}</div>
                      {imm_line_html}{outlier_line_html}
                    </td>
                    <td style="padding:12px 8px;border-bottom:1px solid #e2e8f0;vertical-align:middle;text-align:center;width:10%;">
                      <a href="{esc(url)}" target="_blank" rel="noopener noreferrer" style="display:inline-block;padding:6px 8px;{btn_style}text-decoration:none;border-radius:6px;font-size:10.5px;font-weight:600;white-space:nowrap;">{esc(btn_label)}</a>{quick_links_html}
                    </td>
                  </tr>"""


def _render_total_row_html(
    count: int,
    total_remaining: float,
    total_target: float,
    prev_total_remaining: float | None,
    watch_margin_pct: float,
) -> str:
    if prev_total_remaining is not None:
        d_rem = round(total_remaining - prev_total_remaining, 2)
        if abs(d_rem) < 0.01:
            d_html = '<div style="font-size:10px;color:#94a3b8;margin-top:2px;">= J-1</div>'
        elif d_rem < 0:
            d_html = f'<div style="font-size:10px;color:#15803d;font-weight:700;margin-top:2px;">▼ {esc(fmt_signed_eur(d_rem))} vs J-1</div>'
        else:
            d_html = f'<div style="font-size:10px;color:#b91c1c;font-weight:700;margin-top:2px;">▲ {esc(fmt_signed_eur(d_rem))} vs J-1</div>'
    else:
        d_html = ""
    gap_eur = round(total_remaining - total_target, 2)
    gap_pct = (gap_eur / total_target) * 100.0 if total_target > 0 else 0.0
    gap_color = "#166534" if gap_eur <= 0 else ("#92400e" if gap_pct <= watch_margin_pct else "#64748b")
    return f"""                <tfoot>
                  <tr style="background-color:#f8fafc;">
                    <td style="padding:10px 10px 10px 12px;border-top:2px solid #cbd5e1;font-size:12px;font-weight:700;color:#0f172a;">Total obligatoires ({count})</td>
                    <td style="padding:10px 8px;border-top:2px solid #cbd5e1;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;">
                      <div style="font-size:13px;font-weight:800;color:#0f172a;">{esc(fmt_eur(total_remaining))}</div>
                      {d_html}
                    </td>
                    <td style="padding:10px 8px;border-top:2px solid #cbd5e1;text-align:right;white-space:nowrap;font-variant-numeric:tabular-nums;">
                      <div style="font-size:11.5px;font-weight:700;color:#0f172a;">Cible {esc(fmt_eur(total_target, 0))}</div>
                      <div style="font-size:10px;font-weight:700;color:{gap_color};margin-top:2px;">{esc(fmt_pct(gap_pct))} ({esc(fmt_signed_eur(gap_eur))})</div>
                    </td>
                    <td colspan="2" style="padding:10px 8px;border-top:2px solid #cbd5e1;font-size:10px;color:#64748b;text-align:right;">TTC livré · hors option</td>
                  </tr>
                </tfoot>"""


def render_html(
    cfg: dict[str, Any],
    mode: str,
    run_date: str,
    items: list[dict[str, Any]],
    purchased_comps: list[dict[str, Any]],
    prev_total_remaining: float | None,
    days_count: int,
    meta: dict[str, Any],
    morning_missing_fallback: bool = False,
) -> str:
    rules = cfg.get("pricing_rules", {})
    watch_margin_pct = float(rules.get("watch_margin_pct", 7.0))
    min_days = int(rules.get("min_days_for_rolling_avg", 7))
    show_equal_min = days_count >= min_days
    mandatory_items = [it for it in items if not it["comp"].get("optional", False)]
    optional_items = [it for it in items if it["comp"].get("optional", False)]
    is_flash = mode in ("evening", "midday")

    total_remaining = round(sum(float(it["row"]["total_eur"]) for it in mandatory_items), 2)
    total_target_watching = round(sum(float(it["comp"]["target_price_eur"]) for it in mandatory_items), 2)
    buy_items = [it for it in items if it["status"] == "ACHETER"]
    watch_items = [it for it in items if it["status"] == "SURVEILLER"]
    crit_mandatory = [it for it in mandatory_items if it["critical_stock"]]
    flash_alerts = [it for it in items if it.get("triggered_evening")]

    total_all_mandatory = sum(1 for c in cfg["components"] if not c.get("optional", False))
    purchased_mandatory = [c for c in purchased_comps if not c.get("optional", False)]
    purchased_optional = [c for c in purchased_comps if c.get("optional", False)]
    spent_mandatory = round(
        sum(float((c.get("purchased") or {}).get("price_eur", 0)) for c in purchased_mandatory), 2
    )
    spent_optional = round(
        sum(float((c.get("purchased") or {}).get("price_eur", 0)) for c in purchased_optional), 2
    )
    all_target_mandatory = round(
        sum(float(c["target_price_eur"]) for c in cfg["components"] if not c.get("optional", False)), 2
    )
    projected_total = round(spent_mandatory + total_remaining, 2)

    if mode == "morning":
        title_str = "Veille Prix PC — Matin"
        mode_pill = "MATIN 09H15"
    elif mode == "midday":
        title_str = "Veille Prix PC — Flash Midi Soldes"
        mode_pill = "FLASH MIDI 13H15"
    else:
        title_str = "Veille Prix PC — Flash Soir"
        mode_pill = "FLASH SOIR 18H30"

    dash_url = cfg.get("dashboard_url")
    dash_link_html = (
        f'<div style="margin-top:8px;"><a href="{esc(dash_url)}" target="_blank" rel="noopener noreferrer" '
        f'style="display:inline-block;padding:4px 10px;background-color:#1e293b;color:#e2e8f0;'
        f'text-decoration:none;border-radius:6px;font-size:10.5px;font-weight:600;'
        f'border:1px solid #334155;">Tableau de bord →</a></div>'
        if dash_url
        else ""
    )

    if prev_total_remaining is not None:
        d_rem = round(total_remaining - prev_total_remaining, 2)
        if abs(d_rem) < 0.01:
            d_rem_txt = "stable vs J-1"
            d_rem_color = "#94a3b8"
        elif d_rem < 0:
            d_rem_txt = f"{fmt_signed_eur(d_rem)} vs J-1"
            d_rem_color = "#15803d"
        else:
            d_rem_txt = f"{fmt_signed_eur(d_rem)} vs J-1"
            d_rem_color = "#b91c1c"
    else:
        d_rem_txt = "base initiale"
        d_rem_color = "#94a3b8"
    kpi1_sub_html = (
        f'{esc(fmt_eur(total_remaining))} · <span style="color:{d_rem_color};font-weight:600;">{esc(d_rem_txt)}</span>'
        f' · {len(mandatory_items)} obl.'
    )

    preheader = (
        f"Reste {fmt_eur(total_remaining, 0)} ({d_rem_txt}) · "
        f"{len(buy_items)} ACHETER · {len(watch_items)} à surveiller · "
        f"{len(crit_mandatory)} stock critique"
    )
    preheader_pad = "&zwnj;&nbsp;" * 24

    if is_flash and flash_alerts:
        kpi2_label = "Nouvelles alertes"
        kpi2_val = str(len(flash_alerts))
        kpi2_color = "#166534" if any(it["status"] == "ACHETER" for it in flash_alerts) else "#b91c1c"
    else:
        kpi2_label = "Bonnes affaires"
        kpi2_val = str(len(buy_items))
        kpi2_color = "#166534" if buy_items else "#475569"
    sub2_parts = [esc(f"{len(watch_items)} à surveiller")]
    if crit_mandatory:
        sub2_parts.append(f'<span style="color:#b91c1c;font-weight:700;">{len(crit_mandatory)} stock critique</span>')
    kpi2_sub_html = " · ".join(sub2_parts)

    if buy_items:
        eco = round(
            sum(float(it["comp"]["market_avg_30d_eur"]) - float(it["row"]["total_eur"]) for it in buy_items), 2
        )
        kpi3_label = "Économie vs moy. 30j"
        kpi3_val = fmt_eur(max(0.0, eco), 0)
        kpi3_color = "#166534"
        kpi3_sub = f"sur {len(buy_items)} offre(s) ACHETER"
    else:
        gap_total = round(total_remaining - total_target_watching, 2)
        gap_pct = (gap_total / total_target_watching) * 100.0 if total_target_watching > 0 else 0.0
        kpi3_label = "Écart vs cibles"
        kpi3_val = fmt_signed_eur(gap_total, 0)
        kpi3_color = "#0f172a"
        kpi3_sub = f"{fmt_pct(gap_pct)} vs {fmt_eur(total_target_watching, 0)}"

    progress_html = ""
    if purchased_comps:
        pct_done = int(round((len(purchased_mandatory) / max(1, total_all_mandatory)) * 100))
        pct_clamped = max(0, min(100, pct_done))
        opt_spent_txt = f" (+ {esc(fmt_eur(spent_optional))} opt.)" if spent_optional > 0 else ""
        fill_cell = (
            f'<td width="{pct_clamped}%" style="width:{pct_clamped}%;height:5px;background-color:#16a34a;border-radius:3px;font-size:0;line-height:0;">&nbsp;</td>'
            if pct_clamped > 0
            else ""
        )
        rem_pct = 100 - pct_clamped
        empty_cell = (
            f'<td width="{rem_pct}%" style="width:{rem_pct}%;height:5px;background-color:#e2e8f0;border-radius:3px;font-size:0;line-height:0;">&nbsp;</td>'
            if rem_pct > 0
            else ""
        )
        progress_html = f"""          <tr>
            <td style="padding:0 24px 14px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #16a34a;border-radius:6px;">
                <tr>
                  <td style="padding:10px 14px;font-size:12px;color:#0f172a;">
                    <strong>Progression config :</strong> {len(purchased_mandatory)} / {total_all_mandatory} obligatoires achetés ({pct_done} %) ·
                    <strong>Déjà dépensé :</strong> {esc(fmt_eur(spent_mandatory))}{opt_spent_txt} ·
                    <strong>Projeté :</strong> {esc(fmt_eur(projected_total, 0))} (cible {esc(fmt_eur(all_target_mandatory, 0))})
                    <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;margin-top:7px;background-color:#e2e8f0;border-radius:3px;">
                      <tr>{fill_cell}{empty_cell}</tr>
                    </table>
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    priority_items = flash_alerts if (is_flash and flash_alerts) else buy_items
    buy_block_html = ""
    if priority_items:
        has_buy = any(it["status"] == "ACHETER" or it.get("is_new_buy") for it in priority_items)
        has_drop = any(it.get("drop_vs_morning_pct") is not None or it.get("is_new_odr_target") for it in priority_items)
        if has_buy:
            box_bg, box_bd, accent_fg, hd_fg, line_bd, txt_fg = "#f0fdf4", "#bbf7d0", "#16a34a", "#166534", "#dcfce7", "#14532d"
        elif has_drop:
            box_bg, box_bd, accent_fg, hd_fg, line_bd, txt_fg = "#fffbeb", "#fde68a", "#d97706", "#92400e", "#fef3c7", "#78350f"
        else:
            box_bg, box_bd, accent_fg, hd_fg, line_bd, txt_fg = "#fef2f2", "#fecaca", "#dc2626", "#991b1b", "#fee2e2", "#7f1d1d"

        p_rows = []
        for idx_p, it in enumerate(priority_items):
            row = it["row"]
            comp = it["comp"]
            if it.get("is_new_buy"):
                badge, badge_bg, badge_fg, show_cmd = "NOUVEAU — ACHETER", "#166534", "#ffffff", True
            elif it["status"] == "ACHETER":
                badge, badge_bg, badge_fg, show_cmd = "ACHETER", "#166534", "#ffffff", True
            elif it.get("is_new_odr_target"):
                badge, badge_bg, badge_fg, show_cmd = "NET ODR ≤ CIBLE", "#0f766e", "#ffffff", False
            elif it.get("drop_vs_morning_pct") is not None:
                badge, badge_bg, badge_fg, show_cmd = (
                    f"BAISSE {fmt_pct(it['drop_vs_morning_pct'])} vs matin",
                    "#d97706",
                    "#ffffff",
                    False,
                )
            elif it.get("critical_stock") and is_flash:
                badge, badge_bg, badge_fg, show_cmd = "STOCK CRITIQUE", "#991b1b", "#ffffff", False
            else:
                badge, badge_bg, badge_fg, show_cmd = it["status"], "#475569", "#ffffff", False

            action_label = "Commander →" if show_cmd else "Voir l'offre →"
            b_bot = f"border-bottom:1px solid {line_bd};" if idx_p < len(priority_items) - 1 else ""
            p_rows.append(
                f'<div style="padding:7px 0;{b_bot}">'
                f'<strong style="color:{txt_fg};">{esc(display_component_title(comp))}</strong> '
                f'<span style="display:inline-block;padding:1px 6px;border-radius:8px;background-color:{badge_bg};color:{badge_fg};font-size:10px;font-weight:700;">{esc(badge)}</span><br>'
                f'<span style="font-size:12px;color:{hd_fg};">{esc(fmt_eur(float(row["total_eur"])))} TTC livré chez {esc(row["merchant"])} '
                f'(cible {esc(fmt_eur(float(comp["target_price_eur"]), 0))}) · '
                f'<a href="{esc(row["url"])}" target="_blank" rel="noopener noreferrer" style="color:{txt_fg};font-weight:700;">{action_label}</a></span></div>'
            )
        heading = "Alertes flash" if is_flash else "À commander aujourd'hui"
        buy_block_html = f"""          <tr>
            <td style="padding:0 24px 12px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:{box_bg};border:1px solid {box_bd};border-left:4px solid {accent_fg};border-radius:6px;">
                <tr>
                  <td style="padding:12px 14px;">
                    <div style="font-size:11px;font-weight:700;color:{hd_fg};text-transform:uppercase;letter-spacing:0.5px;margin-bottom:3px;">{heading}</div>
                    {"".join(p_rows)}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""
    elif morning_missing_fallback:
        buy_block_html = """          <tr>
            <td style="padding:0 24px 12px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#eff6ff;border:1px solid #bfdbfe;border-left:4px solid #3b82f6;border-radius:6px;">
                <tr>
                  <td style="padding:10px 14px;font-size:12px;color:#1e3a8a;line-height:1.45;">
                    <strong>Rattrapage du jour :</strong> aucun relevé du matin n'était présent pour cette date — ce flash constitue la photographie de référence du jour (aucun seuil <code>ACHETER</code> franchi).
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    bundle_html = ""
    bundle = meta.get("bundle_offer")
    if bundle:
        b_link = (
            f' · <a href="{esc(bundle["url"])}" target="_blank" rel="noopener noreferrer" style="color:#92400e;font-weight:700;">Voir l\'offre →</a>'
            if bundle.get("url")
            else ""
        )
        bundle_html = f"""          <tr>
            <td style="padding:0 24px 12px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fffbeb;border:1px solid #fde68a;border-left:4px solid #d97706;border-radius:6px;">
                <tr>
                  <td style="padding:11px 14px;font-size:12px;color:#78350f;line-height:1.45;">
                    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:3px;">Offre groupée / Code promo exceptionnel</div>
                    {esc(bundle.get("description", ""))}{b_link}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    dealabs_hot_html = ""
    hot_deals = [m for m in ((meta.get("dealabs") or {}).get("matches") or []) if m.get("under_target")][:4]
    if hot_deals:
        hd_rows: list[str] = []
        for m in hot_deals:
            reg = m.get("feed_region", "FR")
            reg_bg, reg_fg = ("#fef3c7", "#92400e") if reg == "DE" else ("#e0e7ff", "#3730a3")
            comps_txt = ", ".join(m.get("under_target_components") or m.get("components") or [])
            est_val = m.get("estimated_total_eur")
            price_txt = f"~{fmt_eur(float(est_val))}" if est_val is not None else str(m.get("price_raw") or "")
            d_url = m.get("url") or "#"
            hd_rows.append(
                f'<div style="margin-top:4px;">'
                f'<span style="display:inline-block;padding:1px 4px;border-radius:4px;background-color:{reg_bg};color:{reg_fg};font-size:9px;font-weight:700;">{esc(reg)}</span> '
                f'<strong>{esc(comps_txt)}</strong> : <strong>{esc(price_txt)}</strong> TTC est. chez {esc(m.get("merchant", ""))} · '
                f'<a href="{esc(d_url)}" target="_blank" rel="noopener noreferrer" style="color:#0369a1;font-weight:700;">Vérifier →</a>'
                f'</div>'
            )
        dealabs_hot_html = f"""          <tr>
            <td style="padding:0 24px 12px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f0f9ff;border:1px solid #bae6fd;border-left:4px solid #0284c7;border-radius:6px;">
                <tr>
                  <td style="padding:11px 14px;font-size:12px;color:#0c4a6e;line-height:1.45;">
                    <div style="font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:2px;">Deal communauté sous cible — à vérifier</div>
                    {"".join(hd_rows)}
                    <div style="font-size:10px;color:#475569;margin-top:4px;"><em>Non intégré à l'historique CSV tant que non corroboré en direct.</em></div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    crit_html = ""
    if crit_mandatory:
        c_lines = []
        for it in crit_mandatory:
            row = it["row"]
            reason = it.get("critical_reason") or "disponibilité tendue"
            c_lines.append(
                f'• <strong>{esc(it["comp"]["name"])}</strong> '
                f'<span style="color:#7f1d1d;">({esc(row["merchant"])}, {esc(fmt_eur(float(row["total_eur"])))})</span> — {esc(reason)}'
            )
        crit_html = f"""          <tr>
            <td style="padding:0 24px 12px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fef2f2;border:1px solid #fecaca;border-left:4px solid #dc2626;border-radius:6px;">
                <tr>
                  <td style="padding:10px 14px;font-size:12px;color:#991b1b;line-height:1.5;">
                    <div style="font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:3px;">Stock critique ({len(crit_mandatory)})</div>
                    {"<br>".join(c_lines)}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    bullets = (meta.get("summary_bullets") or [])[:4]
    summary_html = ""
    if bullets:
        b_html = "<br>".join(f"• {esc(b)}" for b in bullets)
        summary_html = f"""          <tr>
            <td style="padding:0 24px 14px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #3b82f6;border-radius:6px;">
                <tr>
                  <td style="padding:10px 14px;">
                    <div style="font-size:10.5px;font-weight:700;color:#1e40af;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:4px;">Points clés</div>
                    <div style="font-size:12px;color:#334155;line-height:1.55;">{b_html}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    mandatory_rows_html = "\n".join(
        build_row_html(it, i % 2 == 1, watch_margin_pct=watch_margin_pct, show_equal_min=show_equal_min, run_date=run_date)
        for i, it in enumerate(mandatory_items)
    )
    total_row_html = _render_total_row_html(
        len(mandatory_items),
        total_remaining,
        total_target_watching,
        prev_total_remaining,
        watch_margin_pct,
    )
    optional_rows_html = "\n".join(
        build_row_html(it, i % 2 == 1, watch_margin_pct=watch_margin_pct, show_equal_min=show_equal_min, run_date=run_date)
        for i, it in enumerate(optional_items)
    )

    optional_block_html = ""
    if optional_items:
        optional_block_html = f"""          <tr>
            <td style="padding:16px 24px 14px 24px;">
              <div style="font-size:13px;font-weight:700;color:#475569;margin-bottom:7px;">Composants optionnels <span style="font-weight:400;color:#94a3b8;font-size:11px;">(hors total « Reste à acheter »)</span></div>
              <div style="overflow-x:auto;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;">
                <thead>
                  <tr style="background-color:#f8fafc;">
                    <th style="padding:7px 10px;text-align:left;font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Composant</th>
                    <th style="padding:7px 8px;text-align:right;font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Prix livré</th>
                    <th style="padding:7px 8px;text-align:right;font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Cible / Réf.</th>
                    <th style="padding:7px 8px;text-align:left;font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Statut</th>
                    <th style="padding:7px 8px;text-align:center;font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Lien</th>
                  </tr>
                </thead>
                <tbody>
{optional_rows_html}
                </tbody>
              </table>
              </div>
            </td>
          </tr>"""

    # Unified "Optimisations & bons plans" block (BELOW tables to prevent top-of-email saturation)
    opt_sections: list[str] = []
    cheaper_carts = [sc for sc in (meta.get("cart_scenarios") or []) if sc.get("is_cheaper")][:2]
    if cheaper_carts:
        c_rows: list[str] = []
        for sc in cheaper_carts:
            net_tot = sc.get("net_cart_total_eur", sc["cart_total_eur"])
            net_del = sc.get("net_delta_eur", sc["delta_eur"])
            if sc.get("promo_label"):
                promo_note = f"code {sc['promo_label']}"
            elif sc.get("promo_pct", 0) > 0:
                promo_note = f"code -{sc['promo_pct']:.0f} %"
            else:
                promo_note = "port unique"
            comps_joined = " · ".join(sc["components"])
            c_rows.append(
                f'<div style="margin-top:3px;">'
                f'• <strong style="color:#0f172a;">{esc(sc["merchant"])}</strong> '
                f'({sc["item_count"]} pièces, {esc(promo_note)}) : '
                f'<strong style="color:#0f172a;">{esc(fmt_eur(net_tot))}</strong> '
                f'vs {esc(fmt_eur(sc["best_individual_total_eur"]))} '
                f'(<span style="color:#15803d;font-weight:700;">{esc(fmt_signed_eur(net_del))}</span>)'
                f'<div style="font-size:10.5px;color:#64748b;margin-left:10px;margin-top:1px;">{esc(comps_joined)}</div>'
                f'</div>'
            )
        opt_sections.append(
            '<div style="font-size:10px;font-weight:700;color:#0f766e;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:2px;">Paniers groupés avantageux</div>'
            + "".join(c_rows)
        )

    promos_obj = meta.get("promos") or {}
    promos_url = promos_obj.get("url") or "https://www.topachat.com/bon-plan"
    all_promos = promos_obj.get("promos") or []
    sitewide_promos = [p for p in all_promos if p.get("scope") != "selection"][:6]
    selection_promos = [p for p in all_promos if p.get("scope") == "selection"]
    if sitewide_promos or selection_promos:
        p_lines: list[str] = []
        for p in sitewide_promos:
            snip = truncate_words(str(p.get("snippet", "")), 105)
            p_merch = str(p.get("merchant") or "TopAchat")
            p_url = str(p.get("url") or promos_url)
            disc_txt = f' <span style="color:#0369a1;font-weight:700;">({esc(p["discount_label"])})</span>' if p.get("discount_label") else ""
            p_lines.append(
                f'• <span style="display:inline-block;padding:1px 5px;border-radius:4px;background-color:#e0f2fe;color:#0369a1;font-size:9.5px;font-weight:700;">CODE {esc(p.get("code", ""))}</span>'
                f'{disc_txt} {esc(snip)} · '
                f'<a href="{esc(p_url)}" target="_blank" rel="noopener noreferrer" style="color:#0369a1;text-decoration:none;font-weight:600;">{esc(p_merch)} →</a>'
            )
        if selection_promos:
            sel_groups: dict[tuple[str, str], list[str]] = {}
            for p in selection_promos:
                p_merch = str(p.get("merchant") or "TopAchat")
                p_url = str(p.get("url") or promos_url)
                dl = p.get("discount_label") or ""
                part = f"{p.get('code', '')} ({dl})" if dl else str(p.get("code", ""))
                sel_groups.setdefault((p_merch, p_url), []).append(part)
            for (p_merch, p_url), sel_parts in sel_groups.items():
                cta_lbl = "voir /bon-plan →" if (p_merch == "TopAchat" and "/bon-plan" in p_url) else f"voir {p_merch} →"
                p_lines.append(
                    f'<span style="color:#64748b;">Sélection {esc(p_merch)} : {esc(" · ".join(sel_parts))} — '
                    f'<a href="{esc(p_url)}" target="_blank" rel="noopener noreferrer" style="color:#475569;text-decoration:underline;">{esc(cta_lbl)}</a></span>'
                )
        opt_sections.append(
            '<div style="font-size:10px;font-weight:700;color:#0369a1;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:3px;">Codes promo détectés</div>'
            + "<br>".join(p_lines)
        )

    dealabs_list = ((meta.get("dealabs") or {}).get("matches") or [])[:6]
    if dealabs_list:
        d_lines: list[str] = []
        for m in dealabs_list:
            reg = m.get("feed_region", "FR")
            reg_bg, reg_fg = ("#fef3c7", "#92400e") if reg == "DE" else ("#eef2ff", "#3730a3")
            odr_tag = (
                ' <span style="display:inline-block;padding:1px 4px;border-radius:4px;background-color:#dcfce7;color:#166534;font-size:9px;font-weight:700;">ODR/BUNDLE</span>'
                if m.get("is_odr_or_bundle")
                else ""
            )
            price_txt = f" — {esc(m['price_raw'])}" if m.get("price_raw") else ""
            title_clean = truncate_words(str(m.get("title", "")), 90)
            d_lines.append(
                f'• <span style="display:inline-block;padding:1px 4px;border-radius:4px;background-color:{reg_bg};color:{reg_fg};font-size:9px;font-weight:700;">{esc(reg)}</span>{odr_tag} '
                f'<a href="{esc(m.get("url", "#"))}" target="_blank" rel="noopener noreferrer" style="color:#334155;text-decoration:none;font-weight:600;">{esc(title_clean)}</a> '
                f'<span style="color:#64748b;">({esc(m.get("merchant", ""))}{price_txt})</span>'
            )
        opt_sections.append(
            '<div style="font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:3px;">Deals communauté (Dealabs FR / MyDealz DE)</div>'
            + "<br>".join(d_lines)
        )

    optimizations_html = ""
    if opt_sections:
        inner_opt = ""
        for idx_s, sec in enumerate(opt_sections):
            sep = "border-top:1px solid #e2e8f0;padding-top:9px;margin-top:9px;" if idx_s > 0 else ""
            inner_opt += f'<div style="{sep}">{sec}</div>'
        optimizations_html = f"""          <tr>
            <td style="padding:4px 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;">
                <tr>
                  <td style="padding:12px 15px;font-size:11.5px;color:#334155;line-height:1.5;">
                    <div style="font-size:11px;font-weight:700;color:#0f172a;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:7px;">Optimisations &amp; bons plans</div>
                    {inner_opt}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    purchased_block_html = ""
    if purchased_comps:
        run_dt = datetime.strptime(run_date, "%Y-%m-%d")
        watching_noyau = [
            it["comp"]["name"]
            for it in mandatory_items
            if it["comp"].get("buy_group") == "noyau_14j"
        ]
        noyau_alert_needed = False
        p_items_html = []
        for c in purchased_comps:
            pur = c.get("purchased") or {}
            badge = "REÇU" if c.get("status") == "received" else "COMMANDÉ"
            ret_pill = ""
            dl = pur.get("return_deadline")
            if dl:
                try:
                    dl_dt = datetime.strptime(dl, "%Y-%m-%d")
                    rem_days = (dl_dt - run_dt).days
                    est_txt = " estim." if pur.get("return_deadline_estimated") else ""
                    if rem_days >= 0:
                        if c.get("buy_group") == "noyau_14j" and watching_noyau:
                            noyau_alert_needed = True
                        r_bg, r_fg = ("#fef3c7", "#92400e") if rem_days <= 5 else ("#dcfce7", "#166534")
                        ret_pill = (
                            f' <span style="display:inline-block;padding:1px 6px;border-radius:8px;'
                            f'background-color:{r_bg};color:{r_fg};font-size:10px;font-weight:700;">'
                            f'Rétractation{est_txt} : J-{rem_days} ({esc(fmt_date_short(dl))})</span>'
                        )
                    else:
                        ret_pill = (
                            ' <span style="display:inline-block;padding:1px 6px;border-radius:8px;'
                            'background-color:#f1f5f9;color:#64748b;font-size:10px;font-weight:600;">'
                            'Rétractation expirée</span>'
                        )
                except ValueError:
                    pass
            p_date = pur.get("received_date") or pur.get("order_date") or pur.get("date", "")
            extras = []
            if pur.get("warranty_months"):
                extras.append(f"gar. {pur['warranty_months']} mois")
            if pur.get("odr_claimed"):
                extras.append("ODR déposée")
            extra_txt = f" ({', '.join(extras)})" if extras else ""
            p_items_html.append(
                f"• <strong>{esc(c['name'])}</strong> ({esc(badge)}) — "
                f"{esc(fmt_eur(float(pur.get('price_eur', 0))))} chez {esc(pur.get('merchant', ''))} "
                f"le {esc(p_date)}{esc(extra_txt)}{ret_pill}"
            )
        noyau_note = ""
        if noyau_alert_needed:
            noyau_note = (
                f'<div style="margin-top:8px;padding:7px 10px;background-color:#fffbeb;border:1px solid #fde68a;'
                f'border-radius:6px;font-size:11px;color:#92400e;"><strong>Rappel fenêtre POST (Noyau 14j) :</strong> '
                f'il reste à commander {esc(", ".join(watching_noyau))} avant la fin du délai de rétractation pour tester le démarrage.</div>'
            )
        purchased_block_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <div style="font-size:12px;font-weight:700;color:#166534;text-transform:uppercase;letter-spacing:0.4px;margin-bottom:6px;">Pièces déjà achetées ({len(purchased_comps)})</div>
              <div style="padding:10px 14px;background-color:#f0fdf4;border:1px solid #bbf7d0;border-left:4px solid #16a34a;border-radius:6px;font-size:12px;color:#14532d;line-height:1.65;">
                {"<br>".join(p_items_html)}
                {noyau_note}
              </div>
            </td>
          </tr>"""

    auto_flag = "true" if rules.get("auto_update_targets") else "false"
    phase_txt = (
        f"moyenne glissante {rules.get('window_days', 30)}j active ({days_count}j)"
        if days_count >= min_days
        else f"init {days_count}/{min_days} jours"
    )

    sources_footer = meta.get("sources_footer") or _build_sources_footer_from_snapshot(meta.get("_snapshot_ref"), run_date)
    _promo_label_map = {
        "topachat": "TopAchat",
        "ldlc": "LDLC",
        "materiel_net": "Materiel.net",
        "materiel": "Materiel.net",
    }
    _promo_keys = [k for k, u in (cfg.get("promo_pages") or {}).items() if u]
    if len(_promo_keys) > 1:
        _promo_names = " / ".join(_promo_label_map.get(k.lower(), k) for k in _promo_keys)
        _default_promo_footer = f"Codes promo {_promo_names} & flux RSS Dealabs FR / MyDealz DE."
    else:
        _default_promo_footer = "Codes promo TopAchat /bon-plan & flux RSS Dealabs FR / MyDealz DE."
    promo_footer = meta.get("promo_footer") or _default_promo_footer
    excluded_footer = meta.get("excluded_footer") or "Occasions, reconditionnés, hors stock, marketplaces et vendeurs < 3,5/5 (getgoods.com, Pearl.fr, AliExpress, Kaufland, JoyBuy) exclus."
    already_owned = ", ".join(cfg.get("already_owned", [])) or "aucun"

    parser_health_html = ""
    ph = meta.get("parser_health")
    if isinstance(ph, dict):
        has_structured = "selector_error_count" in ph or "network_domains" in ph
        net_domains = list(ph.get("network_domains") or []) if has_structured else []
        sel_errs = list(ph.get("selector_errors") or []) if has_structured else []
        http_errs = [
            e for e in (ph.get("errors") or []) if e.get("error_kind") == "http"
        ] if has_structured else []
        check_errs = sel_errs + http_errs

        show_banner = False
        if has_structured:
            show_banner = bool(net_domains) or bool(check_errs)
        else:
            show_banner = int(ph.get("error_count", 0)) >= 2

        if show_banner:
            ph_parts: list[str] = []
            if has_structured:
                for dom in net_domains[:5]:
                    cnt = int(dom.get("count", 0))
                    cb_cnt = int(dom.get("circuit_broken_count", 0))
                    cb_txt = " — court-circuité" if cb_cnt > 0 else ""
                    ph_parts.append(
                        f"• Domaine temporairement injoignable : <strong>{esc(dom.get('domain', ''))}</strong> "
                        f"({cnt} fiche{'s' if cnt > 1 else ''}, timeout réseau{cb_txt})"
                    )
                for e in check_errs[:5]:
                    ph_parts.append(
                        f"• Sélecteur / HTTP à vérifier : {esc(e.get('source', ''))} — {esc(e.get('component', ''))} "
                        f"({esc(e.get('sku_label', ''))}) : HTTP {esc(e.get('http_status', '?'))} {esc(e.get('error', ''))}"
                    )
                heading_txt = "Incident réseau / collecte" if (net_domains and not check_errs) else "Santé parsers"
                sub_txt = (
                    f"{len(net_domains)} domaine(s) en timeout réseau"
                    if (net_domains and not check_errs)
                    else f"{len(check_errs)} fiche(s) à vérifier"
                    + (f" · {len(net_domains)} domaine(s) injoignable(s)" if net_domains else "")
                )
            else:
                ph_errs = ph.get("errors") or []
                for e in ph_errs[:5]:
                    ph_parts.append(
                        f"• {esc(e.get('source', ''))} — {esc(e.get('component', ''))} "
                        f"({esc(e.get('sku_label', ''))}) : HTTP {esc(e.get('http_status', '?'))} {esc(e.get('error', ''))}"
                    )
                heading_txt = "Santé parsers"
                sub_txt = f"{int(ph.get('error_count', 0))} fiche(s) en erreur (hors anti-bot 403) — vérifier les sélecteurs HTML."

            parser_health_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fffbeb;border:1px solid #fcd34d;border-left:4px solid #d97706;border-radius:6px;">
                <tr>
                  <td style="padding:10px 14px;font-size:11px;color:#92400e;line-height:1.5;">
                    <strong>⚠ {esc(heading_txt)} :</strong> {esc(sub_txt)}<br>{"<br>".join(ph_parts)}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    main_table_html = f"""          <!-- TABLEAU PRINCIPAL -->
          <tr>
            <td style="padding:0 24px 10px 24px;">
              <div style="font-size:13.5px;font-weight:700;color:#0f172a;margin-bottom:8px;">Composants obligatoires restants ({len(mandatory_items)})</div>
              <div style="overflow-x:auto;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;">
                <thead>
                  <tr style="background-color:#f1f5f9;">
                    <th style="padding:8px 10px 8px 12px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Composant</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Prix livré</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Cible / Réf.</th>
                    <th style="padding:8px 8px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Statut</th>
                    <th style="padding:8px 8px;text-align:center;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Lien</th>
                  </tr>
                </thead>
                <tbody>
{mandatory_rows_html}
                </tbody>
{total_row_html}
              </table>
              </div>
              <div style="font-size:10px;color:#64748b;margin-top:6px;">Repère lots : <strong>Passif</strong> = sans risque de délai · <strong>Noyau 14j</strong> (CPU + CM + RAM) = regrouper pour test POST 14j · <strong>GPU</strong> = indépendant.</div>
            </td>
          </tr>"""

    sections = [
        s
        for s in (
            progress_html,
            buy_block_html,
            bundle_html,
            dealabs_hot_html,
            crit_html,
            summary_html,
            main_table_html,
            optional_block_html,
            optimizations_html,
            purchased_block_html,
            parser_health_html,
        )
        if s
    ]
    body_sections_html = "\n\n".join(sections)

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(title_str)} — {esc(run_date)}</title>
</head>
<body style="margin:0;padding:0;background-color:#f4f6f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;-webkit-text-size-adjust:100%;">
  <div style="display:none;max-height:0;overflow:hidden;opacity:0;color:transparent;mso-hide:all;">{esc(preheader)}{preheader_pad}</div>
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f4f6f8;">
    <tr>
      <td align="center" style="padding:18px 10px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:740px;border-collapse:separate;border-spacing:0;background-color:#ffffff;border-radius:12px;border:1px solid #e2e8f0;overflow:hidden;">

          <!-- EN-TÊTE -->
          <tr>
            <td style="padding:18px 24px 16px 24px;background-color:#0f172a;border-radius:11px 11px 0 0;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;">
                <tr>
                  <td style="vertical-align:top;">
                    <div style="font-size:10px;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:0.8px;">Achat échelonné · France (TTC livré)</div>
                    <h1 style="margin:5px 0 3px 0;font-size:20px;line-height:1.25;font-weight:700;color:#ffffff;">{esc(title_str)}</h1>
                    <div style="font-size:12px;color:#cbd5e1;">{esc(fmt_date_fr(run_date))} ({esc(run_date)}) · Europe/Paris</div>
                  </td>
                  <td style="vertical-align:top;text-align:right;white-space:nowrap;">
                    <span style="display:inline-block;padding:4px 9px;border-radius:999px;background-color:#1e293b;border:1px solid #334155;color:#e2e8f0;font-size:9.5px;font-weight:700;letter-spacing:0.5px;">{esc(mode_pill)}</span>
                    {dash_link_html}
                  </td>
                </tr>
              </table>
            </td>
          </tr>

          <!-- BANDEAU KPI (3 BLOCS) -->
          <tr>
            <td style="padding:16px 24px 14px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:8px 0;">
                <tr>
                  <td width="33%" style="width:33%;padding:11px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;font-variant-numeric:tabular-nums;">
                    <div style="font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:0.4px;">Reste à acheter</div>
                    <div style="font-size:21px;font-weight:800;color:#0f172a;margin-top:4px;">{esc(fmt_eur(total_remaining, 0))}</div>
                    <div style="font-size:10px;color:#64748b;margin-top:3px;">{kpi1_sub_html}</div>
                  </td>
                  <td width="33%" style="width:33%;padding:11px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;font-variant-numeric:tabular-nums;">
                    <div style="font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:0.4px;">{esc(kpi2_label)}</div>
                    <div style="font-size:21px;font-weight:800;color:{kpi2_color};margin-top:4px;">{esc(kpi2_val)}</div>
                    <div style="font-size:10px;color:#64748b;margin-top:3px;">{kpi2_sub_html}</div>
                  </td>
                  <td width="33%" style="width:33%;padding:11px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;font-variant-numeric:tabular-nums;">
                    <div style="font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:0.4px;">{esc(kpi3_label)}</div>
                    <div style="font-size:21px;font-weight:800;color:{kpi3_color};margin-top:4px;">{esc(kpi3_val)}</div>
                    <div style="font-size:10px;color:#64748b;margin-top:3px;">{esc(kpi3_sub)}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

{body_sections_html}

          <!-- PIED DE PAGE -->
          <tr>
            <td style="padding:12px 24px 16px 24px;background-color:#f8fafc;border-top:1px solid #e2e8f0;border-radius:0 0 11px 11px;">
              <div style="font-size:10.5px;color:#64748b;line-height:1.55;">
                <strong>Sources :</strong> {esc(sources_footer)} {esc(promo_footer)}<br>
                <strong>Suivi :</strong> {esc(phase_txt)} · <code>auto_update_targets: {auto_flag}</code> · cibles obl. {esc(fmt_eur(total_target_watching, 0))} · déjà possédé : {esc(already_owned)}.<br>
                <strong>Filtres :</strong> {esc(excluded_footer)}
              </div>
            </td>
          </tr>

        </table>
      </td>
    </tr>
  </table>
</body>
</html>
"""


def build_push_message(
    mode: str,
    buy_items: list[dict[str, Any]],
    bundle: dict[str, Any] | None,
    total_remaining: float,
    extra_items: list[dict[str, Any]] | None = None,
    hot_deals: list[dict[str, Any]] | None = None,
) -> str:
    prefix = "Veille PC Matin" if mode == "morning" else ("Veille PC Flash Midi" if mode == "midday" else "Veille PC Flash Soir")
    parts: list[str] = []
    if bundle:
        parts.append(f"BUNDLE : {bundle.get('description', 'Offre groupée exceptionnelle')}")
    for it in buy_items:
        row = it["row"]
        comp = it["comp"]
        parts.append(
            f"ACHETER {comp['name']} : {fmt_eur(float(row['total_eur']))} chez {row['merchant']} (cible {fmt_eur(float(comp['target_price_eur']), 0)})"
        )
    for m in hot_deals or []:
        comps_txt = ", ".join(m.get("under_target_components") or m.get("components") or [])
        est_val = m.get("estimated_total_eur")
        p_txt = f"~{fmt_eur(float(est_val))}" if est_val is not None else str(m.get("price_raw") or "")
        parts.append(f"DEAL {comps_txt} : {p_txt} chez {m.get('merchant', '')}")
    for it in extra_items or []:
        row = it["row"]
        comp = it["comp"]
        if it.get("is_new_odr_target"):
            odr = it.get("active_odr") or {}
            net_odr = round(float(row["total_eur"]) - float(odr.get("amount_eur", 0)), 2)
            parts.append(
                f"NET ODR <= CIBLE {comp['name']} : {fmt_eur(net_odr)} net chez {row['merchant']}"
            )
        elif it.get("drop_vs_morning_pct") is not None:
            parts.append(
                f"BAISSE {fmt_pct(it['drop_vs_morning_pct'])} {comp['name']} : {fmt_eur(float(row['total_eur']))} chez {row['merchant']}"
            )
        elif it.get("critical_stock"):
            parts.append(f"STOCK CRITIQUE {comp['name']} : {it.get('critical_reason') or 'tendu'}")
    parts.append(f"Reste obligatoire : {fmt_eur(total_remaining, 0)}")
    return f"[{prefix}] " + " | ".join(parts)


def send_push_notification(message: str) -> tuple[bool, str]:
    """Opt-in push delivery via VEILLE_NTFY_URL and/or VEILLE_WEBHOOK_URL (Discord & Slack compatible)."""
    ntfy_url = os.environ.get("VEILLE_NTFY_URL", "").strip()
    webhook_url = os.environ.get("VEILLE_WEBHOOK_URL", "").strip()
    if not ntfy_url and not webhook_url:
        return False, "no_channel_configured"

    results: list[str] = []
    any_ok = False
    if ntfy_url:
        try:
            req = urllib.request.Request(
                ntfy_url,
                data=message.encode("utf-8"),
                headers={"Title": "Veille Prix PC", "Priority": "high"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                ok = 200 <= resp.status < 300
                any_ok = any_ok or ok
                results.append(f"ntfy HTTP {resp.status}")
        except Exception as exc:
            print(f"WARNING: ntfy push failed: {exc}", file=sys.stderr)
            results.append(f"ntfy ERR {exc}")

    if webhook_url:
        try:
            body = json.dumps({"content": message, "text": message}).encode("utf-8")
            req = urllib.request.Request(
                webhook_url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "veille-prix-config"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                ok = 200 <= resp.status < 300
                any_ok = any_ok or ok
                results.append(f"webhook HTTP {resp.status}")
        except Exception as exc:
            print(f"WARNING: webhook push failed: {exc}", file=sys.stderr)
            results.append(f"webhook ERR {exc}")

    return any_ok, "; ".join(results)


def _state_business_view(state_obj: dict[str, Any]) -> dict[str, Any]:
    return {
        "date": state_obj.get("date"),
        "critical_stock_components": sorted(state_obj.get("critical_stock_components") or []),
        "reliable_in_stock_counts": dict(sorted((state_obj.get("reliable_in_stock_counts") or {}).items())),
        "stock_units": dict(sorted((state_obj.get("stock_units") or {}).items())),
        "best_prices_eur": dict(sorted((state_obj.get("best_prices_eur") or {}).items())),
        "seen_deal_urls": list(state_obj.get("seen_deal_urls") or []),
    }


def _append_runs_log(log_path: Path, entry: dict[str, Any]) -> None:
    lines: list[dict[str, Any]] = []
    if log_path.exists():
        for raw in log_path.read_text(encoding="utf-8").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                lines.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    if lines and lines[-1].get("date") == entry["date"] and lines[-1].get("mode") == entry["mode"]:
        lines[-1] = entry
    else:
        lines.append(entry)
    log_path.write_text(
        "\n".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) for x in lines) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _variants_content_changed(variants_path: Path, new_variants: dict[str, Any]) -> bool:
    if not variants_path.exists():
        return True
    try:
        old = json.loads(variants_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return True
    return (
        (old.get("date") != new_variants.get("date"))
        or (old.get("components") != new_variants.get("components"))
        or (old.get("merchant_offers") != new_variants.get("merchant_offers"))
    )


def _apply_overrides_to_variants_snapshot(
    variants_snap: dict[str, Any], meta_overrides: dict[str, Any]
) -> dict[str, Any]:
    """Return a deep copy of variants_snap synchronized with meta['override_best']."""
    if not meta_overrides:
        return variants_snap
    out = copy.deepcopy(variants_snap)
    comps_d = out.get("components")
    if not isinstance(comps_d, dict):
        return out
    merchant_offers = out.setdefault("merchant_offers", {})

    for comp_name, ov in meta_overrides.items():
        if not isinstance(ov, dict):
            continue
        comp_entry = comps_d.get(comp_name)
        if not isinstance(comp_entry, dict):
            continue
        try:
            ov_price = round(float(ov["price_eur"]), 2)
            ov_ship = round(float(ov["shipping_eur"]), 2)
            ov_total = round(float(ov["total_eur"]), 2)
        except (KeyError, TypeError, ValueError):
            continue
        ov_merch = str(ov.get("merchant") or "")
        ov_label = str(ov.get("variant") or ov.get("sku_label") or "")
        ov_url = str(ov.get("url") or "")
        ov_source = str(ov.get("source") or "override")
        ov_tier = str(ov.get("stock_tier") or "immediate")
        ov_stock_text = str(ov.get("stock_text") or "En stock")

        variants = comp_entry.get("variants")
        matched_label = ov_label
        if isinstance(variants, list) and variants:
            target_v = None
            if ov_label:
                for v in variants:
                    if str(v.get("sku_label") or "") == ov_label:
                        target_v = v
                        break
            if target_v is None and len(variants) == 1:
                target_v = variants[0]
            if target_v is not None:
                matched_label = str(target_v.get("sku_label") or ov_label)
                target_v["in_stock"] = True
                target_v["best_total_eur"] = ov_total
                target_v["price_eur"] = ov_price
                target_v["shipping_eur"] = ov_ship
                if ov_merch:
                    target_v["merchant"] = ov_merch
                target_v["source"] = ov_source
                if ov_url:
                    target_v["url"] = ov_url
                target_v["stock_tier"] = ov_tier
                target_v["stock_text"] = ov_stock_text
                in_stock_vs = sorted(
                    [v for v in variants if v.get("in_stock", True) and v.get("best_total_eur") is not None],
                    key=lambda v: float(v["best_total_eur"]),
                )
                oos_vs = [v for v in variants if not (v.get("in_stock", True) and v.get("best_total_eur") is not None)]
                if in_stock_vs:
                    cheapest = float(in_stock_vs[0]["best_total_eur"])
                    for v in in_stock_vs:
                        v["delta_vs_cheapest_eur"] = round(float(v["best_total_eur"]) - cheapest, 2)
                comp_entry["variants"] = in_stock_vs + oos_vs

        if ov_merch and isinstance(merchant_offers, dict):
            m_bucket = merchant_offers.get(ov_merch)
            if isinstance(m_bucket, dict):
                prev_m_off = m_bucket.get(comp_name) if isinstance(m_bucket.get(comp_name), dict) else {}
                m_bucket[comp_name] = {
                    "sku_label": matched_label or str(prev_m_off.get("sku_label") or ""),
                    "price_eur": ov_price,
                    "shipping_eur": ov_ship,
                    "total_eur": ov_total,
                    "stock_tier": ov_tier,
                    "optional": bool(prev_m_off.get("optional", comp_entry.get("optional", False))),
                    "url": ov_url or str(prev_m_off.get("url") or ""),
                }

    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="Update CSV/JSON/state/variants with target lock and render rapport.html.")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--out", default="rapport.html")
    parser.add_argument("--state", default=None, help="State file path (default: <config_dir>/last_run_state.json)")
    parser.add_argument("--variants", default=None, help="Variants file path (default: <config_dir>/variants_latest.json)")
    parser.add_argument("--dashboard", default=None, help="Dashboard HTML path (default: <config_dir>/index.html)")
    parser.add_argument("--log-file", default=None, help="Run log JSONL path (default: <config_dir>/runs_log.jsonl)")
    parser.add_argument("--mode", choices=["morning", "midday", "evening"], default="morning")
    parser.add_argument("--date", default=None)
    parser.add_argument("--snapshot", default=None)
    parser.add_argument("--meta", default=None)
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--force-replace-today", action="store_true", help="Replace existing CSV rows for run_date even if new price is higher")
    parser.add_argument("--init-state", action="store_true", help="Write last_run_state.json even in --render-only mode")
    parser.add_argument("--notify-push", action="store_true", help="Send push alert if ACHETER/bundle and push env var is set")
    parser.add_argument("--no-push", action="store_true", help="Force-disable push notifications even if env vars are set")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    base_dir = cfg_path.resolve().parent
    csv_path = Path(args.csv)
    out_path = Path(args.out)
    state_path = Path(args.state) if args.state else (base_dir / "last_run_state.json")
    variants_path = Path(args.variants) if args.variants else (base_dir / "variants_latest.json")
    dashboard_path = Path(args.dashboard) if args.dashboard else (base_dir / "index.html")
    log_path = Path(args.log_file) if args.log_file else (base_dir / "runs_log.jsonl")

    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    rules = cfg.get("pricing_rules", {})
    rows = load_csv_rows(csv_path)

    run_date = args.date or datetime.now(PARIS_TZ).strftime("%Y-%m-%d")
    if args.render_only and not args.date and rows:
        run_date = max(r["date"] for r in rows)

    snapshot = json.loads(Path(args.snapshot).read_text(encoding="utf-8")) if args.snapshot else {}
    meta = json.loads(Path(args.meta).read_text(encoding="utf-8")) if args.meta else {}
    prev_state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else {}

    if snapshot:
        for k in (
            "summary_bullets",
            "sources_footer",
            "promo_footer",
            "excluded_footer",
            "bundle_offer",
            "cart_scenarios",
            "parser_health",
            "promos",
            "dealabs",
        ):
            if k not in meta and k in snapshot:
                meta[k] = snapshot[k]
        if not meta.get("bundle_offer") and snapshot.get("auto_bundle_offer"):
            meta["bundle_offer"] = snapshot["auto_bundle_offer"]
        meta["_snapshot_ref"] = snapshot

    by_date_comp: dict[tuple[str, str], dict[str, str]] = {
        (r["date"], r["component"]): r for r in rows
    }
    comp_order = [c["name"] for c in cfg["components"]]
    watching = [c for c in cfg["components"] if c.get("status", "watching") == "watching"]
    purchased = [c for c in cfg["components"] if c.get("status", "watching") != "watching"]
    is_flash = args.mode in ("evening", "midday")

    morning_exists_any = any(r["date"] == run_date for r in rows)
    morning_missing_fallback = is_flash and not morning_exists_any
    morning_total: dict[str, float] = {}
    morning_was_buy: dict[str, bool] = {}
    for c in watching:
        name = c["name"]
        mr = by_date_comp.get((run_date, name))
        if mr:
            mt = float(mr["total_eur"])
            morning_total[name] = mt
            morning_was_buy[name] = mt <= float(c["target_price_eur"])

    prev_hist_low_map = {c["name"]: c.get("historical_low_eur") for c in watching}
    csv_modified = False
    json_modified = False
    auto_targets = bool(rules.get("auto_update_targets", False))
    allow_supplier_for_buy = bool(rules.get("allow_supplier_for_buy", False))
    min_days = int(rules.get("min_days_for_rolling_avg", 7))
    window_days = int(rules.get("window_days", 30))
    crit_max_m = int(rules.get("critical_stock_max_merchants", 1))
    crit_max_u = int(rules.get("critical_stock_max_units", 5))

    meta_overrides = meta.get("override_best") or {}
    snap_comps = snapshot.get("components", {}) if snapshot else {}
    best_used_by_comp: dict[str, dict[str, Any]] = {}
    row_corroborated_map: dict[str, bool] = {}
    replaced_old_totals: dict[str, float] = {}

    if not args.render_only and (snapshot or meta_overrides):
        run_dt_obj = datetime.strptime(run_date, "%Y-%m-%d")
        for comp in watching:
            name = comp["name"]
            sc = snap_comps.get(name) or {}
            best = meta_overrides.get(name) or sc.get("override_best") or sc.get("best_offer")
            if not best:
                continue
            best_used_by_comp[name] = best
            new_total = round(float(best["total_eur"]), 2)
            new_price = round(float(best["price_eur"]), 2)
            new_ship = round(float(best["shipping_eur"]), 2)
            corroborated = bool(best.get("corroborated", True))
            best_tier = best.get("stock_tier")

            new_row = {
                "date": run_date,
                "component": name,
                "variant": best.get("variant") or best.get("sku_label") or "",
                "price_eur": f"{new_price:.2f}",
                "shipping_eur": f"{new_ship:.2f}",
                "total_eur": f"{new_total:.2f}",
                "merchant": best.get("merchant", ""),
                "url": best.get("url", ""),
                "in_stock": "true",
            }

            existing = by_date_comp.get((run_date, name))
            row_updated = False
            if existing is None:
                rows.append(new_row)
                by_date_comp[(run_date, name)] = new_row
                csv_modified = True
                row_updated = True
                row_corroborated_map[name] = corroborated
            elif args.force_replace_today or new_total < float(existing["total_eur"]) - 0.001:
                if args.force_replace_today:
                    replaced_old_totals[name] = float(existing["total_eur"])
                idx_old = next(
                    i for i, r in enumerate(rows) if r["date"] == run_date and r["component"] == name
                )
                rows[idx_old] = new_row
                by_date_comp[(run_date, name)] = new_row
                csv_modified = True
                row_updated = True
                row_corroborated_map[name] = corroborated

            if row_updated or args.mode == "morning":
                cur_low = comp.get("historical_low_eur")
                low_allowed = corroborated and (best_tier != "supplier" or allow_supplier_for_buy)
                if args.force_replace_today and name in replaced_old_totals and cur_low is not None:
                    comp_all_totals = [float(r["total_eur"]) for r in rows if r["component"] == name]
                    if comp_all_totals:
                        min_csv_total = min(comp_all_totals)
                        if (
                            abs(float(cur_low) - replaced_old_totals[name]) < 0.01
                            and float(cur_low) < min_csv_total - 0.001
                        ):
                            comp["historical_low_eur"] = round(min_csv_total, 2)
                            cur_low = comp["historical_low_eur"]
                            json_modified = True
                if low_allowed and (cur_low is None or new_total < float(cur_low) - 0.001):
                    comp["historical_low_eur"] = new_total
                    json_modified = True

                cutoff_dt = run_dt_obj - timedelta(days=max(0, window_days - 1))
                window_rows = [
                    r
                    for r in rows
                    if r["component"] == name
                    and cutoff_dt <= datetime.strptime(r["date"], "%Y-%m-%d") <= run_dt_obj
                ]
                comp_hist = [float(r["total_eur"]) for r in window_rows]
                distinct_window_days = {r["date"] for r in window_rows}
                if len(distinct_window_days) >= min_days and comp_hist:
                    new_avg = round(statistics.mean(comp_hist))
                    if comp.get("market_avg_30d_eur") != new_avg:
                        comp["market_avg_30d_eur"] = new_avg
                        json_modified = True
                elif args.mode == "morning" and sc.get("median_top3_eur") is not None:
                    new_avg = round(float(sc["median_top3_eur"]))
                    if comp.get("market_avg_30d_eur") != new_avg:
                        comp["market_avg_30d_eur"] = new_avg
                        json_modified = True

                if auto_targets and comp.get("market_avg_30d_eur") is not None:
                    disc = float(rules.get("target_discount_pct", 8))
                    calc_target = round(float(comp["market_avg_30d_eur"]) * (1.0 - disc / 100.0))
                    if comp.get("max_price_eur") is not None:
                        calc_target = min(calc_target, int(round(float(comp["max_price_eur"]))))
                    if comp.get("target_price_eur") != calc_target:
                        comp["target_price_eur"] = calc_target
                        json_modified = True

    items: list[dict[str, Any]] = []
    prev_dates = sorted({r["date"] for r in rows if r["date"] < run_date})
    prev_date = prev_dates[-1] if prev_dates else None
    all_dates_up_to_run = sorted({r["date"] for r in rows if r["date"] <= run_date})
    days_count = len(all_dates_up_to_run)

    prev_total_remaining_acc = 0.0
    prev_remaining_complete = prev_date is not None
    evening_triggered = morning_missing_fallback

    meta_stock_units = meta.get("stock_units", {})
    meta_merch_cnt = meta.get("reliable_in_stock_counts", {})
    meta_short_notes = meta.get("short_notes", {})
    meta_crit_reasons = meta.get("critical_reasons", {})

    same_day_state = prev_state.get("date") == run_date
    prev_crit_set = set(
        meta.get("previous_critical_stock", prev_state.get("critical_stock_components", []))
    )
    prev_stock_units: dict[str, int] = dict(prev_state.get("stock_units", {}))
    prev_merch_counts: dict[str, int] = dict(prev_state.get("reliable_in_stock_counts", {}))
    prev_seen_deals: list[str] = list(prev_state.get("seen_deal_urls") or [])
    prev_seen_set = set(prev_seen_deals)

    new_state_crit: list[str] = []
    new_state_counts: dict[str, int] = {}
    new_state_units: dict[str, int] = {}
    new_state_prices: dict[str, float] = {}

    run_dt_obj = datetime.strptime(run_date, "%Y-%m-%d")
    cutoff_7d = run_dt_obj - timedelta(days=6)

    for comp in watching:
        name = comp["name"]
        row = by_date_comp.get((run_date, name))
        if not row:
            prior_rows = [r for r in rows if r["component"] == name and r["date"] <= run_date]
            if not prior_rows:
                continue
            row = sorted(prior_rows, key=lambda r: r["date"])[-1]

        prev_row = by_date_comp.get((prev_date, name)) if prev_date else None
        prev_total = float(prev_row["total_eur"]) if prev_row else None
        if not comp.get("optional", False):
            if prev_total is not None:
                prev_total_remaining_acc += prev_total
            else:
                prev_remaining_complete = False

        hist_7d = [
            float(r["total_eur"])
            for r in rows
            if r["component"] == name
            and cutoff_7d <= datetime.strptime(r["date"], "%Y-%m-%d") <= run_dt_obj
        ]
        rolling_max_7d = max(hist_7d) if hist_7d else None

        sc = snap_comps.get(name) or {}
        best_used = best_used_by_comp.get(name) or meta_overrides.get(name) or sc.get("override_best") or sc.get("best_offer") or {}
        total = float(row["total_eur"])
        new_state_prices[name] = total

        row_from_current_offer = bool(
            best_used
            and row.get("merchant") == best_used.get("merchant")
            and abs(total - float(best_used.get("total_eur", -1))) < 0.01
        )
        if name in row_corroborated_map:
            corroborated = row_corroborated_map[name]
        elif row_from_current_offer:
            corroborated = bool(best_used.get("corroborated", True))
        else:
            corroborated = True

        stock_tier = meta.get("stock_tiers", {}).get(name)
        stock_text = meta.get("stock_texts", {}).get(name)
        if stock_tier is None and row_from_current_offer:
            stock_tier = best_used.get("stock_tier")
        if stock_text is None and row_from_current_offer:
            stock_text = best_used.get("stock_text")
        shipping_unknown = bool(best_used.get("shipping_unknown", False)) if row_from_current_offer else False
        best_immediate_offer = sc.get("best_immediate_offer") if row_from_current_offer else None
        active_odr = match_active_odr(cfg, name, row.get("variant", ""), run_date)

        prev_low = prev_hist_low_map.get(name)
        low_eligible = corroborated and (stock_tier != "supplier" or allow_supplier_for_buy)
        is_new_low = low_eligible and (prev_low is None or total < float(prev_low) - 0.001)
        status, status_reason = evaluate_status(
            total,
            comp,
            rules,
            prev_total,
            rolling_max_7d,
            is_new_low,
            corroborated=corroborated,
            stock_tier=stock_tier,
            active_odr=active_odr,
        )

        merch_cnt = meta_merch_cnt.get(name, sc.get("reliable_in_stock_count"))
        if is_flash and merch_cnt is None and same_day_state and name in prev_merch_counts:
            merch_cnt = prev_merch_counts[name]

        stock_units = meta_stock_units.get(name, sc.get("stock_units"))
        if stock_units is None and same_day_state and name in prev_stock_units:
            stock_units = prev_stock_units[name]

        if merch_cnt is not None:
            new_state_counts[name] = int(merch_cnt)
        if stock_units is not None:
            new_state_units[name] = int(stock_units)

        crit_reasons: list[str] = []
        if meta_crit_reasons.get(name):
            crit_reasons.append(meta_crit_reasons[name])
        if merch_cnt is not None and int(merch_cnt) <= crit_max_m:
            if f"{merch_cnt} marchand" not in " ".join(crit_reasons).lower():
                crit_reasons.append(
                    f"{merch_cnt} seul marchand fiable en stock"
                    if int(merch_cnt) == 1
                    else "0 marchand fiable en stock"
                )
        if stock_units is not None and int(stock_units) <= crit_max_u:
            if f"{stock_units} " not in " ".join(crit_reasons):
                crit_reasons.append(f"{stock_units} pièce(s) restante(s)")
        critical_stock = bool(crit_reasons)
        if critical_stock:
            new_state_crit.append(name)

        triggered_evening = False
        is_new_buy = False
        is_new_odr_target = False
        newly_critical = False
        drop_vs_morning_pct = None
        if is_flash:
            m_total = morning_total.get(name)
            was_buy = morning_was_buy.get(name, False)
            if status == "ACHETER" and not was_buy:
                triggered_evening = True
                is_new_buy = True
            if active_odr and corroborated and status != "ACHETER":
                try:
                    odr_amt = float(active_odr.get("amount_eur", 0))
                except (TypeError, ValueError):
                    odr_amt = 0.0
                target_val = float(comp["target_price_eur"])
                if (
                    odr_amt > 0
                    and round(total - odr_amt, 2) <= target_val
                    and m_total is not None
                    and round(m_total - odr_amt, 2) > target_val
                ):
                    triggered_evening = True
                    is_new_odr_target = True
            if m_total is not None and total <= m_total * 0.95:
                triggered_evening = True
                drop_vs_morning_pct = round((total / m_total - 1.0) * 100.0, 1)
            if not comp.get("optional", False) and critical_stock:
                newly_critical = name not in prev_crit_set
                prev_u = prev_stock_units.get(name)
                units_dropped = (
                    stock_units is not None
                    and prev_u is not None
                    and int(stock_units) < int(prev_u)
                    and int(stock_units) <= crit_max_u
                )
                if newly_critical or units_dropped:
                    triggered_evening = True
            if triggered_evening:
                evening_triggered = True

        short_note = meta_short_notes.get(name) or sc.get("short_note")
        if not short_note:
            parts = [status_reason]
            if row_from_current_offer and stock_tier == "supplier" and sc.get("best_immediate_offer"):
                imm = sc["best_immediate_offer"]
                parts.append(f"stock imm. : {imm['merchant']} {fmt_eur(imm['total_eur'])}")
            elif row_from_current_offer and sc.get("second_offer"):
                second = sc["second_offer"]
                parts.append(f"2e : {second['merchant']} {fmt_eur(second['total_eur'])}")
            short_note = ". ".join(parts)

        prev_var = (prev_row.get("variant") or "").strip().lower() if prev_row else ""
        curr_var = (row.get("variant") or "").strip().lower()
        variant_changed = bool(prev_row and prev_var and curr_var and prev_var != curr_var)

        items.append(
            {
                "comp": comp,
                "row": row,
                "prev_total": prev_total,
                "rolling_max_7d": rolling_max_7d,
                "status": status,
                "status_reason": status_reason,
                "critical_stock": critical_stock,
                "critical_reason": " · ".join(crit_reasons),
                "reliable_in_stock_count": merch_cnt,
                "stock_units": stock_units,
                "stock_tier": stock_tier,
                "stock_text": stock_text,
                "shipping_unknown": shipping_unknown,
                "best_immediate_offer": best_immediate_offer,
                "unverified_outlier_offers": sc.get("unverified_outlier_offers") or [],
                "variant_changed": variant_changed,
                "short_note": short_note,
                "active_odr": active_odr,
                "triggered_evening": triggered_evening,
                "is_new_buy": is_new_buy,
                "is_new_odr_target": is_new_odr_target,
                "is_new_low": is_new_low,
                "newly_critical": newly_critical,
                "drop_vs_morning_pct": drop_vs_morning_pct,
            }
        )

    bundle = meta.get("bundle_offer")
    if is_flash and bundle:
        evening_triggered = True

    under_target_deals = [
        m for m in ((meta.get("dealabs") or {}).get("matches") or []) if m.get("under_target")
    ]
    new_under_target_deals = [
        m for m in under_target_deals if m.get("url") and m["url"] not in prev_seen_set
    ]
    if is_flash and new_under_target_deals:
        evening_triggered = True

    seen_deal_urls: list[str] = list(prev_seen_deals)
    for m in under_target_deals:
        u = m.get("url")
        if u and u not in prev_seen_set and u not in seen_deal_urls:
            seen_deal_urls.append(u)
    if len(seen_deal_urls) > 50:
        seen_deal_urls = seen_deal_urls[-50:]

    mandatory_items = [it for it in items if not it["comp"].get("optional", False)]
    total_remaining = round(sum(float(it["row"]["total_eur"]) for it in mandatory_items), 2)
    total_target = round(sum(float(it["comp"]["target_price_eur"]) for it in mandatory_items), 2)
    buy_count = sum(1 for it in items if it["status"] == "ACHETER")
    watch_count = sum(1 for it in items if it["status"] == "SURVEILLER")
    crit_count = sum(1 for it in mandatory_items if it["critical_stock"])

    rem_str = fmt_eur(total_remaining, 0)
    crit_tag = f" + {crit_count} STOCK CRITIQUE" if crit_count else ""
    deal_subject_list = new_under_target_deals if is_flash else under_target_deals
    deal_tag = f" + {len(deal_subject_list)} deal(s) communauté" if deal_subject_list else ""
    if args.mode == "morning":
        if bundle:
            subject = f"[Veille PC - Matin] OFFRE GROUPÉE + {buy_count} alerte(s){deal_tag}{crit_tag} - Reste {rem_str}"
        elif buy_count:
            subject = f"[Veille PC - Matin] {buy_count} bonne(s) affaire(s) à saisir{deal_tag}{crit_tag} - Reste {rem_str}"
        elif deal_subject_list:
            subject = f"[Veille PC - Matin] {len(deal_subject_list)} deal(s) communauté sous cible{crit_tag} - Reste {rem_str}"
        elif crit_count:
            subject = f"[Veille PC - Matin] RAS (attente) · {crit_count} stock critique - Reste {rem_str}"
        else:
            subject = f"[Veille PC - Matin] RAS (attente) - Reste {rem_str}"
    else:
        prefix = "[Veille PC - Flash Midi]" if args.mode == "midday" else "[Veille PC - Flash Soir]"
        n_ev = sum(1 for it in items if it["triggered_evening"])
        if bundle:
            subject = f"{prefix} OFFRE GROUPÉE + {n_ev} alerte(s){deal_tag}{crit_tag} - Reste {rem_str}"
        elif deal_subject_list and n_ev == 0:
            subject = f"{prefix} {len(deal_subject_list)} deal(s) communauté sous cible{crit_tag} - Reste {rem_str}"
        elif morning_missing_fallback and n_ev == 0:
            subject = f"{prefix} Rattrapage du jour{crit_tag} - Reste {rem_str}"
        else:
            subject = f"{prefix} {n_ev} nouvelle(s) alerte(s){deal_tag}{crit_tag} - Reste {rem_str}"

    should_render = (
        args.render_only
        or args.mode == "morning"
        or evening_triggered
        or (args.force_replace_today and csv_modified)
    )
    html_written = False
    state_written = False
    variants_written = False
    dashboard_updated = False
    log_written = False
    files_modified: list[str] = []

    new_state_obj = {
        "date": run_date,
        "mode": args.mode,
        "updated_at_iso": datetime.now(PARIS_TZ).isoformat(),
        "critical_stock_components": sorted(new_state_crit),
        "reliable_in_stock_counts": new_state_counts,
        "stock_units": new_state_units,
        "best_prices_eur": new_state_prices,
        "seen_deal_urls": seen_deal_urls,
    }
    state_changed = _state_business_view(prev_state) != _state_business_view(new_state_obj)

    if not args.dry_run and not args.render_only:
        if csv_modified:
            save_csv_rows(csv_path, rows, comp_order=comp_order)
            files_modified.append(str(csv_path))
        if json_modified:
            cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            files_modified.append(str(cfg_path))
        new_variants = snapshot.get("variants_snapshot")
        if new_variants:
            if meta_overrides:
                new_variants = _apply_overrides_to_variants_snapshot(new_variants, meta_overrides)
            allow_variants_write = (
                (not is_flash)
                or csv_modified
                or json_modified
                or evening_triggered
                or not variants_path.exists()
            )
            if allow_variants_write and _variants_content_changed(variants_path, new_variants):
                variants_path.write_text(
                    json.dumps(new_variants, indent=2, ensure_ascii=False) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                variants_written = True
                files_modified.append(str(variants_path))

    if should_render:
        rendered = render_html(
            cfg=cfg,
            mode=args.mode,
            run_date=run_date,
            items=items,
            purchased_comps=purchased,
            prev_total_remaining=round(prev_total_remaining_acc, 2) if prev_remaining_complete else None,
            days_count=days_count,
            meta=meta,
            morning_missing_fallback=morning_missing_fallback,
        )
        if not args.dry_run:
            out_path.write_text(rendered, encoding="utf-8", newline="\n")
            html_written = True
            files_modified.append(str(out_path))

    if not args.dry_run:
        should_write_state = (
            args.init_state
            or not state_path.exists()
            or (
                not args.render_only
                and (
                    args.mode == "morning"
                    or csv_modified
                    or json_modified
                    or evening_triggered
                    or state_changed
                )
            )
        )
        if should_write_state:
            state_path.write_text(
                json.dumps(new_state_obj, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            state_written = True
            files_modified.append(str(state_path))

        if should_render or csv_modified or json_modified or variants_written or state_written:
            variants_data = (
                json.loads(variants_path.read_text(encoding="utf-8"))
                if variants_path.exists()
                else None
            )
            state_for_embed = (
                new_state_obj
                if state_written
                else (json.loads(state_path.read_text(encoding="utf-8")) if state_path.exists() else None)
            )
            csv_text = csv_path.read_text(encoding="utf-8") if csv_path.exists() else ""
            if embed_dashboard_data(dashboard_path, cfg, csv_text, variants_data, state_for_embed, run_date):
                dashboard_updated = True
                files_modified.append(str(dashboard_path))

        if not args.render_only and (args.mode == "morning" or csv_modified or evening_triggered):
            ph = meta.get("parser_health") or {}
            if isinstance(ph, dict) and "selector_error_count" in ph:
                p_err_cnt = int(ph.get("selector_error_count", 0))
            else:
                p_err_cnt = int(ph.get("error_count", 0)) if isinstance(ph, dict) else 0
            unreachable_domains = (
                [str(d.get("domain", "")) for d in (ph.get("network_domains") or []) if d.get("domain")]
                if isinstance(ph, dict)
                else []
            )
            log_entry = {
                "date": run_date,
                "mode": args.mode,
                "total_remaining_eur": total_remaining,
                "buy_count": buy_count,
                "watch_count": watch_count,
                "critical_stock_count": crit_count,
                "reliable_counts": new_state_counts,
                "parser_errors": p_err_cnt,
                "unreachable_domains": unreachable_domains,
            }
            _append_runs_log(log_path, log_entry)
            log_written = True
            files_modified.append(str(log_path))

    push_sent = False
    push_detail = None
    buy_items_all = [it for it in items if it["status"] == "ACHETER"]
    new_buy_items = [it for it in items if it.get("is_new_buy")]
    extra_flash_items = [
        it for it in items
        if is_flash
        and not it.get("is_new_buy")
        and (
            it.get("is_new_odr_target")
            or it.get("drop_vs_morning_pct") is not None
            or it.get("newly_critical")
        )
    ]
    push_hot_deals = new_under_target_deals if is_flash else under_target_deals
    push_env_configured = bool(
        args.notify_push
        or os.environ.get("VEILLE_NTFY_URL", "").strip()
        or os.environ.get("VEILLE_WEBHOOK_URL", "").strip()
    )
    should_push = (
        not args.dry_run
        and not args.render_only
        and not args.no_push
        and push_env_configured
        and (
            (not is_flash and bool(buy_items_all or bundle or push_hot_deals))
            or (is_flash and evening_triggered and bool(new_buy_items or bundle or extra_flash_items or push_hot_deals))
        )
    )
    if should_push:
        push_msg = build_push_message(
            args.mode,
            new_buy_items if is_flash else buy_items_all,
            bundle,
            total_remaining,
            extra_items=extra_flash_items if is_flash else None,
            hot_deals=push_hot_deals,
        )
        push_sent, push_detail = send_push_notification(push_msg)

    summary = {
        "date": run_date,
        "mode": args.mode,
        "render_only": args.render_only,
        "dry_run": args.dry_run,
        "total_remaining_eur": total_remaining,
        "total_target_eur": total_target,
        "buy_count": buy_count,
        "watch_count": watch_count,
        "critical_stock_count": crit_count,
        "under_target_deals_count": len(under_target_deals),
        "new_under_target_deals_count": len(new_under_target_deals),
        "alerte_soir": evening_triggered if is_flash else None,
        "email_subject": subject,
        "csv_modified": csv_modified,
        "json_modified": json_modified,
        "html_written": html_written,
        "state_written": state_written,
        "variants_written": variants_written,
        "dashboard_updated": dashboard_updated,
        "log_written": log_written,
        "push_sent": push_sent,
        "push_detail": push_detail,
        "files_modified": files_modified,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
