"""Durcit les bases d'entreprise HISTORIQUES (creees avant le role dedie).

    python -m app.scripts.durcir_isolation             # simulation (n'ecrit rien)
    python -m app.scripts.durcir_isolation --appliquer

Actions (idempotentes) :
  1. REVOKE CONNECT ... FROM PUBLIC sur la base centrale et sur chaque base d'entreprise ;
  2. rapporte les entreprises qui utilisent encore le compte partage.
Ne change AUCUN proprietaire de table et ne rend aucune donnee inaccessible a l'application
(le compte DB_USER conserve tous ses droits). La migration complete d'une entreprise
historique vers un role dedie (ALTER DATABASE ... OWNER + REASSIGN OWNED) est volontairement
laissee a une operation planifiee : voir docs/ISOLATION_MULTI_TENANT.md.
"""
import argparse
import os

from psycopg2 import sql

from app.db import pool_central
from app.services.provisioning import _connexion_maintenance


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--appliquer", action="store_true")
    args = ap.parse_args()
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT nom_base, db_role FROM entreprise ORDER BY id")
            entreprises = cur.fetchall()
    finally:
        pool_central.putconn(conn)
    bases = [os.getenv("DB_CENTRAL_NAME", "erp_db")] + [e[0] for e in entreprises]
    admin = _connexion_maintenance()
    try:
        with admin.cursor() as cur:
            for b in bases:
                cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (b,))
                if not cur.fetchone():
                    print(f"[ignore] {b} : base absente")
                    continue
                print(("[applique] " if args.appliquer else "[simulation] ") + f"REVOKE CONNECT ON DATABASE {b} FROM PUBLIC")
                if args.appliquer:
                    cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(sql.Identifier(b)))
    finally:
        admin.close()
    historiques = [e[0] for e in entreprises if not e[1]]
    print(f"\n{len(historiques)} entreprise(s) sur compte partage (historiques) : {', '.join(historiques) or '-'}")


if __name__ == "__main__":
    main()
