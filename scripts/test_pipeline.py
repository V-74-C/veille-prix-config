#!/usr/bin/env python3
"""Offline stdlib unit tests for veille-prix-config scripts pipeline."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))

import fetch_prices  # noqa: E402
import mark_purchased  # noqa: E402
import update_and_render  # noqa: E402

PARIS_TZ = ZoneInfo("Europe/Paris")


def sample_policy() -> dict:
    return {
        "min_trustpilot": 3.5,
        "trustpilot_exempt_merchants": ["Amazon.fr", "Amazon.de"],
        "excluded_substrings": ["getgoods", "aliexpress", "joybuy"],
        "default_shipping_eur": {"Amazon.fr": 0.0, "Compumsa.eu": 6.45, "Alternate.fr": 9.9},
    }


class TestVeillePipeline(unittest.TestCase):
    def test_parse_euro_formats(self) -> None:
        self.assertEqual(fetch_prices.parse_euro("2.067,90 € TTC"), 2067.90)
        self.assertEqual(fetch_prices.parse_euro("1 570,90\xa0€"), 1570.90)
        self.assertEqual(fetch_prices.parse_euro("176.9"), 176.90)
        self.assertEqual(fetch_prices.parse_euro(176.9), 176.90)
        self.assertEqual(fetch_prices.parse_euro("1,570.90"), 1570.90)
        self.assertEqual(fetch_prices.parse_euro("1.200 €"), 1200.0)
        self.assertEqual(fetch_prices.parse_euro("444,90 €&nbsp;TTC"), 444.90)
        self.assertIsNone(fetch_prices.parse_euro("indisponible"))

    def test_parse_comparateur_gamer_shipping_and_filters(self) -> None:
        now = datetime(2026, 12, 31, 14, 0, tzinfo=PARIS_TZ)
        html = """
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
            <td><img alt="CDiscount"><span>★ 4,1 · 288 000 avis</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>+4,99 €</td>
            <td><div class="price-main">147,79 €</div><div class="price-ship">dont 142,80 € produit</div></td>
            <td><a href="https://example.com/cd">Go</a></td>
          </tr>
          <tr>
            <td><img alt="Fnac"><span>★ 4,0</span></td>
            <td><div class="offer-name">Corsair RM850x ATX 3.1</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">179,99 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://example.com/fnac">Go</a></td>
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
            <td><img alt="Top Achat"><span>★ 4,2</span></td>
            <td><div class="offer-name">NZXT Kraken Elite 360 RGB Black</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">220,00 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://example.com/rgb">Go</a></td>
          </tr>
          <tr>
            <td><img alt="Grosbill"><span>★ 4,3</span></td>
            <td><div class="offer-name">ASUS TUF B850M-Plus WiFi</div></td>
            <td><span class="stock-dot sd-green">En stock</span></td>
            <td>Gratuite</td>
            <td><div class="price-main">180,00 €</div><div class="price-ship">Tout inclus</div></td>
            <td><a href="https://example.com/b850m">Go</a></td>
          </tr>
        </table>
        """
        comp_psu = {"name": "Alimentation 850W ATX 3.1", "notes": "ATX 3.1"}
        sku = {"label": "RM850x", "ean": "840006667445"}
        res = fetch_prices.parse_comparateur_gamer(
            "https://www.comparateur-gamer.fr/prix/test", html, sku, comp_psu, sample_policy(), now
        )
        rel = res["reliable_offers"]
        exc = res["excluded_offers"]
        # Amazon, Cdiscount, Fnac, TopAchat, Grosbill pass PSU filter; getgoods excluded
        self.assertEqual(len(rel), 5)
        self.assertEqual(len(exc), 1)
        self.assertTrue("getgoods" in exc[0]["exclude_reason"])

        by_m = {o["merchant"]: o for o in rel}
        self.assertEqual(by_m["Amazon.fr"]["total_eur"], 142.49)
        self.assertEqual(by_m["Cdiscount"]["price_eur"], 142.80)
        self.assertEqual(by_m["Cdiscount"]["shipping_eur"], 4.99)
        self.assertEqual(by_m["Cdiscount"]["total_eur"], 147.79)
        self.assertEqual(by_m["Fnac"]["shipping_eur"], 0.0)
        self.assertEqual(by_m["Fnac"]["total_eur"], 179.99)

        # Component-specific guardrails
        self.assertEqual(
            fetch_prices.is_excluded_offer(
                "TopAchat",
                "NZXT Kraken Elite 360 RGB Black",
                4.2,
                sample_policy(),
                {"name": "NZXT Kraken Elite 360 (Noir, non-RGB)", "notes": "NON-RGB"},
            ),
            "component_mismatch:rgb_excluded",
        )
        self.assertIsNone(
            fetch_prices.is_excluded_offer(
                "Cybertek",
                "NZXT Kraken Elite 360 (non-RGB)",
                4.5,
                sample_policy(),
                {"name": "NZXT Kraken Elite 360 (Noir, non-RGB)", "notes": "NON-RGB"},
            )
        )
        self.assertEqual(
            fetch_prices.is_excluded_offer(
                "Grosbill",
                "ASUS TUF B850M-Plus WiFi",
                4.3,
                sample_policy(),
                {"name": "Carte mère ATX B850 WiFi", "notes": "exclure les formats micro-ATX (B850M)"},
            ),
            "component_mismatch:micro_atx_excluded",
        )

    def test_parse_compumsa(self) -> None:
        now = datetime(2026, 12, 31, 14, 0, tzinfo=PARIS_TZ)
        html_ok = """
        <h1>Asus TUF RTX 5070 Ti</h1>
        <span id="ContentPlaceHolderMain_LabelPrice" class="prix-item">2.067,90 €&nbsp;TTC</span>
        <div class="stock-item"><strong><span class="text-warning text-uppercase">3 à 4 jours</span></strong></div>
        """
        html_oos = """
        <h1>Sold Out GPU</h1>
        <span id="ContentPlaceHolderMain_LabelPrice" class="prix-item">1.200,00 €&nbsp;TTC</span>
        <div class="stock-item"><span class="text-danger">Indisponible</span></div>
        """
        html_imm = """
        <h1>Kingston Fury Beast DDR5</h1>
        <span id="ContentPlaceHolderMain_LabelPrice" class="prix-item">649,90 €&nbsp;TTC</span>
        <div class="stock-item"><strong><span class="text-success">En stock</span></strong></div>
        """
        comp = {"name": "RTX 5070 Ti 16 Go (Noire)", "notes": ""}
        sku = {"label": "Asus TUF", "ean": "4711387861455"}
        r_ok = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/1", html_ok, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_ok["reliable_offers"]), 1)
        off = r_ok["reliable_offers"][0]
        self.assertEqual(off["price_eur"], 2067.90)
        self.assertEqual(off["shipping_eur"], 6.45)
        self.assertEqual(off["total_eur"], 2074.35)
        self.assertEqual(off["stock_tier"], "supplier")
        self.assertEqual(off["stock_text"], "Fourn. 3 à 4 jours")

        r_imm = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/3", html_imm, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_imm["reliable_offers"]), 1)
        off_imm = r_imm["reliable_offers"][0]
        self.assertEqual(off_imm["stock_tier"], "immediate")
        self.assertEqual(off_imm["stock_text"], "En stock")

        r_oos = fetch_prices.parse_compumsa("https://www.compumsa.eu/item/2", html_oos, sku, comp, sample_policy(), now)
        self.assertEqual(len(r_oos["reliable_offers"]), 0)
        self.assertEqual(len(r_oos["excluded_offers"]), 1)
        self.assertEqual(r_oos["excluded_offers"][0]["stock_tier"], "out_of_stock")

    def test_cart_scenarios_with_tiered_promo_rule(self) -> None:
        promo_rules = fetch_prices.parse_promo_rules(["TopAchat:0:5,500:6,1000:7"])
        comps_data = {
            "CPU": {
                "offers_primary": [
                    {"merchant": "Galaxus.fr", "price_eur": 440.0, "shipping_eur": 0.0, "total_eur": 440.0},
                    {"merchant": "TopAchat", "price_eur": 460.0, "shipping_eur": 6.95, "total_eur": 466.95},
                ]
            },
            "RAM": {
                "offers_primary": [
                    {"merchant": "PCcomponentes", "price_eur": 700.0, "shipping_eur": 0.0, "total_eur": 700.0},
                    {"merchant": "TopAchat", "price_eur": 720.0, "shipping_eur": 6.95, "total_eur": 726.95},
                ]
            },
        }
        scs = fetch_prices.compute_cart_scenarios(comps_data, ["CPU", "RAM"], promo_rules=promo_rules)
        self.assertEqual(len(scs), 1)
        sc = scs[0]
        self.assertEqual(sc["merchant"], "TopAchat")
        self.assertEqual(sc["cart_products_eur"], 1180.0)
        self.assertEqual(sc["promo_pct"], 7.0)
        self.assertEqual(sc["promo_discount_eur"], 82.60)
        self.assertEqual(sc["net_cart_total_eur"], round(1180.0 + 6.95 - 82.60, 2))
        self.assertTrue(sc["is_cheaper"])

    def test_rolling_7d_avg_and_target_lock_and_stateful_alerts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            cfg_path = tdir / "components.json"
            csv_path = tdir / "price_history.csv"
            html_path = tdir / "rapport.html"
            dash_path = tdir / "index.html"
            state_path = tdir / "last_run_state.json"

            cfg = {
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
                        "market_avg_30d_eur": 450,
                        "historical_low_eur": 440.0,
                        "target_price_eur": 395,
                        "max_price_eur": None,
                        "tracked_skus": [],
                    },
                ],
            }
            cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

            # Seed 6 days of history + morning run creates day 7 -> rolling avg kicks in
            csv_lines = [
                "date,component,variant,price_eur,shipping_eur,total_eur,merchant,url,in_stock",
                *[
                    f"2026-12-{25 + i:02d},Boîtier Test,V1,190.10,9.90,200.00,Alternate.fr,https://www.alternate.fr/p/{i},true"
                    for i in range(6)
                ],
                *[
                    f"2026-12-{25 + i:02d},CPU Test,Box,440.00,0.00,440.00,Galaxus.fr,https://www.galaxus.fr/p/{i},true"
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

            # Day 7 morning: Boîtier at 180.00 (-10% vs avg 200, STILL > target 165 -> must NOT be ACHETER!)
            snap_m = tdir / "snap_m.json"
            snap_m.write_text(
                json.dumps(
                    {
                        "components": {
                            "Boîtier Test": {
                                "best_offer": {
                                    "price_eur": 170.10,
                                    "shipping_eur": 9.90,
                                    "total_eur": 180.00,
                                    "merchant": "Alternate.fr",
                                    "sku_label": "V1</script>",
                                    "url": "https://www.alternate.fr/p/7",
                                    "corroborated": True,
                                },
                                "reliable_in_stock_count": 1,
                                "stock_units": 5,
                            },
                            "CPU Test": {
                                "best_offer": {
                                    "price_eur": 440.00,
                                    "shipping_eur": 0.00,
                                    "total_eur": 440.00,
                                    "merchant": "Galaxus.fr",
                                    "sku_label": "Box",
                                    "url": "https://www.galaxus.fr/p/7",
                                    "corroborated": True,
                                },
                                "reliable_in_stock_count": 5,
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--out", str(html_path),
                    "--state", str(state_path),
                    "--dashboard", str(dash_path),
                    "--mode", "morning",
                    "--date", "2026-12-31",
                    "--snapshot", str(snap_m),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            out_m = json.loads(res.stdout)
            self.assertEqual(out_m["buy_count"], 0)  # No false -5% vs avg ACHETER!
            self.assertEqual(out_m["critical_stock_count"], 1)
            self.assertTrue(out_m["state_written"])
            self.assertTrue(out_m["dashboard_updated"])

            updated_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            boitier = updated_cfg["components"][0]
            self.assertEqual(boitier["target_price_eur"], 165)  # Strict target lock!
            self.assertEqual(boitier["market_avg_30d_eur"], round((200 * 6 + 180) / 7))
            self.assertEqual(boitier["historical_low_eur"], 180.0)

            # Verify ODR rendered and offline embed escaped </script>
            rep_html = html_path.read_text(encoding="utf-8")
            self.assertIn("Net ODR -20 € : 160,00 €", rep_html)
            dash_src = dash_path.read_text(encoding="utf-8")
            self.assertIn("V1<\\/script>", dash_src)
            self.assertNotIn("V1</script>", dash_src.split("veille-embed-data")[1].split("VEILLE_EMBED_END")[0].replace(";</script>", ""))

            # Evening run with SAME critical stock (1 merchant, 5 units) -> must NOT re-alert!
            res_ev1 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--out", str(html_path),
                    "--state", str(state_path),
                    "--dashboard", str(dash_path),
                    "--mode", "evening",
                    "--date", "2026-12-31",
                    "--snapshot", str(snap_m),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertFalse(json.loads(res_ev1.stdout)["alerte_soir"])

            # Evening run with stock_units drop 5 -> 2 -> MUST alert!
            snap_ev2 = tdir / "snap_ev2.json"
            data_ev2 = json.loads(snap_m.read_text(encoding="utf-8"))
            data_ev2["components"]["Boîtier Test"]["stock_units"] = 2
            snap_ev2.write_text(json.dumps(data_ev2), encoding="utf-8")
            res_ev2 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--out", str(html_path),
                    "--state", str(state_path),
                    "--dashboard", str(dash_path),
                    "--mode", "evening",
                    "--date", "2026-12-31",
                    "--snapshot", str(snap_ev2),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(res_ev2.stdout)["alerte_soir"])

            # Evening run with >= 5% drop on CPU -> MUST alert!
            snap_ev3 = tdir / "snap_ev3.json"
            data_ev3 = json.loads(snap_ev2.read_text(encoding="utf-8"))
            data_ev3["components"]["CPU Test"]["best_offer"]["price_eur"] = 415.0
            data_ev3["components"]["CPU Test"]["best_offer"]["total_eur"] = 415.0
            snap_ev3.write_text(json.dumps(data_ev3), encoding="utf-8")
            res_ev3 = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "update_and_render.py"),
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--out", str(html_path),
                    "--state", str(state_path),
                    "--dashboard", str(dash_path),
                    "--mode", "evening",
                    "--date", "2026-12-31",
                    "--snapshot", str(snap_ev3),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            self.assertTrue(json.loads(res_ev3.stdout)["alerte_soir"])

            # Test mark_purchased.py end-to-end (default 30d Alternate, 14d Cybertek, + validate.py)
            mark_purchased.main(
                [
                    "CPU Test",
                    "--status", "ordered",
                    "--price", "415.00",
                    "--merchant", "Alternate.fr",
                    "--date", "2026-12-31",
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--html", str(html_path),
                ]
            )
            cfg_after = json.loads(cfg_path.read_text(encoding="utf-8"))
            cpu_pur = cfg_after["components"][1]["purchased"]
            self.assertEqual(cpu_pur["return_days"], 30)
            self.assertEqual(cpu_pur["return_deadline"], "2027-01-30")
            rep_after = html_path.read_text(encoding="utf-8")
            self.assertIn("Progression config :", rep_after)
            self.assertIn("Rétractation : J-30", rep_after)

            # Revert to watching and confirm default 14d for Cybertek
            self.assertEqual(mark_purchased.default_return_days("Cybertek"), 14)
            mark_purchased.main(
                [
                    "CPU Test",
                    "--status", "watching",
                    "--config", str(cfg_path),
                    "--csv", str(csv_path),
                    "--html", str(html_path),
                ]
            )
            cfg_rev = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertIsNone(cfg_rev["components"][1]["purchased"])

    def test_phase3_badges_parser_health_and_push(self) -> None:
        cfg = {
            "currency": "EUR",
            "region": "FR",
            "pricing_rules": {
                "auto_update_targets": False,
                "window_days": 30,
                "min_days_for_rolling_avg": 7,
            },
            "already_owned": [],
            "components": [
                {
                    "name": "32 Go DDR5",
                    "category": "RAM",
                    "status": "watching",
                    "optional": False,
                    "buy_group": "noyau_14j",
                    "market_avg_30d_eur": 700,
                    "historical_low_eur": 656.35,
                    "target_price_eur": 660,
                }
            ],
        }
        items = [
            {
                "comp": cfg["components"][0],
                "row": {
                    "date": "2026-12-31",
                    "component": "32 Go DDR5",
                    "variant": "Kingston Fury Beast",
                    "price_eur": "649.90",
                    "shipping_eur": "6.45",
                    "total_eur": "656.35",
                    "merchant": "Compumsa.eu",
                    "url": "https://www.compumsa.eu/item/test",
                    "in_stock": "true",
                },
                "prev_total": 690.0,
                "status": "ACHETER",
                "status_reason": "≤ cible",
                "critical_stock": False,
                "critical_reason": "",
                "reliable_in_stock_count": 3,
                "stock_units": None,
                "stock_tier": "supplier",
                "stock_text": "Fourn. 1 à 6 jours",
                "variant_changed": True,
                "short_note": "Test note",
                "active_odr": None,
                "triggered_evening": True,
            }
        ]
        html_1err = update_and_render.render_html(
            cfg=cfg,
            mode="morning",
            run_date="2026-12-31",
            items=items,
            purchased_comps=[],
            prev_total_remaining=690.0,
            days_count=4,
            meta={"parser_health": {"error_count": 1, "errors": [{"source": "compumsa.eu", "error": "timeout"}]}},
        )
        self.assertIn("⇄ autre réf.", html_1err)
        self.assertIn("Fourn. 1 à 6 jours", html_1err)
        self.assertNotIn("⚠ Santé parsers :", html_1err)

        html_2err = update_and_render.render_html(
            cfg=cfg,
            mode="morning",
            run_date="2026-12-31",
            items=items,
            purchased_comps=[],
            prev_total_remaining=690.0,
            days_count=4,
            meta={
                "parser_health": {
                    "error_count": 2,
                    "errors": [
                        {"source": "compumsa.eu", "component": "RAM", "sku_label": "KF560", "http_status": 500, "error": "http_500"},
                        {"source": "alternate.fr", "component": "Boîtier", "sku_label": "T600", "http_status": 200, "error": "jsonld_product_not_found"},
                    ],
                }
            },
        )
        self.assertIn("⚠ Santé parsers :", html_2err)
        self.assertIn("2 fiche(s) en erreur", html_2err)
        self.assertIn("compumsa.eu", html_2err)
        self.assertIn("jsonld_product_not_found", html_2err)

        msg = update_and_render.build_push_message(
            mode="midday",
            buy_items=items,
            bundle={"description": "TopAchat -7%"},
            total_remaining=3507.43,
        )
        self.assertIn("[Veille PC Flash Midi]", msg)
        self.assertIn("BUNDLE : TopAchat -7%", msg)
        self.assertIn("ACHETER 32 Go DDR5 : 656,35 € chez Compumsa.eu (cible 660 €)", msg)
        self.assertIn("Reste obligatoire : 3 507 €", msg)


if __name__ == "__main__":
    unittest.main()
