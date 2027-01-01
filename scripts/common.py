#!/usr/bin/env python3
"""Shared constants and pure helper functions for veille-prix-config scripts."""

from __future__ import annotations

import html as html_lib
import re
from datetime import datetime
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

VALID_STATUSES = {"watching", "ordered", "received"}
VALID_BUY_GROUPS = {"passif", "noyau_14j", "gpu"}

DIRECT_MERCHANT_DOMAINS = (
    "alternate.fr",
    "alternate.de",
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
    "galaxus.de",
    "fnac.com",
    "darty.com",
    "rueducommerce.fr",
    "proshop.fr",
    "caseking.de",
    "boulanger.com",
    "1fodiscount.com",
    "powerlab.fr",
)

MERCHANT_ALIASES = {
    "alternate": "Alternate.fr",
    "alternate.fr": "Alternate.fr",
    "alternate gmbh": "Alternate.fr",
    "alternate.de": "Alternate.de",
    "top achat": "TopAchat",
    "topachat": "TopAchat",
    "cdiscount": "Cdiscount",
    "pccomponentes": "PCcomponentes",
    "pccomponentes.fr": "PCcomponentes",
    "infomax": "Infomax Paris",
    "infomax paris": "Infomax Paris",
    "rue du commerce": "RueDuCommerce",
    "rueducommerce": "RueDuCommerce",
    "cybertek": "Cybertek",
    "amazon.fr": "Amazon.fr",
    "amazon.de": "Amazon.de",
    "amazon.es": "Amazon.es",
    "amazon.it": "Amazon.it",
    "ldlc": "LDLC",
    "materiel.net": "Materiel.net",
    "grosbill": "Grosbill",
    "fnac": "Fnac",
    "darty": "Darty",
    "galaxus": "Galaxus.fr",
    "galaxus.fr": "Galaxus.fr",
    "galaxus.de": "Galaxus.de",
    "compumsa": "Compumsa.eu",
    "compumsa.eu": "Compumsa.eu",
    "proshop": "Proshop.fr",
    "proshop.fr": "Proshop.fr",
    "caseking": "Caseking.de",
    "caseking.de": "Caseking.de",
    "mindfactory": "Mindfactory.de",
    "mindfactory.de": "Mindfactory.de",
    "boulanger": "Boulanger",
    "1fodiscount": "1fodiscount",
    "powerlab": "Powerlab",
}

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

MIN_DT = datetime.min.replace(tzinfo=PARIS_TZ)


def normalize_merchant(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", html_lib.unescape(name or "")).strip()
    return MERCHANT_ALIASES.get(cleaned.lower(), cleaned)


def normalize_ean13(raw: str | int | None) -> str | None:
    """Normalize EAN-13 / UPC-A (12 digits prefixed with '0') to 13 digits, or None."""
    if raw is None:
        return None
    digits = re.sub(r"\D", "", str(raw))
    if len(digits) == 12:
        return "0" + digits
    if len(digits) == 13:
        return digits
    if len(digits) == 14 and digits.startswith("0"):
        return digits[1:]
    return None


def parse_euro(raw: str | float | int | None) -> float | None:
    """Parse EUR price supporting FR/EU thousands dots/spaces (2.067,90), US (1,570.90), and JSON floats (176.9)."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return round(float(raw), 2)
    s = html_lib.unescape(str(raw))
    s = s.replace("\xa0", "").replace("\u202f", "").replace(" ", "")
    m = re.search(r"(\d[\d.,]*)", s)
    if not m:
        return None
    tok = m.group(1).rstrip(".,")
    if not tok:
        return None

    has_dot = "." in tok
    has_comma = "," in tok
    if has_dot and has_comma:
        if tok.rfind(",") > tok.rfind("."):
            tok = tok.replace(".", "").replace(",", ".")
        else:
            tok = tok.replace(",", "")
    elif has_comma:
        if re.match(r"^\d{1,3}(?:,\d{3})+$", tok):
            tok = tok.replace(",", "")
        else:
            tok = tok.replace(",", ".")
    elif has_dot:
        if re.match(r"^\d{1,3}(?:\.\d{3})+$", tok):
            tok = tok.replace(".", "")

    try:
        return round(float(tok), 2)
    except ValueError:
        return None


def is_valid_iso_date(date_str: Any) -> bool:
    if not isinstance(date_str, str) or not re.match(r"^\d{4}-\d{2}-\d{2}$", date_str):
        return False
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except ValueError:
        return False


def is_valid_http_url(url: Any) -> bool:
    if not isinstance(url, str):
        return False
    s = url.strip()
    return (s.startswith("http://") or s.startswith("https://")) and (" " not in s) and (len(s) > 8)


def parse_iso_dt(ts: str | None) -> datetime:
    """Parse ISO-8601 timestamp into timezone-aware datetime (Europe/Paris); returns MIN_DT if missing/invalid."""
    if not ts or not isinstance(ts, str):
        return MIN_DT
    raw = ts.strip()
    if not raw:
        return MIN_DT
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PARIS_TZ)
        return dt.astimezone(PARIS_TZ)
    except ValueError:
        return MIN_DT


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
    return html_lib.escape(str(text if text is not None else ""))


def truncate_words(text: str, max_len: int) -> str:
    """Trim text cleanly on a word boundary and append '…' when truncated."""
    cleaned = re.sub(r"\s+", " ", (text or "")).strip()
    if max_len <= 1 or len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 1]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,;:-–—·(")
    if not cut:
        cut = cleaned[: max_len - 1]
    return cut + "…"


def evaluate_status(
    total_eur: float,
    comp: dict[str, Any],
    rules: dict[str, Any],
    prev_total: float | None,
    rolling_max_7d: float | None,
    is_new_corroborated_low: bool,
    corroborated: bool = True,
    stock_tier: str | None = None,
    active_odr: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Evaluate ACHETER / SURVEILLER / ATTENDRE status consistently across Python scripts."""
    target = float(comp["target_price_eur"])
    avg30 = float(comp["market_avg_30d_eur"])
    auto_targets = bool(rules.get("auto_update_targets", False))
    allow_supplier_for_buy = bool(rules.get("allow_supplier_for_buy", False))
    watch_margin = float(rules.get("watch_margin_pct", 7))
    watch_drop_7d = float(rules.get("watch_drop_7d_pct", 3))
    supplier_blocked = stock_tier == "supplier" and not allow_supplier_for_buy

    if total_eur <= target:
        if not corroborated:
            return "SURVEILLER", f"≤ cible ({fmt_eur(target, 0)}) — à corroborer"
        if supplier_blocked:
            return "SURVEILLER", f"≤ cible ({fmt_eur(target, 0)}) — délai fournisseur"
        return "ACHETER", f"≤ cible ({fmt_eur(target, 0)})"

    if auto_targets and corroborated and not supplier_blocked and is_new_corroborated_low and total_eur <= avg30 * 0.95:
        return "ACHETER", "nouveau min ≤ moy. 30j -5 %"

    if total_eur <= target * (1.0 + watch_margin / 100.0):
        return "SURVEILLER", f"à {fmt_pct((total_eur / target - 1) * 100)} de la cible"
    if prev_total and total_eur <= prev_total * (1.0 - watch_drop_7d / 100.0):
        return "SURVEILLER", f"baisse {fmt_pct((total_eur / prev_total - 1) * 100)} vs J-1"
    if rolling_max_7d and total_eur <= rolling_max_7d * (1.0 - watch_drop_7d / 100.0):
        return "SURVEILLER", f"repli {fmt_pct((total_eur / rolling_max_7d - 1) * 100)} sur 7j"

    if active_odr:
        try:
            odr_amt = float(active_odr.get("amount_eur", 0))
            if odr_amt > 0:
                net_odr = round(total_eur - odr_amt, 2)
                if net_odr <= target:
                    return "SURVEILLER", f"net ODR {fmt_eur(net_odr)} ≤ cible ({fmt_eur(target, 0)})"
        except (TypeError, ValueError):
            pass

    return "ATTENDRE", f"{fmt_pct((total_eur / target - 1) * 100)} vs cible"


def find_asin_for_component(comp: dict[str, Any], variant_str: str = "") -> str | None:
    """Return the exact Keepa ASIN for a component variant without leaking another SKU's ASIN."""
    all_skus = comp.get("tracked_skus") or []
    skus = [s for s in all_skus if not s.get("reference_only")] or all_skus
    if not skus:
        return None
    v_low = (variant_str or "").strip().lower()
    if v_low:
        for s in skus:
            label = str(s.get("label") or "").strip().lower()
            if label and label == v_low:
                return s.get("keepa_asin") or None
        for s in skus:
            mpn = str(s.get("mpn") or "").strip().lower()
            if mpn and mpn in v_low:
                return s.get("keepa_asin") or None
        v_base = v_low.split("(", 1)[0].strip()
        if v_base:
            base_matches = [
                s for s in skus if str(s.get("label") or "").split("(", 1)[0].strip().lower() == v_base
            ]
            if len(base_matches) == 1:
                return base_matches[0].get("keepa_asin") or None
    if len(skus) == 1:
        return skus[0].get("keepa_asin") or None
    return None

