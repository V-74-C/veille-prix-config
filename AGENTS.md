# Règles de fiabilité — Veille prix PC (`veille-prix-config`)

Ce fichier est la **source de vérité unique** des règles métier et de fiabilité pour toutes les exécutions de veille prix (matin **09h15**, flash midi **Soldes d'hiver 13h15** du 6 au 13 janv. 2027, et flash soir **18h30**, fuseau `Europe/Paris`) sur ce dépôt.
La source de vérité **technique** des composants, EAN/SKU, `alt_eans`, ASIN Keepa, URLs, flux RSS FR/DE, `exclude_keywords`, `dealabs_require_all`, `active_odr`, règles tarifaires et marchands exclus est [`components.json`](components.json).

## 1. Workflow hybride automatisé (`scripts/`)

Ne jamais refaire manuellement les calculs ni le HTML de `rapport.html`. Les constantes et helpers partagés vivent dans [`scripts/common.py`](scripts/common.py). Enchaîner systématiquement :

1. `git pull --rebase` sur la branche `main`.
2. **Collecte Niveau 1 + codes promo + Dealabs FR & MyDealz DE RSS** :
   ```bash
   python3 scripts/fetch_prices.py --config components.json --mode morning|midday|evening --include-dealabs --include-promos --out /tmp/veille_live.json
   ```
   - `--mode midday` filtre Dealabs/MyDealz à `< 6 h` (configurable via `--dealabs-max-age`) ; `--mode evening` à `< 12 h` ; `--mode morning` à `< 24 h`.
   - En `midday`/`evening`, les relevés `comparateur-gamer.fr` antérieurs à `10h00` le jour même sont automatiquement marqués `stale_morning_cg` et écartés des offres fraîches (sans déclencher de faux `STOCK CRITIQUE`).
   - Option de simulation de gros code promo palier panier (pourcentage, plafonné ou remise fixe EUR) :
     `--promo-rule "TopAchat:0:5,500:6,1000:7%:max100"` ou `--promo-rule "TopAchat:500:-40EUR"`.
   - Plafond de concurrence par domaine (`--max-per-host 2`) et **circuit-breaker** (2 timeouts `HTTP 0` consécutifs court-circuitent les autres fiches du domaine sans polluer ni ralentir la collecte).
3. **Complément intelligent (Niveau 2 / EU / anomalies)** :
   - Vérifier les écarts majeurs, les deals Dealabs FR (incl. `alimentation-pc`) / MyDealz DE pertinents (y compris `[SOUS CIBLE !]` et `[ODR/BUNDLE]`) et `idealo.fr` via `google:browse` uniquement si la mention `Données datant du JJ/MM/AAAA HH:MM` respecte la fraîcheur.
   - Contrôler `parser_health` dans le JSON de collecte : les **incidents réseau par domaine** (`network_domains`) sont séparés des **erreurs de sélecteurs HTML / HTTP** (`selector_errors` / `http_error_count`) pour éviter les fausses alertes dans `rapport.html`. Les tables vides/absentes et timestamps manquants sur `comparateur-gamer.fr` remontent comme erreurs explicites.
   - Enrichir si besoin `--meta /tmp/veille_meta.json` (`override_best` **directement pris en charge**, `stock_units`, `stock_tiers`, `stock_texts`, `short_notes`, `summary_bullets`, `bundle_offer`, `sources_footer`, `promo_footer`, `excluded_footer`, `parser_health`).
4. **Mise à jour CSV/JSON/état/variantes/journal + rendu HTML + embed hors-ligne** :
   ```bash
   python3 scripts/update_and_render.py --config components.json --csv price_history.csv --out rapport.html --mode morning|midday|evening --snapshot /tmp/veille_live.json --meta /tmp/veille_meta.json
   ```
   - Ajouter `--force-replace-today` lors d'un rectificatif le même jour pour remplacer une ligne CSV même si le nouveau prix corroboré est plus élevé.
   - Met à jour [`last_run_state.json`](last_run_state.json) (préserve `stock_units` et `reliable_in_stock_counts` en intra-journée, réinitialise les unités d'un jour à l'autre, déduplique les deals communautaires via `seen_deal_urls`), [`variants_latest.json`](variants_latest.json) (variantes en stock + en rupture + matrice `merchant_offers`), [`runs_log.jsonl`](runs_log.jsonl) (historique compact des exécutions + `unreachable_domains`) et l'embed hors-ligne de [`index.html`](index.html).
   - Évite tout commit inutile lors des flashs midi/soir calmes (`alerte_soir: false` → `files_modified: []`).
   - Détecte automatiquement un changement de référence (`⇄ autre réf.` vs J-1), affiche `Port non précisé` si le port est inconnu, une ligne `Total obligatoires`, un bandeau `Deal communauté sous cible — à vérifier` (sans altérer le CSV tant que non corroboré), des liens rapides `Keepa` / `AMZ.de` sur les lignes `ACHETER` / `SURVEILLER` (strictement appariés au SKU), un rappel `⚠ expire J-X !` si une ODR expire dans `≤ 3 jours`, un bloc unifié `Optimisations & bons plans` sous les tableaux (paniers groupés, codes promo multi-marchands sitewide / sélection agrégée sans coupure de mot, deals FR/DE), le preheader Gmail, les tendances 7j, le repère `NOUVEAU MIN` / `= MIN` (actif dès `min_days_for_rolling_avg`) et expose une notification push opt-in (ntfy et/ou webhook compatible Discord **et** Slack) via `VEILLE_NTFY_URL` / `VEILLE_WEBHOOK_URL` uniquement sur nouvelles alertes (`--no-push` pour désactiver).
5. **Validation bloquante avant commit / Gmail** :
   ```bash
   python3 scripts/validate.py --config components.json --csv price_history.csv --html rapport.html --check-targets-ref HEAD
   ```
   (Valide aussi les dates calendaires, URLs `http(s)` incluant `promo_pages`, prix `> 0`, ordre chronologique CSV, fraîcheur/absence de fuites dans `rapport.html`, schémas JSON/`runs_log.jsonl` incluant `allow_supplier_for_buy`, `seen_deal_urls` et `merchant_offers`, synchronisation stricte de `window.__VEILLE_EMBED__` dans `index.html`, et émet un `WARNING:` non bloquant si une `active_odr` est expirée par rapport à la dernière date CSV.)
6. **Commit & publication résiliente** uniquement si `files_modified` est non vide :
   ```bash
   python3 scripts/publish_veille.py --mode morning|midday|evening --message "feat(veille): ..."
   ```
   (Stage uniquement les 7 fichiers suivis existants, refuse tout commit vide, tente un push direct sur `main` et, en cas de refus `HTTP 403` / politique sandbox, pousse automatiquement sur une branche `veille/auto-*` et ouvre une PR auto-mergée par CI après validation complète et contrôle de la liste blanche des 7 fichiers. Vérifier le code retour `0`.)
7. Envoi Gmail :
   - **Matin (09h15)** : toujours envoyer `rapport.html` en corps HTML.
   - **Flash Midi Soldes (13h15, 6–13 janv.) & Flash Soir (18h30)** : envoyer `rapport.html` uniquement si la sortie JSON indique `"alerte_soir": true`.

## 2. Hiérarchie stricte des sources & règle matin vs flashs

1. **Niveau 1 — Prioritaire (temps réel via `curl -sSL -A "Mozilla/5.0" --connect-timeout 6`)**
   - `comparateur-gamer.fr` : rafraîchi quotidiennement à **09h** et parfois **en journée (ex. 13h)**. Toujours vérifier `Prix mis à jour le JJ/MM/AAAA à HHh` (si absent : `corroborated: false` et erreur `parser_health`). Un marchand absent de `default_shipping_eur` sans port explicite est marqué `shipping_unknown: true` (`Port non précisé`). Pour `Amazon.fr`, si le SKU dispose de son `keepa_asin` concordant, le lien émis est nettoyé en `https://www.amazon.fr/dp/<ASIN>` (sans `?tag=` d'affiliation).
   - Pages produit directes `HTTP 200 OK` :
     - `alternate.fr` (JSON-LD `@graph`/`AggregateOffer`, contrôle `sku` + `ean`/`alt_eans` + `priceCurrency: EUR`, port FR `9,90 €` ; `alternate_retired: true` géré silencieusement en `200`, `404` et `410`).
     - `infomaxparis.com` (JSON-LD, port FR `11,90 €`, `curl -sSL -A "Mozilla/5.0"` obligatoire — `urllib` Python reçoit `403`).
     - `compumsa.eu` (`html.parser` ASP.NET, port FR `6,45 €`, contrôle `LabelCodeEAN`, `stock_tier`: `"immediate"` / `text-success` vs `"supplier"` / `text-warning` vs `"out_of_stock"` / `text-danger` / `"délai inconnu"`).
     - Pages promo multi-marchands configurées dans `promo_pages` (`topachat.com/bon-plan`, `ldlc.com/code-promo/`, `materiel.net/code-promo/`) : codes promo en majuscules (incl. codes 3 lettres type `NYE`, filtrés des mots courants/marchands et nombres purs, gestion silencieuse des `HTTP 403/503`).
   - Flux RSS **Dealabs FR** (`dealabs_rss_feeds`, incluant `alimentation-pc`) et **MyDealz DE** (`mydealz_rss_feeds`), avec tag région `[FR]`/`[DE]`, `[ODR/BUNDLE]`, fallback de prix dans le titre RSS, estimation port FR et détection `[SOUS CIBLE !]` (`under_target`).
   - Domaines autorisés pouvant renvoyer `HTTP 403` en `curl` (anti-bot — **ne jamais contourner**) : `cybertek.fr` (retiré des appels actifs `fetch_prices.py`, conservé comme lien de référence), `proshop.fr`, `caseking.de`, `corsair.com/fr/fr`, `amazon.*` direct.

2. **Niveau 2 — Complément horodaté**
   - `idealo.fr` (couverture complète des SKU principaux dans `components.json`) via `google:browse` uniquement après lecture de `Données datant du JJ/MM/AAAA HH:MM` :
     - **Matin** : fraîcheur `≤ 48 h`.
     - **Midi / Soir** : retenir prioritairement les relevés **postérieurs à 10h00 le jour même** (idem pour `comparateur-gamer.fr` si horodaté `> 10h`).
   - **Marchands UE fiables** livrant en France : `Amazon.de/.es/.it`, `Proshop.fr`, `Caseking.de`, `Alternate.fr`, `Galaxus.fr`, `Compumsa.eu`, `PCcomponentes` (ports par défaut renseignés dans `components.json`).
   - **Complément Amazon** : tous les SKU principaux disposent désormais de leur `keepa_asin` vérifié pour des liens 1-clic Keepa / Amazon.de exacts dans [`index.html`](index.html) et sur les lignes `ACHETER` / `SURVEILLER` de `rapport.html` (sans jamais se rabattre sur l'ASIN d'une autre variante).

3. **Sources à ne JAMAIS utiliser seules**
   - `ledenicheur.fr` (caches Google souvent vieux de 1 à 2 semaines — rejeter tout cache `> 3 jours`).
   - Extraits (`snippets`) de `google_search` (découverte d'URLs uniquement).

## 3. Arbitrage, stocks critiques, ODR & paniers groupés

- **Fraîcheur gagnante (incluant ruptures)** : `dedupe_freshness_wins` compare des objets `datetime` timezone-aware sur **toutes** les offres (fiables + hors-stock/retraits) : une rupture temps réel HTTP 200 annule immédiatement un relevé Comparateur-Gamer plus ancien. Les offres non datées ne peuvent jamais battre une offre horodatée.
- **Anti-fausse alerte** : ne jamais déclencher `ACHETER` ni abaisser `historical_low_eur` sans corroboration temps réel (`corroborated: true`, `HTTP 200 OK` en stock ou comparateur `< 24 h`). Tout prix `≤ 0 €` ou `< 35 %` de `market_avg_30d_eur` est automatiquement écarté (`suspect_aberrant_price`). De plus, toute offre la moins chère issue d'un comparateur indirect (`comparateur-gamer.fr`) inférieure d'au moins `18 %` (`comparator_outlier_gap_pct`) au 2e marchand distinct sur le même SKU est écartée de `best_offer`/`price_history.csv`/`historical_low_eur` et signalée en note `⚠ Comparateur non vérifié` (les relevés directs HTTP 200 et les SKU à 1 seul marchand ne sont jamais filtrés).
- **Stock immédiat vs fournisseur (`allow_supplier_for_buy: false`)** : `fetch_prices.py` expose séparément `best_offer` et `best_immediate_offer`. Tant que `allow_supplier_for_buy` vaut `false`, une offre `supplier` (`Fourn. X à Y jours`) `≤ cible` reste en `SURVEILLER`, n'abaisse pas `historical_low_eur`, et `rapport.html` affiche toujours la ligne `Stock immédiat : …` si disponible (même avec une `short_note` personnalisée).
- **Deals communautaires sous cible** : tout deal Dealabs FR / MyDealz DE estimé `≤ target_price_eur` (port par défaut inclus, contrôle anti-aberrant `< 35 %`) apparaît dans le bandeau `Deal communauté sous cible — à vérifier` et déclenche `alerte_soir: true` sur les flashs tant que son URL n'est pas enregistrée dans `last_run_state.json` (`seen_deal_urls`).
- **Filtrage marchands & composants** : exclure occasion, reconditionné, hors stock, marketplaces/vendeurs tiers, et marchands `< 3,5/5` (`getgoods.com`, `Pearl.fr`, `AliExpress`, `Kaufland`, `JoyBuy`). Amazon (`.fr/.de/.es/.it`) est exempté du score Trustpilot brut. Les filtres `exclude_keywords` et `dealabs_require_all` s'appliquent par composant (ex. `anneau RGB` du Kraken `RL-KN36E-B2` toléré, ventilateurs RGB exclus).
- **Alerte `STOCK CRITIQUE`** : déclenchée si `≤ 1` marchand fiable en stock **ou** `≤ 5` pièces restantes connues (`stock_units`). Les flashs midi/soir ne ré-alertent que si une pièce devient nouvellement critique ou si `stock_units` baisse strictement (via `last_run_state.json`).
- **ODR actives (`active_odr`)** : renseigner les cashbacks constructeur valides dans `components.json` pour afficher le net après ODR (avec mention `≤ cible !` si atteint et rappel `⚠ expire J-X !` à `≤ 3 jours` de l'échéance), promouvoir automatiquement l'article de `ATTENDRE` à `SURVEILLER` (sans altérer les prix bruts de `price_history.csv`), et déclencher une alerte flash unique `NET ODR ≤ CIBLE` lorsqu'une baisse corroborée fait passer le net sous la cible. `validate.py` avertit (non bloquant) si une ODR est expirée vs la dernière date CSV.
- **Panier multi-pièces même marchand (meilleur sous-ensemble)** : `fetch_prices.py` évalue pour chaque marchand les préfixes `k ≥ 2` triés par surcoût relatif (un GPU surévalué ne masque plus un panier CPU+RAM gagnant) et génère automatiquement `auto_bundle_offer` si l'économie atteint `bundle_min_saving_pct` (`10 %` vs cibles cumulées).

## 4. Protection des prix cibles calibrés (`auto_update_targets: false`)

Lorsque `pricing_rules.auto_update_targets` vaut `false` dans `components.json` :
1. Continuer à mettre à jour `historical_low_eur` (si corroboré) et `market_avg_30d_eur` (médiane top 3 avant 7 jours, moyenne glissante 30j exacte dès 7 jours dans la fenêtre).
2. Ne **jamais** écraser ni recalculer `target_price_eur` (vérifié par `scripts/validate.py --check-targets-ref HEAD` et en CI).
3. Déclencher `ACHETER` **uniquement** sur `total_eur <= target_price_eur` et `corroborated: true` (hors offre groupée exceptionnelle `≥ 10 %`). La règle alternative `-5 % vs market_avg_30d_eur` est désactivée.

## 5. Cycle de vie d'achat échelonné, tableau de bord 100 % hors-ligne & CI

- Marquer un achat, une réception ou un retour en suivi en 1 commande (résolution par nom, `alternatives`, label SKU, MPN ou catégorie) :
  ```bash
  python3 scripts/mark_purchased.py "Corsair RM850x" --status ordered --price 119.90 --merchant Amazon.fr
  python3 scripts/mark_purchased.py "Corsair RM850x" --status received --warranty-months 120 --odr-claimed
  ```
  (Distinction `order_date` vs `received_date` : recalcul automatique de la fenêtre légale de rétractation `30j` Amazon/Alternate / `14j` sinon lors de la réception ; préservation de `last_run_state.json` pour les pièces restantes ; re-rendu + validation.)
- [`index.html`](index.html) est **100 % hors-ligne** (`./assets/chart.umd.min.js` local + `window.__VEILLE_EMBED__`), fonctionne par simple double-clic (`file://`) sans serveur ni dépôt public ni connexion Internet, avec sélecteur de période (`7j`/`30j`/`Tout`), ligne `Min hist.`, infobulle `Écart cible`, carry-forward des courbes, statut aligné sur Python (`stock_tier` + `active_odr`), tri par priorité métier (`statusRank`), vue réelle des pièces achetées, ODR, badge `⇄ autre réf.`, bandeau `Noyau 14j`, comparatif des variantes (incluant ruptures grisées) et **simulateur de panier & code promo** alimenté par `merchant_offers` (cases à cocher, raccourcis par lot, plafond `€`, indice de meilleur sous-ensemble).
- Tests unitaires & CI (`.github/workflows/ci.yml` avec verrou cible actif + `py_compile` + `node --check` sur `assets/chart.umd.min.js` et `index.html` + job `auto-merge-veille` qui merge en squash les PR `veille/auto-*` ne modifiant que les 7 fichiers de données autorisés) et collecte manuelle `.github/workflows/live-check.yml` (`workflow_dispatch`).

## 6. Récapitulatif des références suivies (miroir de `components.json`)

| Composant | Lot | Variantes / EAN / ASIN Keepa suivis |
|---|---|---|
| Thermaltake The Tower 600 - Bumblebee | `passif` | `CA-1Z1-00M4WN-00` (`4711475648562`, `B0DT4NN3R7`) |
| AMD Ryzen 7 9800X3D | `noyau_14j` | Boxed `100-100001084WOF` (`730143315289`, `B0DKFMSMYK`) · Tray réf. (`8592978592660`) |
| Carte mère ATX B850 WiFi | `noyau_14j` | ASUS TUF Gaming B850-Plus WiFi (`4711387781609`, `B0DP5DQPRC`) · MSI MAG B850 Tomahawk MAX WiFi (`4711377290623`, `B0DPKVF29H`) |
| RTX 5070 Ti 16 Go (Noire) | `gpu` | MSI Ventus 3X OC (`4711377301589`, `B0DV9GC9SR`) · Asus PRIME OC (`4711387861516`, `B0DVGVZZYY`) · Asus TUF OC (`4711387861455`, `B0DVH1Y9VN`) · PNY Triple Fan (`751492794594` / EU `4718006457334`, `B0DXL7GSYC`) · Gigabyte Windforce OC SFF (`4719331355579`, `B0DTR8FDMN`) · Gigabyte Windforce OC V2 (`4719331357023`, `B0G44WJ2LX`) · Gigabyte Gaming OC (`4719331355562`, `B0DTRC7782`) · Gainward Phoenix-S GS (`4710562245530`, `B0FGV38DW1`) |
| 32 Go (2x16 Go) DDR5-6000 CL30 (Noir) | `noyau_14j` | Corsair Vengeance EXPO (`840006673293`, `B0CBRJ63RT`) · G.Skill Trident Z5 Neo (`4713294230454`, `B0BFCV7JZ8`) · Kingston Fury Beast EXPO (`740617342994`, `B0CYHC58P6`) · G.Skill Flare X5 EXPO (`4713294230539`, `B0BYWB3ZXF`) |
| NZXT Kraken Elite 360 (Noir, non-RGB) | `passif` | `RL-KN36E-B2` (`5056547204130`, `B0D9GWDTHZ`) |
| SSD NVMe M.2 2 To (optionnel) | `passif` | Samsung 990 Pro (`8806094215038`, `B0B9C4DKKG`) · WD Black SN850X (`718037891408`, `B0B7CMZ3QH`) |
| Alimentation 850W ATX 3.1 | `passif` | Corsair RM850x 2024 (`840006667445`, `B0D9C1DT62`) · Seasonic Focus GX-850 ATX 3.1 (`4711173878438`, `B0CSN7KNF6`) |
