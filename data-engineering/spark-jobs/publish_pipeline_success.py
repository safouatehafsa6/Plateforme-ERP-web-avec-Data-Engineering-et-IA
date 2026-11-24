"""Etape finale - publication du run apres qualite ET chargement PostgreSQL.

1. verifie le rapport qualite ;
2. verifie que PostgreSQL contient exactement les volumes Gold (par table et par entreprise) ;
3. enregistre les watermarks du run (etl_watermark) : seulement maintenant, donc un
   run en echec sera rejoue sans perte ;
4. publie le pointeur curated/_meta/latest_success.json lu par le backend.
"""
from datetime import datetime, timezone

import psycopg2

from pipeline_common import (
    GLOBAL_DATASETS, GOLD_DATASETS, db_settings, get_run_id, manifest_key, read_json, write_json,
)


def main():
    run_id = get_run_id()
    report = read_json("curated", f"_meta/quality/{run_id}.json")
    if report.get("run_id") != run_id or report.get("passed") is not True:
        raise RuntimeError("Rapport qualite absent, invalide ou refuse : publication annulee.")
    manifest = read_json("raw", manifest_key(run_id))

    cfg = db_settings()
    conn = psycopg2.connect(host=cfg["host"], port=cfg["port"], dbname=cfg["warehouse_db"],
                            user=cfg["user"], password=cfg["password"], connect_timeout=10)
    try:
        with conn.cursor() as cur:
            for dataset in GOLD_DATASETS:
                if dataset in GLOBAL_DATASETS:      # pas de company_id : un seul total
                    cur.execute(f"SELECT COUNT(*) FROM public.{dataset} WHERE run_id = %s", (run_id,))
                    loaded_total = int(cur.fetchone()[0])
                    expected_total = int(report["dataset_rows"][dataset])
                    if loaded_total != expected_total:
                        raise RuntimeError(
                            f"Chargement incomplet pour {dataset} : PostgreSQL={loaded_total}, "
                            f"Gold={expected_total}.")
                    continue
                cur.execute(f"SELECT company_id, COUNT(*) FROM public.{dataset} "
                            "WHERE run_id = %s GROUP BY company_id", (run_id,))
                loaded = {str(int(c)): int(n) for c, n in cur.fetchall()}
                expected = {str(k): int(v) for k, v in report["dataset_companies"][dataset].items()}
                if loaded != expected:
                    raise RuntimeError(
                        f"Chargement incomplet pour {dataset} : PostgreSQL={loaded}, Gold={expected}.")

            now = datetime.now(timezone.utc)
            for e in manifest["entries"]:
                is_full = e["mode"] == "full"
                cur.execute(
                    """
                    INSERT INTO public.etl_watermark (company_id, table_name, watermark, last_full_at, run_id)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (company_id, table_name) DO UPDATE SET
                        watermark = COALESCE(EXCLUDED.watermark, public.etl_watermark.watermark),
                        last_full_at = CASE WHEN %s THEN EXCLUDED.last_full_at
                                            ELSE public.etl_watermark.last_full_at END,
                        run_id = EXCLUDED.run_id, updated_at = NOW()
                    """,
                    (e["company_id"], e["table"], e["new_watermark"],
                     now if is_full else None, run_id, is_full),
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    write_json("curated", "_meta/latest_success.json", {
        "run_id": run_id,
        "dataset": "gold",
        "rows": report["rows"],
        "companies": report["companies"],
        "dataset_rows": report["dataset_rows"],
        "published_at": now.isoformat(),
        "destination": cfg["warehouse_db"],
    })
    print(f"[OK] Run publie : {run_id} | {len(GOLD_DATASETS)} tables Gold chargees et verifiees ; "
          f"{len(manifest['entries'])} watermark(s) enregistre(s).")


if __name__ == "__main__":
    main()
