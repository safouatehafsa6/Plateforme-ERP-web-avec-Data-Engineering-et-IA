"""Etape 2 - RAW (JSONL, Bronze) -> SILVER (tables Delta) par MERGE.

Pour chaque table du manifeste du run :
  1. lecture des JSONL avec un schema explicite (types issus de PostgreSQL) ;
  2. nettoyage (trim), controle des cles, dedoublonnage, empreinte de ligne ;
  3. creation de la table Delta au premier run, sinon MERGE :
       - MATCHED et empreinte differente   -> UPDATE
       - NOT MATCHED                       -> INSERT
       - NOT MATCHED BY SOURCE (snapshots complets uniquement, entreprise par
         entreprise)                       -> DELETE  (capte les suppressions)
Chaque MERGE cree une version Delta : l'historique reste consultable
(DESCRIBE HISTORY / time travel). Statistiques ecrites dans staging/_meta/silver/<run>.json.
"""
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone

from pyspark.sql import Window
from pyspark.sql import functions as F

from pipeline_common import (
    TABLE_REGISTRY, build_spark, get_run_id, is_delta, lake_uri, manifest_key,
    read_json, silver_path, spark_type_from_pg, write_json,
)

META_COLUMNS = ["_company_id", "_run_id", "_processed_at", "_row_hash"]


def read_entry(spark, entry, run_id):
    cols = entry["columns"]
    schema = ", ".join(f"`{name}` string" for name in cols)
    path = f"{lake_uri('raw')}/{entry['object']}"
    df = spark.read.schema(schema).option("mode", "FAILFAST").json(path)
    return df.withColumn("_company_id", F.lit(entry["company_id"]).cast("int"))


def build_silver_frame(spark, entries, table, run_id):
    cfg = TABLE_REGISTRY[table]
    types = {}
    for e in entries:
        for name, pg in e["columns"].items():
            types.setdefault(name, spark_type_from_pg(pg))

    frames = [read_entry(spark, e, run_id) for e in entries if e["object"]]
    if not frames:
        return None, types
    df = frames[0]
    for other in frames[1:]:
        df = df.unionByName(other, allowMissingColumns=True)

    for name, spark_type in types.items():
        col = F.trim(F.col(name)) if spark_type == "string" else F.col(name)
        df = df.withColumn(name, col.cast(spark_type))

    business = list(types)
    sep = "\u001f"
    hash_input = [F.coalesce(F.col(c).cast("string"), F.lit("\u0000")) for c in business]
    df = (
        df.withColumn("_run_id", F.lit(run_id))
        .withColumn("_processed_at", F.current_timestamp())
        .withColumn("_row_hash", F.sha2(F.concat_ws(sep, *hash_input), 256))
    )
    return df, types


def split_valid(df, pk):
    valid_expr = F.col("_company_id").isNotNull() & (F.col("_company_id") > 0)
    for key in pk:
        valid_expr = valid_expr & F.col(key).isNotNull()
    return df.filter(valid_expr), df.filter(~valid_expr)


def dedupe(df, pk, wm_col):
    keys = ["_company_id"] + pk
    order = F.col(wm_col).desc_nulls_last() if wm_col and wm_col in df.columns else F.lit(1)
    window = Window.partitionBy(*keys).orderBy(order)
    return df.withColumn("_rn", F.row_number().over(window)).filter("_rn = 1").drop("_rn")


def merge_into_silver(spark, df, path, pk, full_companies):
    df.createOrReplaceTempView("silver_updates")
    on = " AND ".join(["t._company_id = s._company_id"] + [f"t.`{k}` = s.`{k}`" for k in pk])
    stmt = (
        f"MERGE INTO delta.`{path}` t USING silver_updates s ON {on} "
        "WHEN MATCHED AND t._row_hash <> s._row_hash THEN UPDATE SET * "
        "WHEN NOT MATCHED THEN INSERT * "
    )
    if full_companies:
        ids = ", ".join(str(int(c)) for c in sorted(full_companies))
        stmt += f"WHEN NOT MATCHED BY SOURCE AND t._company_id IN ({ids}) THEN DELETE"
    row = spark.sql(stmt).collect()[0].asDict()
    return {k: int(row.get(k) or 0) for k in
            ("num_inserted_rows", "num_updated_rows", "num_deleted_rows")}


def delta_version(spark, path):
    return int(spark.sql(f"DESCRIBE HISTORY delta.`{path}` LIMIT 1").collect()[0]["version"])


def main():
    run_id = get_run_id()
    manifest = read_json("raw", manifest_key(run_id))
    if manifest.get("run_id") != run_id:
        raise RuntimeError("Manifeste d'extraction invalide pour ce run.")

    by_table = defaultdict(list)
    for entry in manifest["entries"]:
        by_table[entry["table"]].append(entry)

    spark = build_spark("ERP-Silver-Delta")
    stats, errors = {}, []
    try:
        for table in manifest["tables"]:
            entries = by_table.get(table, [])
            if not entries:
                print(f"[IGNOREE] {table} : aucune entreprise ne la fournit")
                continue
            cfg = TABLE_REGISTRY[table]
            path = silver_path(table)
            try:
                df, _ = build_silver_frame(spark, entries, table, run_id)
                if df is None:
                    stats[table] = {"source_rows": 0, "note": "aucun changement (incremental)"}
                    print(f"[OK] {table} : aucun changement")
                    continue

                valid, rejected = split_valid(df, cfg["pk"])
                valid = dedupe(valid, cfg["pk"], cfg["watermark"])
                source_rows = df.count()
                n_rejected = rejected.count()
                if n_rejected:  # audit : cles seulement, aucune donnee metier
                    rejected.select("_company_id", *cfg["pk"]).write.mode("overwrite").parquet(
                        f"{lake_uri('staging')}/rejected/{table}/run_id={run_id}")

                full_companies = {e["company_id"] for e in entries if e["mode"] == "full"}
                if not is_delta(spark, path):
                    valid.write.format("delta").partitionBy("_company_id").save(path)
                    counters = {"num_inserted_rows": valid.count(),
                                "num_updated_rows": 0, "num_deleted_rows": 0}
                else:
                    counters = merge_into_silver(spark, valid, path, cfg["pk"], full_companies)

                stats[table] = {
                    "source_rows": source_rows, "rejected": n_rejected,
                    "inserted": counters["num_inserted_rows"],
                    "updated": counters["num_updated_rows"],
                    "deleted": counters["num_deleted_rows"],
                    "delta_version": delta_version(spark, path),
                    "modes": sorted({e["mode"] for e in entries}),
                }
                s = stats[table]
                print(f"[OK] {table:16s} src={s['source_rows']} +{s['inserted']} ~{s['updated']} "
                      f"-{s['deleted']} rejetees={s['rejected']} version_delta={s['delta_version']}")
            except Exception as exc:
                errors.append(f"{table}: {type(exc).__name__}: {exc}")
                print(f"[ERREUR] {errors[-1]}", file=sys.stderr)
    finally:
        spark.stop()

    write_json("staging", f"_meta/silver/{run_id}.json", {
        "run_id": run_id, "finished_at": datetime.now(timezone.utc).isoformat(), "tables": stats})
    if errors:
        raise RuntimeError(f"{len(errors)} table(s) non transformee(s) :\n- " + "\n- ".join(errors))


if __name__ == "__main__":
    main()
