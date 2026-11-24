"""Etape 5 - Chargement des tables Gold (Delta) vers PostgreSQL erp_analytics.

Pour chaque table : ecriture JDBC dans une table de passage, puis, dans UNE
transaction, remplacement des lignes des entreprises du run (DELETE + INSERT).
Un echec ne laisse donc jamais l'entrepot a moitie charge.
fact_commandes conserve son schema historique (lu par Streamlit).
"""
import psycopg2
from pyspark.sql import functions as F

from pipeline_common import (
    GLOBAL_DATASETS, GOLD_DATASETS, build_spark, db_settings, get_run_id, gold_path,
    manifest_key, read_json,
)

# Vues du schema en etoile pour Power BI / SQL : faits relies aux dimensions client, produit, temps.
# Les tables de faits ne sont pas modifiees ; la cle temps (AAAAMMJJ) est calculee dans la vue.
STAR_VIEWS = {
    "vw_star_commandes": """
        SELECT f.company_id, f.commande_id, f.client_id, c.nom AS client_nom,
               f.statut, f.montant_total, f.date_commande,
               to_char(f.date_commande, 'YYYYMMDD')::int AS date_key,
               t.annee, t.trimestre, t.mois, t.nom_mois, t.semaine_iso, t.est_weekend
        FROM public.fact_commandes f
        LEFT JOIN public.dim_client c ON c.company_id = f.company_id AND c.client_id = f.client_id
        LEFT JOIN public.dim_temps t ON t.date_key = to_char(f.date_commande, 'YYYYMMDD')::int""",
    "vw_star_lignes_commande": """
        SELECT l.company_id, l.ligne_id, l.commande_id, o.client_id, c.nom AS client_nom,
               l.produit_id, p.nom AS produit_nom, p.categorie, o.statut AS statut_commande,
               l.quantite, l.prix_unitaire, l.montant_ligne, l.date_commande,
               to_char(l.date_commande, 'YYYYMMDD')::int AS date_key,
               t.annee, t.trimestre, t.mois, t.nom_mois
        FROM public.fact_lignes_commande l
        LEFT JOIN public.fact_commandes o ON o.company_id = l.company_id AND o.commande_id = l.commande_id
        LEFT JOIN public.dim_client c ON c.company_id = o.company_id AND c.client_id = o.client_id
        LEFT JOIN public.dim_produit p ON p.company_id = l.company_id AND p.produit_id = l.produit_id
        LEFT JOIN public.dim_temps t ON t.date_key = to_char(l.date_commande, 'YYYYMMDD')::int""",
    "vw_star_factures": """
        SELECT f.company_id, f.facture_id, f.commande_id, o.client_id, c.nom AS client_nom,
               f.statut, f.montant_total, f.montant_paye, f.reste_a_payer, f.nb_paiements,
               f.date_facture, to_char(f.date_facture, 'YYYYMMDD')::int AS date_key,
               t.annee, t.trimestre, t.mois, t.nom_mois
        FROM public.fact_factures f
        LEFT JOIN public.fact_commandes o ON o.company_id = f.company_id AND o.commande_id = f.commande_id
        LEFT JOIN public.dim_client c ON c.company_id = o.company_id AND c.client_id = o.client_id
        LEFT JOIN public.dim_temps t ON t.date_key = to_char(f.date_facture, 'YYYYMMDD')::int""",
    "vw_star_paiements": """
        SELECT p.company_id, p.paiement_id, p.facture_id, p.methode, p.montant, p.date_paiement,
               to_char(p.date_paiement, 'YYYYMMDD')::int AS date_key,
               t.annee, t.trimestre, t.mois, t.nom_mois
        FROM public.fact_paiements p
        LEFT JOIN public.dim_temps t ON t.date_key = to_char(p.date_paiement, 'YYYYMMDD')::int""",
}


def ddl(dataset, spec):
    cols = ",\n    ".join(f"{n} {t}" for n, t in spec["columns"])
    return (f"CREATE TABLE IF NOT EXISTS public.{dataset} (\n    {cols},\n"
            f"    run_id TEXT NOT NULL,\n    loaded_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
            f"    PRIMARY KEY ({', '.join(spec['pk'])})\n)")


def main():
    run_id = get_run_id()
    cfg = db_settings()
    wh = cfg["warehouse_db"]
    company_ids = [int(c) for c in read_json("raw", manifest_key(run_id))["company_ids"]]
    jdbc_url = f"jdbc:postgresql://{cfg['host']}:{cfg['port']}/{wh}?currentSchema=public"
    props = {"user": cfg["user"], "password": cfg["password"],
             "driver": "org.postgresql.Driver", "batchsize": "1000"}
    safe = "".join(ch.lower() if ch.isalnum() else "_" for ch in run_id)

    spark = build_spark("ERP-Gold-to-PostgreSQL")
    conn = psycopg2.connect(host=cfg["host"], port=cfg["port"], dbname=wh,
                            user=cfg["user"], password=cfg["password"], connect_timeout=10)
    try:
        for dataset, spec in GOLD_DATASETS.items():
            names = [n for n, _ in spec["columns"]]
            df = (spark.read.format("delta").load(gold_path(dataset))
                  .filter(F.col("run_id") == run_id)
                  .select(*names, "run_id", F.current_timestamp().alias("loaded_at")))
            stage = f"{dataset}_stage_{safe}"
            with conn.cursor() as cur:
                cur.execute(ddl(dataset, spec))
                cur.execute(f'DROP TABLE IF EXISTS public."{stage}"')
                cur.execute(f'CREATE TABLE public."{stage}" (LIKE public.{dataset} INCLUDING DEFAULTS)')
            conn.commit()

            count = df.count()
            if count:
                df.write.mode("append").jdbc(url=jdbc_url, table=f'public."{stage}"', properties=props)

            cols = ", ".join(names + ["run_id", "loaded_at"])
            with conn.cursor() as cur:  # transaction unique (autocommit desactive)
                if dataset in GLOBAL_DATASETS:      # table commune : remplacement complet
                    cur.execute(f"DELETE FROM public.{dataset}")
                else:
                    cur.execute(f"DELETE FROM public.{dataset} WHERE company_id = ANY(%s)", (company_ids,))
                cur.execute(f'INSERT INTO public.{dataset} ({cols}) SELECT {cols} FROM public."{stage}"')
                cur.execute(f'DROP TABLE public."{stage}"')
            conn.commit()
            print(f"[OK] {wh}.public.{dataset} : {count} ligne(s) chargee(s) pour run_id={run_id}")

        with conn.cursor() as cur:  # vues du schema en etoile (idempotent)
            for view, query in STAR_VIEWS.items():
                cur.execute(f"CREATE OR REPLACE VIEW public.{view} AS {query}")
        conn.commit()
        print(f"[OK] {len(STAR_VIEWS)} vue(s) du schema en etoile mises a jour")
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
        spark.stop()


if __name__ == "__main__":
    main()
