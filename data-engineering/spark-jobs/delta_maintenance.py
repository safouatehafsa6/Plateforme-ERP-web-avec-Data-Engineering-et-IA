"""Maintenance Delta Lake : OPTIMIZE (compactage) puis VACUUM (fichiers obsoletes).

VACUUM conserve DELTA_RETENTION_HOURS heures (defaut 168 = 7 jours) : le time travel
reste possible sur cette fenetre.
"""
import os

from pipeline_common import (
    GOLD_DATASETS, TABLE_REGISTRY, build_spark, gold_path, is_delta, silver_path,
)


def main():
    retention = int(os.environ.get("DELTA_RETENTION_HOURS", "168"))
    spark = build_spark("ERP-Delta-Maintenance")
    try:
        paths = [silver_path(t) for t in TABLE_REGISTRY] + [gold_path(d) for d in GOLD_DATASETS]
        for path in paths:
            if not is_delta(spark, path):
                print(f"[IGNOREE] {path} (pas encore creee)")
                continue
            spark.sql(f"OPTIMIZE delta.`{path}`").collect()
            spark.sql(f"VACUUM delta.`{path}` RETAIN {retention} HOURS").collect()
            print(f"[OK] OPTIMIZE + VACUUM {path}")
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
