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

        // evalStatus aligned with Python (watch margin + J-1 drop + 7d pullback)
        const rules = { watch_margin_pct: 7, watch_drop_7d_pct: 3 };
        assert.strictEqual(evalStatus(650, compRam, rules).label, "ACHETER");
        assert.strictEqual(evalStatus(700, compRam, rules).label, "SURVEILLER");
        assert.strictEqual(evalStatus(800, compRam, rules, 850, 850).label, "SURVEILLER");
        assert.strictEqual(evalStatus(800, compRam, rules, 800, 805).label, "ATTENDRE");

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


if __name__ == "__main__":
    unittest.main()
