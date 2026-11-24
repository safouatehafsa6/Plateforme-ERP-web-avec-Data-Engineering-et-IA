"""Etape 3b - GOLD de base (Delta) -> dimension temps + KPI decisionnels (Delta).

Produit 6 tables Delta dans curated/gold/ :
  dim_temps                  1 ligne par jour (globale)
  kpi_synthese               1 ligne par entreprise
  kpi_ventes_mensuel         entreprise x mois
  kpi_top_produits           entreprise x produit (top N)
  kpi_clients                entreprise x client
  kpi_encaissements_mensuel  entreprise x mois

Les perimetres (commande / facture valide) sont definis dans kpi_logic.py ; les statuts exclus
viennent de KPI_EXCLUDED_STATUTS (defaut : annulee,devis). Les tables Gold de base ne sont pas
modifiees. Les statistiques sont ajoutees au rapport curated/_meta/build/<run_id>.json
(lu ensuite par le controle qualite).
"""
from datetime import date, datetime, timezone

from pyspark.sql import Window
from pyspark.sql import functions as F

from kpi_logic import month_start, valid_commandes, valid_factures, valid_paiements
from pipeline_common import (
    GOLD_DATASETS, GLOBAL_DATASETS, JOB_KPI, build_spark, datasets_of_job, delta_version,
    excluded_facture_statuts, excluded_statuts, get_run_id, gold_path, read_json,
    top_produits_limit, write_json,
)

MONEY = "decimal(18,2)"
MOIS_FR = ["janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet",
           "aout", "septembre", "octobre", "novembre", "decembre"]


def read_gold(spark, dataset):
    return spark.read.format("delta").load(gold_path(dataset))


def money(col):
    return F.coalesce(col, F.lit(0)).cast(MONEY)


# ------------------------------------------------------------------ dim_temps
def build_dim_temps(spark, g):
    bounds = None
    for dataset, col in (("fact_commandes", "date_commande"), ("fact_factures", "date_facture"),
                         ("fact_paiements", "date_paiement")):
        part = g[dataset].select(F.min(F.to_date(col)).alias("mn"), F.max(F.to_date(col)).alias("mx"))
        bounds = part if bounds is None else bounds.union(part)
    row = bounds.agg(F.min("mn").alias("mn"), F.max("mx").alias("mx")).first()
    today = date.today()
    first_year = min(row["mn"].year if row["mn"] else today.year, today.year)
    last_year = max(row["mx"].year if row["mx"] else today.year, today.year)
    # bornes issues de dates Python : aucune saisie externe dans la requete
    days = spark.sql(
        f"SELECT explode(sequence(to_date('{first_year}-01-01'), "
        f"to_date('{last_year}-12-31'), interval 1 day)) AS date_jour")
    iso_dow = ((F.dayofweek("date_jour") + F.lit(5)) % F.lit(7)) + F.lit(1)   # 1 = lundi
    noms = F.array(*[F.lit(m) for m in MOIS_FR])
    return days.select(
        F.date_format("date_jour", "yyyyMMdd").cast("int").alias("date_key"),
        "date_jour",
        F.year("date_jour").alias("annee"),
        F.quarter("date_jour").alias("trimestre"),
        F.month("date_jour").alias("mois"),
        F.element_at(noms, F.month("date_jour")).alias("nom_mois"),
        F.weekofyear("date_jour").alias("semaine_iso"),
        F.dayofmonth("date_jour").alias("jour"),
        iso_dow.cast("int").alias("jour_semaine"),
        (iso_dow >= 6).alias("est_weekend"),
    )


# --------------------------------------------------------------------- KPI
def build_kpi_ventes_mensuel(g):
    cmd = valid_commandes(g["fact_commandes"]).withColumn("mois", month_start("date_commande"))
    monthly = cmd.groupBy("company_id", "mois").agg(
        F.count("*").alias("nb_commandes"),
        F.sum("montant_total").alias("ca"),
        F.countDistinct("client_id").alias("nb_clients"),
    )
    # croissance vs le mois calendaire precedent (nulle si ce mois n'existe pas ou vaut 0)
    prev = monthly.select(
        F.col("company_id").alias("p_company"),
        F.add_months("mois", 1).alias("p_mois"),
        F.col("ca").alias("ca_prec"),
    )
    joined = monthly.alias("m").join(
        prev.alias("p"),
        (F.col("m.company_id") == F.col("p.p_company")) & (F.col("m.mois") == F.col("p.p_mois")),
        "left")
    growth = F.when(F.col("ca_prec").isNull() | (F.col("ca_prec") == 0), F.lit(None)).otherwise(
        (F.col("ca") - F.col("ca_prec")) * F.lit(100) / F.col("ca_prec"))
    return joined.select(
        F.col("m.company_id").alias("company_id"), F.col("m.mois").alias("mois"),
        F.col("nb_commandes").cast("int").alias("nb_commandes"),
        money(F.col("ca")).alias("ca"),
        F.when(F.col("nb_commandes") > 0, F.col("ca") / F.col("nb_commandes"))
        .otherwise(F.lit(0)).cast(MONEY).alias("panier_moyen"),
        F.col("nb_clients").cast("int").alias("nb_clients"),
        growth.cast("decimal(9,2)").alias("croissance_ca_pct"),
    )


def build_kpi_encaissements_mensuel(g):
    fac = valid_factures(g["fact_factures"])
    pay = valid_paiements(g["fact_paiements"], fac)
    billed = (fac.withColumn("mois", month_start("date_facture"))
              .groupBy("company_id", "mois")
              .agg(F.sum("montant_total").alias("total_facture"),
                   F.sum(F.when(F.col("reste_a_payer") > 0, 1).otherwise(0)).alias("nb_impayees")))
    cashed = (pay.withColumn("mois", month_start("date_paiement"))
              .groupBy("company_id", "mois")
              .agg(F.sum("montant").alias("total_encaisse")))
    out = billed.join(cashed, ["company_id", "mois"], "full_outer")
    return out.select(
        "company_id", "mois",
        money(F.col("total_facture")).alias("total_facture"),
        money(F.col("total_encaisse")).alias("total_encaisse"),
        F.coalesce(F.col("nb_impayees"), F.lit(0)).cast("int").alias("nb_factures_impayees"),
    )


def build_kpi_synthese(g):
    cmd = valid_commandes(g["fact_commandes"])
    fac = valid_factures(g["fact_factures"])
    pay = valid_paiements(g["fact_paiements"], fac)

    sales = cmd.groupBy("company_id").agg(
        F.sum("montant_total").alias("ca_total"),
        F.count("*").alias("nb_commandes"),
        F.countDistinct("client_id").alias("nb_clients_actifs"))
    billed = fac.groupBy("company_id").agg(
        F.sum("montant_total").alias("total_facture"),
        F.sum(F.greatest(F.col("reste_a_payer"), F.lit(0))).alias("reste_a_encaisser"))
    cashed = pay.groupBy("company_id").agg(F.sum("montant").alias("total_encaisse"))

    companies = (g["fact_commandes"].select("company_id")
                 .union(g["fact_factures"].select("company_id")).distinct())
    d = (companies.join(sales, "company_id", "left")
         .join(billed, "company_id", "left").join(cashed, "company_id", "left"))
    facture, encaisse = F.coalesce(F.col("total_facture"), F.lit(0)), F.coalesce(F.col("total_encaisse"), F.lit(0))
    ca, nb = F.coalesce(F.col("ca_total"), F.lit(0)), F.coalesce(F.col("nb_commandes"), F.lit(0))
    return d.select(
        "company_id",
        ca.cast(MONEY).alias("ca_total"),
        nb.cast("int").alias("nb_commandes"),
        F.when(nb > 0, ca / nb).otherwise(F.lit(0)).cast(MONEY).alias("panier_moyen"),
        F.coalesce(F.col("nb_clients_actifs"), F.lit(0)).cast("int").alias("nb_clients_actifs"),
        facture.cast(MONEY).alias("total_facture"),
        encaisse.cast(MONEY).alias("total_encaisse"),
        money(F.col("reste_a_encaisser")).alias("reste_a_encaisser"),
        F.when(facture > 0, F.round(encaisse * F.lit(100) / facture, 2))
        .otherwise(F.lit(None)).cast("decimal(9,2)").alias("taux_recouvrement"),
    )


def build_kpi_top_produits(g):
    cmd = valid_commandes(g["fact_commandes"]).select("company_id", "commande_id")
    lines = (g["fact_lignes_commande"].filter(F.col("produit_id").isNotNull())
             .join(cmd, ["company_id", "commande_id"], "inner"))
    agg = lines.groupBy("company_id", "produit_id").agg(
        F.sum("quantite").alias("quantite_vendue"), F.sum("montant_ligne").alias("ca"))
    prod = g["dim_produit"].select("company_id", "produit_id", "reference", "nom", "categorie")
    d = agg.join(prod, ["company_id", "produit_id"], "left")
    rank = F.row_number().over(Window.partitionBy("company_id").orderBy(
        F.col("ca").desc(), F.col("quantite_vendue").desc(), F.col("produit_id")))
    d = d.withColumn("rang", rank).filter(F.col("rang") <= top_produits_limit())
    return d.select(
        "company_id", "produit_id", "reference", "nom", "categorie",
        F.coalesce(F.col("quantite_vendue"), F.lit(0)).cast("bigint").alias("quantite_vendue"),
        money(F.col("ca")).alias("ca"),
        F.col("rang").cast("int").alias("rang"),
    )


def build_kpi_clients(g):
    cmd = valid_commandes(g["fact_commandes"]).filter(F.col("client_id").isNotNull())
    agg = cmd.groupBy("company_id", "client_id").agg(
        F.count("*").alias("nb_commandes"), F.sum("montant_total").alias("ca"),
        F.max("date_commande").alias("derniere_commande"))
    names = g["dim_client"].select("company_id", "client_id", "nom")
    d = agg.join(names, ["company_id", "client_id"], "left")
    quintile = F.ntile(5).over(Window.partitionBy("company_id").orderBy(
        F.col("ca").desc(), F.col("client_id")))
    return d.select(
        "company_id", "client_id", "nom",
        F.col("nb_commandes").cast("int").alias("nb_commandes"),
        money(F.col("ca")).alias("ca"),
        "derniere_commande",
        F.datediff(F.current_date(), F.col("derniere_commande")).cast("int").alias("jours_inactivite"),
        quintile.cast("int").alias("quintile_ca"),
    )


def main():
    run_id = get_run_id()
    spark = build_spark("ERP-KPI-Delta")
    stats = {}
    try:
        g = {d: read_gold(spark, d) for d in
             ("fact_commandes", "fact_lignes_commande", "fact_factures", "fact_paiements",
              "dim_client", "dim_produit")}
        builders = {
            "dim_temps": lambda: build_dim_temps(spark, g),
            "kpi_synthese": lambda: build_kpi_synthese(g),
            "kpi_ventes_mensuel": lambda: build_kpi_ventes_mensuel(g),
            "kpi_top_produits": lambda: build_kpi_top_produits(g),
            "kpi_clients": lambda: build_kpi_clients(g),
            "kpi_encaissements_mensuel": lambda: build_kpi_encaissements_mensuel(g),
        }
        assert set(builders) == set(datasets_of_job(JOB_KPI)), "registre Gold et builders divergent"
        for dataset, build in builders.items():
            expected = [n for n, _ in GOLD_DATASETS[dataset]["columns"]]
            df = build().select(*expected).withColumn("run_id", F.lit(run_id))
            writer = df.write.format("delta").mode("overwrite").option("overwriteSchema", "true")
            if dataset not in GLOBAL_DATASETS:
                writer = writer.partitionBy("company_id")
            path = gold_path(dataset)
            writer.save(path)
            rows = spark.read.format("delta").load(path).count()
            stats[dataset] = {"source_rows": rows, "rows": rows, "rejected": 0,
                              "delta_version": delta_version(spark, path)}
            print(f"[OK] gold/{dataset:26s} lignes={rows} version_delta={stats[dataset]['delta_version']}")
    finally:
        spark.stop()

    # Fusion dans le rapport de build du run (ecrit par build_gold.py)
    key = f"_meta/build/{run_id}.json"
    report = read_json("curated", key)
    report.setdefault("datasets", {}).update(stats)
    report["kpi_definitions"] = {
        "excluded_statuts": excluded_statuts(),
        "excluded_facture_statuts": excluded_facture_statuts(),
        "top_produits": top_produits_limit(),
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    write_json("curated", key, report)


if __name__ == "__main__":
    main()
