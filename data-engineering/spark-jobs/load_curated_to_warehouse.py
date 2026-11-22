"""Etape 5 - Chargement Gold vers PostgreSQL erp_analytics.

Le chargement est idempotent par run_id : les lignes du meme run sont
supprimees avant rechargement. MinIO conserve les zones Bronze, Silver et Gold.
"""
import os
import psycopg2
from pyspark.sql import functions as F
from pyspark.sql.types import DecimalType

from pipeline_common import build_spark, get_run_id, lake_uri, db_settings

TABLE = "public.fact_commandes"


def main():
    run_id = get_run_id()
    gold_path = f"{lake_uri('curated')}/commandes/run_id={run_id}"
    cfg = db_settings()
    warehouse_db = os.environ.get("WAREHOUSE_DB_NAME", "erp_analytics")
    jdbc_url = (
        f"jdbc:postgresql://{cfg['host']}:{cfg['port']}/{warehouse_db}"
        "?currentSchema=public"
    )
    jdbc_props = {
        "user": cfg["user"],
        "password": cfg["password"],
        "driver": "org.postgresql.Driver",
        "batchsize": "1000",
    }

    spark = build_spark("ERP-Gold-to-PostgreSQL-Analytics")
    conn = None
    try:
        df = spark.read.parquet(gold_path)
        required = ["_company_id", "id", "client_id", "date_commande",
                    "statut", "montant_total", "_run_id"]
        missing = [c for c in required if c not in df.columns]
        if missing:
            raise RuntimeError(f"Colonnes Gold absentes : {missing}")

        selected = df.select(
            F.col("_company_id").cast("integer").alias("company_id"),
            F.col("id").cast("bigint").alias("commande_id"),
            F.col("client_id").cast("bigint").alias("client_id"),
            F.col("date_commande").cast("timestamp").alias("date_commande"),
            F.col("statut").cast("string").alias("statut"),
            F.col("montant_total").cast(DecimalType(18, 2)).alias("montant_total"),
            F.col("_run_id").cast("string").alias("run_id"),
            F.current_timestamp().alias("loaded_at"),
        )

        conn = psycopg2.connect(
            host=cfg["host"], port=cfg["port"], dbname=warehouse_db,
            user=cfg["user"], password=cfg["password"], connect_timeout=10,
        )
        conn.autocommit = True
        safe_run_id = "".join(
            ch.lower() if ch.isalnum() else "_"
            for ch in run_id
        )
        stage_table = "fact_commandes_stage_" + safe_run_id
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS public.fact_commandes (
                    company_id INTEGER NOT NULL,
                    commande_id BIGINT NOT NULL,
                    client_id BIGINT,
                    date_commande TIMESTAMP,
                    statut TEXT,
                    montant_total NUMERIC(18,2),
                    run_id TEXT NOT NULL,
                    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY (company_id, commande_id)
                )
            """)
            cur.execute(f'DROP TABLE IF EXISTS public."{stage_table}"')
            cur.execute(
                f'CREATE TABLE public."{stage_table}" '
                '(LIKE public.fact_commandes INCLUDING DEFAULTS)'
            )

        count = selected.count()
        if count == 0:
            raise RuntimeError("Le jeu Gold du run courant est vide.")
        selected.write.mode("append").jdbc(
            url=jdbc_url, table=f"public.{stage_table}", properties=jdbc_props
        )

        # Atomic merge: existing business keys are updated, new keys inserted.
        with conn.cursor() as cur:
            cur.execute(f"""
                INSERT INTO public.fact_commandes
                    (company_id, commande_id, client_id, date_commande,
                     statut, montant_total, run_id, loaded_at)
                SELECT company_id, commande_id, client_id, date_commande,
                       statut, montant_total, run_id, loaded_at
                FROM public."{stage_table}"
                ON CONFLICT (company_id, commande_id) DO UPDATE SET
                    client_id = EXCLUDED.client_id,
                    date_commande = EXCLUDED.date_commande,
                    statut = EXCLUDED.statut,
                    montant_total = EXCLUDED.montant_total,
                    run_id = EXCLUDED.run_id,
                    loaded_at = EXCLUDED.loaded_at
            """)
            cur.execute(f'DROP TABLE public."{stage_table}"')
        conn.commit()
        print(
            f"[OK] PostgreSQL analytics : {count} ligne(s) fusionnee(s) "
            f"dans {warehouse_db}.{TABLE} pour run_id={run_id}"
        )
    finally:
        if conn is not None:
            conn.close()
        spark.stop()


if __name__ == "__main__":
    main()
