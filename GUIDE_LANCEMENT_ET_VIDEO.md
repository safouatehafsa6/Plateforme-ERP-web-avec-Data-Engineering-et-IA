# Lancer le projet et capturer la vidéo

Environnement : VM Rocky Linux (VMware) avec Docker Engine + Docker Compose. Remplacez `192.168.244.130` par l'IP réelle de la VM (`ip -4 addr`).

## 1. Préparation (une seule fois)
```bash
unzip Plateforme-ERP-complet.zip && cd Plateforme-ERP-web-avec-Data-Engineering-et-IA
nano .env        # ajouter / vérifier (voir DEMARRAGE_RAPIDE_VMWARE.txt) :
# FRONTEND_PUBLIC_URL=http://192.168.244.130:3000
# FRONTEND_URL=http://192.168.244.130:3000
# STREAMLIT_PUBLIC_URL=http://192.168.244.130:8501
# RAG_LLM_BASE_URL=http://192.168.244.1:11434/v1
```
Optionnel (définitions KPI) : `KPI_EXCLUDED_STATUTS=annulee,devis`.

## 2. Construire et démarrer
```bash
docker compose config > /dev/null && echo "config OK"
docker compose build airflow-init airflow-scheduler airflow-webserver analytics-dashboard
docker compose up -d --build
docker compose ps          # attendre que tout soit Up / healthy (1 à 3 min)
```

## 3. Tests de logique (sans infrastructure, facultatif avant la vidéo)
```bash
python3 -m unittest discover -s data-engineering/tests -v     # 34 tests OK
```

## 4. Scénario de la vidéo (ordre conseillé)

| # | Écran | Action | Capture du rapport |
|---|---|---|---|
| 1 | Terminal | `docker compose ps` : tous les services Up | — |
| 2 | Airflow `http://192.168.244.130:8080` (admin / `AIRFLOW_ADMIN_PASSWORD`, `admin` par défaut) | Activer (unpause) le DAG `erp_data_engineering_pipeline`, puis **Trigger DAG w/ config** avec `{"force_full": true}`. Ouvrir la vue Graph : la tâche `build_kpis` est entre `build_curated` et `quality_gate` ; attendre que tout soit vert | Capture 1 |
| 3 | MinIO `http://192.168.244.130:9001` | Montrer les buckets `raw`, `staging`, `curated` (dossiers `gold/kpi_*`, `gold/dim_temps`, `_meta/quality`) | — |
| 4 | Terminal (PostgreSQL) | voir bloc SQL ci-dessous | Captures 2 à 5 |
| 5 | ERP `http://192.168.244.130:3000` | Connexion admin, page Dashboard Data : le bouton lance aussi le pipeline (la progression affiche « Indicateurs décisionnels (KPI) ») puis ouvre Streamlit | — |
| 6 | Streamlit | Section **Indicateurs décisionnels**, puis onglets **Historique des exécutions**, **Contrôles qualité**, **Origine des données** (choisir `warehouse:kpi_synthese`) | Capture 6 |

### Bloc SQL du terminal
```bash
set -a; . ./.env; set +a
docker exec -it postgres-erp psql -U "${ERP_DB_USER:-erp_user}" -d erp_analytics
```
Puis dans `psql` :
```sql
SELECT * FROM kpi_synthese;
SELECT mois, ca, croissance_ca_pct FROM kpi_ventes_mensuel ORDER BY company_id, mois LIMIT 12;
SELECT date_key, annee, trimestre, nom_mois, est_weekend FROM dim_temps LIMIT 5;
SELECT run_id, state, trigger, failed_task, duration_s, checks_failed FROM etl_run_log ORDER BY started_at DESC;
SELECT check_name, passed FROM etl_quality_check ORDER BY run_id DESC, check_name LIMIT 20;
SELECT * FROM etl_lineage WHERE target_node = 'gold:kpi_synthese';
SELECT target_column, formula FROM etl_lineage_colonne WHERE target_node = 'gold:kpi_synthese';
\q
```

## 5. En cas de problème
| Symptôme | Piste |
|---|---|
| DAG absent d'Airflow | `docker compose logs airflow-scheduler \| tail -50` (erreur d'import ?) |
| `build_kpis` en échec | Airflow → clic sur la tâche → Logs ; envoyer le log pour correction |
| `quality_gate` en échec | le rapport `curated/_meta/quality/<run_id>.json` (MinIO) indique le contrôle en cause ; rien n'est chargé tant qu'il échoue |
| Streamlit « indicateurs disponibles après la prochaine exécution » | le pipeline n'a pas encore réussi une fois |
| Tables `etl_*` vides | elles se remplissent à la fin du run (callbacks) ; vérifier `docker compose logs airflow-scheduler \| grep run_log` |
| Caméra/micro (Room Live) bloqués | ouvrir l'ERP en `localhost` depuis un navigateur dans la VM (HTTP sur IP non autorisé) |

## 6. Arrêter / repartir de zéro
```bash
docker compose down            # arrête, conserve les données
docker compose down -v         # supprime aussi les volumes (repartir de zéro)
```
