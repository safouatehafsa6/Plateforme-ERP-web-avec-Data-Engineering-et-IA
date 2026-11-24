"""Journal des executions du pipeline, dans PostgreSQL erp_analytics.

Tables :
  etl_run_log          1 ligne par run : etat, declencheur, duree, tache en echec, volumes, controles
  etl_dataset_run      volumes, rejets et version Delta par table (Silver et Gold) et par run
  etl_quality_check    resultat de chaque controle qualite du run
  etl_lineage          graphe de provenance (genere par lineage.py)
  etl_lineage_colonne  formule des mesures cles (genere par lineage.py)

Alimente par les callbacks de succes / echec du DAG (log_dag_run). Un echec de journalisation
n'interrompt JAMAIS le pipeline : l'erreur est seulement affichee.
Les fonctions make_* sont pures (testables sans base ni MinIO).
"""
import json
from datetime import datetime, timezone

import psycopg2

import lineage
from pipeline_common import RUN_ID_PATTERN, db_settings, read_json

DDL = [
    """CREATE TABLE IF NOT EXISTS public.etl_run_log (
        run_id          TEXT PRIMARY KEY,
        dag_id          TEXT NOT NULL,
        state           TEXT NOT NULL,
        trigger         TEXT,
        force_full      BOOLEAN NOT NULL DEFAULT FALSE,
        started_at      TIMESTAMPTZ,
        ended_at        TIMESTAMPTZ,
        duration_s      NUMERIC(12,1),
        failed_task     TEXT,
        gold_rows       BIGINT,
        rejected_rows   BIGINT,
        checks_total    INTEGER,
        checks_failed   INTEGER,
        recorded_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS public.etl_dataset_run (
        run_id        TEXT NOT NULL,
        layer         TEXT NOT NULL,
        dataset       TEXT NOT NULL,
        source_rows   BIGINT,
        rows_out      BIGINT,
        rejected      BIGINT,
        inserted      BIGINT,
        updated       BIGINT,
        deleted       BIGINT,
        delta_version BIGINT,
        PRIMARY KEY (run_id, layer, dataset)
    )""",
    """CREATE TABLE IF NOT EXISTS public.etl_quality_check (
        run_id     TEXT NOT NULL,
        check_name TEXT NOT NULL,
        passed     BOOLEAN NOT NULL,
        detail     TEXT,
        PRIMARY KEY (run_id, check_name)
    )""",
    """CREATE TABLE IF NOT EXISTS public.etl_lineage (
        source_node    TEXT NOT NULL,
        target_node    TEXT NOT NULL,
        source_layer   TEXT NOT NULL,
        target_layer   TEXT NOT NULL,
        transformation TEXT,
        job            TEXT,
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (source_node, target_node)
    )""",
    """CREATE TABLE IF NOT EXISTS public.etl_lineage_colonne (
        target_node    TEXT NOT NULL,
        target_column  TEXT NOT NULL,
        formula        TEXT,
        source_columns TEXT,
        job            TEXT,
        updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (target_node, target_column)
    )""",
    "CREATE INDEX IF NOT EXISTS etl_run_log_started_idx ON public.etl_run_log (started_at DESC)",
]


# ------------------------------------------------------------------ fonctions pures
def pipeline_run_id(run_id, conf, logical_date):
    """run_id des donnees : conf.pipeline_run_id, sinon ts_nodash de la date logique (comme le DAG)."""
    candidate = (conf or {}).get("pipeline_run_id")
    if candidate:
        return str(candidate)
    if logical_date is not None:
        return logical_date.strftime("%Y%m%dT%H%M%S")
    return str(run_id)


def make_trigger(run_type, conf):
    """Declencheur lisible : planifie | manuel (dashboard) | manuel (snapshot complet) | autre."""
    if run_type == "scheduled":
        return "planifie"
    if run_type == "manual":
        return "manuel (snapshot complet)" if (conf or {}).get("force_full") else "manuel"
    return str(run_type or "inconnu")


def first_failed_task(task_states):
    """task_states : liste de (task_id, state, start_date). Premiere tache reellement en echec."""
    failed = [t for t in task_states if t[1] == "failed"]
    failed.sort(key=lambda t: (t[2] is None, t[2]))
    return failed[0][0] if failed else None


def make_run_record(run_id, dag_id, state, run_type, conf, started_at, ended_at,
                    failed_task, quality, build, now=None):
    now = now or datetime.now(timezone.utc)
    ended = ended_at or now
    duration = round((ended - started_at).total_seconds(), 1) if started_at else None
    checks = (quality or {}).get("checks", [])
    datasets = (build or {}).get("datasets", {})
    return {
        "run_id": run_id, "dag_id": dag_id, "state": state,
        "trigger": make_trigger(run_type, conf),
        "force_full": bool((conf or {}).get("force_full")),
        "started_at": started_at, "ended_at": ended, "duration_s": duration,
        "failed_task": failed_task,
        "gold_rows": sum(int(d.get("rows", 0)) for d in datasets.values()) if datasets else None,
        "rejected_rows": sum(int(d.get("rejected", 0)) for d in datasets.values()) if datasets else None,
        "checks_total": len(checks) if quality else None,
        "checks_failed": sum(1 for c in checks if not c.get("passed")) if quality else None,
    }


def make_dataset_rows(run_id, build, silver):
    rows = []
    for table, st in ((silver or {}).get("tables") or {}).items():
        rows.append({
            "run_id": run_id, "layer": "silver", "dataset": table,
            "source_rows": st.get("source_rows"), "rows_out": None,
            "rejected": st.get("rejected"), "inserted": st.get("inserted"),
            "updated": st.get("updated"), "deleted": st.get("deleted"),
            "delta_version": st.get("delta_version")})
    for dataset, st in ((build or {}).get("datasets") or {}).items():
        rows.append({
            "run_id": run_id, "layer": "gold", "dataset": dataset,
            "source_rows": st.get("source_rows"), "rows_out": st.get("rows"),
            "rejected": st.get("rejected"), "inserted": None, "updated": None, "deleted": None,
            "delta_version": st.get("delta_version")})
    return rows


def make_quality_rows(run_id, quality):
    return [{"run_id": run_id, "check_name": c["name"], "passed": bool(c["passed"]),
             "detail": c["detail"] if isinstance(c.get("detail"), str)
             else json.dumps(c.get("detail"), ensure_ascii=False, default=str)}
            for c in (quality or {}).get("checks", [])]


def make_lineage_rows():
    edges = [dict(e, source_layer=lineage.layer_of(e["source_node"]),
                  target_layer=lineage.layer_of(e["target_node"])) for e in lineage.build_edges()]
    return edges, lineage.build_column_lineage()


# --------------------------------------------------------------------------- base
def connect():
    cfg = db_settings()
    return psycopg2.connect(host=cfg["host"], port=cfg["port"], dbname=cfg["warehouse_db"],
                            user=cfg["user"], password=cfg["password"], connect_timeout=10,
                            application_name="erp-run-log")


def ensure_tables(cur):
    for statement in DDL:
        cur.execute(statement)


def _try_read(bucket, key):
    try:
        return read_json(bucket, key)
    except Exception:
        return None            # rapport absent (run interrompu avant cette etape)


def save_run(conn, record, dataset_rows, quality_rows):
    with conn.cursor() as cur:
        ensure_tables(cur)
        cols = list(record)
        cur.execute(
            f"INSERT INTO public.etl_run_log ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) "
            "ON CONFLICT (run_id) DO UPDATE SET " +
            ", ".join(f"{c} = EXCLUDED.{c}" for c in cols if c != "run_id") + ", recorded_at = NOW()",
            [record[c] for c in cols])
        cur.execute("DELETE FROM public.etl_dataset_run WHERE run_id = %s", (record["run_id"],))
        for r in dataset_rows:
            cur.execute(
                "INSERT INTO public.etl_dataset_run (run_id, layer, dataset, source_rows, rows_out, "
                "rejected, inserted, updated, deleted, delta_version) VALUES "
                "(%(run_id)s, %(layer)s, %(dataset)s, %(source_rows)s, %(rows_out)s, %(rejected)s, "
                "%(inserted)s, %(updated)s, %(deleted)s, %(delta_version)s)", r)
        cur.execute("DELETE FROM public.etl_quality_check WHERE run_id = %s", (record["run_id"],))
        for q in quality_rows:
            cur.execute(
                "INSERT INTO public.etl_quality_check (run_id, check_name, passed, detail) "
                "VALUES (%(run_id)s, %(check_name)s, %(passed)s, %(detail)s)", q)
    conn.commit()


def sync_lineage(conn):
    """Remplace le catalogue de lineage par celui genere depuis le code courant."""
    edges, columns = make_lineage_rows()
    with conn.cursor() as cur:
        ensure_tables(cur)
        cur.execute("DELETE FROM public.etl_lineage")
        for e in edges:
            cur.execute(
                "INSERT INTO public.etl_lineage (source_node, target_node, source_layer, target_layer, "
                "transformation, job) VALUES (%(source_node)s, %(target_node)s, %(source_layer)s, "
                "%(target_layer)s, %(transformation)s, %(job)s)", e)
        cur.execute("DELETE FROM public.etl_lineage_colonne")
        for c in columns:
            cur.execute(
                "INSERT INTO public.etl_lineage_colonne (target_node, target_column, formula, "
                "source_columns, job) VALUES (%(target_node)s, %(target_column)s, %(formula)s, "
                "%(source_columns)s, %(job)s)", c)
    conn.commit()


# ------------------------------------------------------------------ point d'entree
def log_dag_run(context):
    """Callback Airflow (succes ou echec du DAG run) : ecrit le journal et rafraichit le lineage."""
    dag_run = context["dag_run"]
    run_id = pipeline_run_id(dag_run.run_id, dag_run.conf, getattr(dag_run, "logical_date", None))
    if not RUN_ID_PATTERN.fullmatch(run_id):
        print(f"[run_log] run_id non conforme, journalisation ignoree : {run_id!r}")
        return
    state = str(getattr(dag_run.state, "value", dag_run.state))
    tasks = [(ti.task_id, ti.state, ti.start_date) for ti in dag_run.get_task_instances()]

    quality = _try_read("curated", f"_meta/quality/{run_id}.json")
    build = _try_read("curated", f"_meta/build/{run_id}.json")
    silver = _try_read("staging", f"_meta/silver/{run_id}.json")

    record = make_run_record(
        run_id, dag_run.dag_id, state, dag_run.run_type, dag_run.conf,
        dag_run.start_date, dag_run.end_date, first_failed_task(tasks), quality, build)
    conn = connect()
    try:
        save_run(conn, record, make_dataset_rows(run_id, build, silver), make_quality_rows(run_id, quality))
        sync_lineage(conn)
    finally:
        conn.close()
    print(f"[run_log] run {run_id} journalise : {state}")


def main():
    """Execution manuelle : python run_log.py  -> rafraichit seulement le lineage."""
    conn = connect()
    try:
        sync_lineage(conn)
    finally:
        conn.close()
    print("[run_log] lineage regenere")


if __name__ == "__main__":
    main()
