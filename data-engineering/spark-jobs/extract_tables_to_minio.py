"""Etape 1 - Extraction PostgreSQL (une base par entreprise) -> MinIO/raw (Bronze).

- Entreprises : lues dans la base centrale (entreprise.statut = 'actif').
- Tables : registre TABLE_REGISTRY (ou PIPELINE_TABLES).
- Mode INCREMENTAL si la table a une colonne watermark fiable, qu'un etat existe
  (table etl_watermark de erp_analytics) et que Silver existe ; sinon SNAPSHOT complet.
  Un snapshot complet est force : PIPELINE_FORCE_FULL=true, ou tous les
  PIPELINE_FULL_REFRESH_DAYS jours (defaut 7) pour capter les suppressions.
- Colonnes sensibles toujours exclues. Connexions source en lecture seule.
- Un manifeste raw/_manifests/<run_id>.json decrit ce qui a ete extrait
  (mode, volumes, types, nouveau watermark). Le watermark n'est ENREGISTRE
  qu'a la publication finale : un run en echec est donc rejoue sans perte.
"""
import base64
import json
import os
import tempfile
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor

from pipeline_common import (
    IDENT_PATTERN, SENSITIVE_COLUMN_PATTERN, TABLE_REGISTRY, db_settings,
    get_run_id, manifest_key, minio_client, selected_tables, write_json,
)

BUCKET = "raw"
SCHEMA = "public"
BATCH_SIZE = 1000
OVERLAP_SECONDS = int(os.environ.get("PIPELINE_WATERMARK_OVERLAP_SECONDS", "300"))
FULL_REFRESH_DAYS = int(os.environ.get("PIPELINE_FULL_REFRESH_DAYS", "7"))
FORCE_FULL = os.environ.get("PIPELINE_FORCE_FULL", "false").lower() == "true"

STATE_DDL = """
CREATE TABLE IF NOT EXISTS public.etl_watermark (
    company_id   INTEGER NOT NULL,
    table_name   TEXT NOT NULL,
    watermark    TIMESTAMP,
    last_full_at TIMESTAMPTZ,
    run_id       TEXT,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (company_id, table_name)
)
"""


def json_default(value):
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (bytes, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    raise TypeError(f"Type non supporte : {type(value).__name__}")


def connect(dbname, read_only=True):
    cfg = db_settings()
    options = "-c default_transaction_read_only=on" if read_only else None
    return psycopg2.connect(
        host=cfg["host"], port=cfg["port"], dbname=dbname,
        user=cfg["user"], password=cfg["password"], connect_timeout=10,
        options=options,
    )


def list_companies():
    only_ids = {int(v) for v in os.environ.get("PIPELINE_COMPANY_IDS", "").split(",") if v.strip()}
    conn = connect(db_settings()["central_db"])
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id, nom_base FROM entreprise WHERE statut = 'actif' ORDER BY id")
            companies = [{"company_id": r[0], "database": r[1]} for r in cur.fetchall()]
    finally:
        conn.close()
    return [c for c in companies if not only_ids or c["company_id"] in only_ids]


def load_state():
    """Etat des watermarks : {(company_id, table): {watermark, last_full_at}}."""
    state = {}
    try:
        conn = connect(db_settings()["warehouse_db"], read_only=False)
        try:
            with conn.cursor() as cur:
                cur.execute(STATE_DDL)
                conn.commit()
                cur.execute("SELECT company_id, table_name, watermark, last_full_at FROM public.etl_watermark")
                for cid, tbl, wm, full_at in cur.fetchall():
                    state[(cid, tbl)] = {"watermark": wm, "last_full_at": full_at}
        finally:
            conn.close()
    except Exception as exc:  # warehouse indisponible -> tout en snapshot complet
        print(f"[ATTENTION] etat des watermarks illisible ({exc}) : snapshots complets.")
    return state


def silver_exists(client, table):
    prefix = f"silver/{table}/_delta_log/"
    return any(True for _ in client.list_objects("staging", prefix=prefix, recursive=False))


def table_columns(conn, table):
    """[(colonne, type PostgreSQL)] ; liste vide si la table n'existe pas."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT a.attname, format_type(a.atttypid, a.atttypmod) "
            "FROM pg_attribute a WHERE a.attrelid = to_regclass(%s) "
            "AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
            (f'{SCHEMA}."{table}"',),
        )
        return cur.fetchall()


def choose_mode(company_id, table, cfg, columns, state, silver_ok, now):
    wm_col = cfg["watermark"]
    if FORCE_FULL:
        return "full", None, "PIPELINE_FORCE_FULL"
    if not wm_col or wm_col not in dict(columns):
        return "full", None, "pas de watermark fiable"
    if not silver_ok:
        return "full", None, "Silver absent"
    saved = state.get((company_id, table))
    if not saved or saved["watermark"] is None or saved["last_full_at"] is None:
        return "full", None, "premiere extraction"
    if now - saved["last_full_at"] > timedelta(days=FULL_REFRESH_DAYS):
        return "full", None, f"snapshot de controle (> {FULL_REFRESH_DAYS} j)"
    since = saved["watermark"] - timedelta(seconds=OVERLAP_SECONDS)
    return "incremental", since, "watermark"


def extract_table(conn, client, company, table, cfg, mode, since, run_id, columns_pg):
    kept = [(n, t) for n, t in columns_pg if not SENSITIVE_COLUMN_PATTERN.search(n)]
    excluded = [n for n, _ in columns_pg if SENSITIVE_COLUMN_PATTERN.search(n)]
    if excluded:
        print(f"  Colonnes sensibles exclues : {excluded}")
    names = [n for n, _ in kept]
    if not names:
        raise RuntimeError(f"{SCHEMA}.{table} : aucune colonne exportable")

    wm_col = cfg["watermark"] if cfg["watermark"] in names else None
    query = sql.SQL("SELECT {} FROM {}").format(
        sql.SQL(", ").join(sql.Identifier(c) for c in names), sql.Identifier(SCHEMA, table))
    params = None
    if mode == "incremental":
        query = query + sql.SQL(" WHERE {} >= %s").format(sql.Identifier(wm_col))
        params = (since,)

    object_name = f"company_{company['company_id']}/{SCHEMA}/{table}/{table}_{run_id}.jsonl"
    new_wm, rows = None, 0
    with tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b") as out:
        with conn.cursor(name="extract_cursor", cursor_factory=RealDictCursor) as cur:
            cur.itersize = BATCH_SIZE
            cur.execute(query, params)
            for row in cur:
                record = dict(row)
                if wm_col and record.get(wm_col) is not None:
                    value = record[wm_col]
                    new_wm = value if new_wm is None or value > new_wm else new_wm
                out.write((json.dumps(record, default=json_default, ensure_ascii=False) + "\n").encode("utf-8"))
                rows += 1
        size = out.tell()
        out.seek(0)
        if rows or mode == "full":  # un snapshot vide doit etre materialise
            client.put_object(BUCKET, object_name, data=out, length=size,
                              content_type="application/x-ndjson", part_size=10 * 1024 * 1024)
        else:
            object_name = None
    return {
        "company_id": company["company_id"], "table": table, "mode": mode,
        "rows": rows, "object": object_name, "watermark_column": wm_col,
        "previous_watermark": since.isoformat() if since else None,
        "new_watermark": new_wm.isoformat() if new_wm else None,
        "columns": {n: t for n, t in kept},
    }


def main():
    run_id = get_run_id()
    tables = selected_tables()
    for t in tables:
        if not IDENT_PATTERN.fullmatch(t):
            raise RuntimeError(f"Nom de table invalide : {t!r}")

    client = minio_client()
    if not client.bucket_exists(BUCKET):
        raise RuntimeError(f"Le bucket MinIO '{BUCKET}' n'existe pas")
    companies = list_companies()
    if not companies:
        raise RuntimeError("Aucune entreprise active trouvee : extraction impossible.")

    state = load_state()
    silver_ok = {t: silver_exists(client, t) for t in tables}
    now = datetime.now(timezone.utc)
    print(f"Run {run_id} | tables={len(tables)} | entreprises actives={len(companies)} | force_full={FORCE_FULL}")

    entries, errors, skipped = [], [], []
    for company in companies:
        print(f"\nEntreprise {company['company_id']}")
        conn = None
        try:
            conn = connect(company["database"])
            for table in tables:
                cfg = TABLE_REGISTRY[table]
                try:
                    columns_pg = table_columns(conn, table)
                    if not columns_pg:
                        if cfg["required"]:
                            raise RuntimeError(f"table {SCHEMA}.{table} introuvable")
                        skipped.append(f"entreprise {company['company_id']} | {table} (optionnelle, absente)")
                        print(f"  [IGNOREE] {table} absente (optionnelle)")
                        continue
                    mode, since, why = choose_mode(
                        company["company_id"], table, cfg, columns_pg, state, silver_ok[table], now)
                    entry = extract_table(conn, client, company, table, cfg, mode, since, run_id, columns_pg)
                    entries.append(entry)
                    print(f"  OK | {table:16s} | {mode:11s} ({why}) | lignes={entry['rows']}")
                except Exception as exc:
                    conn.rollback()
                    errors.append(f"entreprise {company['company_id']} | {table} | {exc}")
                    print(f"  ERREUR : {errors[-1]}")
        except Exception as exc:
            errors.append(f"entreprise {company['company_id']} | connexion | {exc}")
            print(f"  ERREUR : {errors[-1]}")
        finally:
            if conn is not None:
                conn.close()

    if errors:
        raise RuntimeError("Extraction incomplete :\n- " + "\n- ".join(errors))

    write_json(BUCKET, manifest_key(run_id), {
        "run_id": run_id,
        "created_at": now.isoformat(),
        "company_ids": [c["company_id"] for c in companies],
        "tables": tables,
        "skipped": skipped,
        "entries": entries,
    })
    total = sum(e["rows"] for e in entries)
    full = sum(1 for e in entries if e["mode"] == "full")
    print(f"\nResume : lignes={total} | extractions full={full} incrementales={len(entries) - full}")
    print("Extraction terminee avec succes.")


if __name__ == "__main__":
    main()
