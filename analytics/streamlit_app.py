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
