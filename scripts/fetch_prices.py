#!/usr/bin/env python3
"""Fetch real-time Level 1 PC component prices, promo codes, and Dealabs RSS deals.

Pure Python 3.12 stdlib using curl (Infomax Paris rejects default Python urllib UA).
Supports Comparateur-Gamer, Alternate.fr, Infomax Paris, Compumsa.eu, TopAchat promos,
Dealabs RSS, multi-variant snapshots, and tiered promo-code cart simulation.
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
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

PARIS_TZ = ZoneInfo("Europe/Paris")
USER_AGENT = "Mozilla/5.0"

MERCHANT_ALIASES = {
    "alternate": "Alternate.fr",
    "alternate.fr": "Alternate.fr",
    "alternate gmbh": "Alternate.fr",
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
    "galaxus.fr": "Galaxus.fr",
    "compumsa": "Compumsa.eu",
    "compumsa.eu": "Compumsa.eu",
}


def normalize_merchant(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", html_lib.unescape(name or "")).strip()
    return MERCHANT_ALIASES.get(cleaned.lower(), cleaned)


def parse_euro(raw: str | float | int | None) -> float | None:
    """Parse EUR price supporting FR/EU thousands dots/spaces (2.067,90), US (1,570.90), and JSON floats (176.9)."""
    if raw is None:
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


def strip_tags(raw: str) -> str:
    txt = re.sub(r"<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html_lib.unescape(txt)).strip()


def curl_get(url: str, timeout: int = 15) -> tuple[int, str, str | None]:
    """Perform HTTP GET via curl; return (http_code, body, error)."""
    try:
        proc = subprocess.run(
            [
                "curl",
                "-sSL",
                "-w",
                "\n__HTTP_CODE__:%{http_code}",
                "-A",
                USER_AGENT,
                "--max-time",
                str(timeout),
                url,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout + 5,
        )
    except Exception as exc:
        return 0, "", str(exc)

    out = proc.stdout or ""
    marker = re.search(r"\n__HTTP_CODE__:(\d{3})\s*$", out)
    if marker:
        code = int(marker.group(1))
        body = out[: marker.start()]
    else:
        code = 0
        body = out
    err = proc.stderr.strip() if proc.returncode != 0 and not code else None
    return code, body, err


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

    comp_name = component.get("name", "").lower()
    notes = component.get("notes", "").lower()
    if "non-rgb" in comp_name or "non-rgb" in notes:
        cleaned = re.sub(r"non[\s-]*rgb|sans[\s-]*rgb", "", offer_name.lower())
        if re.search(r"\brgb\b", cleaned):
            return "component_mismatch:rgb_excluded"
    if "b850" in comp_name and "micro-atx" in notes and re.search(r"\bb850m\b", offer_name.lower()):
        return "component_mismatch:micro_atx_excluded"

    return None


def parse_comparateur_gamer(
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    ts_label, ts_iso = parse_cg_timestamp(page_html)
    age_hours = None
    if ts_iso:
        ts_dt = datetime.fromisoformat(ts_iso)
        age_hours = round((now - ts_dt).total_seconds() / 3600.0, 2)

    idx = page_html.find("<!-- PRICE TABLE -->")
    table_section = page_html[idx:] if idx != -1 else page_html
    m_table = re.search(r"<table[^>]*>(.*?)</table>", table_section, re.S)
    rows = re.findall(r"<tr[^>]*>(.*?)</tr>", m_table.group(1), re.S) if m_table else []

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
        if "gratuite" in ship_low or "offert" in ship_low or "tout inclus" in sub_low:
            shipping_eur = 0.0
            total_eur = price_main
            price_eur = price_main
            shipping_source = "free"
        elif re.search(r"\+\s*\d+(?:[.,]\d{1,2})?\s*€", ship_text):
            shipping_eur = parse_euro(ship_text) or 0.0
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

        offer = {
            "source": "comparateur-gamer.fr",
            "source_timestamp": ts_iso or now.isoformat(),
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
            "url": url,
            "outbound_url": outbound_url,
        }

        if not in_stock:
            offer["exclude_reason"] = f"out_of_stock:{stock_text}"
            excluded.append(offer)
            continue

        reason = is_excluded_offer(merchant, offer_name, trustpilot, policy, component)
        if reason:
            offer["exclude_reason"] = reason
            excluded.append(offer)
        else:
            reliable.append(offer)

    return {
        "source": "comparateur-gamer.fr",
        "url": url,
        "http_status": 200,
        "timestamp_label": ts_label,
        "timestamp_iso": ts_iso,
        "age_hours": age_hours,
        "reliable_offers": reliable,
        "excluded_offers": excluded,
    }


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
        items = data if isinstance(data, list) else [data]
        for item in items:
            if isinstance(item, dict) and item.get("@type") == "Product":
                products.append(item)
    return products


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


def parse_direct_jsonld(
    source_name: str,
    merchant_label: str,
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
    fallback_shipping: float,
) -> dict[str, Any]:
    products = extract_jsonld_products(page_html)
    if not products:
        if source_name == "alternate.fr" and sku.get("alternate_retired"):
            return {
                "source": source_name,
                "url": url,
                "http_status": 200,
                "retired_silent": True,
                "reliable_offers": [],
                "excluded_offers": [],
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
    offers_obj = prod.get("offers", {})
    if isinstance(offers_obj, list):
        offers_obj = offers_obj[0] if offers_obj else {}

    price_eur = parse_euro(offers_obj.get("price"))
    avail = str(offers_obj.get("availability", ""))
    in_stock = "instock" in avail.lower()
    shipping_eur, ship_src = extract_shipping_from_offer(offers_obj, fallback_shipping)

    sku_mismatch = None
    expected_id = re.search(r"/product/(\d+)", url)
    if source_name == "alternate.fr" and expected_id and prod.get("sku"):
        if str(prod.get("sku")) != expected_id.group(1):
            sku_mismatch = f"sku_mismatch:{prod.get('sku')}!={expected_id.group(1)}"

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
        "total_eur": round(price_eur + shipping_eur, 2),
        "shipping_source": ship_src,
        "url": url,
        "outbound_url": url,
    }

    if sku_mismatch:
        offer["exclude_reason"] = sku_mismatch
        excluded.append(offer)
    elif not in_stock:
        offer["exclude_reason"] = f"out_of_stock:{avail}"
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


def parse_compumsa(
    url: str,
    page_html: str,
    sku: dict[str, Any],
    component: dict[str, Any],
    policy: dict[str, Any],
    now: datetime,
) -> dict[str, Any]:
    """Parse Compumsa.eu product HTML (ASP.NET LabelPrice + stock-item)."""
    m_price = re.search(
        r'<span[^>]*id="ContentPlaceHolderMain_LabelPrice"[^>]*>([^<]+)<', page_html, re.I
    )
    price_eur = parse_euro(m_price.group(1)) if m_price else None
    if price_eur is None:
        return {
            "source": "compumsa.eu",
            "url": url,
            "http_status": 200,
            "error": "compumsa_price_not_found",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    m_h1 = re.search(r"<h1[^>]*>(.*?)</h1>", page_html, re.S | re.I)
    prod_name = strip_tags(m_h1.group(1)) if m_h1 else sku["label"]

    m_stock = re.search(r'class="stock-item"[^>]*>(.*?)</(?:div|p|td)>', page_html, re.S | re.I)
    stock_raw = m_stock.group(1) if m_stock else ""
    stock_txt = strip_tags(stock_raw)
    low_raw = stock_raw.lower()
    low_txt = stock_txt.lower()
    has_bad = (
        "text-danger" in low_raw
        or any(w in low_txt for w in ("indisponible", "rupture", "épuisé", "epuise", "fin de vie"))
    )
    if "text-success" in low_raw and not has_bad:
        in_stock = True
        stock_tier = "immediate"
        stock_label = stock_txt or "En stock"
    elif "text-warning" in low_raw and not has_bad:
        in_stock = True
        stock_tier = "supplier"
        stock_label = f"Fourn. {stock_txt}" if stock_txt else "Fourn. délai"
    else:
        in_stock = False
        stock_tier = "out_of_stock"
        stock_label = stock_txt or "Indisponible"

    fallback = float(policy.get("default_shipping_eur", {}).get("Compumsa.eu", 6.45))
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
        "total_eur": round(price_eur + fallback, 2),
        "shipping_source": "default_policy",
        "url": url,
        "outbound_url": url,
    }

    reliable: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    if not in_stock:
        offer["exclude_reason"] = f"out_of_stock:{stock_txt or 'unknown'}"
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


def fetch_topachat_promos(url: str) -> dict[str, Any]:
    code, body, err = curl_get(url, timeout=15)
    if code != 200:
        return {"url": url, "http_status": code, "error": err, "promos": []}

    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", body, flags=re.S | re.I)
    text = strip_tags(text)
    snippets = re.findall(
        r".{0,50}(?:code promo|avec le code)\s+[A-Z0-9_-]{3,20}.{0,110}",
        text,
        re.I,
    )
    seen_codes: dict[str, str] = {}
    for snip in snippets:
        clean = re.sub(r"\s+", " ", snip).strip()
        mc = re.search(r"(?:code promo|avec le code)\s+([A-Z0-9_-]{3,20})", clean, re.I)
        if not mc:
            continue
        promo_code = mc.group(1).upper()
        if promo_code in {"TOPA", "TOPACHAT", "REMISE", "COUPON", "DANS", "SUR"}:
            continue
        if promo_code not in seen_codes:
            seen_codes[promo_code] = clean

    return {
        "url": url,
        "http_status": 200,
        "codes_found": len(seen_codes),
        "promos": [{"code": k, "snippet": v} for k, v in seen_codes.items()],
    }


def match_dealabs_component(title: str, comp: dict[str, Any]) -> bool:
    t = title.lower()
    kws = [k.lower() for k in comp.get("dealabs_keywords", [])]
    if not kws:
        return False
    comp_name = comp.get("name", "").lower()
    notes = comp.get("notes", "").lower()
    if "b850" in comp_name and "micro-atx" in notes and re.search(r"\bb850m\b", t):
        return False
    if "non-rgb" in comp_name or "non-rgb" in notes:
        cleaned = re.sub(r"non[\s-]*rgb|sans[\s-]*rgb", "", t)
        if re.search(r"\brgb\b", cleaned):
            return False
    if comp.get("category", "").lower() == "mémoire ram":
        return "ddr5" in t and ("6000" in t or "cl30" in t or "cas 30" in t)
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
    odr_pat = re.compile(r"\b(?:odr|remboursement|cashback|bundle|offert|jeu\s+offert)\b", re.I)
    for url, code, body, err in results:
        status_entry = {"url": url, "http_status": code, "matched": 0, "error": err}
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

            matched_comps = [c["name"] for c in watching if match_dealabs_component(title, c)]
            if matched_comps:
                seen_links.add(link)
                seen_titles.add(norm_title)
                status_entry["matched"] += 1
                matches.append(
                    {
                        "title": title,
                        "merchant": normalize_merchant(merchant) if merchant else "inconnu",
                        "price_raw": price_raw,
                        "price_eur": parse_euro(price_raw),
                        "published_iso": pub_dt.isoformat() if pub_dt else None,
                        "age_hours": round((now - pub_dt).total_seconds() / 3600.0, 2) if pub_dt else None,
                        "is_odr_or_bundle": bool(odr_pat.search(title)),
                        "components": matched_comps,
                        "url": link,
                        "feed": url,
                    }
                )

    matches.sort(key=lambda x: x.get("age_hours") if x.get("age_hours") is not None else 999.0)
    return {"max_age_hours": max_age_hours, "feeds": feed_statuses, "matches": matches}


def fetch_one_target(
    task: dict[str, Any], policy: dict[str, Any], now: datetime
) -> dict[str, Any]:
    url = task["url"]
    kind = task["kind"]
    sku = task["sku"]
    comp = task["component"]

    code, body, err = curl_get(url, timeout=15)
    if code in (403, 503):
        return {
            "component": comp["name"],
            "sku_label": sku["label"],
            "source": kind,
            "url": url,
            "http_status": code,
            "skipped_antibot": True,
            "reliable_offers": [],
            "excluded_offers": [],
        }
    if code != 200:
        return {
            "component": comp["name"],
            "sku_label": sku["label"],
            "source": kind,
            "url": url,
            "http_status": code,
            "error": err or f"HTTP {code}",
            "reliable_offers": [],
            "excluded_offers": [],
        }

    if kind == "comparateur_gamer":
        res = parse_comparateur_gamer(url, body, sku, comp, policy, now)
    elif kind == "alternate":
        fallback = float(policy.get("default_shipping_eur", {}).get("Alternate.fr", 9.9))
        res = parse_direct_jsonld(
            "alternate.fr", "Alternate.fr", url, body, sku, comp, policy, now, fallback
        )
    elif kind == "infomax":
        fallback = float(policy.get("default_shipping_eur", {}).get("Infomax Paris", 11.9))
        res = parse_direct_jsonld(
            "infomaxparis.com", "Infomax Paris", url, body, sku, comp, policy, now, fallback
        )
    elif kind == "compumsa":
        res = parse_compumsa(url, body, sku, comp, policy, now)
    elif kind == "cybertek":
        res = {
            "source": "cybertek.fr",
            "url": url,
            "http_status": 200,
            "note": "direct_200_parsed_via_cg_or_browse",
            "reliable_offers": [],
            "excluded_offers": [],
        }
    else:
        res = {"source": kind, "url": url, "http_status": code, "reliable_offers": [], "excluded_offers": []}

    res["component"] = comp["name"]
    res["sku_label"] = sku["label"]
    return res


def dedupe_freshness_wins(offers: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep the freshest offer for each (sku_label, merchant) pair."""
    best: dict[tuple[str, str], dict[str, Any]] = {}
    for off in offers:
        key = (off["sku_label"], off["merchant"].lower())
        existing = best.get(key)
        if not existing:
            best[key] = off
            continue
        t_new = off.get("source_timestamp") or ""
        t_old = existing.get("source_timestamp") or ""
        if t_new > t_old:
            best[key] = off
        elif t_new == t_old and off["total_eur"] < existing["total_eur"]:
            best[key] = off
    return list(best.values())


def build_variants_summary(
    primary_offers: list[dict[str, Any]], comp: dict[str, Any]
) -> list[dict[str, Any]]:
    """Compute best reliable offer per tracked SKU variant for side-by-side comparison."""
    sku_meta = {s["label"]: s for s in comp.get("tracked_skus", [])}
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
    return rows


def parse_promo_rules(raw_rules: list[str] | None) -> dict[str, list[tuple[float, float]]]:
    """Parse repeatable --promo-rule 'Merchant:min1:pct1,min2:pct2' strings."""
    parsed: dict[str, list[tuple[float, float]]] = {}
    for raw in raw_rules or []:
        if ":" not in raw:
            continue
        merchant_raw, tiers_str = raw.split(":", 1)
        merchant = normalize_merchant(merchant_raw)
        tiers: list[tuple[float, float]] = []
        for chunk in tiers_str.split(","):
            parts = chunk.strip().split(":")
            if len(parts) != 2:
                continue
            try:
                tiers.append((float(parts[0]), float(parts[1])))
            except ValueError:
                continue
        if tiers:
            tiers.sort(key=lambda x: x[0])
            parsed[merchant.lower()] = tiers
    return parsed


def compute_cart_scenarios(
    components_data: dict[str, dict[str, Any]],
    mandatory_names: list[str],
    promo_rules: dict[str, list[tuple[float, float]]] | None = None,
) -> list[dict[str, Any]]:
    """Compare combining >= 2 mandatory components at a single merchant vs best individual totals."""
    promo_rules = promo_rules or {}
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
        names = sorted(items.keys())
        sum_products = sum(items[n]["price_eur"] for n in names)
        single_shipping = max(items[n]["shipping_eur"] for n in names)
        cart_total = round(sum_products + single_shipping, 2)
        ind_total = round(sum(best_individual[n]["total_eur"] for n in names), 2)
        diff = round(cart_total - ind_total, 2)
        diff_pct = round((diff / ind_total) * 100.0, 2) if ind_total > 0 else 0.0

        tiers = promo_rules.get(merchant.lower(), [])
        promo_pct = 0.0
        for min_eur, pct in tiers:
            if sum_products >= min_eur:
                promo_pct = pct
        promo_discount = round(sum_products * (promo_pct / 100.0), 2) if promo_pct > 0 else 0.0
        net_cart_total = round(cart_total - promo_discount, 2)
        net_delta = round(net_cart_total - ind_total, 2)
        net_delta_pct = round((net_delta / ind_total) * 100.0, 2) if ind_total > 0 else 0.0

        scenarios.append(
            {
                "merchant": merchant,
                "item_count": len(names),
                "components": names,
                "cart_products_eur": round(sum_products, 2),
                "single_shipping_eur": round(single_shipping, 2),
                "cart_total_eur": cart_total,
                "best_individual_total_eur": ind_total,
                "delta_eur": diff,
                "delta_pct": diff_pct,
                "promo_pct": promo_pct,
                "promo_discount_eur": promo_discount,
                "net_cart_total_eur": net_cart_total,
                "net_delta_eur": net_delta,
                "net_delta_pct": net_delta_pct,
                "is_cheaper": net_delta < 0,
            }
        )

    scenarios.sort(key=lambda s: (s["net_delta_eur"], -s["item_count"]))
    return scenarios[:8]


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch live PC component prices (Level 1 + promos + Dealabs).")
    parser.add_argument("--config", default="components.json")
    parser.add_argument("--mode", choices=["morning", "evening"], default="morning")
    parser.add_argument("--out", required=True)
    parser.add_argument("--include-dealabs", action="store_true")
    parser.add_argument("--include-promos", action="store_true")
    parser.add_argument(
        "--promo-rule",
        action="append",
        default=[],
        help="Optional tiered promo simulation e.g. 'TopAchat:0:5,500:6,1000:7'",
    )
    parser.add_argument("--max-workers", type=int, default=8)
    args = parser.parse_args()

    now = datetime.now(PARIS_TZ)
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    policy = cfg.get("merchants_policy", {})
    rules = cfg.get("pricing_rules", {})
    crit_max_merchants = int(rules.get("critical_stock_max_merchants", 1))
    promo_rules = parse_promo_rules(args.promo_rule)

    tasks: list[dict[str, Any]] = []
    watching_components = [c for c in cfg["components"] if c.get("status", "watching") == "watching"]
    for comp in watching_components:
        for sku in comp.get("tracked_skus", []):
            for kind in ("comparateur_gamer", "alternate", "infomax", "compumsa", "cybertek"):
                u = sku.get(kind)
                if u:
                    tasks.append({"component": comp, "sku": sku, "kind": kind, "url": u})

    raw_results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.max_workers) as pool:
        futs = [pool.submit(fetch_one_target, t, policy, now) for t in tasks]
        for fut in concurrent.futures.as_completed(futs):
            raw_results.append(fut.result())

    comp_map: dict[str, dict[str, Any]] = {}
    variants_snapshot: dict[str, Any] = {
        "date": now.strftime("%Y-%m-%d"),
        "fetched_at_iso": now.isoformat(),
        "components": {},
    }

    for comp in watching_components:
        name = comp["name"]
        comp_results = [r for r in raw_results if r["component"] == name]
        all_reliable: list[dict[str, Any]] = []
        all_excluded: list[dict[str, Any]] = []
        source_log: list[dict[str, Any]] = []
        for r in comp_results:
            all_reliable.extend(r.get("reliable_offers", []))
            all_excluded.extend(r.get("excluded_offers", []))
            source_log.append(
                {
                    "source": r["source"],
                    "sku_label": r["sku_label"],
                    "url": r["url"],
                    "http_status": r["http_status"],
                    "timestamp_label": r.get("timestamp_label"),
                    "timestamp_iso": r.get("timestamp_iso"),
                    "age_hours": r.get("age_hours"),
                    "skipped_antibot": r.get("skipped_antibot", False),
                    "retired_silent": r.get("retired_silent", False),
                    "error": r.get("error"),
                    "reliable_count": len(r.get("reliable_offers", [])),
                    "excluded_count": len(r.get("excluded_offers", [])),
                }
            )

        deduped = dedupe_freshness_wins(all_reliable)
        primary = sorted([o for o in deduped if not o.get("reference_only")], key=lambda o: o["total_eur"])
        reference = sorted([o for o in deduped if o.get("reference_only")], key=lambda o: o["total_eur"])

        unique_merchants = sorted({o["merchant"] for o in primary})
        top3 = [o["total_eur"] for o in primary[:3]]
        median_top3 = round(statistics.median(top3), 2) if top3 else None
        best_offer = primary[0] if primary else None
        v_summary = build_variants_summary(primary, comp)

        variants_snapshot["components"][name] = {
            "category": comp["category"],
            "optional": bool(comp.get("optional", False)),
            "target_price_eur": comp.get("target_price_eur"),
            "variants": v_summary,
        }

        comp_map[name] = {
            "category": comp["category"],
            "optional": bool(comp.get("optional", False)),
            "buy_group": comp.get("buy_group", "passif"),
            "target_price_eur": comp.get("target_price_eur"),
            "best_offer": best_offer,
            "second_offer": primary[1] if len(primary) >= 2 else None,
            "variants_summary": v_summary,
            "offers_primary": primary,
            "offers_reference": reference,
            "reliable_merchants": unique_merchants,
            "reliable_in_stock_count": len(unique_merchants),
            "critical_stock": len(unique_merchants) <= crit_max_merchants,
            "median_top3_eur": median_top3,
            "excluded_offers_sample": all_excluded[:15],
            "sources": sorted(source_log, key=lambda s: (s["source"], s["sku_label"])),
        }

    mandatory_names = [c["name"] for c in watching_components if not c.get("optional", False)]
    cart_scenarios = compute_cart_scenarios(comp_map, mandatory_names, promo_rules=promo_rules)

    promos = None
    if args.include_promos:
        topa_url = cfg.get("promo_pages", {}).get("topachat")
        if topa_url:
            promos = fetch_topachat_promos(topa_url)

    dealabs = None
    if args.include_dealabs:
        max_age = 24 if args.mode == "morning" else 12
        dealabs = fetch_dealabs_rss(
            cfg.get("dealabs_rss_feeds", []), cfg["components"], policy, max_age, now
        )

    ph_errors = [
        {
            "source": r["source"],
            "component": r["component"],
            "sku_label": r["sku_label"],
            "http_status": r["http_status"],
            "error": r["error"],
        }
        for r in raw_results
        if r.get("error")
    ]
    antibot_count = sum(1 for r in raw_results if r.get("skipped_antibot"))
    retired_count = sum(1 for r in raw_results if r.get("retired_silent"))
    ok_count = len(raw_results) - antibot_count - retired_count - len(ph_errors)
    parser_health = {
        "total_targets": len(raw_results),
        "ok_count": ok_count,
        "antibot_skipped": antibot_count,
        "retired_silent": retired_count,
        "error_count": len(ph_errors),
        "errors": ph_errors,
    }

    payload = {
        "fetched_at_iso": now.isoformat(),
        "date": now.strftime("%Y-%m-%d"),
        "mode": args.mode,
        "components": comp_map,
        "variants_snapshot": variants_snapshot,
        "cart_scenarios": cart_scenarios,
        "parser_health": parser_health,
        "promos": promos,
        "dealabs": dealabs,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    print(f"=== Veille Live Fetch ({args.mode}) @ {now.strftime('%Y-%m-%d %H:%M:%S %Z')} ===")
    print(
        f"=== Santé parsers : {ok_count}/{len(raw_results)} OK · "
        f"{antibot_count} anti-bot · {retired_count} retiré(s) · {len(ph_errors)} erreur(s) ==="
    )
    for name in [c["name"] for c in watching_components]:
        info = comp_map[name]
        best = info["best_offer"]
        if best:
            crit = " [STOCK CRITIQUE]" if info["critical_stock"] else ""
            print(
                f"- {name}: {best['total_eur']:.2f} € ({best['merchant']}, {best['sku_label']}, "
                f"{best['source']}, {info['reliable_in_stock_count']} marchand(s)){crit}"
            )
        else:
            print(f"- {name}: AUCUNE OFFRE FIABLE EN STOCK")
        errs = [s for s in info["sources"] if s.get("error")]
        for e in errs:
            print(f"    ! ERR {e['source']} ({e['sku_label']}): HTTP {e['http_status']} {e['error']}")
        skips = [s for s in info["sources"] if s.get("skipped_antibot")]
        for sk in skips:
            print(f"    ~ ANTIBOT {sk['source']} ({sk['sku_label']}): HTTP {sk['http_status']} (ignoré)")

    if cart_scenarios:
        cheaper = [s for s in cart_scenarios if s["is_cheaper"]]
        print(f"=== Paniers multi-pièces même marchand ({len(cart_scenarios)} scénario(s), {len(cheaper)} gagnant(s)) ===")
        for sc in cart_scenarios[:5]:
            promo_txt = f" [promo -{sc['promo_pct']:.0f}% => {sc['net_cart_total_eur']:.2f} €, Δ {sc['net_delta_eur']:+.2f} €]" if sc["promo_pct"] > 0 else ""
            print(
                f"  * {sc['merchant']} ({sc['item_count']} pièces): {sc['cart_total_eur']:.2f} € "
                f"vs {sc['best_individual_total_eur']:.2f} € (Δ {sc['delta_eur']:+.2f} €, {sc['delta_pct']:+.2f}%){promo_txt}"
            )
    if promos:
        print(f"=== TopAchat /bon-plan (HTTP {promos['http_status']}): {promos.get('codes_found', 0)} code(s) ===")
        for p in promos.get("promos", [])[:6]:
            print(f"  * {p['code']}: {p['snippet'][:120]}")
    if dealabs:
        print(f"=== Dealabs RSS (< {dealabs['max_age_hours']}h): {len(dealabs['matches'])} match(es) ===")
        for m in dealabs["matches"][:8]:
            odr_tag = " [ODR/BUNDLE]" if m.get("is_odr_or_bundle") else ""
            print(f"  * [{','.join(m['components'])}]{odr_tag} {m['title']} — {m['merchant']} {m['price_raw']}")

    print(f"JSON écrit: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
