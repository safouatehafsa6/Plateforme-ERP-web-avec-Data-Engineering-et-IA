"""Inventaire des entreprises (livrable demande par le client).

    python -m app.scripts.lister_entreprises            # tableau Markdown
    python -m app.scripts.lister_entreprises --csv > entreprises.csv

Affiche : identifiants, base dediee, role PostgreSQL, statut, plan, quota d'essai, nombre
de tables, email de l'administrateur. AUCUN mot de passe ni secret n'est affiche : les
mots de passe des roles restent chiffres en base centrale.
"""
import argparse
import csv
import sys

import psycopg2

from app.db import DB_HOST, DB_PORT, identifiants_entreprise, pool_central

COLONNES = ["id", "nom", "identifiant_unique", "nom_base", "role_pg", "statut", "plan", "essai_utilise",
            "essai_max", "essai_expire_le", "nb_tables", "email_admin", "email_contact", "cree_le"]


def _etat_base(nom_base):
    try:
        user, pwd = identifiants_entreprise(nom_base)
        c = psycopg2.connect(host=DB_HOST, port=DB_PORT, user=user, password=pwd, dbname=nom_base, connect_timeout=5)
        try:
            with c.cursor() as cur:
                cur.execute("SELECT count(*) FROM information_schema.tables WHERE table_schema='public'")
                nb = cur.fetchone()[0]
                cur.execute("SELECT u.email FROM utilisateur u JOIN role r ON r.id=u.role_id "
                            "WHERE r.nom='Admin' ORDER BY u.id LIMIT 1")
                ligne = cur.fetchone()
            return nb, ligne[0] if ligne else ""
        finally:
            c.close()
    except Exception as e:  # base non provisionnee (entreprise en attente) ou inaccessible
        return "", f"(base inaccessible : {type(e).__name__})"


def collecter():
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT e.id, e.nom, e.identifiant_unique, e.nom_base, COALESCE(e.db_role,'(compte partage)'),
                       e.statut, COALESCE(a.type_plan,''), COALESCE(a.connexions_essai_utilisees::text,''),
                       COALESCE(a.connexions_essai_max::text,''), COALESCE(a.essai_expire_le::date::text,''), e.email_contact, e.date_creation::date::text
                FROM entreprise e
                LEFT JOIN LATERAL (SELECT * FROM abonnement WHERE entreprise_id=e.id ORDER BY id DESC LIMIT 1) a ON true
                ORDER BY e.id""")
            lignes = cur.fetchall()
    finally:
        pool_central.putconn(conn)
    for l in lignes:
        nb, admin = _etat_base(l[3]) if l[5] == "actif" else ("", "")
        yield [l[0], l[1], l[2], l[3], l[4], l[5], l[6], l[7], l[8], l[9], nb, admin, l[10], l[11]]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", action="store_true")
    args = ap.parse_args()
    lignes = list(collecter())
    if args.csv:
        w = csv.writer(sys.stdout)
        w.writerow(COLONNES)
        w.writerows(lignes)
    else:
        print("| " + " | ".join(COLONNES) + " |")
        print("|" + "---|" * len(COLONNES))
        for l in lignes:
            print("| " + " | ".join(str(x) for x in l) + " |")


if __name__ == "__main__":
    main()
