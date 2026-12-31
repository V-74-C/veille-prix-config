# Règles de fiabilité — Veille prix PC (`veille-prix-config`)

Ces instructions s'appliquent à toutes les exécutions de veille prix (matin 10h00 et flash soir 18h30, fuseau `Europe/Paris`) sur ce dépôt.

## 1. Hiérarchie stricte des sources

1. **Niveau 1 — Prioritaire (temps réel via `curl` / Python `urllib`)**
   - `comparateur-gamer.fr` (mis à jour quotidiennement à 09h, 14 marchands FR : Amazon.fr, TopAchat, Cdiscount, RueDuCommerce, Fnac, Darty, Cybertek, Grosbill, Materiel.net, LDLC, PcComponentes…). **Toujours vérifier la mention `Prix mis à jour le JJ/MM/AAAA à HHh`.**
   - Pages produit / bons plans directes répondant en `HTTP 200 OK` sans blocage anti-bot :
     - `alternate.fr` (prix JSON-LD + `9,90 €` de port vers la France)
     - `infomaxparis.com` (prix JSON-LD + `11,90 €` de port vers la France ; utiliser `curl -sSL -A "Mozilla/5.0"` — les User-Agents Python par défaut ou Chrome complet peuvent recevoir `403`)
     - `compumsa.eu`
     - `topachat.com` (notamment `https://www.topachat.com/bon-plan` pour vérifier les codes promo panier et bundles actifs)
   - Domaines autorisés pouvant renvoyer `HTTP 403` en `curl` direct (anti-bot — ne pas contourner) :
     - `cybertek.fr` : suivi quotidiennement sur `comparateur-gamer.fr` (09h) et consultable en complément via `google:browse`
     - `corsair.com/fr/fr` : consultable en complément via `google:browse` si besoin

2. **Niveau 2 — Complément sous contrôle strict de fraîcheur (`≤ 48 h`)**
   - `idealo.fr` via `google:browse` **uniquement** après avoir lu la mention `Données datant du JJ/MM/AAAA HH:MM`.
   - Rejeter systématiquement tout relevé Idealo datant de plus de `48 h` ou contredit par une source de Niveau 1 pour le même marchand.

3. **Sources à ne JAMAIS utiliser seules**
   - `ledenicheur.fr` via `google:browse` : sert fréquemment des caches Google vieux de 1 à 2 semaines (vérifier impérativement la dernière date de l'axe du graphique d'historique et rejeter tout cache `> 3 jours`).
   - Les extraits (`snippets`) de `google_search` : servent uniquement à découvrir des URLs, jamais à valider un prix ni une disponibilité.

## 2. Règle d'arbitrage (« fraîcheur gagnante »)

- En cas d'écart de prix pour un même marchand entre deux sources, **la source la plus récente prévaut toujours**.
- Ne jamais retenir un prix inférieur issu d'un cache plus ancien simplement parce qu'il est moins cher.

## 3. Garde-fou anti-fausse alerte (`ACHETER` / `historical_low_eur`)

- Ne **jamais** déclencher un statut `ACHETER` ni enregistrer un nouveau plus bas historique (`historical_low_eur`) sans corroboration temps réel :
  - page marchand directe en `HTTP 200 OK` et en stock (`InStock`), **ou**
  - comparateur horodaté du jour / `< 24 h` non contredit par une source plus récente.
- Si un prix bas n'est visible que sur un cache non vérifiable, l'ignorer (ne pas l'écrire dans `price_history.csv` ni dans `components.json`).

## 4. Filtrage marchands & respect anti-bot

- Exclure : occasion, reconditionné, hors stock (`Indisponible` / `OutOfStock`), marketplaces/vendeurs tiers mal notés (`< 3,5/5`, ex. AliExpress, vendeurs tiers Fnac/Darty/Cdiscount/Amazon Marketplace), et marchands `< 3,5/5` non vérifiables en direct (ex. `getgoods.com` noté `2,7/5`).
- Ne **jamais** tenter de contourner un anti-bot ou un CAPTCHA (`HTTP 403`/`503`, pages « Risk Control » comme Joybuy, Amazon.fr direct). Si une page est bloquée, passer à une source directe accessible ou horodatée fiable.

## 5. Traçabilité obligatoire

- Indiquer dans le pied de page de `rapport.html` les horodatages et sources exacts des relevés utilisés (ex. `Comparateur-Gamer.fr 29/12 09h`, `Alternate.fr` / `Infomax Paris` en direct, `Idealo.fr` horodaté).
- Privilégier dans `price_history.csv` et `rapport.html` les URLs directes produit ou Comparateur-Gamer vérifiées.
- Conserver des fins de ligne LF (`\n`) dans `price_history.csv` (`lineterminator="\n"` en Python).

## 6. URLs directes et EAN/SKU de référence

| Composant | Variante / EAN / SKU | URLs vérifiées |
|---|---|---|
| Thermaltake The Tower 600 - Bumblebee | `CA-1Z1-00M4WN-00` · EAN `4711475648562` | [Alternate.fr](https://www.alternate.fr/Thermaltake/The-Tower-600-bo%C3%AEtier-midi-tower/html/product/100104795) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/thermaltake-the-tower-600-yellow-4711475648562) |
| AMD Ryzen 7 9800X3D | Boxed `100-100001084WOF` · EAN `730143315289` | [Alternate.fr](https://www.alternate.fr/AMD/Ryzen-7-9800X3D-4-7-GHz-5-2-GHz-Turbo-Boost-socket-AM5-processeur/html/product/100093605) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/amd-ryzen-7-9800x3d-4-7-ghz-5-2-ghz-730143315289) |
| AMD Ryzen 7 9800X3D (Tray, réf.) | Tray `100-000001084` · EAN `8592978592660` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/amd-ryzen-7-9800x3d-5-2ghz-104mo-am5-tray-8592978592660) |
| Carte mère ATX B850 WiFi — ASUS | TUF Gaming B850-Plus WiFi · EAN `4711387781609` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/asus-tuf-gaming-b850-plus-wifi-4711387781609) |
| Carte mère ATX B850 WiFi — MSI | MAG B850 Tomahawk MAX WiFi · EAN `4711377290623` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/msi-mag-b850-tomahawk-max-wifi-4711377290623) |
| RTX 5070 Ti 16 Go — MSI Ventus 3X OC | EAN `4711377301589` | [Infomax Paris](https://infomaxparis.com/fr/carte-graphique-pc-gamer/34862-msi-geforce-rtx-5070-ti-16g-ventus-3x-oc.html) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/msi-geforce-rtx-5070-ti-16g-ventus-3x-oc-4711377301589) |
| RTX 5070 Ti 16 Go — Asus PRIME OC | EAN `4711387861516` | [Infomax Paris](https://infomaxparis.com/fr/carte-graphique-pc-gamer/34865-asus-prime-geforce-rtx-5070-ti-16gb-gddr7-oc-edition.html) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/asus-prime-geforce-rtx-5070-ti-16gb-gddr7-oc-edition-4711387861516) |
| RTX 5070 Ti 16 Go — Asus TUF OC | EAN `4711387861455` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/asus-geforce-rtx-5070-ti-tuf-gaming-oc-4711387861455) |
| RAM DDR5-6000 CL30 — Corsair Vengeance | `CMK32GX5M2B6000Z30` (AMD EXPO) · EAN `840006673293` | [Alternate.fr](https://www.alternate.fr/Corsair/Vengeance-32-Go-DDR5-6000-2x-16-Go-m%C3%A9moire-vive/html/product/100006485) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/ddr5-corsair-vengeance-32-go-2x16go-6000-mhz-cas-30-840006673293) |
| RAM DDR5-6000 CL30 — G.Skill Trident Z5 Neo | `F5-6000J3038F16GX2-TZ5N` · EAN `4713294230454` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/g-skill-trident-z5-neo-black-2x16go-32-go-ddr5-6000-mhz-cl30-4713294230454) |
| NZXT Kraken Elite 360 (Noir, non-RGB) | `RL-KN36E-B2` (2024/v2) · EAN `5056547204130` | [Cybertek](https://www.cybertek.fr/nzxt-kraken-elite-360-158031) · [Alternate.fr](https://www.alternate.fr/NZXT/Kraken-Elite-360-Watercooling/html/product/100074060) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/nzxt-kraken-elite-360-360mm-noir-5056547204130) |
| SSD NVMe 2 To — Samsung 990 Pro | `MZ-V9P2T0BW` (sans dissip.) · EAN `8806094215038` | [Infomax Paris](https://infomaxparis.com/fr/ssd-pc-gamer/32631-samsung-ssd-990-pro-m2-pcie-40-nvme-2to.html) · [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/samsung-ssd-990-pro-2-to-8806094215038) |
| SSD NVMe 2 To — WD Black SN850X | `WDS200T2X0E` (sans dissip.) · EAN `718037891408` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/western-digital-disque-dur-sn850x-nvme-ssd-2tb-interne-718037891408) |
| Alimentation 850W ATX 3.1 — Corsair | RM850x (2024) `CP-9020270-EU` · EAN `840006667445` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/corsair-rm850x-2024-840006667445) · [Alternate.fr](https://www.alternate.fr/Corsair/RM850x-2024-alimentation-modulaire-850-watt/html/product/100069063) |
| Alimentation 850W ATX 3.1 — Seasonic | Focus GX-850 ATX 3.1 · EAN `4711173878438` | [Comparateur-Gamer](https://www.comparateur-gamer.fr/prix/seasonic-focus-gx-850-atx-3-2024-black-4711173878438) |
| Offres groupées & codes promo panier | Codes promo actifs (TopAchat) | [TopAchat Bons plans](https://www.topachat.com/bon-plan) |

## 7. Protection des prix cibles calibrés (`auto_update_targets: false`)

Lorsque `pricing_rules.auto_update_targets` vaut `false` dans `components.json` :
1. **Statistiques de marché vs prix cibles** : continuer à mettre à jour `historical_low_eur` et `market_avg_30d_eur` à partir des relevés fiables (matin 10h00 et contrôle du soir 18h30), mais **ne jamais écraser ni recalculer `target_price_eur`** automatiquement (ni le matin, ni le soir).
2. **Déclenchement `ACHETER` strict** : évaluer le statut `ACHETER` uniquement sur `total_eur <= target_price_eur` (hors offre groupée exceptionnelle `>= 10 %` sur cibles cumulées). Ne **pas** déclencher `ACHETER` via la règle alternative `-5 %` par rapport à `market_avg_30d_eur`, afin d'éviter toute fausse alerte sur les composants en bulle ou optionnels (ex. SSD 2 To optionnel).
