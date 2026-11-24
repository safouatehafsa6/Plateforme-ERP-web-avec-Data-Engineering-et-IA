"""Configuration et outils communs aux jobs du pipeline ERP (Lakehouse Delta Lake).

Regles :
- aucune valeur sensible dans le code, tout vient des variables d'environnement ;
- Bronze = fichiers JSONL immuables par run (bucket raw) ;
- Silver = tables Delta (bucket staging, dossier silver/) mises a jour par MERGE ;
- Gold   = tables Delta (bucket curated, dossier gold/) recalculees depuis Silver.
"""
import json
import os
import re
from io import BytesIO

RUN_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
IDENT_PATTERN = re.compile(r"^[a-z_][a-z0-9_]*$")

SENSITIVE_COLUMN_PATTERN = re.compile(
    r"(^|_)(password|passwd|mot_de_passe|motdepasse|secret|token|api_key|"
    r"private_key|code_verification|verification_code|reset_token|hash|otp)(_|$)",
    re.IGNORECASE,
)

# --------------------------------------------------------------------------
# Registre des tables sources (base de chaque entreprise)
#   pk         : cle metier (unique par entreprise)
#   watermark  : colonne de mise a jour fiable -> extraction incrementale.
#                None = pas de colonne fiable -> snapshot complet + MERGE
#                (le MERGE ne reecrit que les lignes dont le hash a change).
#   required   : si la table manque dans une base entreprise -> erreur.
# Les tables 'paiement' et 'mouvement_stock' sont en ajout seul (jamais
# modifiees) : leur date de creation sert de watermark en toute securite.
# --------------------------------------------------------------------------
TABLE_REGISTRY = {
    "client":          {"pk": ["id"], "watermark": None, "required": True},
    "produit":         {"pk": ["id"], "watermark": None, "required": True},
    "commande":        {"pk": ["id"], "watermark": "date_modification", "required": True},
    "ligne_commande":  {"pk": ["id"], "watermark": None, "required": True},
    "facture":         {"pk": ["id"], "watermark": None, "required": True},
    "ligne_facture":   {"pk": ["id"], "watermark": None, "required": False},
    "paiement":        {"pk": ["id"], "watermark": "date_paiement", "required": True},
    "achat":           {"pk": ["id"], "watermark": "date_modification", "required": True},
    "ligne_achat":     {"pk": ["id"], "watermark": None, "required": True},
    "mouvement_stock": {"pk": ["id"], "watermark": "date_mouvement", "required": True},
}

# --------------------------------------------------------------------------
# Tables Gold -> Data Warehouse PostgreSQL (erp_analytics)
# colonnes : (nom, type SQL PostgreSQL) ; cle primaire = pk
# 'run_id' et 'loaded_at' sont ajoutes automatiquement.
# fact_commandes garde EXACTEMENT son schema historique (Streamlit).
# --------------------------------------------------------------------------
GOLD_DATASETS = {
    "dim_client": {
        "pk": ["company_id", "client_id"],
        "columns": [("company_id", "INTEGER"), ("client_id", "BIGINT"), ("nom", "TEXT")],
    },
    "dim_produit": {
        "pk": ["company_id", "produit_id"],
        "columns": [("company_id", "INTEGER"), ("produit_id", "BIGINT"),
                    ("reference", "TEXT"), ("nom", "TEXT"), ("categorie", "TEXT"),
                    ("prix_unitaire", "NUMERIC(18,2)"), ("stock_actuel", "INTEGER")],
    },
    "fact_commandes": {
        "pk": ["company_id", "commande_id"],
        "columns": [("company_id", "INTEGER"), ("commande_id", "BIGINT"),
                    ("client_id", "BIGINT"), ("date_commande", "TIMESTAMP"),
                    ("statut", "TEXT"), ("montant_total", "NUMERIC(18,2)")],
    },
    "fact_lignes_commande": {
        "pk": ["company_id", "ligne_id"],
        "columns": [("company_id", "INTEGER"), ("ligne_id", "BIGINT"),
                    ("commande_id", "BIGINT"), ("produit_id", "BIGINT"),
                    ("date_commande", "TIMESTAMP"), ("quantite", "INTEGER"),
                    ("prix_unitaire", "NUMERIC(18,2)"), ("montant_ligne", "NUMERIC(18,2)")],
    },
    "fact_factures": {
        "pk": ["company_id", "facture_id"],
        "columns": [("company_id", "INTEGER"), ("facture_id", "BIGINT"),
                    ("commande_id", "BIGINT"), ("date_facture", "TIMESTAMP"),
                    ("statut", "TEXT"), ("montant_total", "NUMERIC(18,2)"),
                    ("montant_paye", "NUMERIC(18,2)"), ("reste_a_payer", "NUMERIC(18,2)"),
                    ("nb_paiements", "INTEGER")],
    },
    "fact_paiements": {
        "pk": ["company_id", "paiement_id"],
        "columns": [("company_id", "INTEGER"), ("paiement_id", "BIGINT"),
                    ("facture_id", "BIGINT"), ("date_paiement", "TIMESTAMP"),
                    ("montant", "NUMERIC(18,2)"), ("methode", "TEXT")],
    },
    # ---- Dimension temps (globale : commune a toutes les entreprises) ----
    "dim_temps": {
        "pk": ["date_key"],
        "columns": [("date_key", "INTEGER"), ("date_jour", "DATE"),
                    ("annee", "INTEGER"), ("trimestre", "INTEGER"), ("mois", "INTEGER"),
                    ("nom_mois", "TEXT"), ("semaine_iso", "INTEGER"), ("jour", "INTEGER"),
                    ("jour_semaine", "INTEGER"), ("est_weekend", "BOOLEAN")],
    },
    # ---- KPI decisionnels (par entreprise) ----
    "kpi_synthese": {
        "pk": ["company_id"],
        "columns": [("company_id", "INTEGER"), ("ca_total", "NUMERIC(18,2)"),
                    ("nb_commandes", "INTEGER"), ("panier_moyen", "NUMERIC(18,2)"),
                    ("nb_clients_actifs", "INTEGER"), ("total_facture", "NUMERIC(18,2)"),
                    ("total_encaisse", "NUMERIC(18,2)"), ("reste_a_encaisser", "NUMERIC(18,2)"),
                    ("taux_recouvrement", "NUMERIC(9,2)")],
    },
    "kpi_ventes_mensuel": {
        "pk": ["company_id", "mois"],
        "columns": [("company_id", "INTEGER"), ("mois", "DATE"),
                    ("nb_commandes", "INTEGER"), ("ca", "NUMERIC(18,2)"),
                    ("panier_moyen", "NUMERIC(18,2)"), ("nb_clients", "INTEGER"),
                    ("croissance_ca_pct", "NUMERIC(9,2)")],
    },
    "kpi_top_produits": {
        "pk": ["company_id", "produit_id"],
        "columns": [("company_id", "INTEGER"), ("produit_id", "BIGINT"),
                    ("reference", "TEXT"), ("nom", "TEXT"), ("categorie", "TEXT"),
                    ("quantite_vendue", "BIGINT"), ("ca", "NUMERIC(18,2)"),
                    ("rang", "INTEGER")],
    },
    "kpi_clients": {
        "pk": ["company_id", "client_id"],
        "columns": [("company_id", "INTEGER"), ("client_id", "BIGINT"), ("nom", "TEXT"),
                    ("nb_commandes", "INTEGER"), ("ca", "NUMERIC(18,2)"),
                    ("derniere_commande", "TIMESTAMP"), ("jours_inactivite", "INTEGER"),
                    ("quintile_ca", "INTEGER")],
    },
    "kpi_encaissements_mensuel": {
        "pk": ["company_id", "mois"],
        "columns": [("company_id", "INTEGER"), ("mois", "DATE"),
                    ("total_facture", "NUMERIC(18,2)"), ("total_encaisse", "NUMERIC(18,2)"),
                    ("nb_factures_impayees", "INTEGER")],
    },
}
# Seul fact_commandes doit obligatoirement contenir des lignes.
REQUIRED_NON_EMPTY = ["fact_commandes"]

# Datasets sans colonne company_id : une seule copie, commune a toutes les entreprises.
GLOBAL_DATASETS = {"dim_temps"}

# --------------------------------------------------------------------------
# Provenance de chaque table Gold : alimente le catalogue de lineage (lineage.py).
#   sources : noeuds amont, "silver:<table>" ou "gold:<dataset>"
#   job     : script Spark qui produit la table
# --------------------------------------------------------------------------
JOB_GOLD, JOB_KPI = "build_gold.py", "build_kpis.py"
GOLD_META = {
    "dim_client": {"job": JOB_GOLD, "sources": ["silver:client"],
                   "transformation": "Selection id, nom (donnees personnelles minimisees)"},
    "dim_produit": {"job": JOB_GOLD, "sources": ["silver:produit"],
                     "transformation": "Selection et typage des attributs produit"},
    "fact_commandes": {"job": JOB_GOLD, "sources": ["silver:commande"],
                        "transformation": "Typage ; rejet des montants nuls ou negatifs"},
    "fact_lignes_commande": {"job": JOB_GOLD, "sources": ["silver:ligne_commande", "silver:commande"],
                              "transformation": "Jointure commande (date) ; montant_ligne = quantite x prix x (1 - remise)"},
    "fact_factures": {"job": JOB_GOLD, "sources": ["silver:facture", "silver:paiement"],
                       "transformation": "Jointure des paiements agreges (montant_paye, reste_a_payer, nb_paiements)"},
    "fact_paiements": {"job": JOB_GOLD, "sources": ["silver:paiement"],
                        "transformation": "Typage des paiements"},
    "dim_temps": {"job": JOB_KPI,
                   "sources": ["gold:fact_commandes", "gold:fact_factures", "gold:fact_paiements"],
                   "transformation": "Calendrier journalier couvrant les annees des faits"},
    "kpi_synthese": {"job": JOB_KPI,
                      "sources": ["gold:fact_commandes", "gold:fact_factures", "gold:fact_paiements"],
                      "transformation": "Agregation par entreprise : CA, panier moyen, clients actifs, facture, encaisse"},
    "kpi_ventes_mensuel": {"job": JOB_KPI, "sources": ["gold:fact_commandes"],
                            "transformation": "Agregation entreprise x mois ; croissance vs mois precedent"},
    "kpi_top_produits": {"job": JOB_KPI,
                          "sources": ["gold:fact_lignes_commande", "gold:fact_commandes", "gold:dim_produit"],
                          "transformation": "Agregation entreprise x produit ; rang par CA (top N)"},
    "kpi_clients": {"job": JOB_KPI, "sources": ["gold:fact_commandes", "gold:dim_client"],
                     "transformation": "Agregation entreprise x client ; inactivite ; quintile de CA"},
    "kpi_encaissements_mensuel": {"job": JOB_KPI,
                                   "sources": ["gold:fact_factures", "gold:fact_paiements"],
                                   "transformation": "Facture, encaisse et factures impayees par mois"},
}

# --------------------------------------------------------------------------
# Definitions des KPI (a valider avec l'encadrant)
#   CA = commandes datees dont le statut n'est pas dans KPI_EXCLUDED_STATUTS ;
#   factures : statut 'annulee' exclu (KPI_EXCLUDED_FACTURE_STATUTS).
# --------------------------------------------------------------------------
DEFAULT_EXCLUDED_STATUTS = "annulee,devis"
DEFAULT_EXCLUDED_FACTURE_STATUTS = "annulee"


def _csv_env(name, default):
    raw = os.environ.get(name)
    raw = default if raw is None else raw
    return [v.strip().lower() for v in raw.split(",") if v.strip()]


def excluded_statuts():
    """Statuts de commande exclus du chiffre d'affaires (KPI_EXCLUDED_STATUTS)."""
    return _csv_env("KPI_EXCLUDED_STATUTS", DEFAULT_EXCLUDED_STATUTS)


def excluded_facture_statuts():
    """Statuts de facture exclus du facture / encaisse (KPI_EXCLUDED_FACTURE_STATUTS)."""
    return _csv_env("KPI_EXCLUDED_FACTURE_STATUTS", DEFAULT_EXCLUDED_FACTURE_STATUTS)


def top_produits_limit():
    return max(1, int(os.environ.get("KPI_TOP_PRODUITS", "50")))


def datasets_of_job(job):
    return [d for d, m in GOLD_META.items() if m["job"] == job]


def selected_tables():
    """Tables traitees par le run (PIPELINE_TABLES ou tout le registre)."""
    raw = os.environ.get("PIPELINE_TABLES", "").strip()
    names = [n.strip() for n in raw.split(",") if n.strip()] or list(TABLE_REGISTRY)
    for name in names:
        if name not in TABLE_REGISTRY:
            raise RuntimeError(f"Table inconnue dans PIPELINE_TABLES : {name!r}")
    return names


def require_env(*names):
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise RuntimeError("Variables d'environnement manquantes : " + ", ".join(missing))
    return {name: os.environ[name] for name in names}


def get_run_id():
    run_id = os.environ.get("PIPELINE_RUN_ID", "")
    if not RUN_ID_PATTERN.fullmatch(run_id):
        raise RuntimeError(
            "PIPELINE_RUN_ID absent ou invalide "
            "(attendu : 8 a 64 caracteres parmi A-Z a-z 0-9 _ -)."
        )
    return run_id


def lake_uri(zone):
    return os.environ.get(f"LAKE_{zone.upper()}_URI", f"s3a://{zone}").rstrip("/")


def silver_path(table):
    return f"{lake_uri('staging')}/silver/{table}"


def gold_path(dataset):
    return f"{lake_uri('curated')}/gold/{dataset}"


def minio_settings():
    creds = require_env("MINIO_ROOT_USER", "MINIO_ROOT_PASSWORD")
    return {
        "endpoint": os.environ.get("MINIO_ENDPOINT", "minio:9000"),
        "access_key": creds["MINIO_ROOT_USER"],
        "secret_key": creds["MINIO_ROOT_PASSWORD"],
    }


def db_settings():
    creds = require_env("ERP_DB_USER", "ERP_DB_PASSWORD")
    return {
        "host": os.environ.get("ERP_DB_HOST", "postgres-erp"),
        "port": int(os.environ.get("ERP_DB_PORT", "5432")),
        "user": creds["ERP_DB_USER"],
        "password": creds["ERP_DB_PASSWORD"],
        "central_db": os.environ.get("ERP_DB_NAME", "erp_db"),
        "warehouse_db": os.environ.get("WAREHOUSE_DB_NAME", "erp_analytics"),
    }


# ----------------------------------------------------------------- MinIO (JSON)
def minio_client():
    from minio import Minio

    cfg = minio_settings()
    endpoint = cfg["endpoint"].replace("http://", "").replace("https://", "")
    return Minio(
        endpoint,
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
    )


def read_json(bucket, key):
    response = minio_client().get_object(bucket, key)
    try:
        return json.loads(response.read().decode("utf-8"))
    finally:
        response.close()
        response.release_conn()


def write_json(bucket, key, payload):
    data = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    minio_client().put_object(
        bucket, key, BytesIO(data), length=len(data), content_type="application/json"
    )


def manifest_key(run_id):
    return f"_manifests/{run_id}.json"


# ------------------------------------------------------------------ typage PG -> Spark
def spark_type_from_pg(pg_type):
    """Convertit un type PostgreSQL (format_type) en type SQL Spark."""
    t = (pg_type or "").strip().lower()
    m = re.fullmatch(r"numeric\((\d+),(\d+)\)", t)
    if m:
        return f"decimal({m.group(1)},{m.group(2)})"
    if t == "numeric":
        return "decimal(18,4)"
    if t in ("smallint", "integer", "int", "serial"):
        return "int"
    if t in ("bigint", "bigserial"):
        return "bigint"
    if t.startswith("timestamp"):
        return "timestamp"
    if t == "date":
        return "date"
    if t == "boolean":
        return "boolean"
    if t in ("real", "double precision"):
        return "double"
    return "string"


# ------------------------------------------------------------------------- Spark
def build_spark(app_name):
    from pyspark.sql import SparkSession

    minio = minio_settings()
    secure = os.getenv("MINIO_SECURE", "false").lower() == "true"
    endpoint = minio["endpoint"].replace("http://", "").replace("https://", "")
    spark = (
        SparkSession.builder.appName(app_name)
        .config("spark.hadoop.fs.s3a.endpoint", f"{'https' if secure else 'http'}://{endpoint}")
        .config("spark.hadoop.fs.s3a.access.key", minio["access_key"])
        .config("spark.hadoop.fs.s3a.secret.key", minio["secret_key"])
        .config("spark.hadoop.fs.s3a.path.style.access", "true")
        .config("spark.hadoop.fs.s3a.impl", "org.apache.hadoop.fs.s3a.S3AFileSystem")
        .config("spark.hadoop.fs.s3a.connection.ssl.enabled", "true" if secure else "false")
        # Delta Lake
        .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
        .config("spark.sql.catalog.spark_catalog",
                "org.apache.spark.sql.delta.catalog.DeltaCatalog")
        .config("spark.databricks.delta.schema.autoMerge.enabled", "true")
        .config("spark.sql.session.timeZone", "UTC")
        .getOrCreate()
    )
    spark.sparkContext.setLogLevel("WARN")
    return spark


def delta_version(spark, path):
    """Derniere version Delta de la table `path` (DESCRIBE HISTORY)."""
    return int(spark.sql(f"DESCRIBE HISTORY delta.`{path}` LIMIT 1").collect()[0]["version"])


def is_delta(spark, path):
    """True si `path` est une table Delta existante."""
    try:
        spark.sql(f"DESCRIBE DETAIL delta.`{path}`").collect()
        return True
    except Exception:
        return False
