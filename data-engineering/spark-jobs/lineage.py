"""Catalogue de lineage GENERE DEPUIS LE CODE (aucune saisie manuelle).

Source de verite : TABLE_REGISTRY (extraction, Bronze, Silver), GOLD_META (provenance des tables
Gold et de leur job) et GOLD_DATASETS (tables chargees dans l'entrepot). Tout changement du
registre se retrouve donc automatiquement dans etl_lineage / etl_lineage_colonne.

Noeuds : "<couche>:<nom>" avec couche = postgres | bronze | silver | gold | warehouse.
"""
from pipeline_common import (
    GOLD_DATASETS, GOLD_META, TABLE_REGISTRY, excluded_facture_statuts, excluded_statuts,
    top_produits_limit,
)

LAYERS = ("postgres", "bronze", "silver", "gold", "warehouse")
JOB_EXTRACT = "extract_tables_to_minio.py"
JOB_SILVER = "transform_to_silver.py"
JOB_LOAD = "load_curated_to_warehouse.py"


def node(layer, name):
    return f"{layer}:{name}"


def layer_of(node_id):
    return node_id.split(":", 1)[0]


def build_edges():
    """Aretes du graphe : liste de dicts source_node, target_node, transformation, job."""
    edges = []
    for table, cfg in TABLE_REGISTRY.items():
        wm = cfg["watermark"]
        mode = (f"incrementale sur {wm} (snapshot complet periodique)" if wm
                else "snapshot complet")
        edges.append({
            "source_node": node("postgres", table), "target_node": node("bronze", table),
            "transformation": f"Extraction {mode} ; colonnes sensibles exclues ; JSONL immuable par run",
            "job": JOB_EXTRACT})
        edges.append({
            "source_node": node("bronze", table), "target_node": node("silver", table),
            "transformation": "Typage, nettoyage, dedoublonnage, MERGE Delta (UPDATE si empreinte "
                              "differente, INSERT, DELETE en snapshot)",
            "job": JOB_SILVER})
    for dataset, meta in GOLD_META.items():
        for source in meta["sources"]:
            edges.append({
                "source_node": source, "target_node": node("gold", dataset),
                "transformation": meta["transformation"], "job": meta["job"]})
    for dataset in GOLD_DATASETS:
        edges.append({
            "source_node": node("gold", dataset), "target_node": node("warehouse", dataset),
            "transformation": "Chargement transactionnel PostgreSQL (DELETE + INSERT)",
            "job": JOB_LOAD})
    return edges


def build_column_lineage():
    """Formule des mesures cles ; les perimetres (statuts exclus) suivent la configuration."""
    cmd_scope = ("commandes datees, statut hors {" + ", ".join(excluded_statuts()) + "}")
    fac_scope = ("factures datees, statut hors {" + ", ".join(excluded_facture_statuts()) + "}")
    fc, ff, fp = "gold:fact_commandes", "gold:fact_factures", "gold:fact_paiements"
    kpi = "build_kpis.py"
    rows = [
        # --- Gold de base
        ("gold:fact_lignes_commande", "montant_ligne",
         "quantite x prix_unitaire x (1 - remise_pct / 100)",
         ["silver:ligne_commande.quantite", "silver:ligne_commande.prix_unitaire",
          "silver:ligne_commande.remise_pct"], "build_gold.py"),
        (ff, "montant_paye", "SUM(paiement.montant) par facture",
         ["silver:paiement.montant"], "build_gold.py"),
        (ff, "reste_a_payer", "montant_total - montant_paye",
         ["silver:facture.montant_total", "silver:paiement.montant"], "build_gold.py"),
        # --- KPI de synthese
        ("gold:kpi_synthese", "ca_total", f"SUM(montant_total) sur {cmd_scope}",
         [f"{fc}.montant_total", f"{fc}.statut", f"{fc}.date_commande"], kpi),
        ("gold:kpi_synthese", "nb_commandes", f"COUNT(commandes) sur {cmd_scope}",
         [f"{fc}.commande_id", f"{fc}.statut"], kpi),
        ("gold:kpi_synthese", "panier_moyen", "ca_total / nb_commandes",
         [f"{fc}.montant_total"], kpi),
        ("gold:kpi_synthese", "nb_clients_actifs", f"COUNT(DISTINCT client_id) sur {cmd_scope}",
         [f"{fc}.client_id"], kpi),
        ("gold:kpi_synthese", "total_facture", f"SUM(montant_total) sur {fac_scope}",
         [f"{ff}.montant_total", f"{ff}.statut"], kpi),
        ("gold:kpi_synthese", "total_encaisse", f"SUM(paiement.montant) des paiements dates, sur {fac_scope}",
         [f"{fp}.montant", f"{fp}.facture_id", f"{ff}.statut"], kpi),
        ("gold:kpi_synthese", "reste_a_encaisser", f"SUM(MAX(reste_a_payer, 0)) sur {fac_scope}",
         [f"{ff}.reste_a_payer"], kpi),
        ("gold:kpi_synthese", "taux_recouvrement", "total_encaisse / total_facture x 100 (NULL si facture = 0)",
         [f"{ff}.montant_total", f"{fp}.montant"], kpi),
        # --- Mensuels
        ("gold:kpi_ventes_mensuel", "ca", f"SUM(montant_total) par mois de date_commande, {cmd_scope}",
         [f"{fc}.montant_total", f"{fc}.date_commande"], kpi),
        ("gold:kpi_ventes_mensuel", "croissance_ca_pct",
         "(ca du mois - ca du mois calendaire precedent) / ca precedent x 100",
         [f"{fc}.montant_total"], kpi),
        ("gold:kpi_encaissements_mensuel", "total_facture",
         f"SUM(montant_total) par mois de date_facture, {fac_scope}",
         [f"{ff}.montant_total", f"{ff}.date_facture"], kpi),
        ("gold:kpi_encaissements_mensuel", "total_encaisse",
         "SUM(montant) par mois de date_paiement (factures valides)",
         [f"{fp}.montant", f"{fp}.date_paiement"], kpi),
        ("gold:kpi_encaissements_mensuel", "nb_factures_impayees",
         "COUNT(factures valides avec reste_a_payer > 0) par mois de date_facture",
         [f"{ff}.reste_a_payer"], kpi),
        # --- Produits / clients / temps
        ("gold:kpi_top_produits", "ca", f"SUM(montant_ligne) des lignes de {cmd_scope}",
         ["gold:fact_lignes_commande.montant_ligne"], kpi),
        ("gold:kpi_top_produits", "rang", f"ROW_NUMBER par entreprise ordonne par ca decroissant (top {top_produits_limit()})",
         ["gold:fact_lignes_commande.montant_ligne"], kpi),
        ("gold:kpi_clients", "jours_inactivite", "DATEDIFF(date du run, derniere_commande)",
         [f"{fc}.date_commande"], kpi),
        ("gold:kpi_clients", "quintile_ca", "NTILE(5) par entreprise ordonne par ca decroissant (1 = meilleurs 20 %)",
         [f"{fc}.montant_total"], kpi),
        ("gold:dim_temps", "date_key", "annee x 10000 + mois x 100 + jour (cle AAAAMMJJ)",
         [f"{fc}.date_commande", f"{ff}.date_facture", f"{fp}.date_paiement"], kpi),
    ]
    return [{"target_node": t, "target_column": c, "formula": f,
             "source_columns": ", ".join(src), "job": job} for t, c, f, src, job in rows]


def upstream(edges, target, _seen=None):
    """Toutes les aretes amont d'un noeud (parcours recursif)."""
    seen = set() if _seen is None else _seen
    found = []
    for e in edges:
        if e["target_node"] == target and (e["source_node"], target) not in seen:
            seen.add((e["source_node"], target))
            found.append(e)
            found.extend(upstream(edges, e["source_node"], seen))
    return found
