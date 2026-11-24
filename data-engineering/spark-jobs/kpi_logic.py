"""Definitions UNIQUES des perimetres KPI (partagees par build_kpis.py et les controles qualite).

Un seul endroit definit ce qu'est une commande ou une facture "valide" : le calcul des KPI et
le controle de coherence croisee utilisent donc exactement la meme regle.

  - commande valide : datee, et statut (trim, minuscules) absent de KPI_EXCLUDED_STATUTS ;
  - facture valide  : datee, et statut absent de KPI_EXCLUDED_FACTURE_STATUTS ;
  - paiement valide : date, et rattache a une facture valide.
"""
from pyspark.sql import functions as F

from pipeline_common import excluded_facture_statuts, excluded_statuts


def _status_ok(df, excluded):
    statut = F.lower(F.trim(F.coalesce(F.col("statut"), F.lit(""))))
    return df if not excluded else df.filter(~statut.isin(*excluded))


def valid_commandes(fact_commandes, excluded=None):
    excluded = excluded_statuts() if excluded is None else excluded
    return _status_ok(fact_commandes.filter(F.col("date_commande").isNotNull()), excluded)


def valid_factures(fact_factures, excluded=None):
    excluded = excluded_facture_statuts() if excluded is None else excluded
    return _status_ok(fact_factures.filter(F.col("date_facture").isNotNull()), excluded)


def valid_paiements(fact_paiements, factures_valides):
    keys = factures_valides.select("company_id", "facture_id")
    return (fact_paiements.filter(F.col("date_paiement").isNotNull())
            .join(keys, ["company_id", "facture_id"], "inner"))


def month_start(col):
    """Premier jour du mois (type date) d'une colonne date/timestamp."""
    return F.to_date(F.date_trunc("month", F.col(col)))
