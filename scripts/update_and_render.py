#!/usr/bin/env python3
"""Update price_history.csv, components.json (strict target lock), last_run_state.json,
variants_latest.json, offline index.html embed, and render Gmail-safe rapport.html.
"""

from __future__ import annotations

import argparse
import csv
import html as html_lib
import json
import os
import re
import statistics
import sys
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PARIS_TZ = ZoneInfo("Europe/Paris")
CSV_COLUMNS = [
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

DIRECT_MERCHANT_DOMAINS = (
    "alternate.fr",
    "infomaxparis.com",
    "cybertek.fr",
    "amazon.",
    "compumsa.eu",
    "topachat.com",
    "ldlc.com",
    "materiel.net",
    "grosbill.com",
    "cdiscount.com",
    "pccomponentes.fr",
    "galaxus.fr",
    "fnac.com",
    "darty.com",
    "rueducommerce.fr",
)

FR_DAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"]
FR_MONTHS = [
    "",
    "janvier",
    "février",
    "mars",
    "avril",
    "mai",
    "juin",
    "juillet",
    "août",
    "septembre",
    "octobre",
    "novembre",
    "décembre",
]

BUY_GROUP_LABELS = {
    "passif": ("Passif", "#f1f5f9", "#475569"),
    "noyau_14j": ("Noyau 14j", "#eef2ff", "#3730a3"),
    "gpu": ("GPU", "#faf5ff", "#6b21a8"),
}

EMBED_START = "<!-- VEILLE_EMBED_START -->"
EMBED_END = "<!-- VEILLE_EMBED_END -->"


def fmt_eur(value: float | int, decimals: int = 2) -> str:
    if decimals == 0:
        s = f"{round(value):,}".replace(",", " ")
        return f"{s} €"
    s = f"{value:,.{decimals}f}".replace(",", " ").replace(".", ",")
    return f"{s} €"


def fmt_signed_eur(value: float, decimals: int = 2) -> str:
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}{fmt_eur(abs(value), decimals)}"


def fmt_pct(value: float) -> str:
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    return f"{sign}{abs(value):.1f}".replace(".", ",") + " %"


def fmt_date_fr(date_str: str) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{FR_DAYS[dt.weekday()]} {dt.day} {FR_MONTHS[dt.month]} {dt.year}"


def fmt_date_short(date_str: str) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return f"{dt.day:02d}/{dt.month:02d}"


def esc(text: Any) -> str:
    return html_lib.escape(str(text or ""))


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


def save_csv_rows(csv_path: Path, rows: list[dict[str, str]]) -> None:
    rows_sorted = sorted(rows, key=lambda r: (r["date"], r["component"]))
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


def evaluate_status(
    total_eur: float,
    comp: dict[str, Any],
    rules: dict[str, Any],
    prev_total: float | None,
    rolling_max_7d: float | None,
    is_new_corroborated_low: bool,
) -> tuple[str, str]:
    target = float(comp["target_price_eur"])
    avg30 = float(comp["market_avg_30d_eur"])
    auto_targets = bool(rules.get("auto_update_targets", False))
    watch_margin = float(rules.get("watch_margin_pct", 7))
    watch_drop_7d = float(rules.get("watch_drop_7d_pct", 3))

    if total_eur <= target:
        return "ACHETER", f"≤ cible ({fmt_eur(target, 0)})"
    if auto_targets and is_new_corroborated_low and total_eur <= avg30 * 0.95:
        return "ACHETER", "nouveau min ≤ moy. 30j -5 %"

    if total_eur <= target * (1.0 + watch_margin / 100.0):
        return "SURVEILLER", f"à {fmt_pct((total_eur / target - 1) * 100)} de la cible"
    if prev_total and total_eur <= prev_total * (1.0 - watch_drop_7d / 100.0):
        return "SURVEILLER", f"baisse {fmt_pct((total_eur / prev_total - 1) * 100)} vs J-1"
    if rolling_max_7d and total_eur <= rolling_max_7d * (1.0 - watch_drop_7d / 100.0):
        return "SURVEILLER", f"repli {fmt_pct((total_eur / rolling_max_7d - 1) * 100)} sur 7j"

    return "ATTENDRE", f"{fmt_pct((total_eur / target - 1) * 100)} vs cible"


def build_row_html(item: dict[str, Any], alt_bg: bool) -> str:
    bg = "#f8fafc" if alt_bg else "#ffffff"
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

    g_key = comp.get("buy_group", "passif")
    g_label, g_bg, g_fg = BUY_GROUP_LABELS.get(g_key, BUY_GROUP_LABELS["passif"])
    group_pill = (
        f'<span style="display:inline-block;margin-top:4px;padding:1px 6px;border-radius:4px;'
        f'background-color:{g_bg};color:{g_fg};font-size:10px;font-weight:600;">{esc(g_label)}</span>'
    )

    ship_txt = "Livraison offerte" if ship == 0 else f"dont {fmt_eur(ship)} port"

    if prev_total is None:
        delta_html = '<div style="font-size:10px;color:#94a3b8;margin-top:3px;">nouveau</div>'
    else:
        diff = round(total - prev_total, 2)
        if abs(diff) < 0.01:
            delta_html = '<div style="font-size:10px;color:#64748b;margin-top:3px;">= stable</div>'
        elif diff < 0:
            delta_html = f'<div style="font-size:10px;color:#15803d;font-weight:700;margin-top:3px;">▼ {esc(fmt_signed_eur(diff))}</div>'
        else:
            delta_html = f'<div style="font-size:10px;color:#b91c1c;font-weight:700;margin-top:3px;">▲ {esc(fmt_signed_eur(diff))}</div>'

    odr_html = ""
    if odr:
        amt = float(odr.get("amount_eur", 0))
        net_odr = round(total - amt, 2)
        until = fmt_date_short(odr["valid_until"]) if odr.get("valid_until") else ""
        until_txt = f" ({until})" if until else ""
        odr_html = f'<div style="font-size:10px;color:#15803d;font-weight:700;margin-top:2px;">Net ODR -{fmt_eur(amt, 0)} : {esc(fmt_eur(net_odr))}{esc(until_txt)}</div>'

    gap_eur = round(total - target, 2)
    gap_pct = (gap_eur / target) * 100.0 if target > 0 else 0.0
    gap_color = "#166534" if gap_eur <= 0 else ("#92400e" if gap_pct <= 7 else "#64748b")
    gap_html = f'<div style="font-size:10px;font-weight:700;color:{gap_color};margin-top:2px;">{esc(fmt_pct(gap_pct))} · {esc(fmt_signed_eur(gap_eur))}</div>'

    if status == "ACHETER":
        b_bg, b_fg = "#dcfce7", "#166534"
    elif status == "SURVEILLER":
        b_bg, b_fg = "#fef3c7", "#92400e"
    else:
        b_bg, b_fg = "#f1f5f9", "#475569"
    badges_html = (
        f'<span style="display:inline-block;padding:3px 8px;border-radius:12px;'
        f'background-color:{b_bg};color:{b_fg};font-size:10px;font-weight:700;'
        f'letter-spacing:0.4px;text-transform:uppercase;white-space:nowrap;">{status}</span>'
    )
    if critical:
        badges_html += (
            ' <span style="display:inline-block;margin-top:3px;padding:2px 7px;border-radius:12px;'
            'background-color:#fee2e2;color:#991b1b;font-size:10px;font-weight:700;'
            'letter-spacing:0.3px;text-transform:uppercase;white-space:nowrap;">STOCK CRITIQUE</span>'
        )
    if item.get("variant_changed"):
        badges_html += (
            ' <span style="display:inline-block;margin-top:3px;padding:2px 6px;border-radius:12px;'
            'background-color:#eef2ff;color:#3730a3;font-size:10px;font-weight:700;'
            'white-space:nowrap;">⇄ autre réf.</span>'
        )

    short_note = item.get("short_note") or item["status_reason"]
    if critical and crit_reason and crit_reason.lower() not in short_note.lower():
        short_note = f"{crit_reason}. {short_note}".strip()

    stock_label = "En stock"
    if item.get("stock_units") is not None:
        stock_label = f"{item['stock_units']} rest."
    elif item.get("reliable_in_stock_count") is not None:
        cnt = item["reliable_in_stock_count"]
        stock_label = f"{cnt} marchand{'s' if cnt > 1 else ''}"

    supplier_pill = ""
    if item.get("stock_tier") == "supplier":
        sup_txt = item.get("stock_text") or "Fourn. délai"
        supplier_pill = (
            f' <span style="display:inline-block;margin-left:3px;padding:1px 5px;border-radius:4px;'
            f'background-color:#fef3c7;color:#92400e;font-size:9px;font-weight:700;">{esc(sup_txt)}</span>'
        )

    url = row.get("url", "#")
    btn_label = link_button_label(url)
    btn_bg = "#166534" if status == "ACHETER" else ("#0f172a" if btn_label == "Voir l'offre" else "#334155")

    return f"""                  <tr style="background-color:{bg};">
                    <td style="padding:11px 10px;border-bottom:1px solid #e2e8f0;vertical-align:top;width:29%;">
                      <div style="font-size:13px;font-weight:700;color:#0f172a;line-height:1.3;">{esc(display_component_title(comp))}</div>
                      <div style="font-size:11px;color:#64748b;margin-top:2px;line-height:1.3;">{esc(row.get("variant", ""))}</div>
                      <div style="font-size:10px;color:#94a3b8;margin-top:2px;">{esc(row.get("merchant", ""))} · {esc(stock_label)}{supplier_pill}</div>
                      <div>{group_pill}</div>
                    </td>
                    <td style="padding:11px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;text-align:right;white-space:nowrap;width:16%;">
                      <div style="font-size:14px;font-weight:700;color:#0f172a;">{esc(fmt_eur(total))}</div>
                      <div style="font-size:10px;color:#64748b;margin-top:2px;">{esc(ship_txt)}</div>
                      {delta_html}
                      {odr_html}
                    </td>
                    <td style="padding:11px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;text-align:right;white-space:nowrap;width:18%;">
                      <div style="font-size:11px;color:#0f172a;font-weight:700;">Cible : {esc(fmt_eur(target, 0))}</div>
                      {gap_html}
                      <div style="font-size:10px;color:#64748b;margin-top:2px;">Moy. {esc(fmt_eur(avg30, 0))} · Min {esc(fmt_eur(hist_low))}</div>
                    </td>
                    <td style="padding:11px 8px;border-bottom:1px solid #e2e8f0;vertical-align:top;width:24%;">
                      <div>{badges_html}</div>
                      <div style="font-size:11px;color:#475569;margin-top:4px;line-height:1.35;">{esc(short_note)}</div>
                    </td>
                    <td style="padding:11px 8px;border-bottom:1px solid #e2e8f0;vertical-align:middle;text-align:center;width:13%;">
                      <a href="{esc(url)}" target="_blank" style="display:inline-block;padding:7px 9px;background-color:{btn_bg};color:#ffffff;text-decoration:none;border-radius:6px;font-size:11px;font-weight:600;white-space:nowrap;">{esc(btn_label)}</a>
                    </td>
                  </tr>"""


def render_html(
    cfg: dict[str, Any],
    mode: str,
    run_date: str,
    items: list[dict[str, Any]],
    purchased_comps: list[dict[str, Any]],
    prev_total_remaining: float | None,
    days_count: int,
    meta: dict[str, Any],
) -> str:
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
    spent_total = round(
        sum(float((c.get("purchased") or {}).get("price_eur", 0)) for c in purchased_mandatory), 2
    )
    all_target_mandatory = round(
        sum(float(c["target_price_eur"]) for c in cfg["components"] if not c.get("optional", False)), 2
    )
    projected_total = round(spent_total + total_remaining, 2)

    if mode == "morning":
        title_str = "Veille Prix PC — Matin (09h15)"
    elif mode == "midday":
        title_str = "Veille Prix PC — Flash Midi Soldes (13h15)"
    else:
        title_str = "Veille Prix PC — Flash Soir (18h30)"

    dash_url = cfg.get("dashboard_url")
    dash_link_html = (
        f'<div style="margin-top:8px;"><a href="{esc(dash_url)}" target="_blank" '
        f'style="display:inline-block;padding:4px 10px;background-color:#1e293b;color:#e2e8f0;'
        f'text-decoration:none;border-radius:6px;font-size:11px;font-weight:600;'
        f'border:1px solid #334155;">📊 Ouvrir le tableau de bord</a></div>'
        if dash_url
        else ""
    )

    if prev_total_remaining is not None:
        d_rem = round(total_remaining - prev_total_remaining, 2)
        d_rem_txt = f"{fmt_signed_eur(d_rem)} vs J-1" if abs(d_rem) >= 0.01 else "stable vs J-1"
    else:
        d_rem_txt = "base initiale"
    kpi1_sub = f"{fmt_eur(total_remaining)} ({d_rem_txt}) · {len(mandatory_items)} obl."

    if is_flash and flash_alerts:
        kpi2_label = "Nouvelles alertes"
        kpi2_val = str(len(flash_alerts))
        kpi2_color = "#166534"
    else:
        kpi2_label = "Bonnes affaires"
        kpi2_val = str(len(buy_items))
        kpi2_color = "#166534" if buy_items else "#475569"
    sub2_parts = [f"{len(watch_items)} à surveiller"]
    if crit_mandatory:
        sub2_parts.append(f"{len(crit_mandatory)} stock critique")
    kpi2_sub = " · ".join(sub2_parts)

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
        progress_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;">
                <tr>
                  <td style="padding:12px 16px;font-size:12px;color:#0f172a;">
                    <strong>Progression config :</strong> {len(purchased_mandatory)} / {total_all_mandatory} obligatoires achetés ({pct_done} %) ·
                    <strong>Déjà dépensé :</strong> {esc(fmt_eur(spent_total))} ·
                    <strong>Projeté :</strong> {esc(fmt_eur(projected_total, 0))} (cible {esc(fmt_eur(all_target_mandatory, 0))})
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    priority_items = flash_alerts if (is_flash and flash_alerts) else buy_items
    buy_block_html = ""
    if priority_items:
        p_rows = []
        for it in priority_items:
            row = it["row"]
            comp = it["comp"]
            if it.get("is_new_buy"):
                badge = "NOUVEAU"
            elif it.get("drop_vs_morning_pct") is not None:
                badge = f"{fmt_pct(it['drop_vs_morning_pct'])} vs matin"
            elif it.get("critical_stock") and is_flash:
                badge = "STOCK CRITIQUE"
            else:
                badge = "ACHETER"
            p_rows.append(
                f'<div style="padding:8px 0;border-bottom:1px solid #bbf7d0;">'
                f'<strong style="color:#14532d;">{esc(display_component_title(comp))}</strong> '
                f'<span style="display:inline-block;padding:1px 6px;border-radius:8px;background:#166534;color:#fff;font-size:10px;font-weight:700;">{esc(badge)}</span><br>'
                f'<span style="font-size:12px;color:#166534;">{esc(fmt_eur(float(row["total_eur"])))} TTC livré chez {esc(row["merchant"])} '
                f'(cible {esc(fmt_eur(float(comp["target_price_eur"]), 0))}) · '
                f'<a href="{esc(row["url"])}" target="_blank" style="color:#14532d;font-weight:700;">Commander →</a></span></div>'
            )
        heading = "Alertes flash" if is_flash else "À commander aujourd'hui"
        buy_block_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f0fdf4;border:1px solid #86efac;border-radius:10px;">
                <tr>
                  <td style="padding:14px 16px;">
                    <div style="font-size:12px;font-weight:700;color:#166534;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:4px;">{heading}</div>
                    {"".join(p_rows)}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    bundle_html = ""
    bundle = meta.get("bundle_offer")
    if bundle:
        bundle_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fffbeb;border:1px solid #fcd34d;border-radius:10px;">
                <tr>
                  <td style="padding:14px 16px;font-size:12px;color:#78350f;line-height:1.45;">
                    <div style="font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:4px;">Offre groupée / Code promo exceptionnel</div>
                    {esc(bundle.get("description", ""))}
                    {f' · <a href="{esc(bundle["url"])}" target="_blank" style="color:#92400e;font-weight:700;">Voir l\'offre →</a>' if bundle.get("url") else ""}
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
                f"• <strong>{esc(it['comp']['name'])}</strong> ({esc(row['merchant'])}, {esc(fmt_eur(float(row['total_eur'])))}) — {esc(reason)}"
            )
        crit_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fef2f2;border:1px solid #fecaca;border-radius:10px;">
                <tr>
                  <td style="padding:12px 16px;font-size:12px;color:#991b1b;line-height:1.5;">
                    <div style="font-size:11px;font-weight:700;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:4px;">Alerte stock critique ({len(crit_mandatory)})</div>
                    {"<br>".join(c_lines)}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    bullets = meta.get("summary_bullets") or []
    summary_html = ""
    if bullets:
        b_html = "<br>".join(f"• {esc(b)}" for b in bullets[:6])
        summary_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#eff6ff;border:1px solid #bfdbfe;border-radius:10px;">
                <tr>
                  <td style="padding:13px 16px;">
                    <div style="font-size:11px;font-weight:700;color:#1e40af;text-transform:uppercase;letter-spacing:0.5px;margin-bottom:5px;">Synthèse du jour</div>
                    <div style="font-size:12px;color:#1e3a8a;line-height:1.5;">{b_html}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    cart_html = ""
    cheaper_carts = [sc for sc in (meta.get("cart_scenarios") or []) if sc.get("is_cheaper")]
    if cheaper_carts:
        best_c = cheaper_carts[0]
        net_tot = best_c.get("net_cart_total_eur", best_c["cart_total_eur"])
        net_del = best_c.get("net_delta_eur", best_c["delta_eur"])
        promo_note = f" (code -{best_c['promo_pct']:.0f} %)" if best_c.get("promo_pct", 0) > 0 else " (port unique)"
        cart_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f0fdfa;border:1px solid #99f6e4;border-radius:10px;">
                <tr>
                  <td style="padding:11px 16px;font-size:12px;color:#115e59;line-height:1.45;">
                    <strong>Panier groupé avantageux :</strong> {esc(best_c['merchant'])} ({best_c['item_count']} pièces : {esc(', '.join(best_c['components']))}) à <strong>{esc(fmt_eur(net_tot))}</strong>{esc(promo_note)} vs {esc(fmt_eur(best_c['best_individual_total_eur']))} séparément ({esc(fmt_signed_eur(net_del))}).
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    mandatory_rows_html = "\n".join(
        build_row_html(it, i % 2 == 1) for i, it in enumerate(mandatory_items)
    )
    optional_rows_html = "\n".join(
        build_row_html(it, i % 2 == 1) for i, it in enumerate(optional_items)
    )

    optional_block_html = ""
    if optional_items:
        optional_block_html = f"""          <tr>
            <td style="padding:18px 24px 18px 24px;">
              <div style="font-size:14px;font-weight:700;color:#334155;margin-bottom:8px;">Composants optionnels (hors total « Reste à acheter »)</div>
              <div style="overflow-x:auto;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;border:1px solid #cbd5e1;">
                <thead>
                  <tr style="background-color:#f8fafc;">
                    <th style="padding:8px 10px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Composant</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Prix livré</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Cible / Réf.</th>
                    <th style="padding:8px 8px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Statut</th>
                    <th style="padding:8px 8px;text-align:center;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:1px solid #cbd5e1;">Lien</th>
                  </tr>
                </thead>
                <tbody>
{optional_rows_html}
                </tbody>
              </table>
              </div>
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
                    if rem_days >= 0:
                        if c.get("buy_group") == "noyau_14j" and watching_noyau:
                            noyau_alert_needed = True
                        r_bg, r_fg = ("#fef3c7", "#92400e") if rem_days <= 5 else ("#dcfce7", "#166534")
                        ret_pill = (
                            f' <span style="display:inline-block;padding:1px 6px;border-radius:8px;'
                            f'background-color:{r_bg};color:{r_fg};font-size:10px;font-weight:700;">'
                            f'Rétractation : J-{rem_days} ({esc(fmt_date_short(dl))})</span>'
                        )
                    else:
                        ret_pill = (
                            ' <span style="display:inline-block;padding:1px 6px;border-radius:8px;'
                            'background-color:#f1f5f9;color:#64748b;font-size:10px;font-weight:600;">'
                            'Rétractation expirée</span>'
                        )
                except ValueError:
                    pass
            p_items_html.append(
                f"• <strong>{esc(c['name'])}</strong> ({esc(badge)}) — "
                f"{esc(fmt_eur(float(pur.get('price_eur', 0))))} chez {esc(pur.get('merchant', ''))} "
                f"le {esc(pur.get('date', ''))}{ret_pill}"
            )
        noyau_note = ""
        if noyau_alert_needed:
            noyau_note = (
                f'<div style="margin-top:8px;padding:7px 10px;background-color:#fffbeb;border:1px solid #fde68a;'
                f'border-radius:6px;font-size:11px;color:#92400e;"><strong>Rappel fenêtre POST (Noyau 14j) :</strong> '
                f'il reste à commander {esc(", ".join(watching_noyau))} avant la fin du délai de rétractation pour tester le démarrage.</div>'
            )
        purchased_block_html = f"""          <tr>
            <td style="padding:0 24px 18px 24px;">
              <div style="font-size:13px;font-weight:700;color:#166534;margin-bottom:6px;">Pièces déjà achetées ({len(purchased_comps)})</div>
              <div style="padding:10px 14px;background-color:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;font-size:12px;color:#14532d;line-height:1.65;">
                {"<br>".join(p_items_html)}
                {noyau_note}
              </div>
            </td>
          </tr>"""

    rules = cfg.get("pricing_rules", {})
    auto_flag = "true" if rules.get("auto_update_targets") else "false"
    min_days = int(rules.get("min_days_for_rolling_avg", 7))
    phase_txt = (
        f"moyenne glissante {rules.get('window_days', 30)}j active ({days_count}j)"
        if days_count >= min_days
        else f"phase d'initialisation ({days_count}/{min_days} jours)"
    )

    sources_footer = meta.get("sources_footer") or f"Relevé automatisé du {fmt_date_short(run_date)} via Comparateur-Gamer.fr et pages directes (Alternate.fr, Infomax Paris, Compumsa.eu)."
    promo_footer = meta.get("promo_footer") or "Vérification codes promo TopAchat /bon-plan et flux Dealabs RSS intégrée."
    excluded_footer = meta.get("excluded_footer") or "Occasions, reconditionnés, hors stock, marketplaces et vendeurs < 3,5/5 (getgoods.com, Pearl.fr, AliExpress, Kaufland, JoyBuy) exclus."
    already_owned = ", ".join(cfg.get("already_owned", [])) or "aucun"

    parser_health_html = ""
    ph = meta.get("parser_health")
    if isinstance(ph, dict) and int(ph.get("error_count", 0)) >= 2:
        ph_errs = ph.get("errors") or []
        ph_lines = "<br>".join(
            f"• {esc(e.get('source', ''))} — {esc(e.get('component', ''))} ({esc(e.get('sku_label', ''))}) : HTTP {esc(e.get('http_status', '?'))} {esc(e.get('error', ''))}"
            for e in ph_errs[:5]
        )
        parser_health_html = f"""          <tr>
            <td style="padding:0 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#fffbeb;border:1px solid #fcd34d;border-radius:10px;">
                <tr>
                  <td style="padding:11px 14px;font-size:11px;color:#92400e;line-height:1.5;">
                    <strong>⚠ Santé parsers :</strong> {int(ph.get('error_count', 0))} fiche(s) en erreur (hors anti-bot 403) — vérifier les sélecteurs HTML.<br>{ph_lines}
                  </td>
                </tr>
              </table>
            </td>
          </tr>"""

    return f"""<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{esc(title_str)} — {esc(run_date)}</title>
</head>
<body style="margin:0;padding:0;background-color:#f4f6f8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;color:#0f172a;-webkit-text-size-adjust:100%;">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;background-color:#f4f6f8;">
    <tr>
      <td align="center" style="padding:18px 10px;">
        <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:720px;border-collapse:separate;border-spacing:0;background-color:#ffffff;border-radius:12px;border:1px solid #e2e8f0;overflow:hidden;">

          <!-- EN-TÊTE -->
          <tr>
            <td style="padding:20px 24px 16px 24px;background-color:#0f172a;border-radius:11px 11px 0 0;">
              <div style="font-size:10px;font-weight:700;color:#94a3b8;text-transform:uppercase;letter-spacing:0.8px;">Achat échelonné · Pièce par pièce · France (TTC livré)</div>
              <h1 style="margin:6px 0 4px 0;font-size:20px;line-height:1.25;font-weight:700;color:#ffffff;">{esc(title_str)}</h1>
              <div style="font-size:12px;color:#cbd5e1;">{esc(fmt_date_fr(run_date))} ({esc(run_date)}) · Europe/Paris</div>
              {dash_link_html}
            </td>
          </tr>

          <!-- BANDEAU KPI (3 BLOCS) -->
          <tr>
            <td style="padding:18px 24px 16px 24px;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:separate;border-spacing:8px 0;">
                <tr>
                  <td width="33%" style="width:33%;padding:12px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;">
                    <div style="font-size:10px;font-weight:700;color:#64748b;text-transform:uppercase;letter-spacing:0.4px;">Reste à acheter</div>
                    <div style="font-size:20px;font-weight:800;color:#0f172a;margin-top:5px;">{esc(fmt_eur(total_remaining, 0))}</div>
                    <div style="font-size:10px;color:#94a3b8;margin-top:3px;">{esc(kpi1_sub)}</div>
                  </td>
                  <td width="33%" style="width:33%;padding:12px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;">
                    <div style="font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.4px;">{esc(kpi2_label)}</div>
                    <div style="font-size:20px;font-weight:800;color:{kpi2_color};margin-top:5px;">{esc(kpi2_val)}</div>
                    <div style="font-size:10px;color:#64748b;margin-top:3px;">{esc(kpi2_sub)}</div>
                  </td>
                  <td width="33%" style="width:33%;padding:12px 10px;background-color:#f8fafc;border:1px solid #e2e8f0;border-radius:10px;text-align:center;vertical-align:top;">
                    <div style="font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;letter-spacing:0.4px;">{esc(kpi3_label)}</div>
                    <div style="font-size:20px;font-weight:800;color:{kpi3_color};margin-top:5px;">{esc(kpi3_val)}</div>
                    <div style="font-size:10px;color:#64748b;margin-top:3px;">{esc(kpi3_sub)}</div>
                  </td>
                </tr>
              </table>
            </td>
          </tr>

{progress_html}
{buy_block_html}
{bundle_html}
{crit_html}
{cart_html}
{summary_html}

          <!-- TABLEAU PRINCIPAL -->
          <tr>
            <td style="padding:0 24px 8px 24px;">
              <div style="font-size:14px;font-weight:700;color:#0f172a;margin-bottom:8px;">Composants obligatoires restants ({len(mandatory_items)})</div>
              <div style="overflow-x:auto;">
              <table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="width:100%;border-collapse:collapse;border:1px solid #e2e8f0;">
                <thead>
                  <tr style="background-color:#f1f5f9;">
                    <th style="padding:8px 10px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Composant</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Prix livré</th>
                    <th style="padding:8px 8px;text-align:right;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Cible / Réf.</th>
                    <th style="padding:8px 8px;text-align:left;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Statut</th>
                    <th style="padding:8px 8px;text-align:center;font-size:10px;font-weight:700;color:#475569;text-transform:uppercase;border-bottom:2px solid #cbd5e1;">Lien</th>
                  </tr>
                </thead>
                <tbody>
{mandatory_rows_html}
                </tbody>
              </table>
              </div>
              <div style="font-size:10px;color:#64748b;margin-top:6px;">Repère achat échelonné : <strong>Passif</strong> = sans risque de délai · <strong>Noyau 14j</strong> (CPU + CM + RAM) = à regrouper si possible pour tester le POST dans les 14j de rétractation.</div>
            </td>
          </tr>

{optional_block_html}
{purchased_block_html}
{parser_health_html}

          <!-- PIED DE PAGE -->
          <tr>
            <td style="padding:14px 24px 18px 24px;background-color:#f8fafc;border-top:1px solid #e2e8f0;border-radius:0 0 11px 11px;">
              <div style="font-size:11px;color:#64748b;line-height:1.55;">
                <strong>Sources :</strong> {esc(sources_footer)}<br>
                <strong>Codes promo &amp; bundles :</strong> {esc(promo_footer)}<br>
                <strong>Filtres &amp; exclusions :</strong> {esc(excluded_footer)}<br>
                <strong>Déjà possédé (ignoré) :</strong> {esc(already_owned)} · <strong>Historique :</strong> {esc(phase_txt)}, <code>auto_update_targets: {auto_flag}</code> (total cibles obligatoires rest. {esc(fmt_eur(total_target_watching, 0))}).<br>
                <strong>Astuce Amazon EU :</strong> poser des alertes gratuites Keepa sur les ASIN (.fr/.de/.es/.it) complète la veille sur les ventes flash bloquées au scraping direct.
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
    parts.append(f"Reste obligatoire : {fmt_eur(total_remaining, 0)}")
    return f"[{prefix}] " + " | ".join(parts)


def send_push_notification(message: str) -> tuple[bool, str]:
    """Opt-in push delivery via VEILLE_NTFY_URL or VEILLE_WEBHOOK_URL (Discord/Slack compatible)."""
    ntfy_url = os.environ.get("VEILLE_NTFY_URL", "").strip()
    webhook_url = os.environ.get("VEILLE_WEBHOOK_URL", "").strip()
    try:
        if ntfy_url:
            req = urllib.request.Request(
                ntfy_url,
                data=message.encode("utf-8"),
                headers={"Title": "Veille Prix PC", "Priority": "high"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return (200 <= resp.status < 300), f"ntfy HTTP {resp.status}"
        if webhook_url:
            body = json.dumps({"content": message}).encode("utf-8")
            req = urllib.request.Request(
                webhook_url,
                data=body,
                headers={"Content-Type": "application/json", "User-Agent": "veille-prix-config"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                return (200 <= resp.status < 300), f"webhook HTTP {resp.status}"
    except Exception as exc:
        print(f"WARNING: push notification failed: {exc}", file=sys.stderr)
        return False, str(exc)
    return False, "no_channel_configured"


def main() -> int:
    parser = argparse.ArgumentParser(description="Update CSV/JSON/state/variants with target lock and render rapport.html.")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--csv", default="price_history.csv")
    parser.add_argument("--out", default="rapport.html")
    parser.add_argument("--state", default=None, help="State file path (default: <config_dir>/last_run_state.json)")
    parser.add_argument("--variants", default=None, help="Variants file path (default: <config_dir>/variants_latest.json)")
    parser.add_argument("--dashboard", default=None, help="Dashboard HTML path (default: <config_dir>/index.html)")
    parser.add_argument("--mode", choices=["morning", "midday", "evening"], default="morning")
    parser.add_argument("--date", default=None)
    parser.add_argument("--snapshot", default=None)
    parser.add_argument("--meta", default=None)
    parser.add_argument("--render-only", action="store_true")
    parser.add_argument("--init-state", action="store_true", help="Write last_run_state.json even in --render-only mode")
    parser.add_argument("--notify-push", action="store_true", help="Send push alert if ACHETER/bundle and VEILLE_NTFY_URL or VEILLE_WEBHOOK_URL is set")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg_path = Path(args.config)
    base_dir = cfg_path.resolve().parent
    csv_path = Path(args.csv)
    out_path = Path(args.out)
    state_path = Path(args.state) if args.state else (base_dir / "last_run_state.json")
    variants_path = Path(args.variants) if args.variants else (base_dir / "variants_latest.json")
    dashboard_path = Path(args.dashboard) if args.dashboard else (base_dir / "index.html")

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
        ):
            if k not in meta and k in snapshot:
                meta[k] = snapshot[k]

    by_date_comp: dict[tuple[str, str], dict[str, str]] = {
        (r["date"], r["component"]): r for r in rows
    }
    watching = [c for c in cfg["components"] if c.get("status", "watching") == "watching"]
    purchased = [c for c in cfg["components"] if c.get("status", "watching") != "watching"]
    is_flash = args.mode in ("evening", "midday")

    morning_exists_any = any(r["date"] == run_date for r in rows)
    morning_total: dict[str, float] = {}
    morning_was_buy: dict[str, bool] = {}
    for c in watching:
        name = c["name"]
        mr = by_date_comp.get((run_date, name))
        if mr:
            mt = float(mr["total_eur"])
            morning_total[name] = mt
            morning_was_buy[name] = mt <= float(c["target_price_eur"])

    csv_modified = False
    json_modified = False
    auto_targets = bool(rules.get("auto_update_targets", False))
    min_days = int(rules.get("min_days_for_rolling_avg", 7))
    window_days = int(rules.get("window_days", 30))
    crit_max_m = int(rules.get("critical_stock_max_merchants", 1))
    crit_max_u = int(rules.get("critical_stock_max_units", 5))

    if not args.render_only and snapshot:
        snap_comps = snapshot.get("components", {})
        for comp in watching:
            name = comp["name"]
            sc = snap_comps.get(name)
            if not sc:
                continue
            best = sc.get("override_best") or sc.get("best_offer")
            if not best:
                continue
            new_total = round(float(best["total_eur"]), 2)
            new_price = round(float(best["price_eur"]), 2)
            new_ship = round(float(best["shipping_eur"]), 2)
            corroborated = bool(best.get("corroborated", True))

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
            elif new_total < float(existing["total_eur"]) - 0.001:
                idx_old = next(
                    i for i, r in enumerate(rows) if r["date"] == run_date and r["component"] == name
                )
                rows[idx_old] = new_row
                by_date_comp[(run_date, name)] = new_row
                csv_modified = True
                row_updated = True

            if row_updated or args.mode == "morning":
                cur_low = comp.get("historical_low_eur")
                if corroborated and (cur_low is None or new_total < float(cur_low) - 0.001):
                    comp["historical_low_eur"] = new_total
                    json_modified = True

                cutoff_dt = datetime.strptime(run_date, "%Y-%m-%d") - timedelta(days=window_days)
                comp_hist = [
                    float(r["total_eur"])
                    for r in rows
                    if r["component"] == name
                    and datetime.strptime(r["date"], "%Y-%m-%d") >= cutoff_dt
                    and r["date"] <= run_date
                ]
                distinct_days = {
                    r["date"]
                    for r in rows
                    if r["component"] == name and r["date"] <= run_date
                }
                if len(distinct_days) >= min_days and comp_hist:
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
    evening_triggered = False

    snap_comps = snapshot.get("components", {}) if snapshot else {}
    meta_stock_units = meta.get("stock_units", {})
    meta_merch_cnt = meta.get("reliable_in_stock_counts", {})
    meta_short_notes = meta.get("short_notes", {})
    meta_crit_reasons = meta.get("critical_reasons", {})

    prev_crit_set = set(
        meta.get("previous_critical_stock", prev_state.get("critical_stock_components", []))
    )
    prev_stock_units: dict[str, int] = dict(prev_state.get("stock_units", {}))

    new_state_crit: list[str] = []
    new_state_counts: dict[str, int] = {}
    new_state_units: dict[str, int] = {}
    new_state_prices: dict[str, float] = {}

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

        cutoff_7d = datetime.strptime(run_date, "%Y-%m-%d") - timedelta(days=7)
        hist_7d = [
            float(r["total_eur"])
            for r in rows
            if r["component"] == name
            and cutoff_7d <= datetime.strptime(r["date"], "%Y-%m-%d") <= datetime.strptime(run_date, "%Y-%m-%d")
        ]
        rolling_max_7d = max(hist_7d) if hist_7d else None

        sc = snap_comps.get(name, {})
        total = float(row["total_eur"])
        new_state_prices[name] = total
        is_new_low = total <= float(comp.get("historical_low_eur") or total) + 0.001 and bool(
            (sc.get("best_offer") or {}).get("corroborated", True)
        )
        status, status_reason = evaluate_status(
            total, comp, rules, prev_total, rolling_max_7d, is_new_low
        )

        merch_cnt = meta_merch_cnt.get(name, sc.get("reliable_in_stock_count"))
        stock_units = meta_stock_units.get(name, sc.get("stock_units"))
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
        drop_vs_morning_pct = None
        if is_flash:
            m_total = morning_total.get(name)
            was_buy = morning_was_buy.get(name, False)
            if status == "ACHETER" and not was_buy:
                triggered_evening = True
                is_new_buy = True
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
            if not morning_exists_any:
                triggered_evening = True
            if triggered_evening:
                evening_triggered = True

        short_note = meta_short_notes.get(name) or sc.get("short_note")
        if not short_note:
            second = sc.get("second_offer")
            if second:
                short_note = f"{status_reason}. 2e : {second['merchant']} {fmt_eur(second['total_eur'])}"
            else:
                short_note = status_reason

        active_odr = match_active_odr(cfg, name, row.get("variant", ""), run_date)
        best_snap = sc.get("override_best") or sc.get("best_offer") or {}
        stock_tier = meta.get("stock_tiers", {}).get(name, best_snap.get("stock_tier"))
        stock_text = meta.get("stock_texts", {}).get(name, best_snap.get("stock_text"))
        prev_var = (prev_row.get("variant") or "").strip().lower() if prev_row else ""
        curr_var = (row.get("variant") or "").strip().lower()
        variant_changed = bool(prev_row and prev_var and curr_var and prev_var != curr_var)

        items.append(
            {
                "comp": comp,
                "row": row,
                "prev_total": prev_total,
                "status": status,
                "status_reason": status_reason,
                "critical_stock": critical_stock,
                "critical_reason": " · ".join(crit_reasons),
                "reliable_in_stock_count": merch_cnt,
                "stock_units": stock_units,
                "stock_tier": stock_tier,
                "stock_text": stock_text,
                "variant_changed": variant_changed,
                "short_note": short_note,
                "active_odr": active_odr,
                "triggered_evening": triggered_evening,
                "is_new_buy": is_new_buy,
                "drop_vs_morning_pct": drop_vs_morning_pct,
            }
        )

    bundle = meta.get("bundle_offer")
    if is_flash and bundle:
        evening_triggered = True

    mandatory_items = [it for it in items if not it["comp"].get("optional", False)]
    total_remaining = round(sum(float(it["row"]["total_eur"]) for it in mandatory_items), 2)
    total_target = round(sum(float(it["comp"]["target_price_eur"]) for it in mandatory_items), 2)
    buy_count = sum(1 for it in items if it["status"] == "ACHETER")
    watch_count = sum(1 for it in items if it["status"] == "SURVEILLER")
    crit_count = sum(1 for it in mandatory_items if it["critical_stock"])

    rem_str = fmt_eur(total_remaining, 0)
    crit_tag = f" + {crit_count} STOCK CRITIQUE" if crit_count else ""
    if args.mode == "morning":
        if bundle:
            subject = f"[Veille PC - Matin] OFFRE GROUPÉE + {buy_count} alerte(s){crit_tag} - Reste {rem_str}"
        elif buy_count:
            subject = f"[Veille PC - Matin] {buy_count} bonne(s) affaire(s) à saisir{crit_tag} - Reste {rem_str}"
        elif crit_count:
            subject = f"[Veille PC - Matin] RAS (attente) · {crit_count} stock critique - Reste {rem_str}"
        else:
            subject = f"[Veille PC - Matin] RAS (attente) - Reste {rem_str}"
    else:
        prefix = "[Veille PC - Flash Midi]" if args.mode == "midday" else "[Veille PC - Flash Soir]"
        n_ev = sum(1 for it in items if it["triggered_evening"])
        if bundle:
            subject = f"{prefix} OFFRE GROUPÉE + {n_ev} alerte(s){crit_tag} - Reste {rem_str}"
        else:
            subject = f"{prefix} {n_ev} nouvelle(s) alerte(s){crit_tag} - Reste {rem_str}"

    should_render = args.render_only or args.mode == "morning" or evening_triggered
    html_written = False
    state_written = False
    variants_written = False
    dashboard_updated = False
    files_modified: list[str] = []

    new_state_obj = {
        "date": run_date,
        "mode": args.mode,
        "updated_at_iso": datetime.now(PARIS_TZ).isoformat(),
        "critical_stock_components": sorted(new_state_crit),
        "reliable_in_stock_counts": new_state_counts,
        "stock_units": new_state_units,
        "best_prices_eur": new_state_prices,
    }

    if not args.dry_run and not args.render_only:
        if csv_modified:
            save_csv_rows(csv_path, rows)
            files_modified.append(str(csv_path))
        if json_modified:
            cfg_path.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
            files_modified.append(str(cfg_path))
        if snapshot.get("variants_snapshot"):
            variants_path.write_text(
                json.dumps(snapshot["variants_snapshot"], indent=2, ensure_ascii=False) + "\n",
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
        )
        if not args.dry_run:
            out_path.write_text(rendered, encoding="utf-8", newline="\n")
            html_written = True
            files_modified.append(str(out_path))

    if not args.dry_run:
        should_write_state = (
            args.init_state
            or not state_path.exists()
            or (not args.render_only and (args.mode == "morning" or csv_modified or json_modified or evening_triggered))
        )
        if should_write_state:
            state_path.write_text(
                json.dumps(new_state_obj, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            state_written = True
            files_modified.append(str(state_path))

        if should_render or csv_modified or json_modified or variants_written:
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

    push_sent = False
    push_detail = None
    buy_items_all = [it for it in items if it["status"] == "ACHETER"]
    if (
        not args.dry_run
        and not args.render_only
        and (buy_items_all or bundle)
        and (args.notify_push or os.environ.get("VEILLE_NTFY_URL") or os.environ.get("VEILLE_WEBHOOK_URL"))
    ):
        push_msg = build_push_message(args.mode, buy_items_all, bundle, total_remaining)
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
        "alerte_soir": evening_triggered if is_flash else None,
        "email_subject": subject,
        "csv_modified": csv_modified,
        "json_modified": json_modified,
        "html_written": html_written,
        "state_written": state_written,
        "variants_written": variants_written,
        "dashboard_updated": dashboard_updated,
        "push_sent": push_sent,
        "push_detail": push_detail,
        "files_modified": files_modified,
    }
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
