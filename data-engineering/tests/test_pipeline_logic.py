"""Tests de la logique pure du pipeline (sans Spark, sans base, sans MinIO).

Lancer :  python -m unittest discover -s data-engineering/tests -v
Les dependances lourdes (psycopg2, minio, pyspark) sont remplacees par des doubles.
"""
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

for name in ("psycopg2", "psycopg2.extras", "psycopg2.sql", "minio", "pyspark",
             "pyspark.sql", "pyspark.sql.functions"):
    sys.modules.setdefault(name, mock.MagicMock())
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "spark-jobs"))

import pipeline_common as pc  # noqa: E402
import extract_tables_to_minio as ex  # noqa: E402
import load_curated_to_warehouse as ld  # noqa: E402
import lineage as lin  # noqa: E402
import run_log as rl  # noqa: E402

REPO = os.path.join(os.path.dirname(__file__), "..", "..")

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=timezone.utc)
COLS = [("id", "integer"), ("date_modification", "timestamp without time zone")]


class TypeMapping(unittest.TestCase):
    def test_types(self):
        f = pc.spark_type_from_pg
        self.assertEqual(f("numeric(12,2)"), "decimal(12,2)")
        self.assertEqual(f("numeric"), "decimal(18,4)")
        self.assertEqual(f("integer"), "int")
        self.assertEqual(f("bigint"), "bigint")
        self.assertEqual(f("timestamp without time zone"), "timestamp")
        self.assertEqual(f("character varying(150)"), "string")
        self.assertEqual(f("text"), "string")
        self.assertEqual(f("boolean"), "boolean")


class Registry(unittest.TestCase):
    def test_pk_and_watermarks(self):
        for name, cfg in pc.TABLE_REGISTRY.items():
            self.assertTrue(pc.IDENT_PATTERN.fullmatch(name))
            self.assertTrue(cfg["pk"])
        # tables modifiables sans colonne fiable : jamais d'incremental
        for name in ("facture", "client", "produit"):
            self.assertIsNone(pc.TABLE_REGISTRY[name]["watermark"])

    def test_selected_tables(self):
        with mock.patch.dict(os.environ, {"PIPELINE_TABLES": "client, commande"}):
            self.assertEqual(pc.selected_tables(), ["client", "commande"])
        with mock.patch.dict(os.environ, {"PIPELINE_TABLES": "inconnue"}):
            with self.assertRaises(RuntimeError):
                pc.selected_tables()

    def test_sensitive_columns(self):
        for c in ("mot_de_passe", "code_verification", "reset_token", "otp_code"):
            self.assertTrue(pc.SENSITIVE_COLUMN_PATTERN.search(c), c)
        for c in ("montant_total", "numero", "nom"):
            self.assertFalse(pc.SENSITIVE_COLUMN_PATTERN.search(c), c)

    def test_fact_commandes_schema_historique(self):
        cols = [n for n, _ in pc.GOLD_DATASETS["fact_commandes"]["columns"]]
        self.assertEqual(cols, ["company_id", "commande_id", "client_id",
                                "date_commande", "statut", "montant_total"])


class ChooseMode(unittest.TestCase):
    cfg = pc.TABLE_REGISTRY["commande"]
    saved = {"watermark": datetime(2026, 11, 23, 10, 0),
             "last_full_at": NOW - timedelta(days=1)}

    def mode(self, state, silver=True, columns=COLS, cfg=None, force=False):
        with mock.patch.object(ex, "FORCE_FULL", force):
            return ex.choose_mode(1, "commande", cfg or self.cfg, columns, state, silver, NOW)

    def test_incremental(self):
        mode, since, _ = self.mode({(1, "commande"): self.saved})
        self.assertEqual(mode, "incremental")
        self.assertEqual(since, datetime(2026, 11, 23, 10, 0) - timedelta(seconds=ex.OVERLAP_SECONDS))

    def test_first_run_is_full(self):
        self.assertEqual(self.mode({})[0], "full")

    def test_silver_missing_is_full(self):
        self.assertEqual(self.mode({(1, "commande"): self.saved}, silver=False)[0], "full")

    def test_stale_full_refresh(self):
        old = dict(self.saved, last_full_at=NOW - timedelta(days=30))
        self.assertEqual(self.mode({(1, "commande"): old})[0], "full")

    def test_missing_watermark_column_is_full(self):
        self.assertEqual(self.mode({(1, "commande"): self.saved}, columns=[("id", "integer")])[0], "full")

    def test_table_without_watermark_is_full(self):
        self.assertEqual(self.mode({}, cfg=pc.TABLE_REGISTRY["facture"])[0], "full")

    def test_force_full(self):
        self.assertEqual(self.mode({(1, "commande"): self.saved}, force=True)[0], "full")


class WarehouseDdl(unittest.TestCase):
    def test_ddl_has_pk_run_id(self):
        for name, spec in pc.GOLD_DATASETS.items():
            sql = ld.ddl(name, spec)
            self.assertIn(f"public.{name}", sql)
            self.assertIn("run_id TEXT NOT NULL", sql)
            self.assertIn("PRIMARY KEY (" + ", ".join(spec["pk"]) + ")", sql)


class GoldRegistry(unittest.TestCase):
    """Coherence du registre Gold (modele en etoile + KPI)."""

    def test_six_nouveaux_datasets_et_meta_pour_chacun(self):
        new = {"dim_temps", "kpi_synthese", "kpi_ventes_mensuel", "kpi_top_produits",
               "kpi_clients", "kpi_encaissements_mensuel"}
        self.assertTrue(new <= set(pc.GOLD_DATASETS))
        self.assertEqual(set(pc.GOLD_DATASETS), set(pc.GOLD_META))
        self.assertEqual(set(pc.datasets_of_job("build_kpis.py")), new)
        self.assertEqual(len(pc.datasets_of_job("build_gold.py")), 6)

    def test_cles_dans_les_colonnes_et_company_id(self):
        for name, spec in pc.GOLD_DATASETS.items():
            cols = [c for c, _ in spec["columns"]]
            self.assertEqual(len(cols), len(set(cols)), name)
            self.assertTrue(set(spec["pk"]) <= set(cols), name)
            if name in pc.GLOBAL_DATASETS:
                self.assertNotIn("company_id", cols)
            else:
                self.assertEqual(cols[0], "company_id", name)
                self.assertIn("company_id", spec["pk"], name)

    def test_sources_valides(self):
        for name, meta in pc.GOLD_META.items():
            self.assertTrue(meta["sources"], name)
            for src in meta["sources"]:
                layer, table = src.split(":")
                if layer == "silver":
                    self.assertIn(table, pc.TABLE_REGISTRY, (name, src))
                else:
                    self.assertEqual(layer, "gold")
                    self.assertIn(table, pc.GOLD_DATASETS, (name, src))
                    self.assertNotEqual(table, name)

    def test_faits_existants_non_modifies(self):
        cols = lambda d: [c for c, _ in pc.GOLD_DATASETS[d]["columns"]]  # noqa: E731
        self.assertEqual(cols("fact_factures"), ["company_id", "facture_id", "commande_id", "date_facture",
                                                 "statut", "montant_total", "montant_paye",
                                                 "reste_a_payer", "nb_paiements"])
        self.assertEqual(cols("fact_paiements"), ["company_id", "paiement_id", "facture_id",
                                                  "date_paiement", "montant", "methode"])

    def test_ddl_des_nouvelles_tables(self):
        for name in pc.datasets_of_job("build_kpis.py"):
            sql = ld.ddl(name, pc.GOLD_DATASETS[name])
            self.assertIn(f"public.{name}", sql)
            self.assertIn("run_id TEXT NOT NULL", sql)


class KpiDefinitions(unittest.TestCase):
    def test_defauts(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            for var in ("KPI_EXCLUDED_STATUTS", "KPI_EXCLUDED_FACTURE_STATUTS", "KPI_TOP_PRODUITS"):
                os.environ.pop(var, None)
            self.assertEqual(pc.excluded_statuts(), ["annulee", "devis"])
            self.assertEqual(pc.excluded_facture_statuts(), ["annulee"])
            self.assertEqual(pc.top_produits_limit(), 50)

    def test_parametrage_et_normalisation(self):
        with mock.patch.dict(os.environ, {"KPI_EXCLUDED_STATUTS": " Annulee , DEVIS,brouillon ,",
                                          "KPI_TOP_PRODUITS": "10"}):
            self.assertEqual(pc.excluded_statuts(), ["annulee", "devis", "brouillon"])
            self.assertEqual(pc.top_produits_limit(), 10)
        with mock.patch.dict(os.environ, {"KPI_EXCLUDED_STATUTS": ""}):
            self.assertEqual(pc.excluded_statuts(), [])      # vide = aucun statut exclu


class Lineage(unittest.TestCase):
    edges = lin.build_edges()

    def test_chaque_table_source_traverse_toutes_les_couches(self):
        pairs = {(e["source_node"], e["target_node"]) for e in self.edges}
        for t in pc.TABLE_REGISTRY:
            self.assertIn((f"postgres:{t}", f"bronze:{t}"), pairs)
            self.assertIn((f"bronze:{t}", f"silver:{t}"), pairs)

    def test_chaque_table_gold_arrive_dans_l_entrepot(self):
        pairs = {(e["source_node"], e["target_node"]) for e in self.edges}
        for d in pc.GOLD_DATASETS:
            self.assertIn((f"gold:{d}", f"warehouse:{d}"), pairs)

    def test_kpi_remonte_jusqu_a_postgres(self):
        for d in pc.datasets_of_job("build_kpis.py"):
            chain = lin.upstream(self.edges, f"warehouse:{d}")
            layers = {lin.layer_of(e["source_node"]) for e in chain}
            self.assertEqual(layers, {"gold", "silver", "bronze", "postgres"}, d)

    def test_aretes_uniques_et_jobs_renseignes(self):
        keys = [(e["source_node"], e["target_node"]) for e in self.edges]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertTrue(all(e["job"].endswith(".py") and e["transformation"] for e in self.edges))

    def test_lineage_colonne_reference_des_colonnes_existantes(self):
        rows = lin.build_column_lineage()
        self.assertGreaterEqual(len(rows), 15)
        keys = set()
        for r in rows:
            layer, dataset = r["target_node"].split(":")
            self.assertEqual(layer, "gold")
            self.assertIn(r["target_column"], [c for c, _ in pc.GOLD_DATASETS[dataset]["columns"]])
            keys.add((r["target_node"], r["target_column"]))
            self.assertTrue(r["formula"] and r["source_columns"])
        self.assertEqual(len(keys), len(rows))

    def test_formule_suit_la_configuration(self):
        with mock.patch.dict(os.environ, {"KPI_EXCLUDED_STATUTS": "annulee,brouillon"}):
            formula = next(r["formula"] for r in lin.build_column_lineage()
                           if r["target_node"] == "gold:kpi_synthese" and r["target_column"] == "ca_total")
        self.assertIn("brouillon", formula)


class RunLog(unittest.TestCase):
    T0 = datetime(2026, 11, 24, 2, 0, tzinfo=timezone.utc)

    def test_declencheur(self):
        self.assertEqual(rl.make_trigger("scheduled", {}), "planifie")
        self.assertEqual(rl.make_trigger("manual", {}), "manuel")
        self.assertEqual(rl.make_trigger("manual", {"force_full": True}), "manuel (snapshot complet)")

    def test_run_id_des_donnees(self):
        self.assertEqual(rl.pipeline_run_id("manual__x", {"pipeline_run_id": "abc12345"}, self.T0), "abc12345")
        self.assertEqual(rl.pipeline_run_id("scheduled__x", {}, self.T0), "20261124T020000")

    def test_premiere_tache_en_echec(self):
        t = [("a", "success", self.T0), ("c", "failed", self.T0 + timedelta(minutes=5)),
             ("b", "failed", self.T0 + timedelta(minutes=1)), ("d", "upstream_failed", None)]
        self.assertEqual(rl.first_failed_task(t), "b")
        self.assertIsNone(rl.first_failed_task([("a", "success", self.T0)]))

    def test_enregistrement_de_run(self):
        quality = {"checks": [{"name": "x", "passed": True, "detail": "ok"},
                              {"name": "y", "passed": False, "detail": {"n": 2}}]}
        build = {"datasets": {"fact_commandes": {"rows": 10, "rejected": 1},
                              "kpi_synthese": {"rows": 3, "rejected": 0}}}
        rec = rl.make_run_record("r1abcdef", "dag", "failed", "scheduled", {}, self.T0,
                                 self.T0 + timedelta(seconds=90.04), "quality_gate", quality, build)
        self.assertEqual(rec["duration_s"], 90.0)
        self.assertEqual((rec["checks_total"], rec["checks_failed"]), (2, 1))
        self.assertEqual((rec["gold_rows"], rec["rejected_rows"]), (13, 1))
        self.assertEqual(rec["trigger"], "planifie")
        # run interrompu avant le rapport qualite : pas de faux zero
        early = rl.make_run_record("r2abcdef", "dag", "failed", "manual", {}, self.T0, None,
                                   "extract_raw", None, None, now=self.T0 + timedelta(seconds=5))
        self.assertIsNone(early["checks_total"])
        self.assertEqual(early["duration_s"], 5.0)

    def test_lignes_de_detail(self):
        quality = {"checks": [{"name": "y", "passed": False, "detail": {"n": 2}}]}
        q = rl.make_quality_rows("r1abcdef", quality)
        self.assertEqual(q[0]["detail"], '{"n": 2}')
        silver = {"tables": {"client": {"source_rows": 5, "rejected": 0, "inserted": 5,
                                        "updated": 0, "deleted": 0, "delta_version": 3}}}
        build = {"datasets": {"dim_client": {"source_rows": 5, "rows": 5, "rejected": 0, "delta_version": 1}}}
        rows = rl.make_dataset_rows("r1abcdef", build, silver)
        self.assertEqual({(r["layer"], r["dataset"]) for r in rows}, {("silver", "client"), ("gold", "dim_client")})

    def test_ddl_journal_et_lineage(self):
        ddl = " ".join(rl.DDL)
        for t in ("etl_run_log", "etl_dataset_run", "etl_quality_check", "etl_lineage", "etl_lineage_colonne"):
            self.assertIn(f"public.{t} ", ddl)
        edges, cols = rl.make_lineage_rows()
        self.assertTrue(all(e["source_layer"] and e["target_layer"] for e in edges))
        self.assertTrue(cols)


class StarViewsEtDag(unittest.TestCase):
    def test_vues_en_etoile_utilisent_des_tables_gold(self):
        import re
        for view, query in ld.STAR_VIEWS.items():
            for table in re.findall(r"public\.(\w+)", query):
                self.assertIn(table, pc.GOLD_DATASETS, (view, table))
            self.assertIn("dim_temps", query)

    def test_dag_contient_build_kpis_et_callbacks(self):
        with open(os.path.join(REPO, "airflow", "dags", "erp_data_engineering_pipeline.py"),
                  encoding="utf8") as fh:
            src = fh.read()
        self.assertIn("build_curated >> build_kpis >> quality_gate", src)
        self.assertIn("on_success_callback=log_run", src)
        self.assertIn("on_failure_callback=log_run", src)
        self.assertIn('schedule="0 2 * * *"', src)
        self.assertIn("max_active_runs=1", src)
        with open(os.path.join(REPO, "airflow", "dags", "erp_delta_maintenance.py"),
                  encoding="utf8") as fh:
            maint = fh.read()
        self.assertIn('schedule="0 3 * * 0"', maint)


if __name__ == "__main__":
    unittest.main()
