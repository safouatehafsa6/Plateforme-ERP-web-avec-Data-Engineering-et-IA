# Préparation de la mise en production Cloud (axe 5)

Ce document prépare le déploiement : ce qui est déjà prêt dans le code, ce qu'il reste à faire, et l'ordre conseillé.
Il est volontairement indépendant d'un fournisseur (AWS, Azure, GCP) : le choix doit être validé avec l'encadrant
(budget, contraintes de l'entreprise, localisation des données).

## 1. Correspondance local → Cloud

| Composant actuel (Docker Compose) | Équivalent Cloud possible | Remarque |
|---|---|---|
| MinIO (buckets `raw`, `staging`, `curated`) | stockage objet S3 / ADLS Gen2 / GCS | Delta Lake fonctionne sur les trois ; les URI sont déjà paramétrables (`LAKE_RAW_URI`, `LAKE_STAGING_URI`, `LAKE_CURATED_URI`) |
| PostgreSQL 16 (`erp_db`, `erp_analytics`) | PostgreSQL managé | sauvegardes automatiques, haute disponibilité, rôles distincts |
| Spark master + worker | Spark managé (EMR, Dataproc, Synapse, Databricks) ou Kubernetes | les jobs sont des scripts `spark-submit` standards |
| Airflow 2.9.3 | Airflow managé ou conteneur sur Kubernetes | les DAG et leurs callbacks sont indépendants de l'hébergement |
| Streamlit (dashboard) | service de conteneurs (Cloud Run, App Service, ECS) | exposé uniquement via HTTPS |
| Backend FastAPI + frontend React | mêmes services de conteneurs | |
| Power BI | connexion à PostgreSQL `erp_analytics` (vues `vw_star_*` et tables KPI) | prévoir un rôle en lecture seule |

## 2. Déjà prêt dans le code
- Aucun secret dans le code : tout vient de variables d'environnement.
- Points d'accès au lac paramétrables : `MINIO_ENDPOINT`, `MINIO_SECURE` (HTTPS pour S3A **et** pour le client MinIO), `LAKE_*_URI`.
- Pipeline idempotent et rejouable : watermarks enregistrés seulement après publication, chargement PostgreSQL transactionnel.
- Garde-fous qualité : un contrôle en échec bloque le chargement et la publication ; le dernier run valide reste servi.
- Observabilité de base : `etl_run_log`, `etl_quality_check`, `etl_dataset_run`, lineage généré depuis le code.
- Maintenance Delta planifiée (OPTIMIZE + VACUUM) et versions Delta tracées (time travel).
- Tests de logique exécutables sans infrastructure (`python -m unittest discover -s data-engineering/tests`).

## 3. À faire avant la mise en production

### Sécurité (prioritaire)
- [ ] **Rotation de tous les secrets** (`.env`, mots de passe PostgreSQL, MinIO, `JWT_SECRET`, `DASHBOARD_TOKEN_SECRET`, `AIRFLOW_SECRET_KEY`) puis stockage dans un gestionnaire de secrets du fournisseur. Ne jamais livrer un `.env` réel dans une archive ou un dépôt (le `.env` actuel est à régénérer s'il a été partagé).
- [ ] Remplacer les valeurs par défaut de `docker-compose.yml` : compte Airflow `admin / admin`, utilisateur `airflow / airflow` de `postgres-airflow`, repli `${AIRFLOW_ADMIN_PASSWORD:-admin}`, `${ERP_DB_PASSWORD:-erp_password}`, `${MINIO_ROOT_PASSWORD:-minio_password}`. En production, aucun repli par défaut : la variable absente doit faire échouer le démarrage (syntaxe `${VAR:?message}`).
- [ ] Ne plus publier les ports 5432, 9000/9001, 7077/8081 et 8080 sur Internet : réseau privé, accès administrateur par VPN ou bastion.
- [ ] HTTPS partout (frontend, backend, Streamlit, Airflow) ; le fichier `docker-compose.tls.yml` et `deploy/generer_certificats_postgres.sh` sont un point de départ pour PostgreSQL.
- [ ] Rôles PostgreSQL à moindre privilège : écriture pour le pipeline, **lecture seule** pour Streamlit et Power BI, aucune lecture de `erp_db` par la BI.
- [ ] Power BI : appliquer la sécurité par ligne sur `company_id` (le dashboard Streamlit filtre déjà par jeton signé, pas Power BI).

### Données et fiabilité
- [ ] Sauvegardes PostgreSQL managées + test de restauration ; versionnage et règles de cycle de vie du stockage objet.
- [ ] Vérifier `DELTA_RETENTION_HOURS` (168 h par défaut) par rapport à la durée de conservation exigée.
- [ ] Définir un environnement de recette séparé de la production (mêmes images, données anonymisées).
- [ ] Valider avec l'encadrant les définitions des KPI (statuts exclus, taux de recouvrement) **avant** de les exposer aux clients.

### Exploitation
- [ ] Alertes : e-mail ou messagerie sur échec de DAG (les callbacks de `log_run` sont le bon point d'accrochage) et sur absence de run réussi depuis 26 h (`etl_run_log`).
- [ ] Journaux centralisés (Airflow, Spark, conteneurs) et métriques (durée des runs, taux de rejet).
- [ ] Dimensionner Spark (le worker actuel est unique) et fixer les timeouts selon les volumes réels mesurés en recette.
- [ ] Documenter la procédure de reprise : relancer avec `{"force_full": true}` après incident ou changement de schéma.

### Livraison
- [ ] Construire et publier les images (`erp-spark`, Airflow, Streamlit, backend, frontend) dans un registre privé, avec versions figées.
- [ ] Intégration continue : lancer les tests (`data-engineering/tests`, `backend/tests`) et la construction des images à chaque modification.
- [ ] Décrire l'infrastructure en code (Terraform ou équivalent) pour pouvoir la reconstruire.

## 4. Adaptations techniques propres au Cloud (non réalisées, à planifier)
- **Authentification au stockage** : le code actuel utilise une clé d'accès et un secret (variables `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`). Sur S3, ADLS ou GCS, préférer une identité managée ou un rôle de service ; cela implique de changer le fournisseur d'identifiants Hadoop dans `build_spark` et le client de `pipeline_common.minio_client` (le client `minio` ne couvre pas ADLS ni GCS : prévoir SDK ou chemin Hadoop).
- **Mode d'adressage S3** : `path.style.access` est activé pour MinIO ; il se désactive sur AWS S3.
- **Jars Spark** : les versions `hadoop-aws` / AWS SDK sont figées dans `Dockerfile.spark` et `airflow/Dockerfile` ; sur un Spark managé, utiliser les connecteurs fournis par la plateforme.
- **Coordination Delta multi-écrivains** : une seule exécution concurrente est autorisée (`max_active_runs=1`) ; garder cette limite tant que le magasin de verrous du stockage n'est pas configuré pour Delta.

## 5. Ordre conseillé
1. Sécurité (secrets, ports, rôles, HTTPS) sur l'environnement actuel.
2. Validation complète du pipeline et des KPI dans VMware (captures du rapport).
3. Environnement de recette dans le Cloud choisi : PostgreSQL managé + stockage objet, puis Airflow et Spark.
4. Bascule du dashboard et de Power BI, alertes et sauvegardes.
5. Mise en production après test de reprise et validation des KPI par l'encadrant.
