#!/usr/bin/env python3
"""Fetch real-time Level 1 PC component prices, promo codes, and Dealabs/MyDealz RSS deals.

Pure Python 3.12 stdlib using curl (Infomax Paris rejects default Python urllib UA).
Supports Comparateur-Gamer, Alternate.fr, Infomax Paris, Compumsa.eu, TopAchat promos,
Dealabs FR + MyDealz DE RSS, multi-variant snapshots, and tiered promo-code cart simulation.
Respects anti-bot HTTP 403/503 responses gracefully without retries or bypasses.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import email.utils
import html as html_lib
import json
import re
import statistics
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from common import (  # noqa: E402
    MERCHANT_ALIASES,
    PARIS_TZ,
    normalize_ean13,
    normalize_merchant,
    parse_euro,
    parse_iso_dt,
    truncate_words,
)

USER_AGENT = "Mozilla/5.0"

PROMO_STOPWORDS = {
    "ACTIF",
    "VALIDE",
    "VALIDES",
    "EXCLUSIF",
    "OFFERT",
    "OFFERTE",
    "GRATUIT",
    "GRATUITE",
    "PROMO",
    "PROMOS",
    "CODE",
    "CODES",
    "TOPA",
    "TOPACHAT",
    "REMISE",
    "REMISES",
    "COUPON",
    "DANS",
    "SUR",
    "POUR",
    "AVEC",
    "VOIR",
    "PLUS",
    "TOUT",
    "TOUS",
    "VOTRE",
    "NOTRE",
    "JUSQU",
    "DISPO",
    "DIRECT",
    "PANIER",
    "COMMANDE",
    "SOLDE",
    "SOLDES",
    "BIENTOT",
    "EXPIRE",
    "TEST",
    "INFO",
    "ICI",
    "LES",
    "DES",
    "UNE",
    "EST",
    "SONT",
    "LDLC",
    "MATERIEL",
    "MATERIEL.NET",
    "GROSBILL",
    "CYBERTEK",
    "BONS",
    "PLAN",
    "PLANS",
    "OFFRE",
    "OFFRES",
    "PAR",
    "TTC",
    "TVA",
    "OUI",
    "NON",
    "AUX",
    "SES",
    "NOS",
    "VOS",
    "VIE",
    "FIN",
    "PAS",
    "PEU",
    "TOP",
    "BON",
    "NEW",
    "PRO",
    "MAX",
    "MIN",
    "EUR",
    "USD",
    "NET",
    "WEB",
    "APP",
    "FAQ",
    "SAV",
    "CGV",
    "PDF",
    "USB",
    "RGB",
    "SSD",
    "RAM",
    "CPU",
    "GPU",
    "ATX",
    "PSU",
    "DDR",
    "PCI",
    "HDD",
    "LED",
    "LCD",
    "IPS",
    "QHD",
    "FHD",
    "UHD",
    "HDR",
    "FPS",
    "GHZ",
    "MHZ",
    "ODR",
}

PROMO_PAGE_MERCHANTS = {
    "topachat": "TopAchat",
    "ldlc": "LDLC",
    "materiel_net": "Materiel.net",
    "materiel": "Materiel.net",
}

__all__ = [
    "MERCHANT_ALIASES",
    "PARIS_TZ",
    "normalize_merchant",
    "normalize_ean13",
    "parse_euro",
    "parse_iso_dt",
]


def strip_tags(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html_lib.unescape(txt)).strip()


def curl_get(url: str, timeout: int = 15, retries: int = 1) -> tuple[int, str, str | None]:
    """Perform HTTP GET via curl; return (http_code, body, error).

    Never retries HTTP 403/503/404. Retries once only on transient network errors (code == 0).
    Reports non-zero curl exit codes even if HTTP 200 headers were already received (truncated body).
    """
    attempts = max(1, 1 + retries)
    last_code, last_body, last_err = 0, "", None

    for attempt in range(attempts):
        try:
            proc = subprocess.run(
                [
                    "curl",
                    "-sSL",
                    "-w",
                    "\n__HTTP_CODE__:%{http_code}",
                    "-A",
                    USER_AGENT,
                    "--connect-timeout",
                    "6",
                    "--max-time",
                    str(timeout),
                    url,
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 8,
            )
        except Exception as exc:
            last_code, last_body, last_err = 0, "", str(exc)
            if attempt + 1 < attempts:
                time.sleep(1.5)
                continue
            return last_code, last_body, last_err

        out = proc.stdout or ""
        marker = re.search(r"\n__HTTP_CODE__:(\d{3})\s*$", out)
        if marker:
            code = int(marker.group(1))
            body = out[: marker.start()]
        else:
            code = 0
            body = out

        if proc.returncode != 0:
            err = proc.stderr.strip() or f"curl_exit_{proc.returncode}"
        else:
            err = None

        last_code, last_body, last_err = code, body, err
        if code == 0 and attempt + 1 < attempts:
            time.sleep(1.5)
            continue
        return code, body, err

    return last_code, last_body, last_err


class DomainFetchController:
    """Thread-safe per-host concurrency cap and consecutive-timeout circuit-breaker."""

    def __init__(self, max_per_host: int = 2, breaker_threshold: int = 2) -> None:
        self._max_per_host = max(1, int(max_per_host))
        self._breaker_threshold = max(1, int(breaker_threshold))
        self._lock = threading.Lock()
        self._semaphores: dict[str, threading.Semaphore] = {}
        self._consecutive_net_errors: dict[str, int] = {}
        self._tripped: dict[str, str] = {}

    def semaphore(self, host: str) -> threading.Semaphore:
        key = (host or "").lower()
        with self._lock:
            sem = self._semaphores.get(key)
            if sem is None:
                sem = threading.Semaphore(self._max_per_host)
                self._semaphores[key] = sem
            return sem

    def is_tripped(self, host: str) -> str | None:
        key = (host or "").lower()
        with self._lock:
            return self._tripped.get(key)

    def record_result(self, host: str, http_code: int, err: str | None) -> None:
        key = (host or "").lower()
        with self._lock:
            if http_code == 0 and err:
                cnt = self._consecutive_net_errors.get(key, 0) + 1
                self._consecutive_net_errors[key] = cnt
                if cnt >= self._breaker_threshold and key not in self._tripped:
                    self._tripped[key] = err
            elif http_code > 0:
                self._consecutive_net_errors[key] = 0


def parse_cg_timestamp(page_html: str) -> tuple[str | None, str | None]:
    """Extract Comparateur-Gamer 'Prix mis à jour le ...' timestamp."""
    m = re.search(r"Prix mis à jour le\s*<strong>([^<]+)</strong>", page_html, re.I)
    if not m:
        return None, None
    label = strip_tags(m.group(1))
    dm = re.search(r"(\d{2})/(\d{2})/(\d{4})\s*à\s*(\d{1,2})h(\d{2})?", label)
    if not dm:
        return label, None
    day, month, year, hour, minute = dm.groups()
    dt = datetime(
        int(year), int(month), int(day), int(hour), int(minute or 0), tzinfo=PARIS_TZ
    )
    return label, dt.isoformat()


def default_shipping_for(merchant: str, policy: dict[str, Any]) -> tuple[float, bool]:
    defaults: dict[str, float] = policy.get("default_shipping_eur", {})
    low_map = {k.lower(): float(v) for k, v in defaults.items()}
    norm = normalize_merchant(merchant)
    for key in (merchant.lower(), norm.lower()):
        if key in low_map:
            return low_map[key], True
    return 0.0, False


def _matches_exclude_keyword(text_low: str, kw: str) -> bool:
    kw_low = kw.lower().strip()
    if not kw_low:
        return False
    target = text_low
    if kw_low == "rgb":
        target = re.sub(r"non[\s-]*rgb|sans[\s-]*rgb|anneau[\s-]+rgb", "", target)
    escaped = re.escape(kw_low).replace(r"\ ", r"[\s-]+")
    prefix = r"(?<!\d)" if kw_low[0].isdigit() else r"\b"
    suffix = r"(?!\d)" if kw_low[-1].isdigit() else r"\b"
    if kw_low in {"1 to", "1to", "1 tb", "1tb", "4 to", "4to", "4 tb", "4tb", "8 to", "8tb", "240", "280", "420"}:
        # Ensure we don't match e.g. '3240' or '1280' or '1024' or '2400' or '4200'
        return bool(re.search(rf"(?<!\d)(?<!\w){escaped}(?!\w)(?!\d)", target))
    if kw_low == "ice":
        return bool(re.search(r"\bice\b", target))
    return bool(re.search(rf"{prefix}{escaped}{suffix}", target))


def check_price_sanity(
    price_eur: float | None, total_eur: float | None, component: dict[str, Any]
) -> str | None:
    """Reject <= 0 prices or aberrant prices (< 35% of market_avg_30d_eur)."""
    if price_eur is None or total_eur is None or price_eur <= 0 or total_eur <= 0:
        return "invalid_price:<=0"
    avg30 = component.get("market_avg_30d_eur")
    if avg30 is not None:
        try:
            avg_val = float(avg30)
            if avg_val > 0 and total_eur < avg_val * 0.35:
                return f"suspect_aberrant_price:{total_eur:.2f}"
        except (TypeError, ValueError):
            pass
    return None


def is_excluded_offer(
    merchant: str,
    offer_name: str,
    trustpilot_score: float | None,
    policy: dict[str, Any],
    component: dict[str, Any],
) -> str | None:
    """Return exclusion reason string, or None if reliable."""
    norm_m = normalize_merchant(merchant)
    haystack = f"{merchant} {norm_m} {offer_name}".lower()
    for sub in policy.get("excluded_substrings", []):
        if sub.lower() in haystack:
            return f"excluded_keyword:{sub}"

    exempt = {m.lower() for m in policy.get("trustpilot_exempt_merchants", [])}
    min_tp = float(policy.get("min_trustpilot", 3.5))
    if (
        trustpilot_score is not None
        and trustpilot_score < min_tp
        and norm_m.lower() not in exempt
        and merchant.lower() not in exempt
    ):
        return f"low_trustpilot:{trustpilot_score}"

    offer_low = offer_name.lower()
    if "exclude_keywords" in component:
        for kw in component.get("exclude_keywords") or []:
            if _matches_exclude_keyword(offer_low, str(kw)):
                return f"component_mismatch:{str(kw).lower().replace(' ', '_')}"
    else:
        comp_name = component.get("name", "").lower()
        notes = component.get("notes", "").lower()
        if "non-rgb" in comp_name or "non-rgb" in notes:
            if _matches_exclude_keyword(offer_low, "rgb"):
                return "component_mismatch:rgb_excluded"
        if "b850" in comp_name and "micro-atx" in notes and re.search(r"\bb850m\b", offer_low):
            return "component_mismatch:micro_atx_excluded"

    return None


def _is_stale_for_intraday(ts_iso: str | None, now: datetime) -> bool:
    if not ts_iso:
        return True
    ts_dt = parse_iso_dt(ts_iso)
    if ts_dt.date() < now.date():
        return True
    if ts_dt.date() == now.date() and ts_dt.hour < 10:
        return True
    return False


def parse_comparateur_gamer(
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
    mode: str = "morning",
) -> dict[str, Any]:
    ts_label, ts_iso = parse_cg_timestamp(page_html)
    age_hours = None
    if ts_iso:
        ts_dt = parse_iso_dt(ts_iso)
        age_hours = round((now - ts_dt).total_seconds() / 3600.0, 2)

    idx = page_html.find("<!-- PRICE TABLE -->")
    table_section = page_html[idx:] if idx != -1 else page_html
    m_table = re.search(r"<table[^>]*>(.*?)</table>", table_section, re.S)
    if not m_table:
        return {
            "source": "comparateur-gamer.fr",
            "url": url,
            "http_status": 200,
            "timestamp_label": ts_label,
            "timestamp_iso": ts_iso,
            "age_hours": age_hours,
            "error": "cg_table_missing",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", m_table.group(1), re.S)
    if len(rows) <= 1:
        return {
            "source": "comparateur-gamer.fr",
            "url": url,
            "http_status": 200,
            "timestamp_label": ts_label,
            "timestamp_iso": ts_iso,
            "age_hours": age_hours,
            "error": "cg_empty_table",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    is_stale_intraday = mode in ("midday", "evening") and _is_stale_for_intraday(ts_iso, now)
    parse_error = "cg_timestamp_missing" if ts_label is None else None

    reliable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    for row in rows[1:]:
        tds = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        if len(tds) < 5:
            continue

        m_alt = re.search(r'<img[^>]*alt="([^"]+)"', tds[0])
        merchant_raw = m_alt.group(1) if m_alt else strip_tags(tds[0])
        merchant = normalize_merchant(merchant_raw)

        m_tp = re.search(r"★\s*([0-9]+[.,][0-9]+)", tds[0])
        trustpilot = float(m_tp.group(1).replace(",", ".")) if m_tp else None

        m_name = re.search(r'<div class="offer-name">(.*?)</div>', tds[1], re.S)
        offer_name = strip_tags(m_name.group(1)) if m_name else strip_tags(tds[1])

        m_stock = re.search(r'<span class="stock-dot\s+([^"]+)">([^<]+)</span>', tds[2], re.S)
        stock_cls = m_stock.group(1).lower() if m_stock else ""
        stock_text = strip_tags(m_stock.group(2)) if m_stock else strip_tags(tds[2])
        in_stock = ("sd-green" in stock_cls) and ("en stock" in stock_text.lower())

        ship_text = strip_tags(tds[3])
        m_main = re.search(r'<div class="price-main[^"]*">([^<]+)</div>', tds[4], re.S)
        m_sub = re.search(r'<div class="price-ship[^"]*">([^<]+)</div>', tds[4], re.S)
        price_main = parse_euro(m_main.group(1)) if m_main else parse_euro(strip_tags(tds[4]))
        price_sub = strip_tags(m_sub.group(1)) if m_sub else ""
        if price_main is None:
            continue

        ship_low = ship_text.lower()
        sub_low = price_sub.lower()
        m_ship_explicit = re.search(r"\+\s*(\d+(?:[.,]\d{1,2})?)\s*€", ship_text)
        if "gratuite" in ship_low or "offert" in ship_low or "tout inclus" in sub_low:
            shipping_eur = 0.0
            total_eur = price_main
            price_eur = price_main
            shipping_source = "free"
        elif m_ship_explicit:
            shipping_eur = parse_euro(m_ship_explicit.group(1)) or 0.0
            total_eur = price_main
            m_prod = re.search(r"dont\s+(\d[\d\s\xa0\u202f.]*(?:[.,]\d{1,2})?)\s*€\s*produit", sub_low)
            if m_prod:
                price_eur = parse_euro(m_prod.group(1)) or round(total_eur - shipping_eur, 2)
            else:
                price_eur = round(total_eur - shipping_eur, 2)
            shipping_source = "explicit"
        else:
            est_ship, known = default_shipping_for(merchant, policy)
            shipping_eur = est_ship
            price_eur = price_main
            total_eur = round(price_eur + shipping_eur, 2)
            shipping_source = "estimated_known" if known else "unknown"

        outbound_url = None
        if len(tds) >= 6:
            m_href = re.search(r'href="([^"]+)"', tds[5])
            if m_href:
                outbound_url = html_lib.unescape(m_href.group(1))

        offer_url = url
        if merchant == "Amazon.fr" and sku.get("keepa_asin"):
            asin = str(sku["keepa_asin"]).strip()
            m_out_asin = re.search(r"/dp/([A-Z0-9]{10})\b", outbound_url or "", re.I)
            if m_out_asin is None or m_out_asin.group(1).upper() == asin.upper():
                offer_url = f"https://www.amazon.fr/dp/{asin}"

        offer = {
            "source": "comparateur-gamer.fr",
            "source_timestamp": ts_iso,
            "source_timestamp_label": ts_label or "non daté",
            "source_age_hours": age_hours,
            "corroborated": age_hours is not None and age_hours < 24.0,
            "sku_label": sku["label"],
            "ean": sku.get("ean"),
            "keepa_asin": sku.get("keepa_asin"),
            "reference_only": bool(sku.get("reference_only", False)),
            "merchant": merchant,
            "trustpilot": trustpilot,
            "offer_name": offer_name,
            "in_stock": in_stock,
            "stock_tier": "immediate" if in_stock else "out_of_stock",
            "stock_text": stock_text,
            "price_eur": round(price_eur, 2),
            "shipping_eur": round(shipping_eur, 2),
            "total_eur": round(total_eur, 2),
            "shipping_source": shipping_source,
            "shipping_unknown": shipping_source == "unknown",
            "url": offer_url,
            "outbound_url": outbound_url,
        }

        if is_stale_intraday:
            offer["exclude_reason"] = "stale_morning_cg"
            excluded.append(offer)
            continue

        if not in_stock:
            offer["exclude_reason"] = f"out_of_stock:{stock_text}"
            excluded.append(offer)
            continue

        sanity_err = check_price_sanity(price_eur, total_eur, component)
        if sanity_err:
            offer["exclude_reason"] = sanity_err
            excluded.append(offer)
            continue

        reason = is_excluded_offer(merchant, offer_name, trustpilot, policy, component)
        if reason:
            offer["exclude_reason"] = reason
            excluded.append(offer)
        else:
            reliable.append(offer)

    res: dict[str, Any] = {
        "source": "comparateur-gamer.fr",
        "url": url,
        "http_status": 200,
        "timestamp_label": ts_label,
        "timestamp_iso": ts_iso,
        "age_hours": age_hours,
        "stale_morning_cg": is_stale_intraday,
        "reliable_offers": reliable,
        "excluded_offers": excluded,
    }
    if parse_error:
        res["error"] = parse_error
    return res


def _is_product_type(item: dict[str, Any]) -> bool:
    t = item.get("@type")
    if isinstance(t, str):
        return t == "Product"
    if isinstance(t, list):
        return any(str(x) == "Product" for x in t)
    return False


def _walk_jsonld(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, list):
        for el in node:
            _walk_jsonld(el, out)
    elif isinstance(node, dict):
        if _is_product_type(node):
            out.append(node)
        graph = node.get("@graph")
        if graph is not None:
            _walk_jsonld(graph, out)


def extract_jsonld_products(page_html: str) -> list[dict[str, Any]]:
    products: list[dict[str, Any]] = []
    for block in re.findall(
        r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', page_html, re.S | re.I
    ):
        raw = block.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            continue
        _walk_jsonld(data, products)
    return products


def _select_best_jsonld_offer(offers_raw: Any) -> dict[str, Any]:
    if isinstance(offers_raw, dict):
        return offers_raw
    if not isinstance(offers_raw, list) or not offers_raw:
        return {}
    candidates = [o for o in offers_raw if isinstance(o, dict)]
    if not candidates:
        return {}

    def _offer_key(o: dict[str, Any]) -> tuple[int, int, float]:
        curr = str(o.get("priceCurrency") or "EUR").upper()
        is_eur = 0 if curr == "EUR" else 1
        avail = str(o.get("availability", "")).lower()
        is_instock = 0 if "instock" in avail else 1
        p = parse_euro(o.get("price") if o.get("price") is not None else o.get("lowPrice"))
        price_val = p if (p is not None and p > 0) else 1e12
        return (is_eur, is_instock, price_val)

    return sorted(candidates, key=_offer_key)[0]


def extract_shipping_from_offer(offer_obj: dict[str, Any], fallback: float) -> tuple[float, str]:
    sd = offer_obj.get("shippingDetails")
    if isinstance(sd, list) and sd:
        sd = sd[0]
    if isinstance(sd, dict):
        rate = sd.get("shippingRate")
        if isinstance(rate, dict):
            val = parse_euro(rate.get("value"))
            if val is not None:
                return val, "jsonld"
    return fallback, "default_policy"


def _extract_jsonld_ean(prod: dict[str, Any]) -> str | None:
    for key in ("gtin13", "gtin", "gtin14", "gtin12"):
        norm = normalize_ean13(prod.get(key))
        if norm:
            return norm
    return None


def _check_ean_match(page_ean: str | None, sku: dict[str, Any]) -> str | None:
    if not page_ean:
        return None
    allowed = set()
    primary_ean = normalize_ean13(sku.get("ean"))
    if primary_ean:
        allowed.add(primary_ean)
    for alt in sku.get("alt_eans") or []:
        norm = normalize_ean13(alt)
        if norm:
            allowed.add(norm)
    if allowed and page_ean not in allowed:
        expected = primary_ean or sorted(allowed)[0]
        return f"ean_mismatch:{page_ean}!={expected}"
    return None


def _retired_marker_offer(
    source_name: str, merchant_label: str, url: str, sku: dict[str, Any], now: datetime
) -> dict[str, Any]:
    return {
        "source": source_name,
        "source_timestamp": now.isoformat(),
        "source_timestamp_label": f"direct retired ({now.strftime('%d/%m %Hh%M')})",
        "source_age_hours": 0.0,
        "corroborated": True,
        "sku_label": sku["label"],
        "ean": sku.get("ean"),
        "keepa_asin": sku.get("keepa_asin"),
        "reference_only": bool(sku.get("reference_only", False)),
        "merchant": merchant_label,
        "trustpilot": None,
        "offer_name": sku["label"],
        "in_stock": False,
        "stock_tier": "out_of_stock",
        "stock_text": "Retiré",
        "price_eur": 0.0,
        "shipping_eur": 0.0,
        "total_eur": 0.0,
        "shipping_source": "retired",
        "url": url,
        "outbound_url": url,
        "exclude_reason": "retired_silent",
    }


def parse_direct_jsonld(
    source_name: str,
    merchant_label: str,
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
    fallback_shipping: float | None = None,
) -> dict[str, Any]:
    if fallback_shipping is None:
        fallback_shipping, _ = default_shipping_for(merchant_label, policy)

    products = extract_jsonld_products(page_html)
    if not products:
        if source_name == "alternate.fr" and sku.get("alternate_retired"):
            return {
                "source": source_name,
                "url": url,
                "http_status": 200,
                "timestamp_iso": now.isoformat(),
                "retired_silent": True,
                "reliable_offers": [],
                "excluded_offers": [_retired_marker_offer(source_name, merchant_label, url, sku, now)],
            }
        return {
            "source": source_name,
            "url": url,
            "http_status": 200,
            "error": "jsonld_product_not_found",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    prod = products[0]
    prod_name = str(prod.get("name", ""))
    offers_obj = _select_best_jsonld_offer(prod.get("offers", {}))
    raw_price = offers_obj.get("price") if offers_obj.get("price") is not None else offers_obj.get("lowPrice")
    price_eur = parse_euro(raw_price)
    currency = str(offers_obj.get("priceCurrency") or "").upper().strip()
    avail = str(offers_obj.get("availability", ""))
    in_stock = "instock" in avail.lower()
    shipping_eur, ship_src = extract_shipping_from_offer(offers_obj, fallback_shipping)

    sku_mismatch = None
    expected_id = re.search(r"/product/(\d+)", url)
    if source_name == "alternate.fr" and expected_id and prod.get("sku"):
        if str(prod.get("sku")) != expected_id.group(1):
            sku_mismatch = f"sku_mismatch:{prod.get('sku')}!={expected_id.group(1)}"

    page_ean = _extract_jsonld_ean(prod)
    ean_mismatch = _check_ean_match(page_ean, sku)

    reliable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []

    if price_eur is None:
        return {
            "source": source_name,
            "url": url,
            "http_status": 200,
            "error": "jsonld_price_missing",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    total_eur = round(price_eur + shipping_eur, 2)
    offer = {
        "source": source_name,
        "source_timestamp": now.isoformat(),
        "source_timestamp_label": f"direct HTTP 200 ({now.strftime('%d/%m %Hh%M')})",
        "source_age_hours": 0.0,
        "corroborated": True,
        "sku_label": sku["label"],
        "ean": sku.get("ean"),
        "keepa_asin": sku.get("keepa_asin"),
        "reference_only": bool(sku.get("reference_only", False)),
        "merchant": merchant_label,
        "trustpilot": None,
        "offer_name": prod_name,
        "in_stock": in_stock,
        "stock_tier": "immediate" if in_stock else "out_of_stock",
        "stock_text": "En stock" if in_stock else "Indisponible",
        "price_eur": round(price_eur, 2),
        "shipping_eur": round(shipping_eur, 2),
        "total_eur": total_eur,
        "shipping_source": ship_src,
        "shipping_unknown": False,
        "url": url,
        "outbound_url": url,
    }

    sanity_err = check_price_sanity(price_eur, total_eur, component)
    if currency and currency != "EUR":
        offer["exclude_reason"] = f"non_eur_currency:{currency}"
        excluded.append(offer)
    elif sku_mismatch:
        offer["exclude_reason"] = sku_mismatch
        excluded.append(offer)
    elif ean_mismatch:
        offer["exclude_reason"] = ean_mismatch
        excluded.append(offer)
    elif not in_stock:
        offer["exclude_reason"] = f"out_of_stock:{avail}"
        excluded.append(offer)
    elif sanity_err:
        offer["exclude_reason"] = sanity_err
        excluded.append(offer)
    else:
        reason = is_excluded_offer(merchant_label, prod_name, None, policy, component)
        if reason:
            offer["exclude_reason"] = reason
            excluded.append(offer)
        else:
            reliable.append(offer)

    return {
        "source": source_name,
        "url": url,
        "http_status": 200,
        "timestamp_iso": now.isoformat(),
        "reliable_offers": reliable,
        "excluded_offers": excluded,
    }


class CompumsaHTMLParser(HTMLParser):
    """Lightweight stdlib HTMLParser for Compumsa.eu ASP.NET product pages."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._h1_depth = 0
        self._price_depth = 0
        self._ean_depth = 0
        self._stock_depth = 0

        self.h1_parts: list[str] = []
        self.price_parts: list[str] = []
        self.ean_parts: list[str] = []
        self.stock_parts: list[str] = []
        self.stock_classes: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        el_id = attr_map.get("id", "")
        cls_tokens = {c.lower() for c in attr_map.get("class", "").split()}

        if t == "h1":
            self._h1_depth += 1
        elif self._h1_depth > 0:
            self._h1_depth += 1

        if el_id == "ContentPlaceHolderMain_LabelPrice":
            self._price_depth += 1
        elif self._price_depth > 0:
            self._price_depth += 1

        if el_id == "ContentPlaceHolderMain_LabelCodeEAN":
            self._ean_depth += 1
        elif self._ean_depth > 0:
            self._ean_depth += 1

        if el_id == "ContentPlaceHolderMain_LabelStock" or "stock-item" in cls_tokens:
            self._stock_depth += 1
            self.stock_classes.update(cls_tokens)
        elif self._stock_depth > 0:
            self._stock_depth += 1
            self.stock_classes.update(cls_tokens)

    def handle_endtag(self, tag: str) -> None:
        if self._h1_depth > 0:
            self._h1_depth -= 1
        if self._price_depth > 0:
            self._price_depth -= 1
        if self._ean_depth > 0:
            self._ean_depth -= 1
        if self._stock_depth > 0:
            self._stock_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._h1_depth > 0:
            self.h1_parts.append(data)
        if self._price_depth > 0:
            self.price_parts.append(data)
        if self._ean_depth > 0:
            self.ean_parts.append(data)
        if self._stock_depth > 0:
            self.stock_parts.append(data)

    @property
    def title(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.h1_parts)).strip()

    @property
    def price_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.price_parts)).strip()

    @property
    def ean_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.ean_parts)).strip()

    @property
    def stock_text(self) -> str:
        return re.sub(r"\s+", " ", "".join(self.stock_parts)).strip()


def parse_compumsa(
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Parse Compumsa.eu product HTML using stdlib HTMLParser."""
    parser = CompumsaHTMLParser()
    parser.feed(page_html)
    parser.close()

    price_eur = parse_euro(parser.price_text)
    if price_eur is None:
        return {
            "source": "compumsa.eu",
            "url": url,
            "http_status": 200,
            "error": "compumsa_price_not_found",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    prod_name = parser.title or sku["label"]
    stock_txt = parser.stock_text
    low_txt = stock_txt.lower()
    classes = parser.stock_classes

    has_bad = (
        "text-danger" in classes
        or any(
            w in low_txt
            for w in (
                "indisponible",
                "non disponible",
                "rupture",
                "épuisé",
                "epuise",
                "fin de vie",
                "délai inconnu",
                "delai inconnu",
                "précommande",
                "precommande",
            )
        )
    )
    if "text-success" in classes and not has_bad:
        in_stock = True
        stock_tier = "immediate"
        stock_label = stock_txt or "En stock"
    elif "text-warning" in classes and not has_bad:
        in_stock = True
        stock_tier = "supplier"
        stock_label = f"Fourn. {stock_txt}" if stock_txt else "Fourn. délai"
    else:
        in_stock = False
        stock_tier = "out_of_stock"
        stock_label = stock_txt or "Indisponible"

    page_ean = normalize_ean13(parser.ean_text)
    ean_mismatch = _check_ean_match(page_ean, sku)

    fallback, _ = default_shipping_for("Compumsa.eu", policy)
    if fallback == 0.0 and "compumsa.eu" not in {k.lower() for k in policy.get("default_shipping_eur", {})}:
        fallback = 6.45
    total_eur = round(price_eur + fallback, 2)

    offer = {
        "source": "compumsa.eu",
        "source_timestamp": now.isoformat(),
        "source_timestamp_label": f"direct HTTP 200 ({now.strftime('%d/%m %Hh%M')})",
        "source_age_hours": 0.0,
        "corroborated": True,
        "sku_label": sku["label"],
        "ean": sku.get("ean"),
        "keepa_asin": sku.get("keepa_asin"),
        "reference_only": bool(sku.get("reference_only", False)),
        "merchant": "Compumsa.eu",
        "trustpilot": None,
        "offer_name": prod_name,
        "in_stock": in_stock,
        "stock_tier": stock_tier,
        "stock_text": stock_label,
        "price_eur": round(price_eur, 2),
        "shipping_eur": round(fallback, 2),
        "total_eur": total_eur,
        "shipping_source": "default_policy",
        "shipping_unknown": False,
        "url": url,
        "outbound_url": url,
    }

    reliable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    sanity_err = check_price_sanity(price_eur, total_eur, component)
    if ean_mismatch:
        offer["exclude_reason"] = ean_mismatch
        excluded.append(offer)
    elif not in_stock:
        offer["exclude_reason"] = f"out_of_stock:{stock_txt or 'unknown'}"
        excluded.append(offer)
    elif sanity_err:
        offer["exclude_reason"] = sanity_err
        excluded.append(offer)
    else:
        reason = is_excluded_offer("Compumsa.eu", prod_name, None, policy, component)
        if reason:
            offer["exclude_reason"] = reason
            excluded.append(offer)
        else:
            reliable.append(offer)

    return {
        "source": "compumsa.eu",
        "url": url,
        "http_status": 200,
        "timestamp_iso": now.isoformat(),
        "reliable_offers": reliable,
        "excluded_offers": excluded,
    }


def _fmt_promo_num(val: float) -> str:
    if abs(val - round(val)) < 1e-6:
        return str(int(round(val)))
    return f"{val:.2f}".replace(".", ",")


def _discount_range_label(pcts: list[float], eurs: list[float]) -> tuple[str, str]:
    """Return (discount_label, human_amount_text) for aggregated promo amounts."""
    if eurs and not pcts:
        lo, hi = min(eurs), max(eurs)
        if abs(hi - lo) < 0.01:
            txt = f"{_fmt_promo_num(lo)} €"
        else:
            txt = f"{_fmt_promo_num(lo)} à {_fmt_promo_num(hi)} €"
        return f"-{txt}", txt
    if pcts:
        lo, hi = min(pcts), max(pcts)
        if abs(hi - lo) < 0.01:
            txt = f"{_fmt_promo_num(lo)} %"
        else:
            txt = f"{_fmt_promo_num(lo)} à {_fmt_promo_num(hi)} %"
        return f"-{txt}", txt
    return "", ""


def extract_promos_from_html(
    body: str, merchant: str = "TopAchat", url: str = ""
) -> list[dict[str, str]]:
    """Extract plausible uppercase promo codes from merchant HTML, rejecting French stopwords.

    Supports TopAchat, LDLC, and Materiel.net promo pages. Aggregates repeated codes
    (e.g. ISEKAI across multiple SKUs), strips legal/UI boilerplate, avoids mid-word truncation,
    and tags each promo with scope ('selection' | 'sitewide'), discount_label, merchant, and url.
    """
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", body, flags=re.S | re.I)
    text = strip_tags(text)

    pat = re.compile(
        r"(?i:code\s+promo(?:\s+(?:LDLC|Materiel\.net|TopAchat))?|avec\s+le\s+code|code\s*:)\s+([A-Z0-9][A-Z0-9_-]{2,19})\b"
    )
    tpl_pat = re.compile(r"TopAchat\s+t['’]offre\s+(.+?)\s+Pour\s+profiter", re.I | re.S)
    legal_pat = re.compile(r"\*?\s*ce\s+coupon\s+de\s+r[ée]duction\b.*$", re.I | re.S)
    ui_tail_pat = re.compile(
        r"\s*(?:D[ée]tails\s*(?:de\s+l['’]offre|›)|Comment\s+utiliser\s+un\s+code)\b.*$",
        re.I | re.S,
    )
    before_break_pat = re.compile(
        r"[!.?]\s+|\buniquement(?:\s*\([^)]*\))?\s+|d[ée]tails\s*(?:de\s+l['’]offre|›)\s+",
        re.I,
    )
    selection_pat = re.compile(r"produits?\s+ci-dessous|s[ée]lection", re.I)
    disc_pat = re.compile(
        r"-\s*(\d+(?:[.,]\d+)?)\s*(%|€)|(\d+(?:[.,]\d+)?)\s*(%|€)\s+de\s+(?:r[ée]duction|remise)",
        re.I,
    )
    amount_in_tpl_pat = re.compile(r"(\d+(?:[.,]\d+)?)\s*(%|€)")

    agg: dict[str, dict[str, Any]] = {}
    for m in pat.finditer(text):
        code_tok = m.group(1)
        if code_tok in PROMO_STOPWORDS:
            continue
        if not re.search(r"[A-Z]", code_tok):
            continue

        entry = agg.setdefault(
            code_tok,
            {
                "pcts": [],
                "eurs": [],
                "scopes": set(),
                "is_tpl": False,
                "fallback_snippet": "",
                "raw_tpl_offer": "",
            },
        )

        before = text[max(0, m.start() - 220) : m.start()]
        tpl_matches = list(tpl_pat.finditer(before))
        if tpl_matches:
            entry["is_tpl"] = True
            offer_raw = re.sub(r"\s+", " ", tpl_matches[-1].group(1)).strip()
            offer_raw = legal_pat.sub("", offer_raw).strip()
            if not entry["raw_tpl_offer"]:
                entry["raw_tpl_offer"] = offer_raw
            entry["scopes"].add("selection" if selection_pat.search(offer_raw) else "sitewide")
            for am in amount_in_tpl_pat.finditer(offer_raw):
                val = parse_euro(am.group(1))
                if val is None or val <= 0:
                    continue
                if am.group(2) == "%":
                    entry["pcts"].append(val)
                else:
                    entry["eurs"].append(val)
            continue

        # Generic promo context snapped to word/sentence boundaries
        start = max(0, m.start() - 125)
        end = min(len(text), m.end() + 90)
        if start > 0 and not text[start - 1].isspace():
            sp = text.find(" ", start, m.start())
            if sp != -1:
                start = sp + 1
        if end < len(text) and not text[end].isspace():
            sp = text.rfind(" ", m.end(), end)
            if sp != -1:
                end = sp

        before_code = text[start : m.start()]
        breaks = list(before_break_pat.finditer(before_code))
        if breaks:
            before_clean = before_code[breaks[-1].end() :]
        else:
            before_clean = before_code

        after_code = text[m.end() : end]
        after_clean = legal_pat.sub("", after_code)
        after_clean = ui_tail_pat.sub("", after_clean)
        tail_break = re.search(r"[!.?]\s+(?=[A-ZÀ-Ü])", after_clean)
        if tail_break:
            after_clean = after_clean[: tail_break.start() + 1]

        raw_ctx = re.sub(r"\s+", " ", before_clean + text[m.start() : m.end()] + after_clean).strip()
        raw_ctx = truncate_words(raw_ctx, 115)

        entry["scopes"].add("selection" if selection_pat.search(raw_ctx) else "sitewide")
        for dm in disc_pat.finditer(raw_ctx):
            num_s = dm.group(1) or dm.group(3)
            unit_s = (dm.group(2) or dm.group(4) or "").strip()
            val = parse_euro(num_s)
            if val is None or val <= 0:
                continue
            if "%" in unit_s:
                entry["pcts"].append(val)
            elif "€" in unit_s:
                entry["eurs"].append(val)
        if not entry["fallback_snippet"]:
            entry["fallback_snippet"] = raw_ctx

    results: list[dict[str, str]] = []
    for code_tok, info in agg.items():
        scope = "selection" if ("selection" in info["scopes"] and "sitewide" not in info["scopes"]) else "sitewide"
        discount_label, amt_txt = _discount_range_label(info["pcts"], info["eurs"])
        if info["is_tpl"]:
            if amt_txt:
                scope_desc = f"sélection produits {merchant}" if scope == "selection" else f"offre {merchant}"
                snippet = f"{amt_txt} de réduction immédiate ({scope_desc})"
            else:
                snippet = truncate_words(info["raw_tpl_offer"], 115)
        else:
            snippet = info["fallback_snippet"]
        results.append(
            {
                "code": code_tok,
                "snippet": snippet,
                "scope": scope,
                "discount_label": discount_label,
                "merchant": merchant,
                "url": url,
            }
        )
    return results


def extract_topachat_promos_from_html(body: str) -> list[dict[str, str]]:
    """Backward-compatible wrapper for TopAchat promo HTML extraction."""
    return extract_promos_from_html(body, merchant="TopAchat", url="")


def fetch_all_promos(promo_pages: dict[str, str]) -> dict[str, Any]:
    """Fetch promo codes across configured merchant promo pages in parallel."""
    items = [(k, str(u).strip()) for k, u in (promo_pages or {}).items() if u]
    if not items:
        return {"url": "", "http_status": 0, "codes_found": 0, "promos": [], "pages": []}

    def _fetch_one(pair: tuple[str, str]) -> tuple[dict[str, Any], list[dict[str, str]]]:
        key, page_url = pair
        merchant = PROMO_PAGE_MERCHANTS.get(key.lower(), normalize_merchant(key))
        code, body, err = curl_get(page_url, timeout=15)
        if code in (403, 503):
            return (
                {
                    "key": key,
                    "merchant": merchant,
                    "url": page_url,
                    "http_status": code,
                    "codes_found": 0,
                    "skipped_antibot": True,
                    "error": None,
                },
                [],
            )
        if code != 200:
            return (
                {
                    "key": key,
                    "merchant": merchant,
                    "url": page_url,
                    "http_status": code,
                    "codes_found": 0,
                    "skipped_antibot": False,
                    "error": err or f"HTTP {code}",
                },
                [],
            )
        found = extract_promos_from_html(body, merchant=merchant, url=page_url)
        return (
            {
                "key": key,
                "merchant": merchant,
                "url": page_url,
                "http_status": 200,
                "codes_found": len(found),
                "skipped_antibot": False,
                "error": None,
            },
            found,
        )

    pages_info: list[dict[str, Any]] = []
    all_promos: list[dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(items))) as pool:
        for p_info, found in pool.map(_fetch_one, items):
            pages_info.append(p_info)
            all_promos.extend(found)

    first_status = 200 if any(p["http_status"] == 200 for p in pages_info) else pages_info[0]["http_status"]
    primary_url = promo_pages.get("topachat") or items[0][1]
    return {
        "url": primary_url,
        "http_status": first_status,
        "codes_found": len(all_promos),
        "promos": all_promos,
        "pages": pages_info,
    }


def fetch_topachat_promos(url: str) -> dict[str, Any]:
    """Backward-compatible single-page promo fetcher for TopAchat."""
    res = fetch_all_promos({"topachat": url})
    p0 = res["pages"][0] if res["pages"] else {}
    return {
        "url": url,
        "http_status": p0.get("http_status", res["http_status"]),
        "error": p0.get("error"),
        "codes_found": res["codes_found"],
        "promos": res["promos"],
    }


def match_dealabs_component(title: str, comp: dict[str, Any]) -> bool:
    t = title.lower()
    if "exclude_keywords" in comp:
        for kw in comp.get("exclude_keywords") or []:
            if _matches_exclude_keyword(t, str(kw)):
                return False
    else:
        comp_name = comp.get("name", "").lower()
        notes = comp.get("notes", "").lower()
        if "b850" in comp_name and "micro-atx" in notes and re.search(r"\bb850m\b", t):
            return False
        if "non-rgb" in comp_name or "non-rgb" in notes:
            if _matches_exclude_keyword(t, "rgb"):
                return False

    req_all = comp.get("dealabs_require_all")
    if req_all:
        for group in req_all:
            if not any(term.lower() in t for term in group):
                return False
        return True

    kws = [k.lower() for k in comp.get("dealabs_keywords", [])]
    if not kws:
        return False
    if comp.get("category", "").lower() == "mémoire ram":
        return "ddr5" in t and "6000" in t and ("cl30" in t or "cas 30" in t) and ("32" in t or "2x16" in t)
    return any(k in t for k in kws)


def fetch_dealabs_rss(
    feeds: list[str],
    components: list[dict[str, Any]],
    policy: dict[str, Any],
    max_age_hours: int,
    now: datetime,
) -> dict[str, Any]:
    excluded_subs = [s.lower() for s in policy.get("excluded_substrings", [])]
    watching = [c for c in components if c.get("status", "watching") == "watching"]

    matches: list[dict[str, Any]] = []
    seen_links: set[str] = set()
    seen_titles: set[str] = set()
    feed_statuses: list[dict[str, Any]] = []

    def _get(u: str) -> tuple[str, int, str, str | None]:
        c, b, e = curl_get(u, timeout=12)
        return u, c, b, e

    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(_get, feeds))

    cutoff = now - timedelta(hours=max_age_hours)
    odr_pat = re.compile(
        r"\b(?:odr|remboursement|cashback|bundle|offert|jeu\s+offert|rabatt|aktion)\b", re.I
    )
    for url, code, body, err in results:
        region = "DE" if "mydealz.de" in url.lower() else "FR"
        status_entry = {"url": url, "region": region, "http_status": code, "matched": 0, "error": err}
        feed_statuses.append(status_entry)
        if code != 200 or not body:
            continue
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            status_entry["error"] = f"xml_parse:{exc}"
            continue

        for item in root.findall(".//item"):
            link = (item.findtext("link") or "").strip()
            title = (item.findtext("title") or "").strip()
            norm_title = re.sub(r"\s+", " ", title.lower())
            if not link or link in seen_links or norm_title in seen_titles:
                continue
            pub_raw = (item.findtext("pubDate") or "").strip()
            pub_dt = None
            if pub_raw:
                try:
                    pub_dt = email.utils.parsedate_to_datetime(pub_raw).astimezone(PARIS_TZ)
                except Exception:
                    pub_dt = None
            if pub_dt and pub_dt < cutoff:
                continue

            merchant_el = item.find("{http://www.pepper.com/rss/}merchant")
            if merchant_el is None:
                for child in item:
                    if child.tag.endswith("merchant"):
                        merchant_el = child
                        break
            merchant = merchant_el.attrib.get("name", "") if merchant_el is not None else ""
            price_raw = merchant_el.attrib.get("price", "") if merchant_el is not None else ""

            hay = f"{title} {merchant}".lower()
            if any(sub in hay for sub in excluded_subs):
                continue

            matched_comp_objs = [c for c in watching if match_dealabs_component(title, c)]
            if matched_comp_objs:
                matched_comps = [c["name"] for c in matched_comp_objs]
                seen_links.add(link)
                seen_titles.add(norm_title)
                status_entry["matched"] += 1

                norm_merch = normalize_merchant(merchant) if merchant else "inconnu"
                price_eur = parse_euro(price_raw)
                if price_eur is None:
                    tm_price = re.search(r"(\d{2,4}(?:[.,]\d{1,2})?)\s*€|€\s*(\d{2,4}(?:[.,]\d{1,2})?)", title)
                    if tm_price:
                        price_eur = parse_euro(tm_price.group(1) or tm_price.group(2))
                        if not price_raw and price_eur is not None:
                            price_raw = f"{price_eur:.2f} €".replace(".", ",")

                eff_merchant = norm_merch
                if norm_merch.lower() == "amazon":
                    eff_merchant = "Amazon.de" if region == "DE" else "Amazon.fr"
                est_ship, _ = default_shipping_for(eff_merchant, policy)
                estimated_total = round(price_eur + est_ship, 2) if price_eur is not None else None

                under_target_comps: list[str] = []
                if estimated_total is not None:
                    for mc in matched_comp_objs:
                        tgt = mc.get("target_price_eur")
                        if tgt is None:
                            continue
                        if check_price_sanity(price_eur, estimated_total, mc) is None and estimated_total <= float(tgt):
                            under_target_comps.append(mc["name"])

                matches.append(
                    {
                        "title": title,
                        "merchant": norm_merch,
                        "price_raw": price_raw,
                        "price_eur": price_eur,
                        "estimated_shipping_eur": round(est_ship, 2),
                        "estimated_total_eur": estimated_total,
                        "under_target": bool(under_target_comps),
                        "under_target_components": under_target_comps,
                        "published_iso": pub_dt.isoformat() if pub_dt else None,
                        "age_hours": round((now - pub_dt).total_seconds() / 3600.0, 2) if pub_dt else None,
                        "is_odr_or_bundle": bool(odr_pat.search(title)),
                        "feed_region": region,
                        "components": matched_comps,
                        "url": link,
                        "feed": url,
                    }
                )

    matches.sort(
        key=lambda x: (
            0 if x.get("under_target") else 1,
            x.get("age_hours") if x.get("age_hours") is not None else 999.0,
        )
    )
    return {"max_age_hours": max_age_hours, "feeds": feed_statuses, "matches": matches}


def fetch_one_target(
    task: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
    mode: str = "morning",
    controller: DomainFetchController | None = None,
) -> dict[str, Any]:
    url = task["url"]
    kind = task["kind"]
    sku = task["sku"]
    comp = task["component"]
    host = urlparse(url).netloc.lower()

    if controller is not None:
        tripped = controller.is_tripped(host)
        if tripped:
            return {
                "component": comp["name"],
                "sku_label": sku["label"],
                "source": kind,
                "domain": host,
                "url": url,
                "http_status": 0,
                "error": tripped,
                "error_kind": "network",
                "circuit_broken": True,
                "reliable_offers": [],
                "excluded_offers": [],
            }
        with controller.semaphore(host):
            tripped = controller.is_tripped(host)
            if tripped:
                return {
                    "component": comp["name"],
                    "sku_label": sku["label"],
                    "source": kind,
                    "domain": host,
                    "url": url,
                    "http_status": 0,
                    "error": tripped,
                    "error_kind": "network",
                    "circuit_broken": True,
                    "reliable_offers": [],
                    "excluded_offers": [],
                }
            code, body, err = curl_get(url, timeout=15)
            controller.record_result(host, code, err)
    else:
        code, body, err = curl_get(url, timeout=15)

    if code in (403, 503):
        return {
            "component": comp["name"],
            "sku_label": sku["label"],
            "source": kind,
            "domain": host,
            "url": url,
            "http_status": code,
            "skipped_antibot": True,
            "reliable_offers": [],
            "excluded_offers": [],
        }
    if kind == "alternate" and sku.get("alternate_retired") and code in (404, 410):
        return {
            "component": comp["name"],
            "sku_label": sku["label"],
            "source": "alternate.fr",
            "domain": host,
            "url": url,
            "http_status": code,
            "timestamp_iso": now.isoformat(),
            "retired_silent": True,
            "reliable_offers": [],
            "excluded_offers": [_retired_marker_offer("alternate.fr", "Alternate.fr", url, sku, now)],
        }
    if code != 200 or (err and code == 200):
        err_kind = "network" if (code == 0 or (err and code == 200) or code >= 500) else "http"
        return {
            "component": comp["name"],
            "sku_label": sku["label"],
            "source": kind,
            "domain": host,
            "url": url,
            "http_status": code,
            "error": err or f"HTTP {code}",
            "error_kind": err_kind,
            "reliable_offers": [],
            "excluded_offers": [],
        }

    if kind == "comparateur_gamer":
        res = parse_comparateur_gamer(url, body, sku, comp, policy, now, mode=mode)
    elif kind == "alternate":
        fallback, _ = default_shipping_for("Alternate.fr", policy)
        res = parse_direct_jsonld(
            "alternate.fr", "Alternate.fr", url, body, sku, comp, policy, now, fallback
        )
    elif kind == "infomax":
        fallback, _ = default_shipping_for("Infomax Paris", policy)
        res = parse_direct_jsonld(
            "infomaxparis.com", "Infomax Paris", url, body, sku, comp, policy, now, fallback
        )
    elif kind == "compumsa":
        res = parse_compumsa(url, body, sku, comp, policy, now)
    else:
        res = {"source": kind, "url": url, "http_status": code, "reliable_offers": [], "excluded_offers": []}

    res["component"] = comp["name"]
    res["sku_label"] = sku["label"]
    res["domain"] = host
    if res.get("error"):
        res["error_kind"] = "selector"
    return res


def _is_eligible_offer(off: dict[str, Any]) -> bool:
    return bool(off.get("in_stock", True)) and not off.get("exclude_reason")


def dedupe_freshness_wins(
    offers: list[dict[str, Any]], all_offers: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """Keep the freshest offer for each (sku_label, merchant) pair across ALL statuses.

    If a fresher direct HTTP 200 check marks an item OutOfStock/retired/excluded,
    it cancels any older cached in-stock offer from Comparateur-Gamer.
    """
    pool = all_offers if all_offers is not None else offers
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for off in pool:
        key = (off["sku_label"], off["merchant"].lower())
        existing = best.get(key)
        if not existing:
            best[key] = off
            continue
        dt_new = parse_iso_dt(off.get("source_timestamp"))
        dt_old = parse_iso_dt(existing.get("source_timestamp"))
        if dt_new > dt_old:
            best[key] = off
        elif dt_new == dt_old:
            new_ok = _is_eligible_offer(off)
            old_ok = _is_eligible_offer(existing)
            if new_ok and not old_ok:
                best[key] = off
            elif new_ok == old_ok and float(off.get("total_eur", 0)) < float(existing.get("total_eur", 0)):
                best[key] = off
    return [o for o in best.values() if _is_eligible_offer(o)]


def filter_indirect_comparator_outliers(
    primary_offers: list[dict[str, Any]], gap_pct: float = 18.0
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Quarantine cheapest comparateur-gamer.fr offers far below the 2nd merchant on the same SKU.

    Direct merchant HTTP 200 pages (alternate.fr, infomaxparis.com, compumsa.eu) are never removed,
    and single-merchant SKUs are never emptied.
    """
    if gap_pct <= 0 or not primary_offers:
        return list(primary_offers), []

    excluded_pairs: set[tuple[str, str]] = set()
    outliers: list[dict[str, Any]] = []

    by_sku: dict[str, list[dict[str, Any]]] = {}
    for off in primary_offers:
        by_sku.setdefault(str(off.get("sku_label", "")), []).append(off)

    for sku_label, sku_offers in by_sku.items():
        by_merchant: dict[str, dict[str, Any]] = {}
        for off in sku_offers:
            m_key = str(off.get("merchant", "")).lower()
            cur = by_merchant.get(m_key)
            if cur is None or float(off.get("total_eur", 0)) < float(cur.get("total_eur", 0)):
                by_merchant[m_key] = off

        ranked = sorted(by_merchant.values(), key=lambda o: float(o.get("total_eur", 0)))
        while len(ranked) >= 2:
            cand = ranked[0]
            nxt = ranked[1]
            if cand.get("source") != "comparateur-gamer.fr":
                break
            cand_total = float(cand.get("total_eur", 0))
            nxt_total = float(nxt.get("total_eur", 0))
            if nxt_total <= 0 or cand_total > nxt_total * (1.0 - gap_pct / 100.0):
                break
            gap = round((cand_total / nxt_total - 1.0) * 100.0, 1)
            annotated = dict(cand)
            annotated["corroborated"] = False
            annotated["suspect_outlier"] = True
            annotated["outlier_gap_pct"] = gap
            annotated["outlier_reference_merchant"] = nxt["merchant"]
            annotated["outlier_reference_total_eur"] = nxt["total_eur"]
            annotated["exclude_reason"] = f"indirect_comparator_outlier:{gap:.1f}%_vs_{nxt['merchant']}"
            outliers.append(annotated)
            excluded_pairs.add((sku_label, str(cand.get("merchant", "")).lower()))
            ranked.pop(0)

    if not excluded_pairs:
        return list(primary_offers), []

    kept = [
        o
        for o in primary_offers
        if (str(o.get("sku_label", "")), str(o.get("merchant", "")).lower()) not in excluded_pairs
    ]
    outliers.sort(key=lambda o: float(o.get("total_eur", 0)))
    return kept, outliers


def _first_sku_url(sku: dict[str, Any]) -> str:
    for k in ("comparateur_gamer", "alternate", "infomax", "compumsa", "idealo", "cybertek"):
        if sku.get(k):
            return str(sku[k])
    return ""


def build_variants_summary(
    primary_offers: list[dict[str, Any]], comp: dict[str, Any]
) -> list[dict[str, Any]]:
    """Compute best reliable offer per tracked SKU variant, plus out-of-stock tracked variants."""
    sku_list = comp.get("tracked_skus", [])
    sku_meta = {s["label"]: s for s in sku_list}
    by_sku: dict[str, list[dict[str, Any]]] = {}
    for off in primary_offers:
        by_sku.setdefault(off["sku_label"], []).append(off)

    rows: list[dict[str, Any]] = []
    for label, offs in by_sku.items():
        offs_sorted = sorted(offs, key=lambda o: o["total_eur"])
        best = offs_sorted[0]
        merchants = sorted({o["merchant"] for o in offs_sorted})
        meta = sku_meta.get(label, {})
        rows.append(
            {
                "sku_label": label,
                "ean": meta.get("ean") or best.get("ean"),
                "keepa_asin": meta.get("keepa_asin") or best.get("keepa_asin"),
                "in_stock": True,
                "best_total_eur": best["total_eur"],
                "price_eur": best["price_eur"],
                "shipping_eur": best["shipping_eur"],
                "merchant": best["merchant"],
                "source": best["source"],
                "url": best["url"],
                "stock_tier": best.get("stock_tier", "immediate"),
                "stock_text": best.get("stock_text", "En stock"),
                "in_stock_merchants_count": len(merchants),
            }
        )

    rows.sort(key=lambda r: r["best_total_eur"])
    cheapest = rows[0]["best_total_eur"] if rows else 0.0
    for r in rows:
        r["delta_vs_cheapest_eur"] = round(r["best_total_eur"] - cheapest, 2)

    seen_labels = set(by_sku.keys())
    for sku in sku_list:
        if sku.get("reference_only") or sku["label"] in seen_labels:
            continue
        rows.append(
            {
                "sku_label": sku["label"],
                "ean": sku.get("ean"),
                "keepa_asin": sku.get("keepa_asin"),
                "in_stock": False,
                "best_total_eur": None,
                "price_eur": None,
                "shipping_eur": None,
                "merchant": "—",
                "source": "—",
                "url": _first_sku_url(sku),
                "stock_tier": "out_of_stock",
                "stock_text": "Rupture",
                "in_stock_merchants_count": 0,
                "delta_vs_cheapest_eur": None,
            }
        )
    return rows


def parse_promo_rules(raw_rules: list[str] | None) -> dict[str, list[dict[str, Any]]]:
    """Parse repeatable --promo-rule specs supporting:
    - Percentage: 'TopAchat:0:5,500:6,1000:7'
    - Capped %:   'TopAchat:1000:7%:max100'
    - Fixed EUR:  'TopAchat:500:-40EUR' or 'TopAchat:500:-40€'
    """
    parsed: dict[str, list[dict[str, Any]]] = {}
    for raw in raw_rules or []:
        if ":" not in raw:
            continue
        merchant_raw, tiers_str = raw.split(":", 1)
        merchant = normalize_merchant(merchant_raw)
        tiers: list[dict[str, Any]] = []
        for chunk in tiers_str.split(","):
            parts = [p.strip() for p in chunk.strip().split(":") if p.strip()]
            if len(parts) < 2:
                continue
            try:
                min_eur = float(parts[0])
            except ValueError:
                continue
            disc_raw = parts[1].replace(" ", "")
            max_cap: float | None = None
            for extra in parts[2:]:
                mc = re.match(r"^max(\d+(?:[.,]\d+)?)$", extra.lower())
                if mc:
                    max_cap = float(mc.group(1).replace(",", "."))

            if re.match(r"^-\d+(?:[.,]\d+)?(?:eur|€)$", disc_raw.lower()):
                val = float(re.sub(r"[^0-9.,]", "", disc_raw).replace(",", "."))
                tiers.append({"min_eur": min_eur, "type": "fixed", "value": val, "max_eur": max_cap})
            else:
                val_str = disc_raw.rstrip("%").replace(",", ".")
                try:
                    pct = float(val_str)
                except ValueError:
                    continue
                tiers.append({"min_eur": min_eur, "type": "pct", "value": pct, "max_eur": max_cap})

        if tiers:
            tiers.sort(key=lambda x: x["min_eur"])
            parsed[merchant.lower()] = tiers
    return parsed


def _apply_promo_tiers(sum_products: float, tiers: list[dict[str, Any]]) -> tuple[float, float, str]:
    active = None
    for tier in tiers:
        if sum_products >= tier["min_eur"]:
            active = tier
    if not active:
        return 0.0, 0.0, ""
    if active["type"] == "fixed":
        disc = min(sum_products, float(active["value"]))
        if active.get("max_eur") is not None:
            disc = min(disc, float(active["max_eur"]))
        return 0.0, round(disc, 2), f"-{disc:.0f} €"
    pct = float(active["value"])
    disc = sum_products * (pct / 100.0)
    cap_txt = ""
    if active.get("max_eur") is not None:
        if disc > float(active["max_eur"]):
            disc = float(active["max_eur"])
            cap_txt = f" plaf. {disc:.0f} €"
    return pct, round(disc, 2), f"-{pct:.0f}%{cap_txt}"


def compute_cart_scenarios(
    components_data: dict[str, dict[str, Any]],
    mandatory_names: list[str],
    promo_rules: dict[str, list[dict[str, Any]]] | None = None,
    targets_by_comp: dict[str, float] | None = None,
    bundle_min_saving_pct: float = 10.0,
) -> list[dict[str, Any]]:
    """Compare best subset (>= 2 mandatory items) per merchant vs best individual totals & targets."""
    promo_rules = promo_rules or {}
    targets_by_comp = targets_by_comp or {}
    by_merchant: dict[str, dict[str, dict[str, Any]]] = {}
    best_individual: dict[str, dict[str, Any]] = {}

    for name in mandatory_names:
        entry = components_data.get(name, {})
        offers = entry.get("offers_primary", [])
        if not offers:
            continue
        best_individual[name] = offers[0]
        for off in offers:
            m = off["merchant"]
            cur = by_merchant.setdefault(m, {}).get(name)
            if cur is None or off["price_eur"] < cur["price_eur"]:
                by_merchant[m][name] = off

    scenarios: list[dict[str, Any]] = []
    for merchant, items in by_merchant.items():
        if len(items) < 2:
            continue
        ranked_names = sorted(
            items.keys(),
            key=lambda n: (items[n]["price_eur"] - best_individual[n]["total_eur"], n),
        )
        tiers = promo_rules.get(merchant.lower(), [])
        best_sc: dict[str, Any] | None = None

        for k in range(2, len(ranked_names) + 1):
            subset = sorted(ranked_names[:k])
            sum_products = sum(items[n]["price_eur"] for n in subset)
            single_shipping = max(items[n]["shipping_eur"] for n in subset)
            cart_total = round(sum_products + single_shipping, 2)
            ind_total = round(sum(best_individual[n]["total_eur"] for n in subset), 2)
            diff = round(cart_total - ind_total, 2)
            diff_pct = round((diff / ind_total) * 100.0, 2) if ind_total > 0 else 0.0

            promo_pct, promo_discount, promo_label = _apply_promo_tiers(sum_products, tiers)
            net_cart_total = round(cart_total - promo_discount, 2)
            net_delta = round(net_cart_total - ind_total, 2)
            net_delta_pct = round((net_delta / ind_total) * 100.0, 2) if ind_total > 0 else 0.0

            all_have_targets = all(targets_by_comp.get(n) is not None for n in subset)
            target_sum = round(sum(float(targets_by_comp[n]) for n in subset), 2) if all_have_targets else 0.0
            saving_vs_targets = round(target_sum - net_cart_total, 2) if all_have_targets else None
            saving_vs_targets_pct = (
                round((saving_vs_targets / target_sum) * 100.0, 2)
                if (all_have_targets and target_sum > 0 and saving_vs_targets is not None)
                else None
            )
            is_exceptional = bool(
                saving_vs_targets_pct is not None and saving_vs_targets_pct >= bundle_min_saving_pct
            )
            sample_url = items[subset[0]].get("outbound_url") or items[subset[0]].get("url") or ""

            sc = {
                "merchant": merchant,
                "item_count": len(subset),
                "components": subset,
                "cart_products_eur": round(sum_products, 2),
                "single_shipping_eur": round(single_shipping, 2),
                "cart_total_eur": cart_total,
                "best_individual_total_eur": ind_total,
                "delta_eur": diff,
                "delta_pct": diff_pct,
                "promo_pct": promo_pct,
                "promo_discount_eur": promo_discount,
                "promo_label": promo_label,
                "net_cart_total_eur": net_cart_total,
                "net_delta_eur": net_delta,
                "net_delta_pct": net_delta_pct,
                "target_sum_eur": target_sum if all_have_targets else None,
                "saving_vs_targets_eur": saving_vs_targets,
                "saving_vs_targets_pct": saving_vs_targets_pct,
                "is_exceptional_bundle": is_exceptional,
                "is_cheaper": net_delta < 0,
                "url": sample_url,
            }
            if best_sc is None or (sc["net_delta_eur"], -sc["item_count"]) < (
                best_sc["net_delta_eur"],
                -best_sc["item_count"],
            ):
                best_sc = sc

        if best_sc is not None:
            scenarios.append(best_sc)

    scenarios.sort(key=lambda s: (s["net_delta_eur"], -s["item_count"]))
    return scenarios[:8]


def build_parser_health(raw_results: list[dict[str, Any]]) -> dict[str, Any]:
    """Build structured parser health separating selector/HTTP issues from domain network outages."""
    ph_errors: list[dict[str, Any]] = []
    selector_errors: list[dict[str, Any]] = []
    http_errors: list[dict[str, Any]] = []
    network_errors: list[dict[str, Any]] = []
    domain_agg: dict[str, dict[str, Any]] = {}

    for r in raw_results:
        if not r.get("error"):
            continue
        domain = str(r.get("domain") or urlparse(str(r.get("url") or "")).netloc).lower()
        http_status = r.get("http_status", 0)
        err_kind = r.get("error_kind")
        if not err_kind:
            if http_status == 0 or (isinstance(http_status, int) and http_status >= 500):
                err_kind = "network"
            elif http_status == 200:
                err_kind = "selector"
            else:
                err_kind = "http"
        cb = bool(r.get("circuit_broken", False))
        entry = {
            "source": r["source"],
            "domain": domain,
            "component": r["component"],
            "sku_label": r["sku_label"],
            "http_status": http_status,
            "error": r["error"],
            "error_kind": err_kind,
            "circuit_broken": cb,
        }
        ph_errors.append(entry)
        if err_kind == "selector":
            selector_errors.append(entry)
        elif err_kind == "http":
            http_errors.append(entry)
        else:
            network_errors.append(entry)
            d_rec = domain_agg.setdefault(
                domain or str(r["source"]),
                {
                    "domain": domain or str(r["source"]),
                    "count": 0,
                    "circuit_broken_count": 0,
                    "sample_error": str(r["error"]),
                },
            )
            d_rec["count"] += 1
            if cb:
                d_rec["circuit_broken_count"] += 1

    network_domains = sorted(domain_agg.values(), key=lambda x: (-x["count"], x["domain"]))
    antibot_count = sum(1 for r in raw_results if r.get("skipped_antibot"))
    retired_count = sum(1 for r in raw_results if r.get("retired_silent"))
    stale_cg_total = sum(1 for r in raw_results if r.get("stale_morning_cg"))
    ok_count = len(raw_results) - antibot_count - retired_count - len(ph_errors)
    return {
        "total_targets": len(raw_results),
        "ok_count": ok_count,
        "antibot_skipped": antibot_count,
        "retired_silent": retired_count,
        "stale_morning_cg": stale_cg_total,
        "error_count": len(ph_errors),
        "errors": ph_errors,
        "selector_error_count": len(selector_errors),
        "selector_errors": selector_errors,
        "http_error_count": len(http_errors),
        "network_error_count": len(network_errors),
        "network_domains": network_domains,
        "circuit_broken_count": sum(1 for e in network_errors if e.get("circuit_broken")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch live PC component prices (Level 1 + promos + Dealabs/MyDealz).")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--mode", choices=["morning", "midday", "evening"], default="morning")
    parser.add_argument("--out", required=True)
    parser.add_argument("--include-dealabs", action="store_true")
    parser.add_argument("--dealabs-max-age", type=int, default=None)
    parser.add_argument("--include-promos", action="store_true")
    parser.add_argument(
        "--promo-rule",
        action="append",
        default=[],
        help="Optional tiered promo simulation e.g. 'TopAchat:0:5,500:6,1000:7' or 'TopAchat:500:-40EUR'",
    )
    parser.add_argument("--max-workers", type=int, default=8)
    parser.add_argument("--max-per-host", type=int, default=2)
    args = parser.parse_args()

    now = datetime.now(PARIS_TZ)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    policy = cfg.get("merchants_policy", {})
    rules = cfg.get("pricing_rules", {})
    crit_max_merchants = int(rules.get("critical_stock_max_merchants", 1))
    bundle_min_saving_pct = float(rules.get("bundle_min_saving_pct", 10))
    comparator_outlier_gap_pct = float(rules.get("comparator_outlier_gap_pct", 18.0))
    promo_rules = parse_promo_rules(args.promo_rule)

    tasks: list[dict[str, Any]] = []
    watching_components = [c for c in cfg["components"] if c.get("status", "watching") == "watching"]
    for comp in watching_components:
        for sku in comp.get("tracked_skus", []):
            for kind in ("comparateur_gamer", "alternate", "infomax", "compumsa"):
                u = sku.get(kind)
                if u:
                    tasks.append({"component": comp, "sku": sku, "kind": kind, "url": u})

    controller = DomainFetchController(max_per_host=args.max_per_host, breaker_threshold=2)
    raw_results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futs = [pool.submit(fetch_one_target, t, policy, now, args.mode, controller) for t in tasks]
        for fut in concurrent.futures.as_completed(futs):
            raw_results.append(fut.result())

    comp_map: dict[str, dict[str, Any]] = {}
    variants_snapshot: dict[str, Any] = {
        "date": now.strftime("%Y-%m-%d"),
        "fetched_at_iso": now.isoformat(),
        "components": {},
        "merchant_offers": {},
    }
    merchant_matrix_raw: dict[str, dict[str, dict[str, Any]]] = {}

    for comp in watching_components:
        name = comp["name"]
        comp_results = [r for r in raw_results if r["component"] == name]
        all_reliable: list[dict[str, Any]] = []
        all_excluded: list[dict[str, Any]] = []
        source_log: list[dict[str, Any]] = []
        stale_cg_count = 0
        for r in comp_results:
            all_reliable.extend(r.get("reliable_offers", []))
            all_excluded.extend(r.get("excluded_offers", []))
            if r.get("stale_morning_cg"):
                stale_cg_count += 1
            source_log.append(
                {
                    "source": r["source"],
                    "domain": r.get("domain"),
                    "sku_label": r["sku_label"],
                    "url": r["url"],
                    "http_status": r["http_status"],
                    "timestamp_label": r.get("timestamp_label"),
                    "timestamp_iso": r.get("timestamp_iso"),
                    "age_hours": r.get("age_hours"),
                    "skipped_antibot": r.get("skipped_antibot", False),
                    "retired_silent": r.get("retired_silent", False),
                    "stale_morning_cg": r.get("stale_morning_cg", False),
                    "error": r.get("error"),
                    "error_kind": r.get("error_kind"),
                    "circuit_broken": r.get("circuit_broken", False),
                    "reliable_count": len(r.get("reliable_offers", [])),
                    "excluded_count": len(r.get("excluded_offers", [])),
                }
            )

        non_stale_excluded = [o for o in all_excluded if o.get("exclude_reason") != "stale_morning_cg"]
        deduped = dedupe_freshness_wins(all_reliable, all_offers=all_reliable + non_stale_excluded)
        primary = sorted([o for o in deduped if not o.get("reference_only")], key=lambda o: o["total_eur"])
        primary, outlier_offers = filter_indirect_comparator_outliers(
            primary, gap_pct=comparator_outlier_gap_pct
        )
        reference = sorted([o for o in deduped if o.get("reference_only")], key=lambda o: o["total_eur"])

        for off in primary:
            m_name = off["merchant"]
            cur = merchant_matrix_raw.setdefault(m_name, {}).get(name)
            if cur is None or off["price_eur"] < cur["price_eur"]:
                merchant_matrix_raw[m_name][name] = {
                    "sku_label": off["sku_label"],
                    "price_eur": round(float(off["price_eur"]), 2),
                    "shipping_eur": round(float(off["shipping_eur"]), 2),
                    "total_eur": round(float(off["total_eur"]), 2),
                    "stock_tier": off.get("stock_tier", "immediate"),
                    "optional": bool(comp.get("optional", False)),
                    "url": off.get("url", ""),
                }

        unique_merchants = sorted({o["merchant"] for o in primary})
        top3 = [o["total_eur"] for o in primary[:3]]
        median_top3 = round(statistics.median(top3), 2) if top3 else None
        best_offer = primary[0] if primary else None
        immediate_offers = [o for o in primary if o.get("stock_tier", "immediate") == "immediate"]
        best_immediate_offer = immediate_offers[0] if immediate_offers else None
        v_summary = build_variants_summary(primary, comp)

        if args.mode in ("midday", "evening") and stale_cg_count > 0 and len(unique_merchants) <= crit_max_merchants:
            merch_count: int | None = None
            is_critical = False
        else:
            merch_count = len(unique_merchants)
            is_critical = merch_count <= crit_max_merchants

        variants_snapshot["components"][name] = {
            "category": comp["category"],
            "optional": bool(comp.get("optional", False)),
            "target_price_eur": comp.get("target_price_eur"),
            "variants": v_summary,
        }

        excluded_sorted = sorted(
            all_excluded,
            key=lambda o: (o.get("exclude_reason", ""), o.get("merchant", ""), o.get("sku_label", ""), o.get("total_eur", 0)),
        )

        comp_map[name] = {
            "category": comp["category"],
            "optional": bool(comp.get("optional", False)),
            "buy_group": comp.get("buy_group", "passif"),
            "target_price_eur": comp.get("target_price_eur"),
            "best_offer": best_offer,
            "best_immediate_offer": best_immediate_offer,
            "second_offer": primary[1] if len(primary) >= 2 else None,
            "variants_summary": v_summary,
            "offers_primary": primary,
            "offers_reference": reference,
            "unverified_outlier_offers": outlier_offers,
            "reliable_merchants": unique_merchants,
            "reliable_in_stock_count": merch_count,
            "stale_morning_cg_count": stale_cg_count,
            "critical_stock": is_critical,
            "median_top3_eur": median_top3,
            "excluded_offers_sample": excluded_sorted[:15],
            "sources": sorted(source_log, key=lambda s: (s["source"], s["sku_label"])),
        }

    variants_snapshot["merchant_offers"] = {
        m: dict(sorted(comps_d.items()))
        for m, comps_d in sorted(merchant_matrix_raw.items())
        if len(comps_d) >= 2
    }

    mandatory_comps = [c for c in watching_components if not c.get("optional", False)]
    mandatory_names = [c["name"] for c in mandatory_comps]
    targets_by_comp = {c["name"]: float(c["target_price_eur"]) for c in mandatory_comps}
    cart_scenarios = compute_cart_scenarios(
        comp_map,
        mandatory_names,
        promo_rules=promo_rules,
        targets_by_comp=targets_by_comp,
        bundle_min_saving_pct=bundle_min_saving_pct,
    )

    auto_bundle_offer = None
    exceptional = [s for s in cart_scenarios if s.get("is_exceptional_bundle")]
    if exceptional:
        b = exceptional[0]
        promo_txt = f" ({b['promo_label']})" if b.get("promo_label") else ""
        auto_bundle_offer = {
            "merchant": b["merchant"],
            "saving_pct": b["saving_vs_targets_pct"],
            "net_cart_total_eur": b["net_cart_total_eur"],
            "target_sum_eur": b["target_sum_eur"],
            "url": b.get("url", ""),
            "description": (
                f"Panier {b['merchant']} ({b['item_count']} pièces : {', '.join(b['components'])}) "
                f"à {b['net_cart_total_eur']:.2f} €{promo_txt} soit -{b['saving_vs_targets_pct']:.1f} % "
                f"vs cibles cumulées ({b['target_sum_eur']:.0f} €)."
            ),
        }

    promos = None
    if args.include_promos:
        promo_pages = cfg.get("promo_pages", {})
        if promo_pages:
            promos = fetch_all_promos(promo_pages)

    dealabs = None
    if args.include_dealabs:
        default_max_age = 24 if args.mode == "morning" else (6 if args.mode == "midday" else 12)
        max_age = args.dealabs_max_age if args.dealabs_max_age is not None else default_max_age
        feeds = list(cfg.get("dealabs_rss_feeds", [])) + list(cfg.get("mydealz_rss_feeds", []))
        dealabs = fetch_dealabs_rss(feeds, cfg["components"], policy, max_age, now)

    parser_health = build_parser_health(raw_results)
    ok_count = parser_health["ok_count"]
    antibot_count = parser_health["antibot_skipped"]
    retired_count = parser_health["retired_silent"]
    stale_cg_total = parser_health["stale_morning_cg"]

    payload = {
        "fetched_at_iso": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "mode": args.mode,
        "components": comp_map,
        "variants_snapshot": variants_snapshot,
        "cart_scenarios": cart_scenarios,
        "auto_bundle_offer": auto_bundle_offer,
        "parser_health": parser_health,
        "promos": promos,
        "dealabs": dealabs,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"=== Veille Live Fetch ({args.mode}) @ {now.strftime('%Y-%m-%d %H:%M:%S %Z')} ===")
    stale_txt = f" · {stale_cg_total} CG matin ignoré(s)" if stale_cg_total else ""
    net_dom_txt = (
        f" ({len(parser_health['network_domains'])} domaine(s) injoignable(s), "
        f"{parser_health['selector_error_count']} sélecteur, {parser_health['http_error_count']} HTTP)"
        if parser_health["error_count"]
        else ""
    )
    print(
        f"=== Santé parsers : {ok_count}/{len(raw_results)} OK · "
        f"{antibot_count} anti-bot · {retired_count} retiré(s){stale_txt} · {parser_health['error_count']} erreur(s){net_dom_txt} ==="
    )
    for dom in parser_health["network_domains"]:
        cb_txt = f", {dom['circuit_broken_count']} court-circuitée(s)" if dom["circuit_broken_count"] else ""
        print(f"    ! RESEAU {dom['domain']}: {dom['count']} fiche(s) en échec{cb_txt} ({dom['sample_error']})")
    for name in [c["name"] for c in watching_components]:
        info = comp_map[name]
        best = info["best_offer"]
        if best:
            crit = " [STOCK CRITIQUE]" if info["critical_stock"] else ""
            mc_txt = f"{info['reliable_in_stock_count']} marchand(s)" if info["reliable_in_stock_count"] is not None else "nb marchands non rafraîchi"
            print(
                f"- {name}: {best['total_eur']:.2f} € ({best['merchant']}, {best['sku_label']}, "
                f"{best['source']}, {mc_txt}){crit}"
            )
            imm = info.get("best_immediate_offer")
            if best.get("stock_tier") == "supplier" and imm:
                print(
                    f"    ↳ Stock immédiat : {imm['total_eur']:.2f} € ({imm['merchant']}, {imm['sku_label']})"
                )
        else:
            print(f"- {name}: AUCUNE OFFRE FRAÎCHE FIABLE EN STOCK")
        for out_off in info.get("unverified_outlier_offers") or []:
            print(
                f"    ⚠ Offre comparateur non corroborée "
                f"({out_off['outlier_gap_pct']:.1f} % vs {out_off['outlier_reference_merchant']} {out_off['outlier_reference_total_eur']:.2f} €) : "
                f"{out_off['merchant']} {out_off['total_eur']:.2f} € — à vérifier en direct"
            )
        for e in [s for s in info["sources"] if s.get("error") and s.get("error_kind") != "network"]:
            print(f"    ! ERR {e['source']} ({e['sku_label']}): HTTP {e['http_status']} {e['error']}")
        for sk in [s for s in info["sources"] if s.get("skipped_antibot")]:
            print(f"    ~ ANTIBOT {sk['source']} ({sk['sku_label']}): HTTP {sk['http_status']} (ignoré)")

    if auto_bundle_offer:
        print(f"=== OFFRE GROUPÉE EXCEPTIONNELLE : {auto_bundle_offer['description']} ===")
    if cart_scenarios:
        cheaper = [s for s in cart_scenarios if s["is_cheaper"]]
        print(f"=== Paniers multi-pièces même marchand ({len(cart_scenarios)} scénario(s), {len(cheaper)} gagnant(s)) ===")
        for sc in cart_scenarios[:5]:
            promo_txt = (
                f" [promo {sc['promo_label']} => {sc['net_cart_total_eur']:.2f} €, Δ {sc['net_delta_eur']:+.2f} €]"
                if sc.get("promo_discount_eur", 0) > 0
                else ""
            )
            print(
                f"  * {sc['merchant']} ({sc['item_count']} pièces : {', '.join(sc['components'])}): {sc['cart_total_eur']:.2f} € "
                f"vs {sc['best_individual_total_eur']:.2f} € (Δ {sc['delta_eur']:+.2f} €, {sc['delta_pct']:+.2f}%){promo_txt}"
            )
    if promos:
        pages_info = promos.get("pages") or []
        if pages_info:
            pg_parts = []
            for p in pages_info:
                tail = ", anti-bot" if p.get("skipped_antibot") else f": {p.get('codes_found', 0)}"
                pg_parts.append(f"{p['merchant']} (HTTP {p['http_status']}{tail})")
            print(f"=== Pages promo vérifiées : {', '.join(pg_parts)} ===")
        else:
            print(f"=== TopAchat /bon-plan (HTTP {promos['http_status']}): {promos.get('codes_found', 0)} code(s) ===")
        for p in promos.get("promos", [])[:8]:
            m_tag = f"[{p['merchant']}] " if p.get("merchant") else ""
            print(f"  * {m_tag}{p['code']}: {p['snippet'][:120]}")
    if dealabs:
        print(f"=== Dealabs FR + MyDealz DE RSS (< {dealabs['max_age_hours']}h): {len(dealabs['matches'])} match(es) ===")
        for m in dealabs["matches"][:8]:
            odr_tag = " [ODR/BUNDLE]" if m.get("is_odr_or_bundle") else ""
            tgt_tag = " [SOUS CIBLE !]" if m.get("under_target") else ""
            reg_tag = f"[{m.get('feed_region', 'FR')}]"
            est_txt = f" (est. {m['estimated_total_eur']:.2f} € livré)" if m.get("estimated_total_eur") is not None else ""
            print(f"  * {reg_tag}[{','.join(m['components'])}]{tgt_tag}{odr_tag} {m['title']} — {m['merchant']} {m['price_raw']}{est_txt}")

    print(f"JSON écrit: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
