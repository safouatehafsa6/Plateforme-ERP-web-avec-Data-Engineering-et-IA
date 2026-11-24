"""Dashboard analytique : lecture de PostgreSQL erp_analytics."""
import os

import jwt
import pandas as pd
import plotly.express as px
import psycopg2
import streamlit as st
from streamlit_autorefresh import st_autorefresh

st.set_page_config(page_title="ERP | Data Analytics", page_icon="📊", layout="wide")
TOKEN_SECRET = os.environ.get("DASHBOARD_TOKEN_SECRET", "")


def refuse(message):
    st.error(message)
    st.stop()


def company_from_token():
    """L'entreprise autorisee provient exclusivement du jeton signe par le backend."""
    if "company_id" in st.session_state:
        return st.session_state["company_id"]
    token = st.query_params.get("t")
    if not token or not TOKEN_SECRET:
        refuse("Accès refusé. Ouvrez le Dashboard depuis la plateforme ERP.")
    try:
        claims = jwt.decode(token, TOKEN_SECRET, algorithms=["HS256"])
        company_id = int(claims.get("entrepriseId"))
        if claims.get("purpose") != "dashboard" or company_id <= 0:
            raise jwt.InvalidTokenError
    except jwt.ExpiredSignatureError:
        refuse("Lien expiré. Retournez dans l'ERP et cliquez à nouveau sur Dashboard.")
    except Exception:
        refuse("Accès refusé. Ouvrez le Dashboard depuis la plateforme ERP.")
    st.session_state["company_id"] = company_id
    st.query_params.clear()
    return company_id


def analytics_connection():
    required = ["ERP_DB_USER", "ERP_DB_PASSWORD"]
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise RuntimeError("Configuration PostgreSQL manquante : " + ", ".join(missing))
    return psycopg2.connect(
        host=os.getenv("ERP_DB_HOST", "postgres-erp"),
        port=int(os.getenv("ERP_DB_PORT", "5432")),
        dbname=os.getenv("WAREHOUSE_DB_NAME", "erp_analytics"),
        user=os.environ["ERP_DB_USER"],
        password=os.environ["ERP_DB_PASSWORD"],
        connect_timeout=10,
        application_name="erp-streamlit-analytics",
    )


@st.cache_data(ttl=20, show_spinner="Chargement des données depuis PostgreSQL…")
def load_company_orders(company_id):
    conn = analytics_connection()
    try:
        return pd.read_sql_query(
            """
            SELECT
                commande_id AS id,
                company_id AS _company_id,
                client_id,
                date_commande,
                COALESCE(NULLIF(BTRIM(statut), ''), 'Non renseigné') AS statut,
                montant_total,
                run_id,
                loaded_at
            FROM public.fact_commandes
            WHERE company_id = %s
            ORDER BY date_commande DESC NULLS LAST, commande_id DESC
            """,
            conn,
            params=(int(company_id),),
        )
    finally:
        conn.close()


def format_mad(value):
    return f"{value:,.2f} MAD".replace(",", " ")


# --------------------------------------------------------------------------
# Indicateurs decisionnels (tables KPI Gold) et tracabilite
# --------------------------------------------------------------------------
def query_df(sql, params=()):
    conn = analytics_connection()
    try:
        return pd.read_sql_query(sql, conn, params=params)
    finally:
        conn.close()


@st.cache_data(ttl=20, show_spinner=False)
def load_kpi(table, company_id):
    """Tables KPI : nom en liste blanche, filtre entreprise toujours applique."""
    allowed = {
        "kpi_synthese": "SELECT * FROM public.kpi_synthese WHERE company_id = %s",
        "kpi_ventes_mensuel": "SELECT * FROM public.kpi_ventes_mensuel WHERE company_id = %s ORDER BY mois",
        "kpi_encaissements_mensuel":
            "SELECT * FROM public.kpi_encaissements_mensuel WHERE company_id = %s ORDER BY mois",
        "kpi_top_produits": "SELECT * FROM public.kpi_top_produits WHERE company_id = %s ORDER BY rang",
        "kpi_clients": "SELECT * FROM public.kpi_clients WHERE company_id = %s ORDER BY ca DESC",
    }
    return query_df(allowed[table], (int(company_id),))


@st.cache_data(ttl=20, show_spinner=False)
def load_run_history():
    return query_df(
        "SELECT run_id, state, trigger, started_at, duration_s, failed_task, "
        "checks_total, checks_failed FROM public.etl_run_log ORDER BY started_at DESC NULLS LAST LIMIT 50")


@st.cache_data(ttl=20, show_spinner=False)
def load_last_valid_checks():
    return query_df(
        "SELECT r.run_id, r.started_at, q.check_name, q.passed, q.detail "
        "FROM public.etl_run_log r JOIN public.etl_quality_check q USING (run_id) "
        "WHERE r.run_id = (SELECT run_id FROM public.etl_run_log WHERE state = 'success' "
        "                  ORDER BY started_at DESC NULLS LAST LIMIT 1) "
        "ORDER BY q.passed, q.check_name")


@st.cache_data(ttl=60, show_spinner=False)
def load_lineage():
    edges = query_df("SELECT source_node, target_node, transformation, job FROM public.etl_lineage "
                     "ORDER BY target_node, source_node")
    columns = query_df("SELECT target_node, target_column, formula, source_columns, job "
                       "FROM public.etl_lineage_colonne ORDER BY target_node, target_column")
    return edges, columns


def numeric(df, columns):
    for col in columns:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def render_decision_kpis():
    st.header("🎯 Indicateurs décisionnels")
    st.caption("Tables KPI Gold (Delta Lake → PostgreSQL), limitées à votre entreprise. "
               "Chiffre d'affaires : commandes datées hors statuts annulés / devis ; factures annulées exclues.")
    try:
        synth = numeric(load_kpi("kpi_synthese", COMPANY_ID),
                        ["ca_total", "nb_commandes", "panier_moyen", "nb_clients_actifs",
                         "total_facture", "total_encaisse", "reste_a_encaisser", "taux_recouvrement"])
        ventes = numeric(load_kpi("kpi_ventes_mensuel", COMPANY_ID),
                         ["nb_commandes", "ca", "panier_moyen", "nb_clients", "croissance_ca_pct"])
        encaiss = numeric(load_kpi("kpi_encaissements_mensuel", COMPANY_ID),
                          ["total_facture", "total_encaisse", "nb_factures_impayees"])
        produits = numeric(load_kpi("kpi_top_produits", COMPANY_ID), ["quantite_vendue", "ca", "rang"])
        clients = numeric(load_kpi("kpi_clients", COMPANY_ID),
                          ["nb_commandes", "ca", "jours_inactivite", "quintile_ca"])
    except Exception as exc:
        st.info("Les indicateurs seront disponibles après la prochaine exécution du pipeline "
                "(tâche build_kpis).")
        with st.expander("Détail technique"):
            st.code(str(exc))
        return
    if synth.empty:
        st.info("Aucun indicateur calculé pour votre entreprise.")
        return

    row = synth.iloc[0]
    cols = st.columns(4)
    cols[0].metric("Chiffre d'affaires", format_mad(float(row["ca_total"])))
    cols[1].metric("Commandes", f"{int(row['nb_commandes']):,}".replace(",", " "))
    cols[2].metric("Panier moyen", format_mad(float(row["panier_moyen"])))
    cols[3].metric("Clients actifs", f"{int(row['nb_clients_actifs']):,}".replace(",", " "))
    cols = st.columns(4)
    cols[0].metric("Facturé", format_mad(float(row["total_facture"])))
    cols[1].metric("Encaissé", format_mad(float(row["total_encaisse"])))
    cols[2].metric("Reste à encaisser", format_mad(float(row["reste_a_encaisser"])))
    taux = row["taux_recouvrement"]
    cols[3].metric("Taux de recouvrement", "—" if pd.isna(taux) else f"{float(taux):.1f} %")

    left, right = st.columns(2)
    with left:
        st.subheader("Chiffre d'affaires mensuel")
        if ventes.empty:
            st.info("Aucune vente mensuelle.")
        else:
            fig = px.bar(ventes, x="mois", y="ca", hover_data=["nb_commandes", "croissance_ca_pct"],
                         title="CA par mois (MAD)")
            fig.update_layout(xaxis_title="Mois", yaxis_title="CA (MAD)")
            st.plotly_chart(fig, use_container_width=True)
    with right:
        st.subheader("Facturé et encaissé")
        if encaiss.empty:
            st.info("Aucune facture.")
        else:
            long = encaiss.melt(id_vars="mois", value_vars=["total_facture", "total_encaisse"],
                                var_name="mesure", value_name="montant")
            long["mesure"] = long["mesure"].map({"total_facture": "Facturé", "total_encaisse": "Encaissé"})
            fig = px.bar(long, x="mois", y="montant", color="mesure", barmode="group",
                         title="Facturé vs encaissé par mois (MAD)")
            fig.update_layout(xaxis_title="Mois", yaxis_title="Montant (MAD)")
            st.plotly_chart(fig, use_container_width=True)

    left, right = st.columns(2)
    with left:
        st.subheader("Top produits")
        if produits.empty:
            st.info("Aucun produit vendu.")
        else:
            top = produits.head(10).sort_values("ca")
            fig = px.bar(top, x="ca", y="nom", orientation="h", title="10 premiers produits par CA")
            fig.update_layout(xaxis_title="CA (MAD)", yaxis_title="")
            st.plotly_chart(fig, use_container_width=True)
    with right:
        st.subheader("Meilleurs clients")
        if clients.empty:
            st.info("Aucun client actif.")
        else:
            shown = clients.head(10)[["nom", "nb_commandes", "ca", "derniere_commande",
                                      "jours_inactivite", "quintile_ca"]]
            st.dataframe(shown, use_container_width=True, hide_index=True)

    with st.expander("Détail des tables KPI"):
        st.dataframe(ventes, use_container_width=True, hide_index=True)


def lineage_dot(edges):
    """Graphe Graphviz (DOT) des aretes donnees."""
    colors = {"postgres": "#E8F0FE", "bronze": "#FCE8D5", "silver": "#E6E6E6",
              "gold": "#FFF4C2", "warehouse": "#D8F3DC"}
    nodes = sorted(set(edges["source_node"]) | set(edges["target_node"]))
    lines = ["digraph G { rankdir=LR; node [shape=box, style=filled, fontname=Helvetica];"]
    for n in nodes:
        lines.append(f'"{n}" [fillcolor="{colors.get(n.split(":")[0], "#FFFFFF")}"];')
    for _, e in edges.iterrows():
        lines.append(f'"{e["source_node"]}" -> "{e["target_node"]}";')
    lines.append("}")
    return "\n".join(lines)


def upstream_edges(edges, target):
    rows, frontier, seen = [], [target], set()
    while frontier:
        node = frontier.pop()
        if node in seen:
            continue
        seen.add(node)
        part = edges[edges["target_node"] == node]
        rows.append(part)
        frontier.extend(part["source_node"].tolist())
    return pd.concat(rows) if rows else edges.iloc[0:0]


def render_traceability():
    st.header("🔎 Traçabilité et qualité des données")
    tab_runs, tab_quality, tab_lineage = st.tabs(
        ["Historique des exécutions", "Contrôles qualité", "Origine des données"])

    with tab_runs:
        try:
            runs = load_run_history()
        except Exception:
            runs = None
        if runs is None or runs.empty:
            st.info("Aucune exécution journalisée pour le moment.")
        else:
            runs["started_at"] = pd.to_datetime(runs["started_at"], errors="coerce")
            ok = int((runs["state"] == "success").sum())
            c = st.columns(3)
            c[0].metric("Exécutions journalisées", len(runs))
            c[1].metric("Réussies", ok)
            c[2].metric("En échec", int((runs["state"] == "failed").sum()))
            st.dataframe(runs, use_container_width=True, hide_index=True)

    with tab_quality:
        try:
            checks = load_last_valid_checks()
        except Exception:
            checks = None
        if checks is None or checks.empty:
            st.info("Aucun contrôle qualité enregistré pour un run valide.")
        else:
            st.caption(f"Dernier run valide : {checks.iloc[0]['run_id']}")
            failed = int((~checks["passed"]).sum())
            st.metric("Contrôles réussis", f"{len(checks) - failed} / {len(checks)}")
            checks = checks.assign(resultat=checks["passed"].map({True: "✅ OK", False: "❌ KO"}))
            st.dataframe(checks[["resultat", "check_name", "detail"]],
                         use_container_width=True, hide_index=True)

    with tab_lineage:
        try:
            edges, columns = load_lineage()
        except Exception:
            edges, columns = None, None
        if edges is None or edges.empty:
            st.info("Le catalogue de lineage sera généré à la fin de la prochaine exécution.")
        else:
            targets = sorted(n for n in edges["target_node"].unique() if n.startswith("warehouse:"))
            choice = st.selectbox("Table de l'entrepôt", targets,
                                  index=targets.index("warehouse:kpi_synthese")
                                  if "warehouse:kpi_synthese" in targets else 0)
            chain = upstream_edges(edges, choice)
            st.graphviz_chart(lineage_dot(chain), use_container_width=True)
            st.dataframe(chain, use_container_width=True, hide_index=True)
            gold_node = choice.replace("warehouse:", "gold:")
            cols = columns[columns["target_node"] == gold_node]
            if not cols.empty:
                st.subheader("Lineage par colonne (mesures clés)")
                st.dataframe(cols, use_container_width=True, hide_index=True)


COMPANY_ID = company_from_token()

st.title("📊 Dashboard des commandes")
st.caption(
    "Source : PostgreSQL 16 / erp_analytics — données chargées après validation qualité. "
    "Actualisation automatique toutes les 30 secondes."
)
st_autorefresh(interval=30_000, key="dashboard_refresh")

try:
    df = load_company_orders(COMPANY_ID)
except Exception as exc:
    st.error("Impossible de charger les données depuis PostgreSQL erp_analytics.")
    st.info("Vérifiez la disponibilité de PostgreSQL et la configuration de connexion du Dashboard.")
    with st.expander("Détail technique"):
        st.code(str(exc))
    st.stop()

if not df.empty:
    df["date_commande"] = pd.to_datetime(df["date_commande"], errors="coerce")
    df["montant_total"] = pd.to_numeric(df["montant_total"], errors="coerce")
    df["_company_id"] = pd.to_numeric(df["_company_id"], errors="coerce").astype("Int64")
    df["statut"] = df["statut"].fillna("Non renseigné").astype(str)

st.success(f"{len(df):,} commande(s) chargée(s) pour votre entreprise.".replace(",", " "))
if df.empty:
    st.warning("Aucune commande analytique n'est disponible pour votre entreprise.")
    render_decision_kpis()
    render_traceability()
    st.stop()

st.sidebar.header("Filtres")
valid_dates = df["date_commande"].dropna()
if not valid_dates.empty:
    min_date, max_date = valid_dates.min().date(), valid_dates.max().date()
    date_range = st.sidebar.date_input(
        "Période des commandes",
        value=(min_date, max_date),
        min_value=min_date,
        max_value=max_date,
    )
else:
    date_range = ()

status_options = sorted(df["statut"].unique().tolist())
selected_statuses = st.sidebar.multiselect("Statut", status_options, default=status_options)

filtered = df[df["statut"].isin(selected_statuses)].copy()
if isinstance(date_range, (tuple, list)) and len(date_range) == 2:
    start_date, end_date = date_range
    filtered = filtered[
        filtered["date_commande"].notna()
        & (filtered["date_commande"].dt.date >= start_date)
        & (filtered["date_commande"].dt.date <= end_date)
    ]

clients_count = filtered[["_company_id", "client_id"]].dropna().drop_duplicates().shape[0]
orders_count = filtered[["_company_id", "id"]].dropna().drop_duplicates().shape[0]
revenue = float(filtered["montant_total"].fillna(0).sum())
average_order = revenue / orders_count if orders_count else 0.0

st.subheader("Vue générale des commandes")
kpis = st.columns(4)
kpis[0].metric("Nombre de commandes", f"{orders_count:,}".replace(",", " "))
kpis[1].metric("Chiffre d'affaires", format_mad(revenue))
kpis[2].metric("Clients ayant commandé", f"{clients_count:,}".replace(",", " "))
kpis[3].metric("Valeur moyenne d'une commande", format_mad(average_order))

left, right = st.columns(2)
with left:
    st.subheader("Évolution des commandes")
    dated = filtered.dropna(subset=["date_commande"]).copy()
    if dated.empty:
        st.info("Aucune date exploitable pour les filtres choisis.")
    else:
        dated["jour"] = dated["date_commande"].dt.date
        trend = dated.groupby("jour", as_index=False).size().rename(columns={"size": "commandes"})
        fig = px.line(trend, x="jour", y="commandes", markers=True, title="Nombre de commandes par jour")
        fig.update_layout(xaxis_title="Date", yaxis_title="Commandes")
        st.plotly_chart(fig, use_container_width=True)

with right:
    st.subheader("Répartition par statut")
    status_counts = filtered.groupby("statut", as_index=False).size().rename(columns={"size": "commandes"})
    if status_counts.empty:
        st.info("Aucune commande pour ces filtres.")
    else:
        fig = px.pie(status_counts, names="statut", values="commandes", hole=0.45, title="Commandes par statut")
        st.plotly_chart(fig, use_container_width=True)

with st.expander("Consulter les données analytiques PostgreSQL"):
    st.dataframe(
        filtered.sort_values("date_commande", ascending=False),
        use_container_width=True,
        hide_index=True,
    )

st.caption("Source : public.fact_commandes dans erp_analytics, filtrée par entreprise autorisée.")

st.divider()
render_decision_kpis()
st.divider()
render_traceability()
