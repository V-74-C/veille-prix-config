# Règles de fiabilité — Veille prix PC (`veille-prix-config`)

Ce fichier est la **source de vérité unique** des règles métier et de fiabilité pour toutes les exécutions de veille prix (matin **09h15**, flash midi **Soldes d'hiver 13h15** du 6 au 13 janv. 2027, et flash soir **18h30**, fuseau `Europe/Paris`) sur ce dépôt.
La source de vérité **technique** des composants, EAN/SKU, ASIN Keepa, URLs, flux RSS, `active_odr`, règles tarifaires et marchands exclus est [`components.json`](components.json).

## 1. Workflow hybride automatisé (`scripts/`)

Ne jamais refaire manuellement les calculs ni le HTML de `rapport.html`. Enchaîner systématiquement :

1. `git pull --rebase` sur la branche `main`.
2. **Collecte Niveau 1 + codes promo + Dealabs RSS** :
   ```bash
   python3 scripts/fetch_prices.py --config components.json --mode morning|evening --include-dealabs --include-promos --out /tmp/veille_live.json
   ```
   Option de simulation de gros code promo palier panier (ex. Soldes TopAchat/LDLC) :
   `--promo-rule "TopAchat:0:5,500:6,1000:7"`.
3. **Complément intelligent (Niveau 2 / EU / anomalies)** :
   - Vérifier les écarts majeurs, les deals Dealabs pertinents (y compris `[ODR/BUNDLE]`) et `idealo.fr` via `google:browse` uniquement si la mention `Données datant du JJ/MM/AAAA HH:MM` respecte la fraîcheur.
   - Contrôler `parser_health` dans le JSON de collecte (`error_count >= 2` affiche automatiquement un bandeau d'alerte discret dans `rapport.html`).
   - Enrichir si besoin `--meta /tmp/veille_meta.json` (`override_best`, `stock_units`, `stock_tiers`, `stock_texts`, `short_notes`, `summary_bullets`, `bundle_offer`, `sources_footer`, `promo_footer`, `excluded_footer`, `parser_health`).
4. **Mise à jour CSV/JSON/état/variantes + rendu HTML + embed hors-ligne** :
   ```bash
   python3 scripts/update_and_render.py --config components.json --csv price_history.csv --out rapport.html --mode morning|midday|evening --snapshot /tmp/veille_live.json --meta /tmp/veille_meta.json
   ```
   - Met automatiquement à jour [`last_run_state.json`](last_run_state.json) (évite les faux positifs `STOCK CRITIQUE` répétés le midi/soir), [`variants_latest.json`](variants_latest.json) et les données hors-ligne embarquées dans [`index.html`](index.html).
   - Détecte automatiquement un changement de référence la moins chère (`⇄ autre réf.` vs J-1) et expose une notification push optionnelle (`--notify-push`, `VEILLE_NTFY_URL` ou `VEILLE_WEBHOOK_URL`) sur alerte `ACHETER` ou bundle.
5. **Validation bloquante avant commit / Gmail** :
   ```bash
   python3 scripts/validate.py --config components.json --csv price_history.csv --html rapport.html --check-targets-ref HEAD
   ```
6. **Commit & push explicites** sur `main` uniquement si `files_modified` est non vide (pas de commit vide) :
   ```bash
   git add price_history.csv components.json rapport.html index.html last_run_state.json variants_latest.json
   ```
7. Envoi Gmail :
   - **Matin (09h15)** : toujours envoyer `rapport.html` en corps HTML.
   - **Flash Midi Soldes (13h15, 6–13 janv.) & Flash Soir (18h30)** : envoyer `rapport.html` uniquement si la sortie JSON indique `"alerte_soir": true`.

## 2. Hiérarchie stricte des sources & règle matin vs flashs

1. **Niveau 1 — Prioritaire (temps réel via `curl -sSL -A "Mozilla/5.0"`)**
   - `comparateur-gamer.fr` : rafraîchi quotidiennement à **09h** et parfois **en journée (ex. 13h)**. Toujours vérifier `Prix mis à jour le JJ/MM/AAAA à HHh`.
   - Pages produit directes `HTTP 200 OK` :
     - `alternate.fr` (JSON-LD, `9,90 €` port FR par défaut ; flag `alternate_retired: true` pour surveiller sans erreur un éventuel retour en stock du Kraken non-RGB).
     - `infomaxparis.com` (JSON-LD, `11,90 €` port FR réel ; toujours utiliser `curl -sSL -A "Mozilla/5.0"` — `urllib` Python reçoit `403`).
     - `compumsa.eu` (HTML ASP.NET, `6,45 €` port FR par défaut ; distingue `stock_tier`: `"immediate"` / `text-success` vs `"supplier"` / `text-warning` avec délai fournisseur vs `"out_of_stock"`).
     - `topachat.com/bon-plan` (codes promo panier et remises paliers).
   - Flux RSS **Dealabs** configurés dans `components.json` (`dealabs_rss_feeds`), avec tag `[ODR/BUNDLE]`.
   - Domaines autorisés pouvant renvoyer `HTTP 403` en `curl` (anti-bot — **ne jamais contourner**) : `cybertek.fr`, `proshop.fr`, `caseking.de`, `corsair.com/fr/fr`, `amazon.*` direct.

2. **Niveau 2 — Complément horodaté**
   - `idealo.fr` via `google:browse` uniquement après lecture de `Données datant du JJ/MM/AAAA HH:MM` :
     - **Matin** : fraîcheur `≤ 48 h`.
     - **Midi / Soir** : retenir prioritairement les relevés **postérieurs à 10h00 le jour même** (idem pour `comparateur-gamer.fr` si horodaté `> 10h`).
   - **Marchands UE fiables** livrant en France : `Amazon.de/.es/.it`, `Proshop.fr`, `Caseking.de`, `Alternate.fr`, `Galaxus.fr`, `Compumsa.eu`, `PCcomponentes`.
   - **Complément Amazon** : les `keepa_asin` renseignés dans `components.json` exposent des liens 1-clic Keepa / Amazon.de dans [`index.html`](index.html).

3. **Sources à ne JAMAIS utiliser seules**
   - `ledenicheur.fr` (caches Google souvent vieux de 1 à 2 semaines — rejeter tout cache `> 3 jours`).
   - Extraits (`snippets`) de `google_search` (découverte d'URLs uniquement).

## 3. Arbitrage, stocks critiques, ODR & paniers groupés

- **Fraîcheur gagnante** : entre deux sources pour un même marchand, la source la plus récente prévaut toujours.
- **Anti-fausse alerte** : ne jamais déclencher `ACHETER` ni abaisser `historical_low_eur` sans corroboration temps réel (`HTTP 200 OK` en stock ou comparateur `< 24 h` non contredit).
- **Filtrage marchands** : exclure occasion, reconditionné, hors stock, marketplaces/vendeurs tiers, et marchands `< 3,5/5` (`getgoods.com`, `Pearl.fr`, `AliExpress`, `Kaufland`, `JoyBuy`). Amazon (`.fr/.de/.es/.it`) est exempté du score Trustpilot brut affiché sur Comparateur-Gamer.
- **Alerte `STOCK CRITIQUE`** : déclenchée si `≤ 1` marchand fiable en stock **ou** `≤ 5` pièces restantes connues (`stock_units`). Les flashs midi/soir ne ré-alertent que si une pièce devient nouvellement critique ou si `stock_units` baisse strictement (via `last_run_state.json`).
- **ODR actives (`active_odr`)** : renseigner les cashbacks constructeur valides dans `components.json` pour afficher le net après ODR dans `rapport.html` sans altérer les prix bruts de `price_history.csv`.
- **Panier multi-pièces même marchand** : `fetch_prices.py` compare automatiquement le port unique (et d'éventuels paliers `--promo-rule`) face aux meilleurs prix unitaires cumulés (`≥ 10 %` d'économie sur cibles cumulées = offre groupée exceptionnelle).

## 4. Protection des prix cibles calibrés (`auto_update_targets: false`)

Lorsque `pricing_rules.auto_update_targets` vaut `false` dans `components.json` :
1. Continuer à mettre à jour `historical_low_eur` (si corroboré) et `market_avg_30d_eur` (médiane top 3 avant 7 jours, moyenne glissante 30j dès 7 jours).
2. Ne **jamais** écraser ni recalculer `target_price_eur` (vérifié par `scripts/validate.py --check-targets-ref HEAD`).
3. Déclencher `ACHETER` **uniquement** sur `total_eur <= target_price_eur` (hors offre groupée exceptionnelle `≥ 10 %`). La règle alternative `-5 % vs market_avg_30d_eur` est désactivée.

## 5. Cycle de vie d'achat échelonné, tableau de bord hors-ligne & CI

- Marquer un achat ou une réception en 1 commande :
  ```bash
  python3 scripts/mark_purchased.py "Corsair RM850x" --status ordered --price 119.90 --merchant Amazon.fr
  ```
  (Calcule automatiquement la date limite de rétractation : `30j` Amazon/Alternate, `14j` sinon ; affiche le compte à rebours `J-X` et le rappel `noyau_14j` dans `rapport.html` et `index.html`, puis relance rendu + validation.)
- [`index.html`](index.html) intègre un mode hors-ligne embarqué (`window.__VEILLE_EMBED__`) fonctionnant par simple double-clic (`file://`) sans serveur ni dépôt public, avec courbes Chart.js enrichies (infobulles marchand/variante/écart cible), liens Keepa/AMZ.de, badge `⇄ autre réf.` et comparatif des variantes avec pastilles `Stock`/`Fourn.` ([`variants_latest.json`](variants_latest.json)).
- Tests unitaires & CI (`.github/workflows/ci.yml`) : `python3 -m unittest discover -s scripts -p "test_*.py" -v`, `scripts/validate.py`, et vérification syntaxe JS `node --check`. [`.gitignore`](.gitignore) ignore `__pycache__/` et les temporaires.

## 6. Récapitulatif des références suivies (miroir de `components.json`)

| Composant | Lot | Variantes / EAN suivis |
|---|---|---|
| Thermaltake The Tower 600 - Bumblebee | `passif` | `CA-1Z1-00M4WN-00` (`4711475648562`, Keepa `B0DT4NN3R7`) |
| AMD Ryzen 7 9800X3D | `noyau_14j` | Boxed `100-100001084WOF` (`730143315289`, Keepa `B0DKFMSMYK`) · Tray réf. (`8592978592660`) |
| Carte mère ATX B850 WiFi | `noyau_14j` | ASUS TUF Gaming B850-Plus WiFi (`4711387781609`, `B0DP5DQPRC`) · MSI MAG B850 Tomahawk MAX WiFi (`4711377290623`, `B0DPKVF29H`) |
| RTX 5070 Ti 16 Go (Noire) | `gpu` | MSI Ventus 3X OC (`4711377301589`, `B0DV9GC9SR`) · Asus PRIME OC (`4711387861516`, `B0DVGVZZYY`) · Asus TUF OC (`4711387861455`, `B0DVH1Y9VN`) · PNY Triple Fan (`751492794594`, `B0DXL7GSYC`) · Gigabyte Windforce OC SFF (`4719331355579`) · Gigabyte Windforce OC V2 (`4719331357023`) · Gigabyte Gaming OC (`4719331355562`) · Gainward Phoenix-S GS (`4710562245530`, `B0FGV38DW1`) |
| 32 Go (2x16 Go) DDR5-6000 CL30 (Noir) | `noyau_14j` | Corsair Vengeance EXPO (`840006673293`) · G.Skill Trident Z5 Neo (`4713294230454`, `B0BFCV7JZ8`) · Kingston Fury Beast EXPO (`740617342994`) · G.Skill Flare X5 EXPO (`4713294230539`, `B0BYWB3ZXF`) |
| NZXT Kraken Elite 360 (Noir, non-RGB) | `passif` | `RL-KN36E-B2` (`5056547204130`, Keepa `B0D9GWDTHZ`) |
| SSD NVMe M.2 2 To (optionnel) | `passif` | Samsung 990 Pro (`8806094215038`) · WD Black SN850X (`718037891408`) |
| Alimentation 850W ATX 3.1 | `passif` | Corsair RM850x 2024 (`840006667445`, `B0D9C1DT62`) · Seasonic Focus GX-850 ATX 3.1 (`4711173878438`, `B0CSN7KNF6`) |
