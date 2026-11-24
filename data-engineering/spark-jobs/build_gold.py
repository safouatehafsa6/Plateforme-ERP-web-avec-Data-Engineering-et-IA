"""Etape 3 - SILVER (Delta) -> GOLD (Delta) : tables analytiques pretes pour la BI.

Gold est recalcule depuis l'etat courant de Silver (coherent apres MERGE/DELETE)
et ecrit en Delta (overwrite atomique, ancien etat consultable par time travel).

  dim_client, dim_produit, fact_commandes, fact_lignes_commande,
  fact_factures (avec paiements agreges), fact_paiements

Donnees personnelles minimisees : dim_client ne garde ni e-mail, ni telephone, ni adresse.
"""
from datetime import datetime, timezone

from pyspark.sql import functions as F

from pipeline_common import (
    build_spark, delta_version, get_run_id, gold_path, is_delta, lake_uri, silver_path, write_json,
)

REQUIRED_SILVER = ["client", "produit", "commande", "ligne_commande", "facture", "paiement"]
MONEY = "decimal(18,2)"


def read_silver(spark, table):
    path = silver_path(table)
    if not is_delta(spark, path):
        raise RuntimeError(f"Table Silver absente : {path}")
    return spark.read.format("delta").load(path)


def to_company(df):
    return df.withColumnRenamed("_company_id", "company_id")


def build_dim_client(s):
    c = s["client"]
    return c.select(
        F.col("_company_id").cast("int").alias("company_id"),
        F.col("id").cast("bigint").alias("client_id"),
        F.col("nom").alias("nom"),
    ), None


def build_dim_produit(s):
    p = s["produit"]
    return p.select(
        F.col("_company_id").cast("int").alias("company_id"),
        F.col("id").cast("bigint").alias("produit_id"),
        "reference", "nom", "categorie",
        F.col("prix_unitaire").cast(MONEY).alias("prix_unitaire"),
        F.col("stock_actuel").cast("int").alias("stock_actuel"),
    ), None


def build_fact_commandes(s):
    c = s["commande"]
    base = c.select(
        F.col("_company_id").cast("int").alias("company_id"),
        F.col("id").cast("bigint").alias("commande_id"),
        F.col("client_id").cast("bigint").alias("client_id"),
        F.col("date_commande").cast("timestamp").alias("date_commande"),
        F.col("statut").alias("statut"),
        F.col("montant_total").cast(MONEY).alias("montant_total"),
    )
    ok = F.col("montant_total").isNotNull() & (F.col("montant_total") >= 0)
    return base.filter(ok), base.filter(~ok)


def build_fact_lignes(s):
    l, c = s["ligne_commande"], s["commande"]
    remise = F.coalesce(F.col("l.remise_pct"), F.lit(0)) if "remise_pct" in l.columns else F.lit(0)
    joined = l.alias("l").join(
        c.select("_company_id", F.col("id").alias("cid"), "date_commande").alias("c"),
        (F.col("l._company_id") == F.col("c._company_id")) & (F.col("l.commande_id") == F.col("c.cid")),
        "left",
    )
    return joined.select(
        F.col("l._company_id").cast("int").alias("company_id"),
        F.col("l.id").cast("bigint").alias("ligne_id"),
        F.col("l.commande_id").cast("bigint").alias("commande_id"),
        F.col("l.produit_id").cast("bigint").alias("produit_id"),
        F.col("c.date_commande").cast("timestamp").alias("date_commande"),
        F.col("l.quantite").cast("int").alias("quantite"),
        F.col("l.prix_unitaire").cast(MONEY).alias("prix_unitaire"),
        (F.col("l.quantite") * F.col("l.prix_unitaire") * (F.lit(1) - remise / F.lit(100)))
        .cast(MONEY).alias("montant_ligne"),
    ), None


def build_fact_factures(s):
    f, p = s["facture"], s["paiement"]
    paid = p.groupBy("_company_id", "facture_id").agg(
        F.sum("montant").alias("montant_paye"), F.count("*").alias("nb_paiements"))
    joined = f.alias("f").join(
        paid.alias("p"),
        (F.col("f._company_id") == F.col("p._company_id")) & (F.col("f.id") == F.col("p.facture_id")),
        "left",
    )
    paye = F.coalesce(F.col("p.montant_paye"), F.lit(0))
    return joined.select(
        F.col("f._company_id").cast("int").alias("company_id"),
        F.col("f.id").cast("bigint").alias("facture_id"),
        F.col("f.commande_id").cast("bigint").alias("commande_id"),
        F.col("f.date_facture").cast("timestamp").alias("date_facture"),
        F.col("f.statut").alias("statut"),
        F.col("f.montant_total").cast(MONEY).alias("montant_total"),
        paye.cast(MONEY).alias("montant_paye"),
        (F.col("f.montant_total") - paye).cast(MONEY).alias("reste_a_payer"),
        F.coalesce(F.col("p.nb_paiements"), F.lit(0)).cast("int").alias("nb_paiements"),
    ), None


def build_fact_paiements(s):
    p = s["paiement"]
    return p.select(
        F.col("_company_id").cast("int").alias("company_id"),
        F.col("id").cast("bigint").alias("paiement_id"),
        F.col("facture_id").cast("bigint").alias("facture_id"),
        F.col("date_paiement").cast("timestamp").alias("date_paiement"),
        F.col("montant").cast(MONEY).alias("montant"),
        F.col("methode").alias("methode"),
    ), None


BUILDERS = {
    "dim_client": build_dim_client,
    "dim_produit": build_dim_produit,
    "fact_commandes": build_fact_commandes,
    "fact_lignes_commande": build_fact_lignes,
    "fact_factures": build_fact_factures,
    "fact_paiements": build_fact_paiements,
}


def main():
    run_id = get_run_id()
    spark = build_spark("ERP-Gold-Delta")
    stats = {}
    try:
        silver = {t: read_silver(spark, t) for t in REQUIRED_SILVER}
        for dataset, builder in BUILDERS.items():
            valid, rejected = builder(silver)
            valid = valid.withColumn("run_id", F.lit(run_id))
            kept = valid.count()
            n_rejected = rejected.count() if rejected is not None else 0
            if n_rejected:
                rejected.select("company_id", "commande_id").write.mode("overwrite").parquet(
                    f"{lake_uri('staging')}/rejected/gold_{dataset}/run_id={run_id}")
            (valid.write.format("delta").mode("overwrite")
             .option("overwriteSchema", "true").partitionBy("company_id")
             .save(gold_path(dataset)))
            stats[dataset] = {"source_rows": kept + n_rejected, "rows": kept, "rejected": n_rejected,
                              "delta_version": delta_version(spark, gold_path(dataset))}
            print(f"[OK] gold/{dataset:22s} lignes={kept} rejetees={n_rejected} "
                  f"version_delta={stats[dataset]['delta_version']}")
    finally:
        spark.stop()
    write_json("curated", f"_meta/build/{run_id}.json", {
        "run_id": run_id, "built_at": datetime.now(timezone.utc).isoformat(), "datasets": stats})


if __name__ == "__main__":
    main()
