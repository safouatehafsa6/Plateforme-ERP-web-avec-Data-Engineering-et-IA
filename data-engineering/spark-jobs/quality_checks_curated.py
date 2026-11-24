"""Etape 4 - Controle qualite des tables Gold (Delta) et de Silver.

Ecrit curated/_meta/quality/<run_id>.json. NE publie PAS latest_success.json :
la publication a lieu apres le chargement reussi dans PostgreSQL.
Code retour 1 si un controle echoue (le DAG s'arrete avant le chargement).
"""
import json
import os
import sys
from datetime import datetime, timezone

from pyspark.sql import functions as F

from kpi_logic import valid_commandes, valid_factures, valid_paiements
from pipeline_common import (
    GLOBAL_DATASETS, GOLD_DATASETS, REQUIRED_NON_EMPTY, build_spark, get_run_id, gold_path,
    read_json, write_json,
)

TOLERANCE = 0.005   # ecart de montant admis (arrondi au centime)


def sum_by_company(df, col, alias):
    return df.groupBy("company_id").agg(F.sum(col).alias(alias))


def company_mismatches(left, right):
    """Nombre d'entreprises dont les deux sommes (colonnes 'a' et 'b') different."""
    both = left.join(right, "company_id", "full_outer")
    gap = F.abs(F.coalesce(F.col("a"), F.lit(0)) - F.coalesce(F.col("b"), F.lit(0)))
    return both.filter(gap > TOLERANCE).count()


def consistency_checks(gold, check):
    """Coherence croisee Gold de base <-> KPI. Meme perimetre que build_kpis (kpi_logic)."""
    fc, ff, fp = gold["fact_commandes"], gold["fact_factures"], gold["fact_paiements"]
    cmd = valid_commandes(fc)
    fac = valid_factures(ff)
    pay = valid_paiements(fp, fac)

    # 1. CA mensuel = CA des faits
    n = company_mismatches(sum_by_company(gold["kpi_ventes_mensuel"], "ca", "a"),
                           sum_by_company(cmd, "montant_total", "b"))
    check("coherence_ca_mensuel_vs_faits", n == 0, f"{n} entreprise(s) en ecart")

    # 2. CA de synthese = CA des faits
    n = company_mismatches(gold["kpi_synthese"].select("company_id", F.col("ca_total").alias("a")),
                           sum_by_company(cmd, "montant_total", "b"))
    check("coherence_ca_synthese_vs_faits", n == 0, f"{n} entreprise(s) en ecart")

    # 3. encaisse des factures = somme des paiements
    n = company_mismatches(sum_by_company(ff, "montant_paye", "a"),
                           sum_by_company(fp, "montant", "b"))
    check("coherence_encaisse_factures_vs_paiements", n == 0, f"{n} entreprise(s) en ecart")

    # 4. dim_temps couvre toutes les dates des faits
    dim = gold["dim_temps"].select(F.col("date_jour").alias("d"))
    missing = 0
    for df, col in ((fc, "date_commande"), (ff, "date_facture"), (fp, "date_paiement")):
        days = df.filter(F.col(col).isNotNull()).select(F.to_date(col).alias("d")).distinct()
        missing += days.join(dim, "d", "left_anti").count()
    check("dim_temps_couvre_les_faits", missing == 0, f"{missing} jour(s) absent(s) de dim_temps")

    # 5. mensuel facture / encaisse = synthese
    ke = gold["kpi_encaissements_mensuel"]
    ks = gold["kpi_synthese"]
    n = company_mismatches(sum_by_company(ke, "total_facture", "a"),
                           ks.select("company_id", F.col("total_facture").alias("b")))
    n += company_mismatches(sum_by_company(ke, "total_encaisse", "a"),
                            ks.select("company_id", F.col("total_encaisse").alias("b")))
    check("coherence_encaissements_mensuel_vs_synthese", n == 0, f"{n} ecart(s) entreprise")


def main():
    run_id = get_run_id()
    max_reject_pct = float(os.environ.get("QUALITY_MAX_REJECT_PCT", "5"))
    max_montant = float(os.environ.get("QUALITY_MAX_MONTANT", "1000000000"))

    build = read_json("curated", f"_meta/build/{run_id}.json")
    silver = read_json("staging", f"_meta/silver/{run_id}.json")

    spark = build_spark("ERP-Quality-Gate")
    checks = []
    report = {"run_id": run_id, "checked_at": datetime.now(timezone.utc).isoformat()}

    def check(name, ok, detail):
        checks.append({"name": name, "passed": bool(ok), "detail": detail})
        print(f"[{'OK ' if ok else 'KO'}] {name} : {detail}")

    try:
        gold = {d: spark.read.format("delta").load(gold_path(d)) for d in GOLD_DATASETS}
        counts = {d: df.count() for d, df in gold.items()}
        report["dataset_rows"] = counts

        for d in REQUIRED_NON_EMPTY:
            check(f"{d}_non_vide", counts[d] > 0, f"{counts[d]} ligne(s)")

        for d, spec in GOLD_DATASETS.items():
            df = gold[d]
            nulls = df.select(*[F.sum(F.col(c).isNull().cast("int")).alias(c) for c in spec["pk"]]).first().asDict()
            nulls = {k: int(v or 0) for k, v in nulls.items()}
            check(f"{d}_cles_non_nulles", sum(nulls.values()) == 0, nulls)
            dupes = df.groupBy(*spec["pk"]).count().filter("count > 1").count()
            check(f"{d}_pas_de_doublons", dupes == 0, f"{dupes} cle(s) dupliquee(s)")

        for d, col in (("fact_commandes", "montant_total"), ("fact_factures", "montant_total"),
                       ("fact_paiements", "montant"), ("fact_lignes_commande", "montant_ligne")):
            bad = gold[d].filter((F.col(col) < 0) | (F.col(col) > max_montant)).count()
            check(f"{d}_montants_coherents", bad == 0, f"{bad} valeur(s) hors [0 ; {max_montant:g}]")

        for d, col in (("fact_commandes", "date_commande"), ("fact_factures", "date_facture"),
                       ("fact_paiements", "date_paiement")):
            bad = gold[d].filter(
                (F.col(col) < F.lit("2000-01-01").cast("timestamp"))
                | (F.col(col) > F.expr("current_timestamp() + INTERVAL 1 DAY"))).count()
            check(f"{d}_dates_coherentes", bad == 0, f"{bad} date(s) hors plage")

        # Integrite referentielle entre tables Gold
        def orphans(child, child_key, parent, parent_key):
            p = gold[parent].select(F.col("company_id").alias("pc"), F.col(parent_key).alias("pk"))
            return gold[child].filter(F.col(child_key).isNotNull()).join(
                p, (gold[child].company_id == p.pc) & (gold[child][child_key] == p.pk), "left_anti").count()

        for child, ck, parent, pk in (
            ("fact_commandes", "client_id", "dim_client", "client_id"),
            ("fact_lignes_commande", "produit_id", "dim_produit", "produit_id"),
            ("fact_lignes_commande", "commande_id", "fact_commandes", "commande_id"),
            ("fact_paiements", "facture_id", "fact_factures", "facture_id"),
        ):
            n = orphans(child, ck, parent, pk)
            check(f"integrite_{child}.{ck}->{parent}", n == 0, f"{n} orphelin(s)")

        for d, st in build["datasets"].items():
            pct = 0.0 if st["source_rows"] == 0 else st["rejected"] * 100.0 / st["source_rows"]
            check(f"{d}_taux_de_rejet", pct <= max_reject_pct, f"{pct:.2f}% (seuil {max_reject_pct:g}%)")
        for t, st in silver["tables"].items():
            src, rej = st.get("source_rows", 0), st.get("rejected", 0)
            pct = 0.0 if src == 0 else rej * 100.0 / src
            check(f"silver_{t}_taux_de_rejet", pct <= max_reject_pct, f"{pct:.2f}%")

        consistency_checks(gold, check)

        by_company = {
            str(int(r[0])): int(r[1])
            for r in gold["fact_commandes"].groupBy("company_id").count().collect()
        }
        report["rows"] = counts["fact_commandes"]        # compatibilite
        report["companies"] = by_company                 # compatibilite
        report["dataset_companies"] = {
            d: ({"global": counts[d]} if d in GLOBAL_DATASETS else
                {str(int(r[0])): int(r[1]) for r in df.groupBy("company_id").count().collect()})
            for d, df in gold.items()
        }

        passed = all(c["passed"] for c in checks)
        report["passed"], report["checks"] = passed, checks
        write_json("curated", f"_meta/quality/{run_id}.json", report)
        print("QUALITE VALIDEE - chargement PostgreSQL autorise." if passed
              else "QUALITE REFUSEE - le chargement PostgreSQL est bloque.")
        return 0 if passed else 1
    finally:
        spark.stop()


if __name__ == "__main__":
    sys.exit(main())
