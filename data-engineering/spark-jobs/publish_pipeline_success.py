"""Etape finale - publication du run apres qualite ET chargement PostgreSQL."""
import json
import os
from io import BytesIO
from datetime import datetime, timezone

import psycopg2
from minio import Minio

from pipeline_common import (
    db_settings, get_run_id, minio_settings
)


def read_minio_json(bucket, key):
    cfg = minio_settings()
    endpoint = cfg["endpoint"].replace("http://", "").replace("https://", "")
    client = Minio(
        endpoint,
        access_key=cfg["access_key"],
        secret_key=cfg["secret_key"],
        secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
    )
    response = client.get_object(bucket, key)
    try:
        return json.loads(response.read().decode("utf-8"))
    finally:
        response.close()
        response.release_conn()


def main():
    run_id = get_run_id()
    bucket = os.environ.get("LAKE_CURATED_BUCKET", "curated")
    report = read_minio_json(bucket, f"_meta/quality/{run_id}.json")
    if report.get("run_id") != run_id or report.get("passed") is not True:
        raise RuntimeError("Rapport qualite absent, invalide ou refuse : publication annulee.")

    cfg = db_settings()
    target_db = os.environ.get("WAREHOUSE_DB_NAME", "erp_analytics")
    conn = psycopg2.connect(
        host=cfg["host"], port=cfg["port"], dbname=target_db,
        user=cfg["user"], password=cfg["password"], connect_timeout=10,
    )
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM public.fact_commandes WHERE run_id = %s",
                (run_id,),
            )
            loaded_rows = int(cur.fetchone()[0])
            expected_rows = int(report.get("rows", 0))
            if loaded_rows != expected_rows or loaded_rows <= 0:
                raise RuntimeError(
                    f"Chargement incomplet : PostgreSQL={loaded_rows}, Gold={expected_rows}."
                )

            cur.execute(
                """
                SELECT company_id, COUNT(*)
                FROM public.fact_commandes
                WHERE run_id = %s
                GROUP BY company_id
                """,
                (run_id,),
            )
            loaded_companies = {str(int(company)): int(count) for company, count in cur.fetchall()}

        expected_companies = {
            str(company): int(count)
            for company, count in report.get("companies", {}).items()
        }
        if loaded_companies != expected_companies:
            raise RuntimeError(
                "Les volumes par entreprise dans PostgreSQL ne correspondent pas au rapport qualite."
            )
    finally:
        conn.close()

    dataset = f"commandes/run_id={run_id}"
    pointer = {
        "run_id": run_id,
        "dataset": dataset,
        "rows": loaded_rows,
        "companies": loaded_companies,
        "published_at": datetime.now(timezone.utc).isoformat(),
        "destination": target_db,
    }

    # Publication directe dans MinIO, sans dependance a PySpark.
    minio_cfg = minio_settings()
    endpoint = minio_cfg["endpoint"].replace("http://", "").replace("https://", "")
    client = Minio(
        endpoint,
        access_key=minio_cfg["access_key"],
        secret_key=minio_cfg["secret_key"],
        secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
    )

    payload = json.dumps(pointer, ensure_ascii=False).encode("utf-8")
    client.put_object(
        bucket,
        "_meta/latest_success.json",
        BytesIO(payload),
        length=len(payload),
        content_type="application/json",
    )

    print(
        f"[OK] Run publie : {run_id} | {loaded_rows} ligne(s) "
        f"chargee(s) et verifiee(s) dans PostgreSQL {target_db}."
    )


if __name__ == "__main__":
    main()
