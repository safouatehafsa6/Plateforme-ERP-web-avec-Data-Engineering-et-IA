"""Demonstration Delta Lake : historique des versions et time travel.

Usage : delta_inspect.py <silver|gold> <table> [version]
Sans version : affiche DESCRIBE HISTORY. Avec version : nombre de lignes a cette version.
"""
import sys

from pipeline_common import build_spark, gold_path, silver_path


def main():
    if len(sys.argv) < 3 or sys.argv[1] not in ("silver", "gold"):
        raise SystemExit(__doc__)
    path = (silver_path if sys.argv[1] == "silver" else gold_path)(sys.argv[2])
    spark = build_spark("ERP-Delta-Inspect")
    try:
        if len(sys.argv) > 3:
            n = spark.sql(f"SELECT COUNT(*) FROM delta.`{path}` VERSION AS OF {int(sys.argv[3])}").first()[0]
            print(f"{path} @ version {sys.argv[3]} : {n} ligne(s)")
        else:
            spark.sql(f"DESCRIBE HISTORY delta.`{path}`").select(
                "version", "timestamp", "operation", "operationMetrics").show(20, truncate=False)
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
