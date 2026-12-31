# Règles de fiabilité — Veille prix PC (`veille-prix-config`)

Ce fichier est la **source de vérité unique** des règles métier et de fiabilité pour toutes les exécutions de veille prix (matin **09h15** et flash soir **18h30**, fuseau `Europe/Paris`) sur ce dépôt.
La source de vérité **technique** des composants, EAN/SKU, URLs, flux RSS, règles tarifaires et marchands exclus est [`components.json`](components.json).

## 1. Workflow hybride automatisé (`scripts/`)

Ne jamais refaire manuellement les calculs ni le HTML de `rapport.html`. Enchaîner systématiquement :

1. `git pull --rebase` sur la branche `main`.
2. **Collecte Niveau 1 + codes promo + Dealabs RSS** :
   ```bash
   python3 scripts/fetch_prices.py --config components.json --mode morning|evening --include-dealabs --include-promos --out /tmp/veille_live.json
   ```
3. **Complément intelligent (Niveau 2 / EU / anomalies)** :
   - Vérifier les éventuels écarts majeurs, les deals Dealabs pertinents et `idealo.fr` via `google:browse` uniquement si la mention `Données datant du JJ/MM/AAAA HH:MM` respecte la fraîcheur.
   - Enrichir si besoin le JSON (`/tmp/veille_live.json` ou `--meta /tmp/veille_meta.json`) avec : `override_best`, `stock_units` (ex. nb de pièces restantes chez Cybertek), `short_note`, `summary_bullets`, `bundle_offer`, `sources_footer`, `promo_footer`, `excluded_footer`.
4. **Mise à jour CSV/JSON + rendu HTML** :
   ```bash
   python3 scripts/update_and_render.py --config components.json --csv price_history.csv --out rapport.html --mode morning|evening --snapshot /tmp/veille_live.json --meta /tmp/veille_meta.json
   ```
5. **Validation bloquante avant commit / Gmail** :
   ```bash
   python3 scripts/validate.py --config components.json --csv price_history.csv --html rapport.html --check-targets-ref HEAD
   ```
6. Commit & push sur `main` uniquement si des fichiers ont été modifiés (pas de commit vide).
7. Envoi Gmail :
   - **Matin (09h15)** : toujours envoyer `rapport.html` en corps HTML.
   - **Soir (18h30)** : envoyer `rapport.html` uniquement si la sortie JSON indique `"alerte_soir": true`.

## 2. Hiérarchie stricte des sources & règle matin vs soir

1. **Niveau 1 — Prioritaire (temps réel via `curl -sSL -A "Mozilla/5.0"`)**
   - `comparateur-gamer.fr` : rafraîchi quotidiennement à **09h** et parfois **en journée (ex. 13h)**. Toujours vérifier `Prix mis à jour le JJ/MM/AAAA à HHh`.
   - Pages produit directes `HTTP 200 OK` (JSON-LD) :
     - `alternate.fr` (`9,90 €` port FR par défaut, vérifié JSON-LD).
     - `infomaxparis.com` (`11,90 €` port FR réel JSON-LD ; toujours utiliser `curl -sSL -A "Mozilla/5.0"` — `urllib` Python reçoit `403`).
     - `compumsa.eu` (complément ponctuel).
     - `topachat.com/bon-plan` (codes promo panier et remises paliers).
   - flux RSS **Dealabs** configurés dans `components.json` (`dealabs_rss_feeds`).
   - Domaines autorisés pouvant renvoyer `HTTP 403` en `curl` (anti-bot — **ne jamais contourner**) : `cybertek.fr`, `proshop.fr`, `caseking.de`, `corsair.com/fr/fr`, `amazon.*` direct.

2. **Niveau 2 — Complément horodaté**
   - `idealo.fr` via `google:browse` uniquement après lecture de `Données datant du JJ/MM/AAAA HH:MM` :
     - **Matin** : fraîcheur `≤ 48 h`.
     - **Soir** : retenir prioritairement les relevés **postérieurs à 10h00 le jour même** (idem pour `comparateur-gamer.fr` si horodaté `> 10h`).
   - **Marchands UE fiables** livrant en France : `Amazon.de/.es/.it`, `Proshop.fr`, `Caseking.de`, `Alternate.fr`, `Galaxus.fr`, `Compumsa.eu`, `PCcomponentes`.
   - **Complément Amazon** : les ASIN renseignés (`keepa_asin`) permettent de poser en parallèle des alertes gratuites **Keepa** pour capter les ventes flash bloquées au scraping direct.

3. **Sources à ne JAMAIS utiliser seules**
   - `ledenicheur.fr` (caches Google souvent vieux de 1 à 2 semaines — rejeter tout cache `> 3 jours`).
   - Extraits (`snippets`) de `google_search` (découverte d'URLs uniquement).

## 3. Arbitrage (« fraîcheur gagnante ») & garde-fou anti-fausse alerte

- Pour un même marchand entre deux sources, **la source la plus récente prévaut toujours** (ne jamais retenir un prix inférieur issu d'un cache plus ancien).
- Ne **jamais** déclencher `ACHETER` ni abaisser `historical_low_eur` sans corroboration temps réel (page directe `HTTP 200 OK` en stock ou comparateur horodaté `< 24 h` non contredit).

## 4. Filtrage marchands, stocks critiques & paniers groupés

- Exclure : occasion, reconditionné, hors stock (`Indisponible` / `OutOfStock`), marketplaces/vendeurs tiers, et marchands `< 3,5/5` (`getgoods.com`, `Pearl.fr`, `AliExpress`, `Kaufland`, etc. — liste dans `merchants_policy`). Amazon (.fr/.de/.es/.it) est exempté du score Trustpilot brut affiché sur Comparateur-Gamer.
- **Alerte `STOCK CRITIQUE`** : déclenchée automatiquement sur une pièce obligatoire suivie si `≤ 1` marchand fiable en stock **ou** `≤ 5` pièces restantes connues (`stock_units`).
- **Panier multi-pièces même marchand** : `fetch_prices.py` compare automatiquement le regroupement de `≥ 2` pièces obligatoires chez un même marchand (port unique) face aux meilleurs prix unitaires cumulés. Une **offre groupée exceptionnelle** est signalée si l'économie atteint `≥ 10 %` sur les cibles cumulées.

## 5. Protection des prix cibles calibrés (`auto_update_targets: false`)

Lorsque `pricing_rules.auto_update_targets` vaut `false` dans `components.json` :
1. Continuer à mettre à jour `historical_low_eur` (si corroboré) et `market_avg_30d_eur` (médiane top 3 avant 7 jours, moyenne glissante 30j dès 7 jours).
2. Ne **jamais** écraser ni recalculer `target_price_eur` (vérifié par `scripts/validate.py --check-targets-ref HEAD`).
3. Déclencher `ACHETER` **uniquement** sur `total_eur <= target_price_eur` (hors offre groupée exceptionnelle `≥ 10 %`). La règle alternative `-5 % vs market_avg_30d_eur` est désactivée.

## 6. Cycle de vie d'achat échelonné & tableau de bord

- Chaque composant possède dans `components.json` :
  - `"status"` : `"watching"` (suivi actif), `"ordered"` (commandé), ou `"received"` (reçu).
  - `"purchased"` : `null` ou `{"price_eur": ..., "date": "YYYY-MM-DD", "merchant": "...", "variant": "...", "url": "..."}`.
  - `"buy_group"` : `"passif"` (sans risque de délai), `"noyau_14j"` (CPU + CM + RAM à regrouper dans la fenêtre légale de 14j pour tester le POST), `"gpu"`.
- Conserver les fins de ligne LF (`\n`) dans `price_history.csv` (garanti par `update_and_render.py` et vérifié par `validate.py`).
- [`index.html`](index.html) affiche les courbes interactives d'évolution (Chart.js) à partir de `components.json` et `price_history.csv`.

## 7. Récapitulatif des références suivies (miroir de `components.json`)

| Composant | Lot | Variantes / EAN suivis |
|---|---|---|
| Thermaltake The Tower 600 - Bumblebee | `passif` | `CA-1Z1-00M4WN-00` (`4711475648562`) |
| AMD Ryzen 7 9800X3D | `noyau_14j` | Boxed `100-100001084WOF` (`730143315289`) · Tray réf. (`8592978592660`) |
| Carte mère ATX B850 WiFi | `noyau_14j` | ASUS TUF Gaming B850-Plus WiFi (`4711387781609`) · MSI MAG B850 Tomahawk MAX WiFi (`4711377290623`) |
| RTX 5070 Ti 16 Go (Noire) | `gpu` | MSI Ventus 3X OC (`4711377301589`) · Asus PRIME OC (`4711387861516`) · Asus TUF OC (`4711387861455`) · PNY Triple Fan (`751492794594`) · Gigabyte Windforce OC SFF (`4719331355579`) · Gigabyte Gaming OC (`4719331355562`) · Gainward Phoenix-S GS (`4710562245530`) |
| 32 Go (2x16 Go) DDR5-6000 CL30 (Noir) | `noyau_14j` | Corsair Vengeance EXPO (`840006673293`) · G.Skill Trident Z5 Neo (`4713294230454`) · Kingston Fury Beast EXPO (`740617342994`) · G.Skill Flare X5 EXPO (`4713294230539`) |
| NZXT Kraken Elite 360 (Noir, non-RGB) | `passif` | `RL-KN36E-B2` (`5056547204130`) |
| SSD NVMe M.2 2 To (optionnel) | `passif` | Samsung 990 Pro (`8806094215038`) · WD Black SN850X (`718037891408`) |
| Alimentation 850W ATX 3.1 | `passif` | Corsair RM850x 2024 (`840006667445`, Keepa `B0D9C1DT62`) · Seasonic Focus GX-850 ATX 3.1 (`4711173878438`) |
