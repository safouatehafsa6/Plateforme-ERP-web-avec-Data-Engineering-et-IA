# Pipeline Data Engineering — Lakehouse Delta Lake, multi-tables, incrémental

DAG Airflow `erp_data_engineering_pipeline` (tous les jours à 02h00 UTC, ou bouton Dashboard) :

    extract_raw -> transform_staging -> build_curated -> build_kpis -> quality_gate -> load_postgres -> publish_success

(les identifiants de tâches existants sont inchangés ; `build_kpis` est ajoutée et apparaît dans la progression du bouton Dashboard)

## Architecture Médaillon

| Couche | Bucket / chemin | Format | Rôle |
|---|---|---|---|
| Bronze | `raw/company_<id>/public/<table>/<table>_<run_id>.jsonl` + `raw/_manifests/<run_id>.json` | JSONL (immuable, 1 fichier par run) | copie fidèle de la source, rejouable |
| Silver | `staging/silver/<table>/` | **Delta Lake**, partitionné par `_company_id` | état courant typé, dédoublonné, mis à jour par `MERGE` |
| Gold | `curated/gold/<dataset>/` | **Delta Lake**, partitionné par `company_id` | tables analytiques recalculées depuis Silver |
| Warehouse | PostgreSQL `erp_analytics` | tables relationnelles | lecture par Streamlit / Power BI |

## Tables traitées (10) et mode d'extraction

| Table | Watermark | Mode normal |
|---|---|---|
| commande, achat | `date_modification` | incrémental |
| paiement, mouvement_stock | `date_paiement`, `date_mouvement` (ajout seul) | incrémental |
| client, produit, facture, ligne_commande, ligne_facture, ligne_achat | aucune colonne fiable | snapshot + MERGE (seules les lignes dont l'empreinte change sont réécrites) |

Un **snapshot complet** est forcé : au premier run, si Silver n'existe pas, si `PIPELINE_FORCE_FULL=true`
(ou `{"force_full": true}` dans la configuration du DAG run), et tous les `PIPELINE_FULL_REFRESH_DAYS` jours (défaut 7) pour capter les suppressions.
Les watermarks sont enregistrés dans `erp_analytics.etl_watermark` **uniquement à la publication finale** ;
un chevauchement de `PIPELINE_WATERMARK_OVERLAP_SECONDS` (défaut 300 s) protège des transactions tardives, le MERGE étant idempotent.

## Silver : MERGE Delta
- `WHEN MATCHED AND hash différent THEN UPDATE` ; `WHEN NOT MATCHED THEN INSERT` ;
  `WHEN NOT MATCHED BY SOURCE AND _company_id IN (<entreprises en snapshot>) THEN DELETE`.
- Colonnes techniques : `_company_id`, `_run_id` (dernier run ayant modifié la ligne), `_processed_at`, `_row_hash`.
- Chaque MERGE crée une version Delta : historique (`DESCRIBE HISTORY`) et time travel (`VERSION AS OF`).
- Lignes rejetées (clé nulle) : clés seules dans `staging/rejected/<table>/run_id=<run>`.

## Gold de base (6 tables) → PostgreSQL
`dim_client` (sans e-mail/téléphone/adresse), `dim_produit`, `fact_commandes` (schéma historique inchangé),
`fact_lignes_commande`, `fact_factures` (avec `montant_paye`, `reste_a_payer`, `nb_paiements`), `fact_paiements`.
Chargement transactionnel par table (DELETE + INSERT des entreprises du run).

## Contrôle qualité (bloque le chargement s'il échoue)
Tables non vides requises, clés non nulles, pas de doublons, montants et dates cohérents,
intégrité référentielle entre tables Gold, taux de rejet Silver/Gold ≤ `QUALITY_MAX_REJECT_PCT`,
et 5 contrôles de cohérence croisée Gold ↔ KPI (voir « Fonction 4 »).
Rapport : `curated/_meta/quality/<run_id>.json`. Pointeur : `curated/_meta/latest_success.json`.

## Maintenance et démonstration
- DAG `erp_delta_maintenance` (dimanche 03h00 UTC) : `OPTIMIZE` + `VACUUM` (rétention `DELTA_RETENTION_HOURS`, défaut 168 h).
- Historique : `spark-submit ... delta_inspect.py silver commande` ; time travel : `... delta_inspect.py silver commande 2`.
- Tests de logique : `python -m unittest discover -s data-engineering/tests -v`.

## Migration depuis l'ancienne version Parquet
Après `docker compose build spark-master spark-worker airflow-scheduler airflow-webserver airflow-init` puis redémarrage,
lancer un premier run avec `{"force_full": true}`. Les anciens dossiers Parquet (`staging/company_*`, `curated/commandes/`) ne sont
plus lus ; ils peuvent être supprimés après validation.

## Sécurité
Aucun secret dans le code ; colonnes sensibles toujours exclues ; sources en lecture seule ;
Streamlit n'affiche que la partition de l'entreprise du jeton signé (`DASHBOARD_TOKEN_SECRET`).


---

# Fonction 3 — Modèle en étoile et KPI décisionnels

Job `build_kpis.py` (après `build_curated`). Il lit Gold, écrit 6 tables Delta (partitionnées par `company_id`, sauf `dim_temps`)
et les ajoute à `curated/_meta/build/<run_id>.json`. Chargées ensuite dans PostgreSQL comme les autres tables Gold.

| Table | Grain | Contenu |
|---|---|---|
| `dim_temps` | 1 jour (globale) | `date_key` AAAAMMJJ, année, trimestre, mois, nom du mois, semaine ISO, jour, jour de semaine, week-end |
| `kpi_synthese` | entreprise | CA, commandes, panier moyen, clients actifs, facturé, encaissé, reste à encaisser, taux de recouvrement |
| `kpi_ventes_mensuel` | entreprise × mois | commandes, CA, panier moyen, clients, croissance du CA vs mois calendaire précédent |
| `kpi_top_produits` | entreprise × produit | quantité vendue, CA, rang (top `KPI_TOP_PRODUITS`, défaut 50) |
| `kpi_clients` | entreprise × client | commandes, CA, dernière commande, jours d'inactivité, quintile de CA (1 = meilleurs 20 %) |
| `kpi_encaissements_mensuel` | entreprise × mois | facturé, encaissé, factures impayées |

## Schéma en étoile
4 tables de faits (`fact_commandes`, `fact_lignes_commande`, `fact_factures`, `fact_paiements`) reliées aux dimensions
`dim_client`, `dim_produit` et `dim_temps`. **Les faits existants ne sont pas modifiés** (le dashboard historique reste compatible).
La clé temps AAAAMMJJ est calculée dans 4 vues PostgreSQL prêtes pour Power BI, recréées à chaque chargement :
`vw_star_commandes`, `vw_star_lignes_commande`, `vw_star_factures`, `vw_star_paiements`.

## Définitions des KPI (à valider avec l'encadrant)
Définies **une seule fois** dans `kpi_logic.py` (calcul et contrôle qualité partagent la même règle).

| Notion | Règle | Paramètre |
|---|---|---|
| Commande valide | datée **et** statut (minuscules, sans espaces) hors `annulee`, `devis` | `KPI_EXCLUDED_STATUTS` |
| Facture valide | datée **et** statut hors `annulee` | `KPI_EXCLUDED_FACTURE_STATUTS` |
| Paiement valide | daté **et** rattaché à une facture valide | — |
| CA | somme de `montant_total` des commandes valides | |
| Panier moyen | CA / nombre de commandes valides | |
| Clients actifs | clients distincts ayant au moins une commande valide | |
| Facturé / Encaissé | somme des factures valides / somme des paiements valides | |
| Reste à encaisser | somme, facture par facture, de `max(reste_a_payer, 0)` (un trop-perçu ne compense pas un impayé) | |
| Taux de recouvrement | encaissé / facturé × 100 (NULL si facturé = 0) | |
| Croissance du CA | (CA − CA du mois calendaire précédent) / CA précédent × 100 ; NULL si ce mois n'existe pas ou vaut 0 | |

Les paramètres se règlent dans `.env` (variables transmises au scheduler par `docker-compose.yml`), sans modifier le code.

## Dashboard Streamlit
Section **Indicateurs décisionnels** (KPI, CA mensuel, facturé/encaissé, top produits, meilleurs clients), strictement limitée
à l'entreprise du jeton signé (filtre `company_id` dans chaque requête, tables en liste blanche).

# Fonction 4 — Qualité, traçabilité, planification

## Contrôles de cohérence croisée (bloquent le chargement)
1. `coherence_ca_mensuel_vs_faits` : somme de `kpi_ventes_mensuel.ca` = CA des faits, par entreprise.
2. `coherence_ca_synthese_vs_faits` : `kpi_synthese.ca_total` = CA des faits.
3. `coherence_encaisse_factures_vs_paiements` : somme de `montant_paye` des factures = somme des paiements.
4. `dim_temps_couvre_les_faits` : chaque date des trois faits existe dans `dim_temps`.
5. `coherence_encaissements_mensuel_vs_synthese` : facturé et encaissé mensuels = totaux de synthèse.
Tolérance : 0,005 (arrondi au centime).

## Journal des exécutions (erp_analytics)
Alimenté par les callbacks de succès **et** d'échec du DAG (`run_log.py`) ; une panne de journalisation ne change jamais l'état du run.

| Table | Contenu |
|---|---|
| `etl_run_log` | état, déclencheur (planifié / manuel / manuel snapshot complet), durée, tâche en échec, lignes Gold, rejets, contrôles total / en échec |
| `etl_dataset_run` | par table Silver et Gold : lignes, rejets, insertions / mises à jour / suppressions (Silver), **version Delta** |
| `etl_quality_check` | résultat et détail de chaque contrôle du run |
| `etl_lineage` | arêtes PostgreSQL → Bronze → Silver → Gold → entrepôt (transformation, job) |
| `etl_lineage_colonne` | formule et colonnes sources des mesures clés |

Le lineage est **généré depuis le code** (`lineage.py` à partir de `TABLE_REGISTRY`, `GOLD_META`, `GOLD_DATASETS`) :
aucune saisie manuelle, donc toujours à jour. Régénération seule : `python run_log.py` (dans le conteneur scheduler).
Pour le lineage par colonne, ajouter une ligne dans `build_column_lineage()`.

## Planification
DAG principal chaque jour à 02h00 UTC, DAG `erp_delta_maintenance` le dimanche à 03h00 UTC, déclenchement manuel conservé
(bouton Dashboard ou `{"force_full": true}`), `max_active_runs=1` (un seul run actif).

## Dashboard
Onglets **Historique des exécutions**, **Contrôles qualité** (dernier run valide) et **Origine des données** (graphe de lineage
par table de l'entrepôt + lineage par colonne).
Les volumes détaillés par table ne sont pas affichés (ils agrègent toutes les entreprises) ; l'historique n'expose que l'état,
la durée et les contrôles.

## Requêtes d'exemple (PostgreSQL erp_analytics)
```sql
SELECT * FROM kpi_synthese;
SELECT mois, ca, croissance_ca_pct FROM kpi_ventes_mensuel WHERE company_id = 1 ORDER BY mois;
SELECT run_id, state, trigger, failed_task, duration_s, checks_failed FROM etl_run_log ORDER BY started_at DESC;
SELECT check_name, passed, detail FROM etl_quality_check WHERE run_id = '<run_id>' AND NOT passed;
SELECT layer, dataset, rows_out, rejected, delta_version FROM etl_dataset_run WHERE run_id = '<run_id>';
SELECT * FROM etl_lineage WHERE target_node = 'gold:kpi_synthese';
SELECT * FROM etl_lineage_colonne WHERE target_node = 'gold:kpi_synthese';
SELECT * FROM vw_star_commandes WHERE company_id = 1 LIMIT 20;
```

## Procédure de test
```
docker compose build airflow-init airflow-scheduler airflow-webserver analytics-dashboard
docker compose up -d
# Airflow : déclencher erp_data_engineering_pipeline ({"force_full": true} au premier run) ; le graphe contient build_kpis
```
Tests de logique : `python -m unittest discover -s data-engineering/tests -v` (34 tests, sans Spark ni base).
