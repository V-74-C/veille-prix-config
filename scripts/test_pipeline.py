#!/usr/bin/env python3
"""Offline stdlib unit tests for veille-prix-config scripts pipeline."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPTS_DIR.parent
sys.path.insert(0, str(SCRIPTS_DIR))

import common  # noqa: E402
import fetch_prices  # noqa: E402
import mark_purchased  # noqa: E402
import publish_veille  # noqa: E402
import update_and_render  # noqa: E402
import validate  # noqa: E402

PARIS_TZ = common.PARIS_TZ


def sample_policy() -> dict:
    return {
        "min_trustpilot": 3.5,
        "trustpilot_exempt_merchants": ["Amazon.fr", "Amazon.de"],
        "excluded_substrings": ["getgoods", "aliexpress", "joybuy", "reconditionn", "occasion", "vendeur tiers"],
        "default_shipping_eur": {"Amazon.fr": 0.0, "Compumsa.eu": 6.45, "Alternate.fr": 9.9, "Infomax Paris": 11.9},
    }


def make_test_cfg() -> dict:
    return {
        "currency": "EUR",
        "region": "FR",
        "pricing_rules": {
            "auto_update_targets": False,
            "window_days": 30,
            "target_discount_pct": 8,
            "min_days_for_rolling_avg": 7,
            "watch_margin_pct": 7,
            "watch_drop_7d_pct": 3,
            "critical_stock_max_merchants": 1,
            "critical_stock_max_units": 5,
            "bundle_min_saving_pct": 10,
        },
        "merchants_policy": sample_policy(),
        "active_odr": [
            {
                "component": "Boîtier Test",
                "label": "ODR Hiver",
                "amount_eur": 20,
                "valid_until": "2027-01-31",
            }
        ],
        "components": [
            {
                "name": "Boîtier Test",
                "category": "Boîtier",
                "status": "watching",
                "purchased": None,
                "buy_group": "passif",
                "optional": False,
                "market_avg_30d_eur": 200,
                "historical_low_eur": 190.0,
                "target_price_eur": 165,
                "max_price_eur": None,
                "tracked_skus": [],
            },
            {
                "name": "CPU Test",
                "category": "Processeur",
                "status": "watching",
                "purchased": None,
                "buy_group": "noyau_14j",
                "optional": False,
                "alternatives": ["Corsair RM850x Alias Sample"],
                "market_avg_30d_eur": 450,
                "historical_low_eur": 440.0,
                "target_price_eur": 395,
                "max_price_eur": None,
                "tracked_skus": [{"label": "Boxed", "mpn": "CPU-BOX-01", "ean": "0730143315289"}],
            },
        ],
    }


class TestVeillePipeline(unittest.TestCase):
    def test_common_helpers_and_corroboration(self) -> None:
        self.assertEqual(common.normalize_ean13("730143315289"), "0730143315289")
        self.assertEqual(common.normalize_ean13("0730143315289"), "0730143315289")
        self.assertEqual(common.normalize_ean13("00730143315289"), "0730143315289")
        self.assertIsNone(common.normalize_ean13("12345"))
        self.assertTrue(common.is_valid_iso_date("2026-12-31"))
        self.assertFalse(common.is_valid_iso_date("2026-02-31"))
        self.assertFalse(common.is_valid_iso_date("31/12/2026"))
        self.assertTrue(common.is_valid_http_url("https://example.com/a"))
        self.assertFalse(common.is_valid_http_url("javascript:alert(1)"))

        comp = {"target_price_eur": 400, "market_avg_30d_eur": 450}
        rules = {"auto_update_targets": False, "watch_margin_pct": 7, "watch_drop_7d_pct": 3}
        st_ok, _ = common.evaluate_status(395.0, comp, rules, 450.0, 450.0, True, corroborated=True)
        st_uncorr, r_uncorr = common.evaluate_status(395.0, comp, rules, 450.0, 450.0, True, corroborated=False)
        self.assertEqual(st_ok, "ACHETER")
        self.assertEqual(st_uncorr, "SURVEILLER")
        self.assertIn("corroborer", r_uncorr)

    def test_parse_euro_formats(self) -> None:
        self.assertEqual(fetch_prices.parse_euro("2.067,90 € TTC"), 2067.90)
        self.assertEqual(fetch_prices.parse_euro("1 570,90\xa0€"), 1570.90)
        self.assertEqual(fetch_prices.parse_euro("176.9"), 176.90)
        self.assertEqual(fetch_prices.parse_euro(176.9), 176.90)
        self.assertEqual(fetch_prices.parse_euro("1,570.90"), 1570.90)
        self.assertEqual(fetch_prices.parse_euro("1.200 €"), 1200.0)
        self.assertEqual(fetch_prices.parse_euro("444,90 €&nbsp;TTC"), 444.90)
        self.assertIsNone(fetch_prices.parse_euro("indisponible"))
        self.assertIsNone(fetch_prices.parse_euro(True))

    def test_parse_comparateur_gamer_shipping_silent_errors_and_intraday(self) -> None:
        now = datetime(2026, 12, 31, 14, 0, tzinfo=PARIS_TZ)
        html_ok = """
        <div>Prix mis à jour le <strong>31/12/2026 à 13h</strong></div>
        <!-- PRICE TABLE -->
        <table>
          <tr><th>Marchand</th><th>Nom</th><th>Stock</th><th>Livraison</th><th>Prix</th><th>Lien</th></tr>
          <tr>
            <td><img alt="Amazon.fr"><span>★ 1,6 · 19 000 avis</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>non communiquée</td>
            <td><div class="price-main">142,49 €</div><div class="price-ship">hors livraison</div></td>
            <td><a href="https://www.amazon.fr/dp/B0D9C1DT62">Go</a></td>
          </tr>
          <tr>
            <td><img alt="CDiscount"><span>★ 4,1</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>24h · +4,99 €</td>
            <td><div class="price-main">147,79 €</div><div class="price-ship">dont 142,80 € produit</div></td>
            <td><a href="https://example.com/cd">Go</a></td>
          </tr>
          <tr>
            <td><img alt="getgoods.com"><span>★ 2,7</span></td>
            <td><div class="offer-name">Corsair RM850x</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">110,00 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://example.com/bad">Go</a></td>
          </tr>
          <tr>
            <td><img alt="Fnac"><span>★ 4,0</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">10,00 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://example.com/aberrant">Go</a></td>
          </tr>
        </table>
        """
        comp_psu = {"name": "Alimentation 850W ATX 3.1", "market_avg_30d_eur": 150, "notes": "ATX 3.1"}
        sku = {"label": "RM850x", "ean": "840006667445"}
        res = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/test", html_ok, sku, comp_psu, sample_policy(), now, mode="midday"
        )
        self.assertIsNone(res.get("error"))
        self.assertFalse(res["stale_morning_cg"])
        by_m = {o["merchant"]: o for o in res["reliable_offers"]}
        self.assertEqual(set(by_m.keys()), {"Amazon.fr", "Cdiscount"})
        self.assertEqual(by_m["Cdiscount"]["shipping_eur"], 4.99)
        self.assertEqual(by_m["Cdiscount"]["price_eur"], 142.80)
        exc_reasons = [o["exclude_reason"] for o in res["excluded_offers"]]
        self.assertTrue(any("getgoods" in r for r in exc_reasons))
        self.assertTrue(any("suspect_aberrant_price" in r for r in exc_reasons))

        # Missing table -> explicit parser error
        res_missing = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/broken", "<html><body>oops</body></html>", sku, comp_psu, sample_policy(), now
        )
        self.assertEqual(res_missing.get("error"), "cg_table_missing")

        # Missing timestamp -> error, source_timestamp=None, corroborated=False
        html_nots = html_ok.replace("Prix mis à jour le <strong>31/12/2026 à 13h</strong>", "")
        res_nots = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/nots", html_nots, sku, comp_psu, sample_policy(), now, mode="morning"
        )
        self.assertEqual(res_nots.get("error"), "cg_timestamp_missing")
        self.assertIsNone(res_nots["reliable_offers"][0]["source_timestamp"])
        self.assertFalse(res_nots["reliable_offers"][0]["corroborated"])

        # Morning timestamp (09h) in midday mode -> stale_morning_cg
        html_am = html_ok.replace("31/12/2026 à 13h", "31/12/2026 à 09h")
        res_stale = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/am", html_am, sku, comp_psu, sample_policy(), now, mode="midday"
        )
        self.assertTrue(res_stale["stale_morning_cg"])
        self.assertEqual(res_stale["reliable_offers"], [])
        self.assertTrue(all(o["exclude_reason"] == "stale_morning_cg" for o in res_stale["excluded_offers"]))

    def test_parse_direct_jsonld_graph_aggregate_ean_and_retired(self) -> None:
        now = datetime(2026, 12, 31, 14, 0, tzinfo=PARIS_TZ)
        comp = {"name": "RTX 5070 Ti", "market_avg_30d_eur": 1500}
        sku = {"label": "MSI Ventus", "ean": "4711377301589"}

        html_graph = """
        <script type="application/ld+json">
        {
          "@context": "https://schema.org",
          "@graph": [{
            "@type": ["Product", "Thing"],
            "name": "MSI RTX 5070 Ti Ventus 3X",
            "sku": "100111973",
            "gtin13": "4711377301589",
            "offers": [
              {"@type": "Offer", "price": "1600.00", "priceCurrency": "EUR", "availability": "https://schema.org/InStock"},
              {"@type": "Offer", "price": "1499.00", "priceCurrency": "EUR", "availability": "https://schema.org/OutOfStock"},
              {"@type": "Offer", "price": "1540.00", "priceCurrency": "EUR", "availability": "https://schema.org/InStock"},
              {"@type": "Offer", "price": "1200.00", "priceCurrency": "USD", "availability": "https://schema.org/InStock"}
            ]
          }]
        }
        </script>
        """
        r = fetch_prices.parse_direct_jsonld(
            "alternate.fr",
            "Alternate.fr",
            "https://www.alternate.fr/MSI/RTX/html/product/100111973",
            html_graph,
            sku,
            comp,
            sample_policy(),
            now,
        )
        self.assertEqual(len(r["reliable_offers"]), 1)
        self.assertEqual(r["reliable_offers"][0]["price_eur"], 1540.0)
        self.assertEqual(r["reliable_offers"][0]["shipping_eur"], 9.9)

        # AggregateOffer + lowPrice
        html_agg = """
        <script type="application/ld+json">
        {"@type": "Product", "name": "GPU", "offers": {"@type": "AggregateOffer", "lowPrice": "1520.00", "priceCurrency": "EUR", "availability": "InStock"}}
        </script>
        """
        r_agg = fetch_prices.parse_direct_jsonld(
            "infomaxparis.com", "Infomax Paris", "https://infomaxparis.com/p", html_agg, sku, comp, sample_policy(), now
        )
        self.assertEqual(len(r_agg["reliable_offers"]), 1)
        self.assertEqual(r_agg["reliable_offers"][0]["total_eur"], 1531.9)

        # Non-EUR currency excluded
        html_usd = """
        <script type="application/ld+json">
        {"@type": "Product", "name": "GPU", "offers": {"price": "1500.00", "priceCurrency": "USD", "availability": "InStock"}}
        </script>
        """
        r_usd = fetch_prices.parse_direct_jsonld(
            "infomaxparis.com", "Infomax Paris", "https://infomaxparis.com/p", html_usd, sku, comp, sample_policy(), now
        )
        self.assertEqual(len(r_usd["reliable_offers"]), 0)
        self.assertIn("non_eur_currency", r_usd["excluded_offers"][0]["exclude_reason"])

        # EAN mismatch excluded
        html_bad_ean = """
        <script type="application/ld+json">
        {"@type": "Product", "name": "GPU", "gtin13": "9999999999999", "offers": {"price": "1500.00", "priceCurrency": "EUR", "availability": "InStock"}}
        </script>
        """
        r_ean = fetch_prices.parse_direct_jsonld(
            "infomaxparis.com", "Infomax Paris", "https://infomaxparis.com/p", html_bad_ean, sku, comp, sample_policy(), now
        )
        self.assertEqual(len(r_ean["reliable_offers"]), 0)
        self.assertIn("ean_mismatch", r_ean["excluded_offers"][0]["exclude_reason"])

        # alternate_retired HTTP 200 without JSON-LD and HTTP 404
        sku_ret = {"label": "Kraken", "alternate_retired": True}
        r_ret200 = fetch_prices.parse_direct_jsonld(
            "alternate.fr", "Alternate.fr", "https://www.alternate.fr/p/100074060", "<html>gone</html>", sku_ret, comp, sample_policy(), now
        )
        self.assertTrue(r_ret200["retired_silent"])
        self.assertEqual(r_ret200["excluded_offers"][0]["exclude_reason"], "retired_silent")

        with mock.patch.object(fetch_prices, "curl_get", return_value=(404, "not found", None)):
            r_ret404 = fetch_prices.fetch_one_target(
                {"component": comp, "sku": sku_ret, "kind": "alternate", "url": "https://www.alternate.fr/p/100074060"},
                sample_policy(),
                now,
            )
            self.assertTrue(r_ret404["retired_silent"])
            self.assertIsNone(r_ret404.get("error"))

    def test_parse_compumsa_htmlparser_and_ean(self) -> None:
        now = datetime(2026, 12, 31, 14, 0, tzinfo=PARIS_TZ)
        comp = {"name": "DDR5", "market_avg_30d_eur": 700}
        sku = {"label": "Kingston Fury Beast", "ean": "740617342994"}

        html_imm = """
        <h1>Kingston Fury Beast 32GB</h1>
        <span id="ContentPlaceHolderMain_LabelCodeEAN">0740617342994</span>
        <span id="ContentPlaceHolderMain_LabelStock" class="stock-item"><strong><Span class="text-success text-uppercase">en stock</span></strong></span>
        <span id="ContentPlaceHolderMain_LabelPrice" class="prix-item">649,90 €&nbsp;TTC</span>
        """
        r_imm = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/1", html_imm, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_imm["reliable_offers"]), 1)
        self.assertEqual(r_imm["reliable_offers"][0]["stock_tier"], "immediate")
        self.assertEqual(r_imm["reliable_offers"][0]["total_eur"], 656.35)

        html_unk = html_imm.replace("text-success", "text-warning").replace("en stock", "délai inconnu")
        r_unk = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/2", html_unk, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_unk["reliable_offers"]), 0)
        self.assertEqual(r_unk["excluded_offers"][0]["stock_tier"], "out_of_stock")

        html_bad_ean = html_imm.replace("0740617342994", "1234567890123")
        r_bad_ean = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/3", html_bad_ean, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_bad_ean["reliable_offers"]), 0)
        self.assertIn("ean_mismatch", r_bad_ean["excluded_offers"][0]["exclude_reason"])

    def test_dedupe_freshness_wins_cancels_stale_and_handles_tz(self) -> None:
        old_cg = {
            "sku_label": "GPU",
            "merchant": "Alternate.fr",
            "source_timestamp": "2026-12-31T09:00:00+01:00",
            "total_eur": 1500.0,
            "in_stock": True,
        }
        new_oos = {
            "sku_label": "GPU",
            "merchant": "Alternate.fr",
            "source_timestamp": "2026-12-31T14:00:00Z",  # 15:00 CET
            "total_eur": 1500.0,
            "in_stock": False,
            "exclude_reason": "out_of_stock:OutOfStock",
        }
        undated_cheap = {
            "sku_label": "GPU",
            "merchant": "Alternate.fr",
            "source_timestamp": None,
            "total_eur": 1200.0,
            "in_stock": True,
        }
        # Fresher OOS cancels older in-stock offer
        res = fetch_prices.dedupe_freshness_wins([], all_offers=[old_cg, new_oos, undated_cheap])
        self.assertEqual(res, [])

        # Dated offer beats undated cheaper offer
        res2 = fetch_prices.dedupe_freshness_wins([], all_offers=[old_cg, undated_cheap])
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0]["total_eur"], 1500.0)

    def test_exclude_keywords_dealabs_mydealz_and_promos(self) -> None:
        ram_comp = {
            "name": "32 Go DDR5",
            "category": "Mémoire RAM",
            "status": "watching",
            "exclude_keywords": ["rgb", "white", "64gb", "cl36", "cl40"],
            "dealabs_require_all": [["ddr5"], ["6000"], ["cl30", "cas 30"], ["32", "2x16"]],
        }
        self.assertTrue(fetch_prices.match_dealabs_component("Kingston Fury Beast 32GB (2x16GB) DDR5-6000 CL30", ram_comp))
        self.assertFalse(fetch_prices.match_dealabs_component("Corsair Vengeance 32GB DDR5-6000 CL36", ram_comp))
        self.assertFalse(fetch_prices.match_dealabs_component("G.Skill 32GB DDR5-6000 CL30 RGB", ram_comp))
        self.assertFalse(fetch_prices.match_dealabs_component("Crucial 64GB DDR5-6000 CL30", ram_comp))

        # Test Tower 600 Bumblebee allows 'Jaune/Noir'
        case_comp = {
            "name": "Tower 600 Bumblebee",
            "exclude_keywords": ["tower 300", "snow", "matcha", "white"],
            "dealabs_require_all": [["tower 600"], ["bumblebee", "jaune", "yellow", "gelb"]],
        }
        self.assertIsNone(fetch_prices.is_excluded_offer("Alternate.fr", "Thermaltake The Tower 600 Bumblebee (Jaune/Noir)", 4.2, sample_policy(), case_comp))
        self.assertIsNotNone(fetch_prices.is_excluded_offer("Alternate.fr", "Thermaltake The Tower 300 Bumblebee", 4.2, sample_policy(), case_comp))

        # Test Kraken non-RGB fans mentioning 'anneau RGB' on pump cap are NOT falsely excluded
        aio_comp = {"name": "NZXT Kraken Elite 360 (Noir, non-RGB)", "exclude_keywords": ["rgb", "white"]}
        self.assertIsNone(fetch_prices.is_excluded_offer("Cdiscount", "NZXT RL-KN36E-B2 Kraken Elite 360 - Ecran 2.72 et anneau RGB", 4.1, sample_policy(), aio_comp))
        self.assertIsNotNone(fetch_prices.is_excluded_offer("Cdiscount", "NZXT Kraken Elite 360 RGB Black", 4.1, sample_policy(), aio_comp))

        # Test alt_eans accepts EU EAN for PNY US UPC
        self.assertIsNone(fetch_prices._check_ean_match("4718006457334", {"ean": "751492794594", "alt_eans": ["4718006457334"]}))
        self.assertIsNotNone(fetch_prices._check_ean_match("9999999999999", {"ean": "751492794594", "alt_eans": ["4718006457334"]}))

        # TopAchat promo filter drops French stopwords
        html_promo = """
        <div>Profitez de notre code promo ACTIF sur tout le site !</div>
        <div>-7% dès 1000€ avec le code SOLDES7 jusqu'au 13/01</div>
        <div>Remise spéciale avec le code VALIDE maintenant</div>
        """
        promos = fetch_prices.extract_topachat_promos_from_html(html_promo)
        codes = [p["code"] for p in promos]
        self.assertEqual(codes, ["SOLDES7"])

        # Dealabs + MyDealz RSS XML
        now = datetime(2026, 12, 31, 15, 0, tzinfo=PARIS_TZ)
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:pepper="http://www.pepper.com/rss/">
          <channel>
            <item>
              <title>Kingston 32GB (2x16) DDR5-6000 CL30 Cashback Aktion</title>
              <link>https://www.mydealz.de/deals/test-1</link>
              <pubDate>Thu, 31 Dec 2026 14:00:00 +0100</pubDate>
              <pepper:merchant name="Alternate.de" price="599€" />
            </item>
          </channel>
        </rss>"""
        with mock.patch.object(fetch_prices, "curl_get", return_value=(200, rss_xml, None)):
            out = fetch_prices.fetch_dealabs_rss(
                ["https://www.mydealz.de/rss/gruppe/arbeitsspeicher"],
                [ram_comp],
                sample_policy(),
                6,
                now,
            )
            self.assertEqual(len(out["matches"]), 1)
            self.assertEqual(out["matches"][0]["feed_region"], "DE")
            self.assertTrue(out["matches"][0]["is_odr_or_bundle"])

    def test_cart_scenarios_best_subset_fixed_cap_and_bundle(self) -> None:
        # Overpriced GPU at TopAchat must NOT hide the winning CPU+RAM subset!
        promo_rules = fetch_prices.parse_promo_rules(["TopAchat:0:5,500:6,1000:7%:max100"])
        comps_data = {
            "CPU": {
                "offers_primary": [
                    {"merchant": "Galaxus.fr", "price_eur": 440.0, "shipping_eur": 0.0, "total_eur": 440.0},
                    {"merchant": "TopAchat", "price_eur": 450.0, "shipping_eur": 6.95, "total_eur": 456.95},
                ]
            },
            "RAM": {
                "offers_primary": [
                    {"merchant": "PCcomponentes", "price_eur": 700.0, "shipping_eur": 0.0, "total_eur": 700.0},
                    {"merchant": "TopAchat", "price_eur": 710.0, "shipping_eur": 6.95, "total_eur": 716.95},
                ]
            },
            "GPU": {
                "offers_primary": [
                    {"merchant": "Infomax Paris", "price_eur": 1500.0, "shipping_eur": 11.90, "total_eur": 1511.90},
                    {"merchant": "TopAchat", "price_eur": 1950.0, "shipping_eur": 6.95, "total_eur": 1956.95},
                ]
            },
        }
        scs = fetch_prices.compute_cart_scenarios(
            comps_data,
            ["CPU", "RAM", "GPU"],
            promo_rules=promo_rules,
            targets_by_comp={"CPU": 420.0, "RAM": 700.0, "GPU": 1460.0},
            bundle_min_saving_pct=10.0,
        )
        self.assertEqual(len(scs), 1)
        sc = scs[0]
        self.assertEqual(sc["components"], ["CPU", "RAM"])
        self.assertEqual(sc["promo_discount_eur"], 81.20)
        self.assertTrue(sc["is_cheaper"])

        # Fixed EUR discount rule & >= 10% exceptional bundle detection
        fixed_rules = fetch_prices.parse_promo_rules(["Alternate.fr:500:-150EUR"])
        scs_fix = fetch_prices.compute_cart_scenarios(
            {
                "CPU": {"offers_primary": [{"merchant": "Alternate.fr", "price_eur": 400.0, "shipping_eur": 9.9, "total_eur": 409.9}]},
                "RAM": {"offers_primary": [{"merchant": "Alternate.fr", "price_eur": 600.0, "shipping_eur": 9.9, "total_eur": 609.9}]},
            },
            ["CPU", "RAM"],
            promo_rules=fixed_rules,
            targets_by_comp={"CPU": 400.0, "RAM": 600.0},
            bundle_min_saving_pct=10.0,
        )
        self.assertEqual(scs_fix[0]["promo_discount_eur"], 150.0)
        self.assertTrue(scs_fix[0]["is_exceptional_bundle"])

    def test_update_render_override_meta_flash_churn_fallback_and_push(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            state_path = tdir / "last_run_state.json"
            var_path = tdir / "variants_latest.json"
            log_path = tdir / "runs_log.jsonl"

            cfg_path.write_text(json.dumps(make_test_cfg(), indent=2), encoding="utf-8")
            csv_lines = [
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock",
                *[
                    f"2026-12-{25 + i:02d},Boîtier Test,V1,190.10,9.90,200.00,Alternate.fr,https://www.alternate.fr/p/{i},true"
                    for i in range(6)
                ],
                *[
                    f"2026-12-{25 + i:02d},CPU Test,Boxed,440.00,0.00,440.00,Galaxus.fr,https://www.galaxus.fr/p/{i},true"
                    for i in range(6)
                ],
            ]
            csv_path.write_text("\n".join(csv_lines) + "\n", encoding="utf-8")
            dash_path.write_text(
                "<html><body><!-- VEILLE_EMBED_START -->\n"
                '<script id="veille-embed-data">window.__VEILLE_EMBED__ = null;</script>\n'
                "<!-- VEILLE_EMBED_END --></body></html>\n",
                encoding="utf-8",
            )

            # Day 7 morning: test override_best passed via --meta
            snap_m = tdir / "snap_m.json"
            snap_m.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2026-12-31T09:15:00+01:00",
                        "variants_snapshot": {"date": "2026-12-31", "components": {"Boîtier Test": {"category": "Boîtier", "variants": []}}},
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {"price_eur": 190.10, "shipping_eur": 9.90, "total_eur": 200.00, "merchant": "Alternate.fr", "sku_label": "V1", "url": "https://www.alternate.fr/p/7", "corroborated": True},
                                "reliable_in_stock_count": 1,
                            },
                            "CPU Test": {
                                "best_offer": {"price_eur": 440.00, "shipping_eur": 0.00, "total_eur": 440.00, "merchant": "Galaxus.fr", "sku_label": "Boxed", "url": "https://www.galaxus.fr/p/7", "corroborated": True},
                                "reliable_in_stock_count": 5,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            meta_m = tdir / "meta_m.json"
            meta_m.write_text(
                json.dumps(
                    {
                        "override_best": {
                            "Boîtier Test": {
                                "price_eur": 170.10,
                                "shipping_eur": 9.90,
                                "total_eur": 180.00,
                                "merchant": "Alternate.fr",
                                "sku_label": "V1</script>",
                                "url": "https://www.alternate.fr/p/ov",
                                "corroborated": True,
                            }
                        },
                        "stock_units": {"Boîtier Test": 5},
                    }
                ),
                encoding="utf-8",
            )

            res = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "morning", "--date", "2026-12-31",
                    "--snapshot", str(snap_m), "--meta", str(meta_m),
                ],
                capture_output=True, text=True, check=True,
            )
            out_m = json.loads(res.stdout)
            self.assertEqual(out_m["buy_count"], 0)
            self.assertTrue(out_m["log_written"])
            self.assertEqual(out_m["total_remaining_eur"], 620.0)  # 180 (override!) + 440
            self.assertIn("V1<\\/script>", dash_path.read_text(encoding="utf-8"))
            self.assertIn("Net ODR -20 € : 160,00 €", html_path.read_text(encoding="utf-8"))
            self.assertIn("runs_log.jsonl", " ".join(out_m["files_modified"]))

            # Evening calm with HIGHER Compumsa supplier offer: must NOT leak supplier badge, must NOT churn git!
            snap_calm = tdir / "snap_calm.json"
            snap_calm.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2026-12-31T18:30:00+01:00",
                        "variants_snapshot": {"date": "2026-12-31", "components": {"CPU Test": {"category": "Processeur", "variants": []}}},
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {"price_eur": 190.10, "shipping_eur": 9.90, "total_eur": 200.00, "merchant": "Alternate.fr", "sku_label": "V1", "url": "https://www.alternate.fr/p/7", "corroborated": True},
                                "reliable_in_stock_count": 1,
                            },
                            "CPU Test": {
                                "best_offer": {"price_eur": 445.00, "shipping_eur": 6.45, "total_eur": 451.45, "merchant": "Compumsa.eu", "sku_label": "Boxed", "url": "https://www.compumsa.eu/item/1", "stock_tier": "supplier", "stock_text": "Fourn. 3 à 6 jours", "corroborated": True},
                                "reliable_in_stock_count": 5,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            res_ev_calm = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2026-12-31",
                    "--snapshot", str(snap_calm),
                ],
                capture_output=True, text=True, check=True,
            )
            out_calm = json.loads(res_ev_calm.stdout)
            self.assertFalse(out_calm["alerte_soir"])
            self.assertEqual(out_calm["files_modified"], [])  # Zero git churn on calm flash!
            # stock_units preserved intra-day!
            self.assertEqual(json.loads(state_path.read_text(encoding="utf-8"))["stock_units"]["Boîtier Test"], 5)

            # Render-only with higher supplier offer must NOT leak supplier badge onto Galaxus row
            subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--mode", "morning", "--date", "2026-12-31", "--render-only", "--snapshot", str(snap_calm),
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertNotIn("Fourn. 3 à 6 jours", html_path.read_text(encoding="utf-8"))

            # Evening on a date with NO morning CSV row -> rattrapage without fake ACHETER badge!
            res_miss = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_calm),
                ],
                capture_output=True, text=True, check=True,
            )
            self.assertTrue(json.loads(res_miss.stdout)["alerte_soir"])
            miss_html = html_path.read_text(encoding="utf-8")
            self.assertIn("Rattrapage du jour", miss_html)
            self.assertNotIn("Commander →", miss_html)

            # Mark purchased by alias ('Corsair RM850x') -> ordered then received recalculating deadline!
            mark_purchased.main(
                [
                    "Corsair RM850x", "--status", "ordered", "--price", "415.00",
                    "--merchant", "top achat", "--date", "2026-12-20",
                    "--config", str(cfg_path), "--csv", str(csv_path), "--html", str(html_path),
                ]
            )
            c1 = json.loads(cfg_path.read_text(encoding="utf-8"))["components"][1]
            self.assertEqual(c1["purchased"]["merchant"], "TopAchat")
            self.assertEqual(c1["purchased"]["return_days"], 14)
            self.assertTrue(c1["purchased"]["return_deadline_estimated"])
            self.assertEqual(c1["purchased"]["return_deadline"], "2027-01-03")
            # Remaining component critical stock preserved during re-render! (1 merchant after cross-day reset of yesterday's stock_units)
            self.assertIn("1 seul marchand fiable en stock", html_path.read_text(encoding="utf-8"))

            mark_purchased.main(
                [
                    "CPU Test", "--status", "received", "--date", "2026-12-28",
                    "--warranty-months", "36", "--odr-claimed",
                    "--config", str(cfg_path), "--csv", str(csv_path), "--html", str(html_path),
                ]
            )
            c2 = json.loads(cfg_path.read_text(encoding="utf-8"))["components"][1]
            self.assertFalse(c2["purchased"]["return_deadline_estimated"])
            self.assertEqual(c2["purchased"]["return_deadline"], "2027-01-11")
            self.assertEqual(c2["purchased"]["warranty_months"], 36)
            self.assertTrue(c2["purchased"]["odr_claimed"])

    def test_send_push_notification_dual_channels(self) -> None:
        calls: list[tuple[str, bytes]] = []

        class _FakeResp:
            status = 204

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def _fake_urlopen(req, timeout=8):
            calls.append((req.full_url, req.data))
            return _FakeResp()

        with mock.patch.dict(
            "os.environ",
            {"VEILLE_NTFY_URL": "https://ntfy.example/topic", "VEILLE_WEBHOOK_URL": "https://hooks.example/wh"},
            clear=False,
        ), mock.patch.object(update_and_render.urllib.request, "urlopen", side_effect=_fake_urlopen):
            ok, detail = update_and_render.send_push_notification("Hello PC")
            self.assertTrue(ok)
            self.assertIn("ntfy HTTP 204", detail)
            self.assertIn("webhook HTTP 204", detail)
            self.assertEqual(len(calls), 2)
            wh_json = json.loads(calls[1][1].decode("utf-8"))
            self.assertEqual(wh_json["content"], "Hello PC")
            self.assertEqual(wh_json["text"], "Hello PC")

    def test_validate_negative_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            log_path = tdir / "runs_log.jsonl"

            cfg = make_test_cfg()
            cfg["components"][0]["buy_group"] = "invalid_lot"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

            # CRLF, invalid calendar date, price <= 0, empty variant
            csv_path.write_bytes(
                b"date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\r\n"
                b"2026-02-31,Bo\xc3\xaetier Test,,-5.00,0.00,-5.00,Amazon.fr,ftp://bad,true\r\n"
            )
            html_path.write_text("<html><script>x</script><iframe></iframe><div>NaN €</div><div>None</div></html>", encoding="utf-8")
            dash_path.write_text(
                '<!-- VEILLE_EMBED_START --><script id="veille-embed-data">window.__VEILLE_EMBED__ = {"components":{"currency":"EUR"},"csv":"stale"};</script><!-- VEILLE_EMBED_END -->',
                encoding="utf-8",
            )
            log_path.write_text("{not-json\n", encoding="utf-8")

            errs: list[str] = []
            loaded = validate.validate_config(cfg_path, errs)
            assert loaded is not None
            rows = validate.validate_csv(csv_path, loaded, errs)
            validate.validate_html(html_path, loaded, rows, errs)
            validate.validate_auxiliary_files(tdir, loaded, csv_path, errs)
            joined = "\n".join(errs)
            for expected in (
                "invalid_lot",
                "CRLF",
                "2026-02-31",
                "empty variant",
                "invalid URL",
                "price_eur must be > 0",
                "<script>",
                "<iframe>",
                "NaN €",
                "out of sync",
                "invalid JSONL",
            ):
                self.assertIn(expected, joined)

    def test_index_html_js_pure_functions_in_node(self) -> None:
        html_src = (REPO_DIR / "index.html").read_text(encoding="utf-8")
        blocks = re.findall(r"<script(?![^>]*src=)[^>]*>(.*?)</script>", html_src, re.S)
        self.assertGreaterEqual(len(blocks), 2)
        app_js = blocks[-1]

        test_driver = app_js + """
        const assert = require("node:assert");
        const compRam = {
          target_price_eur: 660,
          tracked_skus: [
            { label: "Corsair Vengeance", mpn: "CMK32GX5M2B6000Z30" },
            { label: "G.Skill Trident Z5 Neo", mpn: "F5-6000J3038F16GX2-TZ5N", keepa_asin: "B0BFCV7JZ8" }
          ]
        };
        // Must NOT leak G.Skill ASIN onto Corsair Vengeance!
        assert.strictEqual(findAsinForComponent(compRam, "Corsair Vengeance (CMK32GX5M2B6000Z30 / Noir)"), null);
        assert.strictEqual(findAsinForComponent(compRam, "G.Skill Trident Z5 Neo"), "B0BFCV7JZ8");
        assert.strictEqual(findAsinForComponent({ tracked_skus: [{ label: "Only", keepa_asin: "B000000001" }] }, "Unknown"), "B000000001");

        // evalStatus aligned with Python (watch margin + J-1 drop + 7d pullback + supplier + ODR)
        const rules = { watch_margin_pct: 7, watch_drop_7d_pct: 3, allow_supplier_for_buy: false };
        assert.strictEqual(evalStatus(650, compRam, rules).label, "ACHETER");
        assert.strictEqual(evalStatus(650, compRam, rules, null, null, "supplier").label, "SURVEILLER");
        assert.strictEqual(evalStatus(650, compRam, { ...rules, allow_supplier_for_buy: true }, null, null, "supplier").label, "ACHETER");
        assert.strictEqual(evalStatus(700, compRam, rules).label, "SURVEILLER");
        assert.strictEqual(evalStatus(800, compRam, rules, 850, 850).label, "SURVEILLER");
        assert.strictEqual(evalStatus(800, compRam, rules, 800, 805).label, "ATTENDRE");
        assert.strictEqual(evalStatus(720, compRam, rules, 720, 720, "immediate", { amount_eur: 60 }).label, "SURVEILLER");

        // buildMerchantCartMap prefers merchant_offers and unlocks non-#1 merchants
        const simCfg = {
          components: [
            { name: "CPU", status: "watching", optional: false, buy_group: "noyau_14j", target_price_eur: 400 },
            { name: "RAM", status: "watching", optional: false, buy_group: "noyau_14j", target_price_eur: 650 },
            { name: "GPU", status: "watching", optional: false, buy_group: "gpu", target_price_eur: 1460 }
          ]
        };
        const simVars = {
          components: {
            CPU: { variants: [{ in_stock: true, merchant: "Galaxus.fr", price_eur: 440, shipping_eur: 0, best_total_eur: 440 }] },
            RAM: { variants: [{ in_stock: true, merchant: "Compumsa.eu", price_eur: 650, shipping_eur: 6.45, best_total_eur: 656.45 }] }
          },
          merchant_offers: {
            TopAchat: {
              CPU: { price_eur: 460, shipping_eur: 6.95, total_eur: 466.95, stock_tier: "immediate", optional: false },
              RAM: { price_eur: 700, shipping_eur: 6.95, total_eur: 706.95, stock_tier: "immediate", optional: false },
              GPU: { price_eur: 1900, shipping_eur: 6.95, total_eur: 1906.95, stock_tier: "immediate", optional: false }
            }
          }
        };
        const cartMap = buildMerchantCartMap(simCfg, simVars);
        assert.deepStrictEqual(cartMap.merchants, ["TopAchat"]);
        const simRes = computeSimulatedCart(
          { CPU: cartMap.byMerchant.TopAchat.CPU, RAM: cartMap.byMerchant.TopAchat.RAM },
          cartMap.bestByComp,
          simCfg.components,
          10,
          "pct",
          100
        );
        assert.strictEqual(simRes.prodSum, 1160);
        assert.strictEqual(simRes.discEur, 100);
        assert.strictEqual(simRes.capped, true);
        assert.strictEqual(simRes.netTotal, 1066.95);
        assert.strictEqual(simRes.indSum, 1096.45);
        assert.strictEqual(simRes.deltaInd, -29.5);
        const bestSub = findBestCartSubset(cartMap.byMerchant.TopAchat, cartMap.bestByComp, simCfg.components, 10, "pct", 100);
        assert.strictEqual(bestSub.itemCount, 2);

        // parseCsv handles quoted commas
        const parsed = parseCsv('date,component,price_eur,shipping_eur,total_eur\\n2026-12-31,"NZXT (Noir, non-RGB)",240.00,0.00,240.00');
        assert.strictEqual(parsed.length, 1);
        assert.strictEqual(parsed[0].component, "NZXT (Noir, non-RGB)");
        assert.strictEqual(parsed[0].total_eur, 240);
        assert.strictEqual(safeUrl("javascript:alert(1)"), "#");
        assert.strictEqual(escHtml("a'b<c"), "a&#x27;b&lt;c");
        console.log("NODE_JS_PURE_TESTS_OK");
        """
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8") as f:
            f.write(test_driver)
            f.flush()
            proc = subprocess.run(["node", f.name], capture_output=True, text=True, check=True)
            self.assertIn("NODE_JS_PURE_TESTS_OK", proc.stdout)

    def test_email_readability_promos_min_gating_and_layout(self) -> None:
        # 1. Word-boundary truncation never cuts mid-word
        self.assertEqual(common.truncate_words("hello world example sentence", 18), "hello world…")
        self.assertEqual(common.truncate_words("short text", 30), "short text")

        # 2. TopAchat real template aggregation, boilerplate removal, and scope tagging
        real_topachat_html = """
        <div>TopAchat t'offre 30 % de réduction immédiate sur les produits ci-dessous
        Pour profiter de cette réduction de 30 %, il suffit d'entrer le code promo CHIBI dans ton panier
        *Ce coupon de réduction est utilisable sur les commandes sur le site uniquement</div>
        <div>TopAchat t'offre 15.00 € de réduction immédiate sur le produit ci-dessous
        Pour profiter de cette réduction de 15.00 €, il suffit d'entrer le code promo ISEKAI dans ton panier
        *Ce coupon de réduction est utilisable sur les commandes sur le site uniquement</div>
        <div>TopAchat t'offre 50.00 € de réduction immédiate sur le produit ci-dessous
        Pour profiter de cette réduction de 50.00 €, il suffit d'entrer le code promo ISEKAI dans ton panier
        *Ce coupon de réduction est utilisable sur les commandes sur le site uniquement</div>
        <div>-7% dès 1000€ avec le code SOLDES7 jusqu'au 13/01</div>
        """
        promos = fetch_prices.extract_topachat_promos_from_html(real_topachat_html)
        by_code = {p["code"]: p for p in promos}
        self.assertEqual(set(by_code.keys()), {"CHIBI", "ISEKAI", "SOLDES7"})
        self.assertEqual(by_code["CHIBI"]["scope"], "selection")
        self.assertEqual(by_code["CHIBI"]["discount_label"], "-30 %")
        self.assertNotIn("est util", by_code["CHIBI"]["snippet"])
        self.assertNotIn("tte réduction", by_code["CHIBI"]["snippet"])
        self.assertEqual(by_code["ISEKAI"]["scope"], "selection")
        self.assertEqual(by_code["ISEKAI"]["discount_label"], "-15 à 50 €")
        self.assertEqual(by_code["SOLDES7"]["scope"], "sitewide")
        self.assertEqual(by_code["SOLDES7"]["discount_label"], "-7 %")

        # 3. render_html layout invariants: smart MIN gating, total row, optimizations below main table, validate KPI regex
        cfg = make_test_cfg()
        items = [
            {
                "comp": cfg["components"][0],
                "row": {
                    "component": "Boîtier Test",
                    "variant": "V1",
                    "price_eur": "180.10",
                    "shipping_eur": "9.90",
                    "total_eur": "190.00",
                    "merchant": "Alternate.fr",
                    "url": "https://www.alternate.fr/p/1",
                },
                "prev_total": 190.0,
                "rolling_max_7d": 190.0,
                "status": "ATTENDRE",
                "status_reason": "+15,2 % vs cible",
                "critical_stock": False,
                "critical_reason": "",
                "reliable_in_stock_count": 3,
                "stock_units": None,
                "stock_tier": "immediate",
                "stock_text": "En stock",
                "variant_changed": False,
                "short_note": "Alternate.fr (+9,90 € port FR).",
                "active_odr": None,
                "triggered_evening": False,
                "is_new_buy": False,
                "is_new_low": False,
            },
            {
                "comp": cfg["components"][1],
                "row": {
                    "component": "CPU Test",
                    "variant": "Boxed",
                    "price_eur": "430.00",
                    "shipping_eur": "0.00",
                    "total_eur": "430.00",
                    "merchant": "Galaxus.fr",
                    "url": "https://www.galaxus.fr/p/2",
                },
                "prev_total": 440.0,
                "rolling_max_7d": 440.0,
                "status": "SURVEILLER",
                "status_reason": "nouveau min",
                "critical_stock": False,
                "critical_reason": "",
                "reliable_in_stock_count": 5,
                "stock_units": None,
                "stock_tier": "immediate",
                "stock_text": "En stock",
                "variant_changed": False,
                "short_note": "Baisse récente.",
                "active_odr": None,
                "triggered_evening": False,
                "is_new_buy": False,
                "is_new_low": True,
            },
        ]
        meta = {
            "promos": {"url": "https://www.topachat.com/bon-plan", "promos": promos},
            "cart_scenarios": [
                {
                    "merchant": "Compumsa.eu",
                    "item_count": 2,
                    "components": ["Boîtier Test", "CPU Test"],
                    "cart_total_eur": 610.0,
                    "net_cart_total_eur": 610.0,
                    "best_individual_total_eur": 620.0,
                    "delta_eur": -10.0,
                    "net_delta_eur": -10.0,
                    "is_cheaper": True,
                }
            ],
            "dealabs": {
                "matches": [
                    {
                        "title": "AMD Ryzen 7 9800X3D boxed super longue description pour vérifier la troncature propre sans couper un mot important",
                        "merchant": "Amazon.de",
                        "price_raw": "409 €",
                        "feed_region": "DE",
                        "is_odr_or_bundle": False,
                        "url": "https://www.mydealz.de/deals/test",
                    }
                ]
            },
        }
        # Init phase (days_count=4 < 7): no '= MIN' spam on tied row; 'NOUVEAU MIN' on real new low
        html_init = update_and_render.render_html(
            cfg, "morning", "2026-12-31", items, [], 630.0, 4, meta
        )
        self.assertNotIn(">= MIN<", html_init)
        self.assertIn(">NOUVEAU MIN<", html_init)
        self.assertIn("Total obligatoires (2)", html_init)
        self.assertIn("Optimisations &amp; bons plans", html_init)
        self.assertIn("Sélection TopAchat : CHIBI (-30 %) · ISEKAI (-15 à 50 €)", html_init)
        self.assertIn("CODE SOLDES7", html_init)
        self.assertLess(
            html_init.index("Composants obligatoires restants"),
            html_init.index("Optimisations &amp; bons plans"),
        )
        # Validate KPI regex compatibility (620 €)
        m_kpi = re.search(
            r"Reste à acheter</div>\s*<div[^>]*>\s*([0-9\s\xa0\u202f]+)(?:&nbsp;)?\s*€",
            html_init,
            re.I,
        )
        self.assertIsNotNone(m_kpi)
        self.assertEqual(re.sub(r"[^\d]", "", m_kpi.group(1)), "620")

        # After init phase (days_count=7 >= 7): tied row gets '= MIN'
        html_mature = update_and_render.render_html(
            cfg, "morning", "2026-12-31", items, [], 630.0, 7, meta
        )
        self.assertIn(">= MIN<", html_mature)

    def test_domain_circuit_breaker_and_structured_parser_health(self) -> None:
        now = datetime(2027, 1, 1, 10, 0, tzinfo=PARIS_TZ)
        ctrl = fetch_prices.DomainFetchController(max_per_host=2, breaker_threshold=2)
        comp = {"name": "GPU", "market_avg_30d_eur": 1500}
        sku = {"label": "SKU1", "ean": "4711377301589"}

        calls: list[str] = []

        def _fake_curl(url, timeout=15):
            calls.append(url)
            if "host-a.example" in url:
                return (0, "", "curl: (28) timeout")
            return (200, "<html>broken</html>", None)

        with mock.patch.object(fetch_prices, "curl_get", side_effect=_fake_curl):
            r1 = fetch_prices.fetch_one_target(
                {"component": comp, "sku": sku, "kind": "compumsa", "url": "https://host-a.example/item/1"},
                sample_policy(), now, controller=ctrl,
            )
            r2 = fetch_prices.fetch_one_target(
                {"component": comp, "sku": sku, "kind": "compumsa", "url": "https://host-a.example/item/2"},
                sample_policy(), now, controller=ctrl,
            )
            r3 = fetch_prices.fetch_one_target(
                {"component": comp, "sku": sku, "kind": "compumsa", "url": "https://host-a.example/item/3"},
                sample_policy(), now, controller=ctrl,
            )
            r4 = fetch_prices.fetch_one_target(
                {"component": comp, "sku": sku, "kind": "compumsa", "url": "https://host-b.example/item/1"},
                sample_policy(), now, controller=ctrl,
            )

        self.assertFalse(r1.get("circuit_broken", False))
        self.assertFalse(r2.get("circuit_broken", False))
        self.assertTrue(r3.get("circuit_broken", False))
        self.assertEqual(r3["error_kind"], "network")
        self.assertEqual(r4["error_kind"], "selector")
        # 3rd call to host-a must NOT have invoked curl_get!
        self.assertEqual(len([u for u in calls if "host-a.example" in u]), 2)

        ph = fetch_prices.build_parser_health([r1, r2, r3, r4])
        self.assertEqual(ph["error_count"], 4)
        self.assertEqual(ph["network_error_count"], 3)
        self.assertEqual(ph["selector_error_count"], 1)
        self.assertEqual(ph["circuit_broken_count"], 1)
        self.assertEqual(ph["network_domains"][0]["domain"], "host-a.example")
        self.assertEqual(ph["network_domains"][0]["count"], 3)

        # Network-only parser_health banner must NOT ask to check HTML selectors
        ph_net_only = fetch_prices.build_parser_health([r1, r2, r3])
        cfg = make_test_cfg()
        rendered = update_and_render.render_html(
            cfg, "morning", "2027-01-01", [], [], None, 1, {"parser_health": ph_net_only}
        )
        self.assertIn("Domaine temporairement injoignable", rendered)
        self.assertIn("host-a.example", rendered)
        self.assertNotIn("vérifier les sélecteurs HTML", rendered)

    def test_unknown_shipping_display(self) -> None:
        now = datetime(2027, 1, 1, 10, 0, tzinfo=PARIS_TZ)
        html_unk_ship = """
        <div>Prix mis à jour le <strong>01/01/2027 à 09h</strong></div>
        <!-- PRICE TABLE -->
        <table>
          <tr><th>Marchand</th><th>Nom</th><th>Stock</th><th>Livraison</th><th>Prix</th><th>Lien</th></tr>
          <tr>
            <td><img alt="BoutiqueInconnue"><span>★ 4,2</span></td>
            <td><div class="offer-name">Boîtier Test</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>non communiquée</td>
            <td><div class="price-main">190,00 €</div><div class="price-ship">hors livraison</div></td>
            <td><a href="https://boutique.example/p">Go</a></td>
          </tr>
        </table>
        """
        comp = {"name": "Boîtier Test", "market_avg_30d_eur": 200}
        res = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/test", html_unk_ship, {"label": "V1"}, comp, sample_policy(), now
        )
        off = res["reliable_offers"][0]
        self.assertEqual(off["shipping_source"], "unknown")
        self.assertTrue(off["shipping_unknown"])

        cfg = make_test_cfg()
        row_html = update_and_render.build_row_html(
            {
                "comp": cfg["components"][0],
                "row": {
                    "variant": "V1",
                    "merchant": "BoutiqueInconnue",
                    "total_eur": "190.00",
                    "shipping_eur": "0.00",
                    "url": "https://boutique.example/p",
                },
                "status": "ATTENDRE",
                "status_reason": "+15 % vs cible",
                "critical_stock": False,
                "shipping_unknown": True,
            },
            False,
        )
        self.assertIn("Port non précisé", row_html)
        self.assertNotIn("Port offert", row_html)

    def test_dealabs_under_target_fallback_and_flash_antispam(self) -> None:
        now = datetime(2027, 1, 1, 10, 0, tzinfo=PARIS_TZ)
        mobo_comp = {
            "name": "Carte mère ATX B850 WiFi",
            "category": "Carte mère",
            "status": "watching",
            "market_avg_30d_eur": 213,
            "historical_low_eur": 196.35,
            "target_price_eur": 185,
            "dealabs_keywords": ["b850-plus", "b850 plus"],
            "exclude_keywords": ["b850m"],
        }
        rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0" xmlns:pepper="http://www.pepper.com/rss/">
          <channel>
            <item>
              <title>ASUS TUF B850-Plus WiFi à 170,57 €</title>
              <link>https://www.dealabs.com/bons-plans/b850-1</link>
              <pubDate>Fri, 01 Jan 2027 08:00:00 +0100</pubDate>
              <pepper:merchant name="Amazon" price="" />
            </item>
            <item>
              <title>ASUS TUF B850-Plus WiFi à 10,00 €</title>
              <link>https://www.dealabs.com/bons-plans/b850-aberrant</link>
              <pubDate>Fri, 01 Jan 2027 08:30:00 +0100</pubDate>
              <pepper:merchant name="Amazon" price="10,00€" />
            </item>
            <item>
              <title>ASUS TUF B850-Plus WiFi à 180,00 €</title>
              <link>https://www.mydealz.de/deals/b850-de-1</link>
              <pubDate>Fri, 01 Jan 2027 09:00:00 +0100</pubDate>
              <pepper:merchant name="Amazon.de" price="180€" />
            </item>
          </channel>
        </rss>"""
        policy = sample_policy()
        policy["default_shipping_eur"]["Amazon.de"] = 6.99
        with mock.patch.object(fetch_prices, "curl_get", return_value=(200, rss_xml, None)):
            out_fr = fetch_prices.fetch_dealabs_rss(
                ["https://www.dealabs.com/rss/groupe/cartes-meres"], [mobo_comp], policy, 12, now
            )
        by_url = {m["url"]: m for m in out_fr["matches"]}
        self.assertEqual(by_url["https://www.dealabs.com/bons-plans/b850-1"]["price_eur"], 170.57)
        self.assertEqual(by_url["https://www.dealabs.com/bons-plans/b850-1"]["estimated_total_eur"], 170.57)
        self.assertTrue(by_url["https://www.dealabs.com/bons-plans/b850-1"]["under_target"])
        # Aberrant price (<35% avg) must NOT be flagged under_target
        self.assertFalse(by_url["https://www.dealabs.com/bons-plans/b850-aberrant"]["under_target"])
        # Amazon.de 180 + 6.99 shipping = 186.99 > 185 target
        self.assertEqual(by_url["https://www.mydealz.de/deals/b850-de-1"]["estimated_total_eur"], 186.99)
        self.assertFalse(by_url["https://www.mydealz.de/deals/b850-de-1"]["under_target"])

        # End-to-end flash anti-spam via update_and_render.py + seen_deal_urls
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            state_path = tdir / "last_run_state.json"
            var_path = tdir / "variants_latest.json"
            log_path = tdir / "runs_log.jsonl"

            cfg = make_test_cfg()
            cfg["components"].append(mobo_comp)
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            csv_path.write_text(
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\n"
                "2027-01-01,Boîtier Test,V1,190.10,9.90,200.00,Alternate.fr,https://www.alternate.fr/p/1,true\n"
                "2027-01-01,CPU Test,Boxed,440.00,0.00,440.00,Galaxus.fr,https://www.galaxus.fr/p/1,true\n"
                "2027-01-01,Carte mère ATX B850 WiFi,ASUS TUF,196.35,0.00,196.35,Amazon.fr,https://www.amazon.fr/p/1,true\n",
                encoding="utf-8",
            )
            dash_path.write_text(
                '<!-- VEILLE_EMBED_START --><script id="veille-embed-data">window.__VEILLE_EMBED__ = null;</script><!-- VEILLE_EMBED_END -->',
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps({"date": "2027-01-01", "critical_stock_components": [], "reliable_in_stock_counts": {}, "stock_units": {}, "best_prices_eur": {}}),
                encoding="utf-8",
            )
            snap_path = tdir / "snap.json"
            snap_path.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2027-01-01T18:30:00+01:00",
                        "components": {},
                        "dealabs": {"matches": [by_url["https://www.dealabs.com/bons-plans/b850-1"]]},
                    }
                ),
                encoding="utf-8",
            )
            # 1st flash triggers alert and saves seen_deal_urls
            res1 = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out1 = json.loads(res1.stdout)
            self.assertTrue(out1["alerte_soir"])
            self.assertIn("Deal communauté sous cible", html_path.read_text(encoding="utf-8"))
            self.assertIn("https://www.dealabs.com/bons-plans/b850-1", json.loads(state_path.read_text(encoding="utf-8"))["seen_deal_urls"])

            # 2nd flash with same deal stays silent with zero churn
            res2 = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out2 = json.loads(res2.stdout)
            self.assertFalse(out2["alerte_soir"])
            self.assertEqual(out2["files_modified"], [])

    def test_supplier_gating_odr_promotion_and_force_replace_today(self) -> None:
        # common.evaluate_status checks
        comp = {"target_price_eur": 400, "market_avg_30d_eur": 450}
        rules = {"auto_update_targets": False, "allow_supplier_for_buy": False, "watch_margin_pct": 7, "watch_drop_7d_pct": 3}
        st_sup, r_sup = common.evaluate_status(390.0, comp, rules, 420.0, 420.0, True, corroborated=True, stock_tier="supplier")
        self.assertEqual(st_sup, "SURVEILLER")
        self.assertIn("fournisseur", r_sup)
        st_odr, r_odr = common.evaluate_status(440.0, comp, rules, 440.0, 440.0, False, corroborated=True, active_odr={"amount_eur": 50})
        self.assertEqual(st_odr, "SURVEILLER")
        self.assertIn("net ODR", r_odr)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            state_path = tdir / "last_run_state.json"
            var_path = tdir / "variants_latest.json"
            log_path = tdir / "runs_log.jsonl"

            cfg = make_test_cfg()
            cfg["pricing_rules"]["allow_supplier_for_buy"] = False
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            csv_path.write_text(
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\n"
                "2027-01-01,Boîtier Test,V1,190.10,9.90,200.00,Alternate.fr,https://www.alternate.fr/p/1,true\n"
                "2027-01-01,CPU Test,Boxed,390.00,0.00,390.00,Compumsa.eu,https://www.compumsa.eu/item/1,true\n",
                encoding="utf-8",
            )
            dash_path.write_text(
                '<!-- VEILLE_EMBED_START --><script id="veille-embed-data">window.__VEILLE_EMBED__ = null;</script><!-- VEILLE_EMBED_END -->',
                encoding="utf-8",
            )
            snap_sup = tdir / "snap_sup.json"
            snap_sup.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2027-01-01T09:15:00+01:00",
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {"price_eur": 190.10, "shipping_eur": 9.90, "total_eur": 200.00, "merchant": "Alternate.fr", "sku_label": "V1", "url": "https://www.alternate.fr/p/1", "corroborated": True},
                                "reliable_in_stock_count": 3,
                            },
                            "CPU Test": {
                                "best_offer": {"price_eur": 383.55, "shipping_eur": 6.45, "total_eur": 390.00, "merchant": "Compumsa.eu", "sku_label": "Boxed", "url": "https://www.compumsa.eu/item/1", "stock_tier": "supplier", "stock_text": "Fourn. 3 à 6 jours", "corroborated": True},
                                "best_immediate_offer": {"total_eur": 410.00, "merchant": "Alternate.fr"},
                                "reliable_in_stock_count": 5,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            meta_sup = tdir / "meta_sup.json"
            meta_sup.write_text(json.dumps({"short_notes": {"CPU Test": "Note personnalisée sans délai."}}), encoding="utf-8")
            res = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "morning", "--date", "2027-01-01",
                    "--snapshot", str(snap_sup), "--meta", str(meta_sup), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out = json.loads(res.stdout)
            # Supplier offer <= target must be SURVEILLER (NOT ACHETER) and must NOT lower historical_low_eur
            self.assertEqual(out["buy_count"], 0)
            self.assertEqual(json.loads(cfg_path.read_text(encoding="utf-8"))["components"][1]["historical_low_eur"], 440.0)
            # Even with custom short_note, Stock immédiat line is preserved
            self.assertIn("Stock immédiat : Alternate.fr 410,00 €", html_path.read_text(encoding="utf-8"))

            # --force-replace-today replaces even with higher price
            snap_hi = tdir / "snap_hi.json"
            snap_hi.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2027-01-01T11:00:00+01:00",
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {"price_eur": 195.10, "shipping_eur": 9.90, "total_eur": 205.00, "merchant": "Alternate.fr", "sku_label": "V1", "url": "https://www.alternate.fr/p/1", "corroborated": True},
                                "reliable_in_stock_count": 3,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            res_f = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "morning", "--date", "2027-01-01",
                    "--snapshot", str(snap_hi), "--force-replace-today", "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out_f = json.loads(res_f.stdout)
            self.assertTrue(out_f["csv_modified"])
            self.assertIn("205.00", csv_path.read_text(encoding="utf-8"))

            # Validate negative checks for new schemas
            cfg_bad = make_test_cfg()
            cfg_bad["pricing_rules"]["allow_supplier_for_buy"] = "yes"
            cfg_path.write_text(json.dumps(cfg_bad), encoding="utf-8")
            state_path.write_text(json.dumps({"date": "2027-01-01", "seen_deal_urls": "not-a-list"}), encoding="utf-8")
            var_path.write_text(json.dumps({"date": "2027-01-01", "components": {}, "merchant_offers": {"Shop": {"Unknown": {"price_eur": -1, "total_eur": 0}}}}), encoding="utf-8")
            errs: list[str] = []
            loaded = validate.validate_config(cfg_path, errs)
            assert loaded is not None
            validate.validate_auxiliary_files(tdir, loaded, csv_path, errs)
            joined = "\n".join(errs)
            self.assertIn("allow_supplier_for_buy", joined)
            self.assertIn("seen_deal_urls", joined)
            self.assertIn("merchant_offers", joined)

    def test_multi_merchant_promos_3letter_and_antibot(self) -> None:
        topa_html = """
        <p>TopAchat t'offre <strong>15 %</strong> de réduction immédiate sur les produits ci-dessous</p>
        <p>Pour profiter de cette réduction de 15 %, il suffit d'entrer le code promo <strong>NYE</strong> dans ton panier</p>
        <p>*Ce coupon de réduction est utilisable sur les commandes sur le site uniquement</p>
        """
        ldlc_html = """
        <div class="code-item">
          <p class="multiline-ellipsis">Jusqu'à 300&#x20AC; de remise immédiate au panier sur une sélection de TV Samsung</p>
          <div class="bottom">Code promo LDLC <strong>TVSAMSUNG</strong> <a href="/code-promo/52885/">Détails ›</a></div>
        </div>
        <div>Comment utiliser un code promo LDLC sur votre panier ? Code promo 2027 non valide.</div>
        """
        mat_html = """
        <div class="c-promotions__item">
          <p>Jusqu'à 300€ de remise immédiate au panier sur une sélection de TV Samsung</p>
          <p>Code promo Materiel.net <strong>SAMSUNGTV</strong> Détails de l'offre Offre valable jusqu'au 03/01/2027</p>
        </div>
        <div>Avec un code promo Materiel.net profitez de bons de réduction.</div>
        """
        p_topa = fetch_prices.extract_promos_from_html(topa_html, merchant="TopAchat", url="https://www.topachat.com/bon-plan")
        p_ldlc = fetch_prices.extract_promos_from_html(ldlc_html, merchant="LDLC", url="https://www.ldlc.com/code-promo/")
        p_mat = fetch_prices.extract_promos_from_html(mat_html, merchant="Materiel.net", url="https://www.materiel.net/code-promo/")

        self.assertEqual([p["code"] for p in p_topa], ["NYE"])
        self.assertEqual(p_topa[0]["discount_label"], "-15 %")
        self.assertEqual(p_topa[0]["scope"], "selection")
        self.assertEqual(p_topa[0]["merchant"], "TopAchat")

        self.assertEqual([p["code"] for p in p_ldlc], ["TVSAMSUNG"])
        self.assertEqual(p_ldlc[0]["discount_label"], "-300 €")
        self.assertEqual(p_ldlc[0]["scope"], "selection")
        self.assertEqual(p_ldlc[0]["merchant"], "LDLC")

        self.assertEqual([p["code"] for p in p_mat], ["SAMSUNGTV"])
        self.assertEqual(p_mat[0]["discount_label"], "-300 €")
        self.assertEqual(p_mat[0]["scope"], "selection")
        self.assertEqual(p_mat[0]["merchant"], "Materiel.net")

        def _fake_curl(url, timeout=15):
            if "topachat.com" in url:
                return (200, topa_html, None)
            if "ldlc.com" in url:
                return (200, ldlc_html, None)
            if "materiel.net" in url:
                return (200, mat_html, None)
            return (403, "forbidden", None)

        with mock.patch.object(fetch_prices, "curl_get", side_effect=_fake_curl):
            res = fetch_prices.fetch_all_promos(
                {
                    "topachat": "https://www.topachat.com/bon-plan",
                    "ldlc": "https://www.ldlc.com/code-promo/",
                    "materiel_net": "https://www.materiel.net/code-promo/",
                    "grosbill": "https://www.grosbill.com/bons-plans",
                }
            )
        self.assertEqual(res["http_status"], 200)
        self.assertEqual(res["codes_found"], 3)
        gb_page = next(p for p in res["pages"] if p["key"] == "grosbill")
        self.assertTrue(gb_page["skipped_antibot"])
        self.assertEqual(gb_page["http_status"], 403)

        cfg = make_test_cfg()
        cfg["promo_pages"] = {
            "topachat": "https://www.topachat.com/bon-plan",
            "ldlc": "https://www.ldlc.com/code-promo/",
            "materiel_net": "https://www.materiel.net/code-promo/",
        }
        rendered = update_and_render.render_html(cfg, "morning", "2027-01-01", [], [], None, 1, {"promos": res})
        self.assertIn("Sélection TopAchat : NYE (-15 %)", rendered)
        self.assertIn("voir /bon-plan →", rendered)
        self.assertIn("Sélection LDLC : TVSAMSUNG (-300 €)", rendered)
        self.assertIn("voir LDLC →", rendered)
        self.assertIn("Sélection Materiel.net : SAMSUNGTV (-300 €)", rendered)
        self.assertIn("voir Materiel.net →", rendered)
        self.assertIn("Codes promo TopAchat / LDLC / Materiel.net", rendered)

    def test_amazon_clean_direct_url_and_keepa_links_in_report(self) -> None:
        now = datetime(2027, 1, 1, 10, 0, tzinfo=PARIS_TZ)
        cg_html = """
        <div>Prix mis à jour le <strong>01/01/2027 à 09h</strong></div>
        <!-- PRICE TABLE -->
        <table>
          <tr><th>Marchand</th><th>Nom</th><th>Stock</th><th>Livraison</th><th>Prix</th><th>Lien</th></tr>
          <tr>
            <td><img alt="Amazon.fr"><span>★ 1,8</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">142,49 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://www.amazon.fr/dp/B0D9C1DT62?tag=confgame-21&amp;linkCode=osi">Go</a></td>
          </tr>
        </table>
        """
        comp_psu = {"name": "Alimentation 850W ATX 3.1", "market_avg_30d_eur": 150, "notes": "ATX 3.1"}
        sku_match = {"label": "Corsair RM850x (2024)", "ean": "840006667445", "keepa_asin": "B0D9C1DT62"}
        cg_url = "https://www.comparateur-gamer.fr/prix/corsair-rm850x"
        res_ok = fetch_prices.parse_comparateur_gamer(cg_url, cg_html, sku_match, comp_psu, sample_policy(), now)
        off_ok = res_ok["reliable_offers"][0]
        self.assertEqual(off_ok["url"], "https://www.amazon.fr/dp/B0D9C1DT62")
        self.assertNotIn("tag=", off_ok["url"])
        self.assertEqual(off_ok["source"], "comparateur-gamer.fr")
        self.assertEqual(update_and_render.link_button_label(off_ok["url"]), "Voir l'offre")

        cg_html_mismatch = cg_html.replace("B0D9C1DT62", "B0DIFFEREN")
        res_mm = fetch_prices.parse_comparateur_gamer(cg_url, cg_html_mismatch, sku_match, comp_psu, sample_policy(), now)
        self.assertEqual(res_mm["reliable_offers"][0]["url"], cg_url)

        comp_multi = {
            "name": "RAM",
            "target_price_eur": 660,
            "market_avg_30d_eur": 700,
            "historical_low_eur": 650,
            "tracked_skus": [
                {"label": "Corsair Vengeance (CMK32GX5M2B6000Z30 / Noir)", "mpn": "CMK32GX5M2B6000Z30", "keepa_asin": "B0CBRJ63RT"},
                {"label": "G.Skill Trident Z5 Neo (F5-6000J3038F16GX2-TZ5N / Noir)", "mpn": "F5-6000J3038F16GX2-TZ5N"},
            ],
        }
        self.assertEqual(common.find_asin_for_component(comp_multi, "Corsair Vengeance (CMK32GX5M2B6000Z30 / Noir)"), "B0CBRJ63RT")
        self.assertEqual(common.find_asin_for_component(comp_multi, "Kit CMK32GX5M2B6000Z30"), "B0CBRJ63RT")
        self.assertEqual(common.find_asin_for_component(comp_multi, "Corsair Vengeance (autre info)"), "B0CBRJ63RT")
        self.assertIsNone(common.find_asin_for_component(comp_multi, "G.Skill Trident Z5 Neo (F5-6000J3038F16GX2-TZ5N / Noir)"))

        base_item = {
            "comp": comp_multi,
            "row": {"variant": "Corsair Vengeance (CMK32GX5M2B6000Z30 / Noir)", "merchant": "Amazon.fr", "total_eur": "650.00", "shipping_eur": "0.00", "url": "https://www.amazon.fr/dp/B0CBRJ63RT"},
            "status_reason": "test",
            "critical_stock": False,
        }
        html_buy = update_and_render.build_row_html({**base_item, "status": "ACHETER"}, False)
        html_watch = update_and_render.build_row_html({**base_item, "status": "SURVEILLER"}, False)
        html_wait = update_and_render.build_row_html({**base_item, "status": "ATTENDRE"}, False)
        for h in (html_buy, html_watch):
            self.assertIn("https://keepa.com/#!product/4-B0CBRJ63RT", h)
            self.assertIn("https://www.amazon.de/dp/B0CBRJ63RT", h)
        self.assertNotIn("keepa.com", html_wait)
        self.assertNotIn("amazon.de/dp/", html_wait)

    def test_odr_expiry_reminder_flash_trigger_and_validate_warning(self) -> None:
        cfg = make_test_cfg()
        base_item = {
            "comp": cfg["components"][0],
            "row": {"variant": "V1", "merchant": "Alternate.fr", "total_eur": "180.00", "shipping_eur": "9.90", "url": "https://www.alternate.fr/p/1"},
            "status": "SURVEILLER",
            "status_reason": "net ODR",
            "critical_stock": False,
            "active_odr": {"component": "Boîtier Test", "label": "ODR", "amount_eur": 20, "valid_until": "2027-01-03"},
        }
        h_j2 = update_and_render.build_row_html(base_item, False, run_date="2027-01-01")
        h_j0 = update_and_render.build_row_html(base_item, False, run_date="2027-01-03")
        h_j5 = update_and_render.build_row_html(base_item, False, run_date="2026-12-29")
        self.assertIn("⚠ expire J-2 !", h_j2)
        self.assertIn("⚠ expire aujourd&#x27;hui !", h_j0)
        self.assertNotIn("expire", h_j5)

        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            state_path = tdir / "last_run_state.json"
            var_path = tdir / "variants_latest.json"
            log_path = tdir / "runs_log.jsonl"

            cfg_flash = make_test_cfg()
            cfg_flash["active_odr"] = [{"component": "Boîtier Test", "label": "ODR Hiver", "amount_eur": 20, "valid_until": "2027-01-03"}]
            cfg_path.write_text(json.dumps(cfg_flash), encoding="utf-8")
            # Morning price 190 -> 190 - 20 = 170 > 165 target
            csv_path.write_text(
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\n"
                "2027-01-01,Boîtier Test,V1,180.10,9.90,190.00,Alternate.fr,https://www.alternate.fr/p/1,true\n"
                "2027-01-01,CPU Test,Boxed,440.00,0.00,440.00,Galaxus.fr,https://www.galaxus.fr/p/1,true\n",
                encoding="utf-8",
            )
            dash_path.write_text(
                '<!-- VEILLE_EMBED_START --><script id="veille-embed-data">window.__VEILLE_EMBED__ = null;</script><!-- VEILLE_EMBED_END -->',
                encoding="utf-8",
            )
            # Evening flash: 184 -> 184 - 20 = 164 <= 165 target (less than 5% drop, so only ODR crossing triggers!)
            snap_path = tdir / "snap.json"
            snap_path.write_text(
                json.dumps(
                    {
                        "fetched_at_iso": "2027-01-01T18:30:00+01:00",
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {"price_eur": 174.10, "shipping_eur": 9.90, "total_eur": 184.00, "merchant": "Alternate.fr", "sku_label": "V1", "url": "https://www.alternate.fr/p/1", "corroborated": True},
                                "reliable_in_stock_count": 3,
                            },
                            "CPU Test": {
                                "best_offer": {"price_eur": 440.00, "shipping_eur": 0.00, "total_eur": 440.00, "merchant": "Galaxus.fr", "sku_label": "Boxed", "url": "https://www.galaxus.fr/p/1", "corroborated": True},
                                "reliable_in_stock_count": 4,
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            res1 = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out1 = json.loads(res1.stdout)
            self.assertTrue(out1["alerte_soir"])
            self.assertIn("NET ODR ≤ CIBLE", html_path.read_text(encoding="utf-8"))

            res2 = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--log-file", str(log_path), "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out2 = json.loads(res2.stdout)
            self.assertFalse(out2["alerte_soir"])
            self.assertEqual(out2["files_modified"], [])

            # Validate non-blocking expired ODR warning + blocking invalid promo_pages URL
            cfg_exp = make_test_cfg()
            cfg_exp["active_odr"] = [{"component": "Boîtier Test", "label": "Old", "amount_eur": 20, "valid_until": "2026-12-20"}]
            cfg_path.write_text(json.dumps(cfg_exp), encoding="utf-8")
            update_and_render.embed_dashboard_data(dash_path, cfg_exp, csv_path.read_text(encoding="utf-8"), None, None, "2027-01-01")
            proc_v = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "validate.py"), "--config", str(cfg_path), "--csv", str(csv_path), "--html", str(html_path)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_v.returncode, 0, proc_v.stderr)
            self.assertIn("VALIDATION OK", proc_v.stdout)
            self.assertIn("WARNING: Expired active_odr[0]", proc_v.stderr)

            cfg_bad_pp = make_test_cfg()
            cfg_bad_pp["promo_pages"] = {"ldlc": "not-a-url"}
            cfg_path.write_text(json.dumps(cfg_bad_pp), encoding="utf-8")
            errs: list[str] = []
            validate.validate_config(cfg_path, errs)
            self.assertTrue(any("promo_pages['ldlc']" in e for e in errs))

    def test_indirect_comparator_outlier_guard(self) -> None:
        # 1. Outlier comparateur-gamer.fr (-21.7% vs Cdiscount) is quarantined
        offers = [
            {
                "source": "comparateur-gamer.fr",
                "sku_label": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                "merchant": "Amazon.fr",
                "price_eur": 170.57,
                "shipping_eur": 0.0,
                "total_eur": 170.57,
                "corroborated": True,
                "stock_tier": "immediate",
                "stock_text": "En stock",
                "url": "https://www.amazon.fr/dp/B0DP5DQPRC",
            },
            {
                "source": "comparateur-gamer.fr",
                "sku_label": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                "merchant": "Cdiscount",
                "price_eur": 212.90,
                "shipping_eur": 4.99,
                "total_eur": 217.89,
                "corroborated": True,
                "stock_tier": "immediate",
                "stock_text": "En stock",
                "url": "https://www.comparateur-gamer.fr/prix/asus-tuf-gaming-b850-plus-wifi-4711387781609",
            },
        ]
        kept, outliers = fetch_prices.filter_indirect_comparator_outliers(offers, gap_pct=18.0)
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["merchant"], "Cdiscount")
        self.assertEqual(len(outliers), 1)
        out0 = outliers[0]
        self.assertFalse(out0["corroborated"])
        self.assertTrue(out0["suspect_outlier"])
        self.assertEqual(out0["outlier_gap_pct"], -21.7)
        self.assertEqual(out0["outlier_reference_merchant"], "Cdiscount")
        self.assertEqual(out0["outlier_reference_total_eur"], 217.89)
        self.assertIn("indirect_comparator_outlier:-21.7%_vs_Cdiscount", out0["exclude_reason"])

        # 2. Direct HTTP 200 offer (-25%) is never excluded
        direct_offers = [
            {
                "source": "compumsa.eu",
                "sku_label": "SKU-A",
                "merchant": "Compumsa.eu",
                "total_eur": 150.0,
                "corroborated": True,
            },
            {
                "source": "alternate.fr",
                "sku_label": "SKU-A",
                "merchant": "Alternate.fr",
                "total_eur": 200.0,
                "corroborated": True,
            },
        ]
        kept_d, outliers_d = fetch_prices.filter_indirect_comparator_outliers(direct_offers, gap_pct=18.0)
        self.assertEqual(len(kept_d), 2)
        self.assertEqual(outliers_d, [])

        # 3. Gap < 18% (-15.1%) is kept
        close_offers = [
            {
                "source": "comparateur-gamer.fr",
                "sku_label": "SKU-B",
                "merchant": "Amazon.fr",
                "total_eur": 185.0,
                "corroborated": True,
            },
            {
                "source": "comparateur-gamer.fr",
                "sku_label": "SKU-B",
                "merchant": "Cdiscount",
                "total_eur": 217.89,
                "corroborated": True,
            },
        ]
        kept_c, outliers_c = fetch_prices.filter_indirect_comparator_outliers(close_offers, gap_pct=18.0)
        self.assertEqual(len(kept_c), 2)
        self.assertEqual(outliers_c, [])

        # 4. Single-merchant SKU is never emptied
        solo = [
            {
                "source": "comparateur-gamer.fr",
                "sku_label": "SKU-SOLO",
                "merchant": "Amazon.fr",
                "total_eur": 120.0,
                "corroborated": True,
            }
        ]
        kept_s, outliers_s = fetch_prices.filter_indirect_comparator_outliers(solo, gap_pct=18.0)
        self.assertEqual(len(kept_s), 1)
        self.assertEqual(outliers_s, [])

        # 5. Render warning note without ACHETER, historical_low corruption, or alerte_soir
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg = {
                "currency": "EUR",
                "region": "FR",
                "pricing_rules": {
                    "auto_update_targets": False,
                    "allow_supplier_for_buy": False,
                    "window_days": 30,
                    "target_discount_pct": 8,
                    "min_days_for_rolling_avg": 7,
                    "watch_margin_pct": 7,
                    "watch_drop_7d_pct": 3,
                    "critical_stock_max_merchants": 1,
                    "critical_stock_max_units": 5,
                    "bundle_min_saving_pct": 10,
                },
                "merchants_policy": sample_policy(),
                "active_odr": [],
                "components": [
                    {
                        "name": "Carte mère Test",
                        "category": "Carte mère",
                        "status": "watching",
                        "purchased": None,
                        "buy_group": "noyau_14j",
                        "optional": False,
                        "market_avg_30d_eur": 218,
                        "historical_low_eur": 212.75,
                        "target_price_eur": 185,
                        "max_price_eur": None,
                        "tracked_skus": [{"label": "ASUS TUF Gaming B850-Plus WiFi (ATX)", "keepa_asin": "B0DP5DQPRC"}],
                    }
                ],
            }
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            state_path = tdir / "last_run_state.json"
            snap_path = tdir / "snap.json"
            dash_path = tdir / "index.html"
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            csv_path.write_text(
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\n"
                "2027-01-01,Carte mère Test,ASUS TUF Gaming B850-Plus WiFi (ATX),212.75,0.00,212.75,Amazon.fr,https://www.amazon.fr/dp/B0DP5DQPRC,true\n",
                encoding="utf-8",
            )
            state_path.write_text(
                json.dumps(
                    {
                        "date": "2027-01-01",
                        "mode": "morning",
                        "critical_stock_components": [],
                        "reliable_in_stock_counts": {"Carte mère Test": 3},
                        "stock_units": {},
                        "best_prices_eur": {"Carte mère Test": 212.75},
                        "seen_deal_urls": [],
                    }
                ),
                encoding="utf-8",
            )
            dash_path.write_text("<!-- VEILLE_EMBED_START -->\n<!-- VEILLE_EMBED_END -->\n", encoding="utf-8")
            snap_path.write_text(
                json.dumps(
                    {
                        "date": "2027-01-01",
                        "components": {
                            "Carte mère Test": {
                                "best_offer": kept[0],
                                "best_immediate_offer": kept[0],
                                "unverified_outlier_offers": outliers,
                                "reliable_in_stock_count": 3,
                            }
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--dashboard", str(dash_path),
                    "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out = json.loads(res.stdout)
            self.assertFalse(out["alerte_soir"])
            self.assertEqual(out["buy_count"], 0)
            self.assertFalse(out["json_modified"])
            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["components"][0]["historical_low_eur"], 212.75)

            # Render HTML explicitly to verify outlier warning line
            subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--dashboard", str(dash_path),
                    "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--render-only", "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            rendered = html_path.read_text(encoding="utf-8")
            self.assertIn("Comparateur non vérifié", rendered)
            self.assertIn("170,57 €", rendered)
            self.assertIn("Cdiscount", rendered)
            self.assertNotIn("ACHETER</span>", rendered)

    def test_force_replace_today_rectificatif_evening(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            comp_name = "Carte mère ATX B850 WiFi"
            cfg = {
                "currency": "EUR",
                "region": "FR",
                "pricing_rules": {
                    "auto_update_targets": False,
                    "allow_supplier_for_buy": False,
                    "window_days": 30,
                    "target_discount_pct": 8,
                    "min_days_for_rolling_avg": 7,
                    "watch_margin_pct": 7,
                    "watch_drop_7d_pct": 3,
                    "critical_stock_max_merchants": 1,
                    "critical_stock_max_units": 5,
                    "bundle_min_saving_pct": 10,
                },
                "merchants_policy": sample_policy(),
                "active_odr": [],
                "components": [
                    {
                        "name": comp_name,
                        "category": "Carte mère",
                        "status": "watching",
                        "purchased": None,
                        "buy_group": "noyau_14j",
                        "optional": False,
                        "market_avg_30d_eur": 218,
                        "historical_low_eur": 170.57,
                        "target_price_eur": 185,
                        "max_price_eur": None,
                        "tracked_skus": [
                            {"label": "ASUS TUF Gaming B850-Plus WiFi (ATX)", "keepa_asin": "B0DP5DQPRC"},
                            {"label": "MSI MAG B850 Tomahawk MAX WiFi (ATX)", "keepa_asin": "B0DPKVF29H"},
                        ],
                    }
                ],
            }
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            state_path = tdir / "last_run_state.json"
            var_path = tdir / "variants_latest.json"
            dash_path = tdir / "index.html"
            snap_path = tdir / "snap.json"
            meta_path = tdir / "meta.json"
            cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
            csv_path.write_text(
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock\n"
                f"2026-12-31,{comp_name},ASUS TUF Gaming B850-Plus WiFi (ATX),212.75,0.00,212.75,Amazon.fr,https://www.amazon.fr/dp/B0DP5DQPRC,true\n"
                f"2027-01-01,{comp_name},ASUS TUF Gaming B850-Plus WiFi (ATX),170.57,0.00,170.57,Amazon.fr,https://www.amazon.fr/dp/B0DP5DQPRC,true\n",
                encoding="utf-8",
            )
            dash_path.write_text("<!-- VEILLE_EMBED_START -->\n<!-- VEILLE_EMBED_END -->\n", encoding="utf-8")
            state_path.write_text(
                json.dumps(
                    {
                        "date": "2027-01-01",
                        "mode": "evening",
                        "critical_stock_components": [],
                        "reliable_in_stock_counts": {comp_name: 4},
                        "stock_units": {},
                        "best_prices_eur": {comp_name: 170.57},
                        "seen_deal_urls": [],
                    }
                ),
                encoding="utf-8",
            )
            snap_path.write_text(
                json.dumps(
                    {
                        "date": "2027-01-01",
                        "components": {
                            comp_name: {
                                "best_offer": {
                                    "sku_label": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                                    "merchant": "Amazon.fr",
                                    "price_eur": 170.57,
                                    "shipping_eur": 0.0,
                                    "total_eur": 170.57,
                                    "corroborated": True,
                                    "stock_tier": "immediate",
                                    "stock_text": "En stock",
                                    "url": "https://www.amazon.fr/dp/B0DP5DQPRC",
                                },
                                "reliable_in_stock_count": 4,
                            }
                        },
                        "variants_snapshot": {
                            "date": "2027-01-01",
                            "components": {
                                comp_name: {
                                    "category": "Carte mère",
                                    "optional": False,
                                    "target_price_eur": 185,
                                    "variants": [
                                        {
                                            "sku_label": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                                            "in_stock": True,
                                            "best_total_eur": 170.57,
                                            "price_eur": 170.57,
                                            "shipping_eur": 0.0,
                                            "merchant": "Amazon.fr",
                                            "source": "comparateur-gamer.fr",
                                            "url": "https://www.amazon.fr/dp/B0DP5DQPRC",
                                            "stock_tier": "immediate",
                                            "stock_text": "En stock",
                                            "delta_vs_cheapest_eur": 0.0,
                                        },
                                        {
                                            "sku_label": "MSI MAG B850 Tomahawk MAX WiFi (ATX)",
                                            "in_stock": True,
                                            "best_total_eur": 318.62,
                                            "price_eur": 318.62,
                                            "shipping_eur": 0.0,
                                            "merchant": "Amazon.fr",
                                            "source": "comparateur-gamer.fr",
                                            "url": "https://www.amazon.fr/dp/B0DPKVF29H",
                                            "stock_tier": "immediate",
                                            "stock_text": "En stock",
                                            "delta_vs_cheapest_eur": 148.05,
                                        },
                                    ],
                                }
                            },
                            "merchant_offers": {
                                "Amazon.fr": {
                                    comp_name: {
                                        "sku_label": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                                        "price_eur": 170.57,
                                        "shipping_eur": 0.0,
                                        "total_eur": 170.57,
                                        "stock_tier": "immediate",
                                        "optional": False,
                                        "url": "https://www.amazon.fr/dp/B0DP5DQPRC",
                                    }
                                }
                            },
                        },
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            meta_path.write_text(
                json.dumps(
                    {
                        "override_best": {
                            comp_name: {
                                "variant": "ASUS TUF Gaming B850-Plus WiFi (ATX)",
                                "price_eur": 212.75,
                                "shipping_eur": 0.0,
                                "total_eur": 212.75,
                                "merchant": "Amazon.fr",
                                "source": "amazon.fr (vérifié en direct)",
                                "url": "https://www.amazon.fr/dp/B0DP5DQPRC",
                                "corroborated": True,
                                "stock_tier": "immediate",
                                "stock_text": "En stock",
                            }
                        }
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    sys.executable, str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path), "--csv", str(csv_path), "--out", str(html_path),
                    "--state", str(state_path), "--variants", str(var_path), "--dashboard", str(dash_path),
                    "--mode", "evening", "--date", "2027-01-01",
                    "--snapshot", str(snap_path), "--meta", str(meta_path),
                    "--force-replace-today", "--no-push",
                ],
                capture_output=True, text=True, check=True,
            )
            out = json.loads(res.stdout)
            self.assertTrue(out["csv_modified"])
            self.assertTrue(out["json_modified"])
            self.assertTrue(out["html_written"])
            self.assertTrue(out["variants_written"])
            self.assertFalse(out["alerte_soir"])

            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(cfg_after["components"][0]["historical_low_eur"], 212.75)
            self.assertEqual(cfg_after["components"][0]["target_price_eur"], 185)

            csv_txt = csv_path.read_text(encoding="utf-8")
            self.assertNotIn("170.57", csv_txt)
            self.assertIn("2027-01-01," + comp_name + ",ASUS TUF Gaming B850-Plus WiFi (ATX),212.75,0.00,212.75,Amazon.fr", csv_txt)

            var_after = json.loads(var_path.read_text(encoding="utf-8"))
            vs = var_after["components"][comp_name]["variants"]
            self.assertEqual(vs[0]["best_total_eur"], 212.75)
            self.assertEqual(vs[0]["source"], "amazon.fr (vérifié en direct)")
            self.assertEqual(vs[1]["delta_vs_cheapest_eur"], 105.87)
            self.assertEqual(var_after["merchant_offers"]["Amazon.fr"][comp_name]["total_eur"], 212.75)

            rendered = html_path.read_text(encoding="utf-8")
            self.assertIn("212,75 €", rendered)

            proc_v = subprocess.run(
                [sys.executable, str(SCRIPTS_DIR / "validate.py"), "--config", str(cfg_path), "--csv", str(csv_path), "--html", str(html_path)],
                capture_output=True, text=True,
            )
            self.assertEqual(proc_v.returncode, 0, proc_v.stderr)
            self.assertIn("VALIDATION OK", proc_v.stdout)


class TestPublishVeille(unittest.TestCase):
    def _make_repo(self, tmp: str) -> Path:
        repo = Path(tmp)
        (repo / "price_history.csv").write_text("date,component\n", encoding="utf-8")
        (repo / "rapport.html").write_text("<html></html>", encoding="utf-8")
        return repo

    def _cp(self, cmd: list[str], rc: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)

    def test_parse_github_slug(self) -> None:
        self.assertEqual(
            publish_veille.parse_github_slug("https://github.com/V-74-C/veille-prix-config.git"),
            "V-74-C/veille-prix-config",
        )
        self.assertEqual(
            publish_veille.parse_github_slug("https://github.com/V-74-C/veille-prix-config"),
            "V-74-C/veille-prix-config",
        )
        self.assertEqual(
            publish_veille.parse_github_slug("git@github.com:V-74-C/veille-prix-config.git"),
            "V-74-C/veille-prix-config",
        )
        self.assertIsNone(publish_veille.parse_github_slug("https://gitlab.com/user/repo.git"))

    def test_error_classifiers(self) -> None:
        self.assertTrue(publish_veille.is_policy_push_error("error: RPC failed; HTTP 403 curl 22"))
        self.assertTrue(publish_veille.is_policy_push_error("Not allowed by policy"))
        self.assertTrue(publish_veille.is_policy_push_error("remote: error: GH006: Protected branch update failed"))
        self.assertFalse(publish_veille.is_policy_push_error("! [rejected] main -> main (fetch first)"))

        self.assertTrue(publish_veille.is_non_fast_forward("! [rejected] main -> main (fetch first)"))
        self.assertTrue(publish_veille.is_non_fast_forward("failed to push some refs (non-fast-forward)"))
        self.assertFalse(publish_veille.is_non_fast_forward("HTTP 403 [rejected] not allowed by policy"))

    def test_no_changes_skips_commit_and_push(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            res = publish_veille.publish_veille("morning", "msg", repo_dir=repo, runner=runner)
        self.assertFalse(res["published"])
        self.assertEqual(res["reason"], "no_changes")
        self.assertFalse(any(c[:2] == ["git", "commit"] for c in calls))
        self.assertFalse(any(c[:2] == ["git", "push"] for c in calls))

    def test_direct_main_push_succeeds(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "diff", "--cached"] and "--quiet" in cmd:
                return self._cp(cmd, rc=1)
            if cmd[:2] == ["git", "rev-parse"]:
                return self._cp(cmd, rc=0, stdout="abc1234\n")
            if cmd[:2] == ["git", "show"]:
                return self._cp(cmd, rc=0, stdout="price_history.csv\nrapport.html\n")
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            res = publish_veille.publish_veille("morning", "feat(veille): test", repo_dir=repo, runner=runner)
        self.assertTrue(res["published"])
        self.assertEqual(res["method"], "direct_main")
        self.assertEqual(res["commit"], "abc1234")
        self.assertEqual(res["branch"], "main")
        self.assertIsNone(res["pr_url"])
        self.assertIn(["git", "push", "origin", "HEAD:main"], calls)
        self.assertFalse(any(c[0] == "gh" for c in calls))

    def test_fallback_403_pushes_branch_and_opens_pr(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "diff", "--cached"] and "--quiet" in cmd:
                return self._cp(cmd, rc=1)
            if cmd[:2] == ["git", "rev-parse"]:
                return self._cp(cmd, rc=0, stdout="def5678\n")
            if cmd[:2] == ["git", "show"]:
                return self._cp(cmd, rc=0, stdout="price_history.csv\n")
            if cmd == ["git", "push", "origin", "HEAD:main"]:
                return self._cp(cmd, rc=1, stderr="error: RPC failed; HTTP 403 curl 22")
            if cmd[:3] == ["git", "remote", "get-url"]:
                return self._cp(cmd, rc=0, stdout="https://github.com/V-74-C/veille-prix-config.git\n")
            if cmd[:3] == ["gh", "pr", "create"]:
                return self._cp(cmd, rc=0, stdout="https://github.com/V-74-C/veille-prix-config/pull/42\n")
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            res = publish_veille.publish_veille(
                "morning", "feat(veille): test 403", run_date="2027-01-01", repo_dir=repo, runner=runner
            )
        self.assertTrue(res["published"])
        self.assertEqual(res["method"], "pr_auto_merge")
        self.assertTrue(res["branch"].startswith("veille/auto-2027-01-01-morning-"))
        self.assertEqual(res["pr_url"], "https://github.com/V-74-C/veille-prix-config/pull/42")
        self.assertTrue(any(c[:3] == ["gh", "pr", "create"] for c in calls))
        self.assertFalse(any(c[:2] == ["gh", "api"] for c in calls))

    def test_fallback_graphql_403_uses_rest_api(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "diff", "--cached"] and "--quiet" in cmd:
                return self._cp(cmd, rc=1)
            if cmd[:2] == ["git", "rev-parse"]:
                return self._cp(cmd, rc=0, stdout="999aaaa\n")
            if cmd[:2] == ["git", "show"]:
                return self._cp(cmd, rc=0, stdout="price_history.csv\n")
            if cmd == ["git", "push", "origin", "HEAD:main"]:
                return self._cp(cmd, rc=1, stderr="Not allowed by policy")
            if cmd[:3] == ["git", "remote", "get-url"]:
                return self._cp(cmd, rc=0, stdout="git@github.com:V-74-C/veille-prix-config.git\n")
            if cmd[:3] == ["gh", "pr", "create"]:
                return self._cp(cmd, rc=1, stderr="HTTP 403: GraphQL mutation blocked")
            if cmd[:4] == ["gh", "api", "-X", "POST"]:
                return self._cp(cmd, rc=0, stdout="https://github.com/V-74-C/veille-prix-config/pull/77\n")
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            res = publish_veille.publish_veille(
                "evening", "feat(veille): test rest", run_date="2027-01-01", repo_dir=repo, runner=runner
            )
        self.assertTrue(res["published"])
        self.assertEqual(res["method"], "pr_auto_merge")
        self.assertEqual(res["pr_url"], "https://github.com/V-74-C/veille-prix-config/pull/77")
        self.assertTrue(any(c[:4] == ["gh", "api", "-X", "POST"] and "repos/V-74-C/veille-prix-config/pulls" in c for c in calls))

    def test_non_fast_forward_raises_without_pr(self) -> None:
        calls: list[list[str]] = []

        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            calls.append(cmd)
            if cmd[:3] == ["git", "diff", "--cached"] and "--quiet" in cmd:
                return self._cp(cmd, rc=1)
            if cmd[:2] == ["git", "rev-parse"]:
                return self._cp(cmd, rc=0, stdout="111bbbb\n")
            if cmd[:2] == ["git", "show"]:
                return self._cp(cmd, rc=0, stdout="price_history.csv\n")
            if cmd == ["git", "push", "origin", "HEAD:main"]:
                return self._cp(cmd, rc=1, stderr="! [rejected] main -> main (fetch first)")
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            with self.assertRaises(RuntimeError) as ctx:
                publish_veille.publish_veille("morning", "msg", repo_dir=repo, runner=runner)
        self.assertIn("non-fast-forward", str(ctx.exception))
        self.assertFalse(any(c[0] == "gh" for c in calls))
        self.assertFalse(any("refs/heads/veille/auto-" in " ".join(c) for c in calls))

    def test_fallback_branch_push_failure_raises(self) -> None:
        def runner(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
            if cmd[:3] == ["git", "diff", "--cached"] and "--quiet" in cmd:
                return self._cp(cmd, rc=1)
            if cmd[:2] == ["git", "rev-parse"]:
                return self._cp(cmd, rc=0, stdout="222cccc\n")
            if cmd[:2] == ["git", "show"]:
                return self._cp(cmd, rc=0, stdout="price_history.csv\n")
            if cmd == ["git", "push", "origin", "HEAD:main"]:
                return self._cp(cmd, rc=1, stderr="HTTP 403 forbidden")
            if cmd[:3] == ["git", "push", "-u"]:
                return self._cp(cmd, rc=1, stderr="HTTP 403 branch push denied")
            return self._cp(cmd, rc=0)

        with tempfile.TemporaryDirectory() as tmp:
            repo = self._make_repo(tmp)
            with self.assertRaises(RuntimeError) as ctx:
                publish_veille.publish_veille("midday", "msg", repo_dir=repo, runner=runner)
        self.assertIn("branch push denied", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
