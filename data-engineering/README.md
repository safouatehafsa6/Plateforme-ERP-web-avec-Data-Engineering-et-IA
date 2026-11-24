# Data Engineering ERP — Lakehouse Delta Lake

Voir `docs/PIPELINE_DATA_ENGINEERING.md` (version à jour : Delta Lake, 10 tables sources, 12 tables Gold dont 6 KPI/dimension temps, journal des runs et lineage).
Les sections ci-dessous concernent l'ancienne version Parquet et sont conservées pour l'historique.

---

# Data Engineering ERP — version enrichie

Cette version conserve les jobs existants de la version actuelle et ajoute
l'initialisation non destructive des buckets MinIO ainsi que le chargement Gold
vers un PostgreSQL Data Warehouse.

## Architecture

PostgreSQL ERP -> MinIO `raw` (Bronze) -> Spark -> MinIO `staging` (Silver)
-> Spark -> MinIO `curated` (Gold) -> Spark JDBC -> PostgreSQL `erp_analytics`
(Data Warehouse) -> Streamlit et Power BI.

Le bucket `documents` est indépendant : il reste réservé aux documents RAG.
Aucun script de cette version ne supprime de bucket ou de volume.

## Contenu

- `docker/Dockerfile.spark` : image Spark existante avec les connecteurs JDBC/S3A.
- `spark-jobs/` : extraction, transformation, construction Gold, contrôles qualité
  et nouveau chargement PostgreSQL.
- `scripts/init_minio_buckets.py` : crée `raw`, `staging`, `curated` si absents.
- `README.md` : instructions d'intégration.

## Variables d'environnement requises

Déjà utilisées par les jobs existants :
- `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`
- `MINIO_ENDPOINT` (défaut `minio:9000`)
- `ERP_DB_HOST` (défaut `postgres-erp`), `ERP_DB_PORT`, `ERP_DB_USER`,
  `ERP_DB_PASSWORD`, `ERP_DB_NAME` (défaut `erp_db`)
- `PIPELINE_RUN_ID`
- `LAKE_RAW_URI`, `LAKE_STAGING_URI`, `LAKE_CURATED_URI` (facultatives;
  défauts `s3a://raw`, `s3a://staging`, `s3a://curated`)

Pour le Data Warehouse :
- `WAREHOUSE_DB_NAME=erp_analytics` (défaut `erp_analytics`)
- les identifiants `ERP_DB_USER` et `ERP_DB_PASSWORD` sont réutilisés.

Le rôle PostgreSQL doit pouvoir se connecter à la base du warehouse et créer/
modifier les tables dans le schéma `public`. La base `erp_analytics` doit exister
avant le premier chargement.

## Initialisation MinIO

Exécuter depuis un conteneur qui possède le package Python `minio` et les
variables MinIO :

    python /opt/airflow/data-engineering/scripts/init_minio_buckets.py

Le script ne fait que créer les buckets manquants. Il ne supprime rien.
Il ne faut pas confondre `documents` (RAG) avec les zones du Data Lake.

## Ordre des tâches Airflow à intégrer

Le DAG `airflow/dags/erp_data_engineering_pipeline.py` n'est pas inclus dans
cette archive; il doit appeler les jobs avec le même `PIPELINE_RUN_ID` :

1. `extract_commandes_to_minio.py`
2. `transform_commandes.py`
3. `build_curated_commandes.py`
4. `quality_checks_curated.py`
5. `load_curated_to_warehouse.py`

Le chargement Warehouse doit être une tâche après les contrôles qualité.
Ne pas publier les données au dashboard comme « actualisées » tant que cette
dernière tâche n'a pas réussi. Le DAG doit transmettre le même `PIPELINE_RUN_ID`
aux cinq tâches.

## Streamlit / Power BI

Streamlit lit les tables analytiques de `erp_analytics` (par exemple
`public.fact_commandes`). Le bouton Actualiser doit déclencher le DAG via le
backend ERP, puis interroger l'état du run; il ne doit pas exécuter Spark dans
le processus Streamlit.

Power BI se connecte à PostgreSQL `erp_analytics`, jamais directement aux
fichiers intermédiaires Raw/Silver.

## Important — limites de cette archive

Cette archive est le dossier `data-engineering` enrichi. Elle ne modifie pas
automatiquement `docker-compose.yml`, le DAG Airflow, le backend ni le dashboard
Streamlit. Ces intégrations doivent être vérifiées et raccordées avant de
considérer le pipeline complet opérationnel.

Le job d'entrepôt suppose que Gold contient les colonnes `_company_id`, `id`,
`client_id`, `date_commande`, `statut`, `montant_total` et `_run_id`, ce qui
correspond au contrat actuel du job `build_curated_commandes.py`.
