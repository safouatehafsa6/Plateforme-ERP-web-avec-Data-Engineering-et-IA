import logging
import os
import re
import secrets

import psycopg2
from psycopg2 import sql

from app.db import (
    chiffrer_secret_entreprise,
    identifiants_entreprise,
    oublier_identifiants_entreprise,
    pool_central,
)

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "erp_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "erp_password")

# Chemin du script SQL qui définit le schéma type d'une entreprise
# (utilisateurs, rôles, clients, produits, commandes...).
DOSSIER_TEMPLATE = os.path.join(os.path.dirname(__file__), "..", "..", "database", "tenant-template")

# Scripts de STRUCTURE (tables), appliqués dans cet ordre à l'initialisation.
SCRIPTS_SCHEMA_ENTREPRISE = [
    os.path.join(DOSSIER_TEMPLATE, "001_init_schema_entreprise.sql"),
    os.path.join(DOSSIER_TEMPLATE, "009_utilisateurs_externes.sql"),
    os.path.join(DOSSIER_TEMPLATE, "010_code_verification_facture.sql"),
    os.path.join(DOSSIER_TEMPLATE, "011_ventes_metier.sql"),
    os.path.join(DOSSIER_TEMPLATE, "012_achats_metier.sql"),
    os.path.join(DOSSIER_TEMPLATE, "013_assistant_rag.sql"),
    os.path.join(DOSSIER_TEMPLATE, "014_assistant_documents.sql"),
    os.path.join(DOSSIER_TEMPLATE, "016_assistant_rag_embeddings.sql"),
    os.path.join(DOSSIER_TEMPLATE, "017_support.sql"),
    os.path.join(DOSSIER_TEMPLATE, "018_calculs_taux.sql"),
    os.path.join(DOSSIER_TEMPLATE, "019_prospects.sql"),
    os.path.join(DOSSIER_TEMPLATE, "021_room_live.sql"),
    os.path.join(DOSSIER_TEMPLATE, "021_moteur_regles_metier.sql"),
    os.path.join(DOSSIER_TEMPLATE, "022_parametres_entreprise.sql"),
]

# Scripts appliqués APRÈS la création du schéma, dans cet ordre. Ils
# préparent le moteur RBAC de la nouvelle entreprise : sans eux, la base
# ne contient aucune permission ni aucun profil métier, et la page
# « Rôles & Permissions » s'affiche vide.
SCRIPTS_SEED_ENTREPRISE = [
    os.path.join(DOSSIER_TEMPLATE, "008_roles_permissions_preconfigures.sql"),
    os.path.join(DOSSIER_TEMPLATE, "015_documents_permissions.sql"),
    os.path.join(DOSSIER_TEMPLATE, "020_prospects_permissions.sql"),
]


def _connexion_maintenance():
    """Connexion à la base 'postgres' (toujours présente), nécessaire pour
    exécuter un CREATE DATABASE, qui ne peut pas se faire à l'intérieur
    d'une transaction normale."""
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASSWORD, dbname="postgres"
    )
    conn.autocommit = True
    return conn


# nom_base sert d'identifiant SQL (base + role) : alphabet restreint, longueur bornee
# (PostgreSQL tronque silencieusement les identifiants a 63 caracteres).
_log = logging.getLogger("erp.provisioning")
_REGEX_NOM_BASE = re.compile(r"^[a-z0-9_]{1,60}$")


def _verifier_nom_base(nom_base: str) -> None:
    if not isinstance(nom_base, str) or not _REGEX_NOM_BASE.match(nom_base):
        raise ValueError("nom_base invalide (a-z, 0-9, _ ; 60 caracteres maximum).")


def _roles_dedies_actifs() -> bool:
    """Roles dedies actifs par defaut, SAUF si aucune cle de chiffrement n'est configuree :
    on ne peut pas stocker leurs mots de passe en toute securite. On retombe alors sur le
    compte partage (comportement historique) avec un avertissement, plutot que de bloquer
    l'inscription des nouvelles entreprises."""
    if os.getenv("TENANT_ROLES", "1") != "1":
        return False
    if os.getenv("ERP_KEY_PROVIDER", "env").lower() == "aws-kms":
        cle_ok = bool(os.getenv("AWS_KMS_KEY_ID"))
    else:
        cle_ok = bool(os.getenv("ERP_ENCRYPTION_KEY"))
    if not cle_ok:
        _log.warning("ERP_ENCRYPTION_KEY absente : nouvelles entreprises creees SANS role PostgreSQL dedie "
                     "(isolation applicative uniquement). Definissez la cle pour activer l'isolation renforcee.")
    return cle_ok


def nom_role_entreprise(nom_base: str) -> str:
    return "r_" + nom_base


def preparer_role_entreprise(nom_base: str, entreprise_id: int):
    """Etape 0 : role PostgreSQL DEDIE a l'entreprise (isolation renforcee).

    - NOSUPERUSER / NOCREATEDB / NOCREATEROLE : le role ne peut rien en dehors de SA base ;
    - son mot de passe (aleatoire, 256 bits) est stocke CHIFFRE dans la base centrale ;
    - rejouable : un role deja configure en base centrale est conserve tel quel ;
    - entreprise historique (base deja existante sans role dedie) : on n'y touche pas
      (les tables appartiennent deja au compte partage) -> retourne None.

    Retourne le nom du role, ou None si les roles dedies sont desactives (TENANT_ROLES=0)
    ou si l'entreprise est historique.
    """
    if not _roles_dedies_actifs():
        return None
    # Idempotent : garantit que les colonnes db_role / db_secret existent, meme sur un
    # volume PostgreSQL cree avant la migration 017.
    from app.security.schema_central import assurer_schema_central
    assurer_schema_central()
    role = nom_role_entreprise(nom_base)
    conn = _connexion_maintenance()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (nom_base,))
            base_existe = cur.fetchone() is not None
        c = pool_central.getconn()
        try:
            with c.cursor() as cc:
                cc.execute("SELECT db_role, db_secret FROM entreprise WHERE id = %s", (entreprise_id,))
                ligne = cc.fetchone()
        finally:
            pool_central.putconn(c)
        deja_configure = bool(ligne and ligne[0] and ligne[1])
        if base_existe and not deja_configure:
            return None  # entreprise historique (compte partage) : on ne change rien
        if deja_configure:
            return ligne[0]

        mot_de_passe = secrets.token_urlsafe(32)
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (role,))
            attributs = sql.SQL(
                "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION CONNECTION LIMIT 25 PASSWORD {}"
            ).format(sql.Literal(mot_de_passe))
            if cur.fetchone():
                cur.execute(sql.SQL("ALTER ROLE {} ").format(sql.Identifier(role)) + attributs)
            else:
                cur.execute(sql.SQL("CREATE ROLE {} ").format(sql.Identifier(role)) + attributs)
            # Necessaire sur les PostgreSQL manages (RDS, Cloud SQL...) ou le compte
            # d'administration n'est pas superuser : CREATE DATABASE ... OWNER exige d'etre
            # membre du role. Sans effet sur un superuser.
            cur.execute(sql.SQL("GRANT {} TO CURRENT_USER").format(sql.Identifier(role)))
            # La base CENTRALE ne doit jamais etre ouverte aux roles des entreprises
            # (CONNECT est accorde a PUBLIC par defaut). Idempotent.
            cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM PUBLIC").format(
                sql.Identifier(os.getenv("DB_CENTRAL_NAME", "erp_db"))))
    finally:
        conn.close()

    c = pool_central.getconn()
    try:
        with c.cursor() as cc:
            cc.execute(
                "UPDATE entreprise SET db_role = %s, db_secret = %s WHERE id = %s",
                (role, chiffrer_secret_entreprise(mot_de_passe), entreprise_id),
            )
        c.commit()
    finally:
        pool_central.putconn(c)
    oublier_identifiants_entreprise(nom_base)
    return role


def creer_base_entreprise(nom_base: str, proprietaire: str | None = None) -> None:
    """Étape 1 du provisioning : créer une base de données physiquement
    isolée pour cette entreprise (conforme à l'architecture multi-tenant
    du cahier des charges). Avec un propriétaire dédié, la base n'est plus
    ouverte à PUBLIC : seul son rôle (et l'administration) peut s'y connecter."""
    conn = _connexion_maintenance()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (nom_base,))
            if cur.fetchone():
                return  # reprise apres un echec partiel : la base existe deja
            if proprietaire:
                cur.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(
                    sql.Identifier(nom_base), sql.Identifier(proprietaire)))
                cur.execute(sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(nom_base)))
            else:
                cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(nom_base)))
    finally:
        conn.close()


def _connexion_tenant(nom_base: str):
    """Connexion a la base d'une entreprise avec SES identifiants (role dedie si
    configure, compte partage pour une entreprise historique)."""
    utilisateur, mot_de_passe = identifiants_entreprise(nom_base)
    return psycopg2.connect(host=DB_HOST, port=DB_PORT, user=utilisateur, password=mot_de_passe, dbname=nom_base)


def initialiser_schema_entreprise(nom_base: str) -> None:
    """Étape 2 : exécuter les scripts SQL qui créent toutes les tables
    (utilisateur, rôle, client, produit, commande, utilisateur_externe...)
    dans cette nouvelle base, à partir des mêmes scripts utilisés en
    développement."""
    conn = _connexion_tenant(nom_base)
    try:
        with conn.cursor() as cur:
            for chemin in SCRIPTS_SCHEMA_ENTREPRISE:
                with open(chemin, "r", encoding="utf-8") as f:
                    cur.execute(f.read())
        conn.commit()
    finally:
        conn.close()


def creer_administrateur_entreprise(nom_base: str, nom: str, email: str, mot_de_passe_hash: str) -> None:
    """Étape 3 : créer le rôle Admin et le premier compte utilisateur
    (l'administrateur de l'entreprise) dans sa nouvelle base."""
    conn = _connexion_tenant(nom_base)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO role (nom, description) VALUES ('Admin', 'Administrateur de l''entreprise') RETURNING id"
            )
            role_id = cur.fetchone()[0]

            prenom, _, nom_famille = nom.partition(" ")
            cur.execute(
                """INSERT INTO utilisateur (nom, prenom, email, mot_de_passe, role_id)
                   VALUES (%s, %s, %s, %s, %s)""",
                (nom_famille or nom, prenom, email, mot_de_passe_hash, role_id),
            )
        conn.commit()
    finally:
        conn.close()


def appliquer_seed_rbac(nom_base: str) -> None:
    """Étape 4 : préconfigurer les profils métier et leurs permissions
    (008_roles_permissions_preconfigures.sql).

    Exécuté APRÈS la création du rôle Admin, car le script attribue aussi
    à ce rôle l'intégralité des permissions existantes. Les scripts sont
    idempotents (INSERT ... WHERE NOT EXISTS) : les rejouer ne crée pas
    de doublons."""
    conn = _connexion_tenant(nom_base)
    try:
        with conn.cursor() as cur:
            for chemin in SCRIPTS_SEED_ENTREPRISE:
                with open(chemin, "r", encoding="utf-8") as f:
                    cur.execute(f.read())
        conn.commit()
    finally:
        conn.close()


class CompteDejaIndexeError(Exception):
    """L'email est deja rattache a une AUTRE entreprise."""


def email_disponible_pour(email: str, entreprise_id) -> bool:
    """Vrai seulement si l'email n'est rattache a AUCUN compte (interne ou
    externe, de cette entreprise ou d'une autre). A appeler AVANT de creer un
    compte dans la base d'une entreprise."""
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT entreprise_id FROM compte_index WHERE email = %s",
                (email.strip().lower(),),
            )
            ligne = cur.fetchone()
    finally:
        pool_central.putconn(conn)
    return ligne is None


def indexer_compte_central(email: str, entreprise_id: int, nom_base: str, type_compte: str = "interne") -> None:
    """Enregistre (ou met à jour) dans la base centrale la correspondance
    email -> entreprise, indispensable au point d'entrée unique de
    connexion : à la saisie de son email, le backend doit pouvoir
    retrouver dans QUELLE base entreprise chercher le compte, sans que
    l'utilisateur ait à le préciser lui-même (voir diagramme de séquence
    'Routage multi-tenant'). N'indexe jamais le mot de passe — celui-ci
    reste uniquement dans la base entreprise elle-même.

    type_compte distingue un compte interne (Admin/collaborateur, table
    utilisateur) d'un compte externe (client/partenaire du portail, table
    utilisateur_externe) : le login lit cette valeur pour savoir dans
    quelle table chercher, sans avoir à interroger les deux à chaque
    tentative de connexion."""
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO compte_index (email, entreprise_id, nom_base, type_compte)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (email) DO UPDATE
                    SET nom_base = EXCLUDED.nom_base,
                        type_compte = EXCLUDED.type_compte
                    WHERE compte_index.entreprise_id = EXCLUDED.entreprise_id
                RETURNING email
                """,
                (email.strip().lower(), entreprise_id, nom_base, type_compte),
            )
            enregistre = cur.fetchone() is not None
        conn.commit()
    finally:
        pool_central.putconn(conn)

    if not enregistre:
        # Jamais d'ecrasement : l'email appartient deja a une autre entreprise.
        raise CompteDejaIndexeError("Cet email est deja rattache a une autre entreprise.")


def _schema_existe(nom_base: str) -> bool:
    conn = _connexion_tenant(nom_base)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('public.utilisateur') IS NOT NULL")
            return bool(cur.fetchone()[0])
    finally:
        conn.close()


def _admin_existe(nom_base: str, email: str) -> bool:
    conn = _connexion_tenant(nom_base)
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT EXISTS (SELECT 1 FROM utilisateur WHERE LOWER(email) = LOWER(%s))", (email,))
            return bool(cur.fetchone()[0])
    finally:
        conn.close()


def provisionner_entreprise(nom_base: str, nom_admin: str, email_admin: str, mot_de_passe_hash: str, entreprise_id: int) -> None:
    """Orchestre les étapes du provisioning, dans l'ordre. Si une étape
    échoue, l'exception remonte pour que l'appelant puisse marquer
    l'entreprise en erreur plutôt que 'active' à tort."""
    # Chaque etape est rejouable : un echec partiel peut etre repris sans erreur
    # « base deja existante » ni doublon.
    _verifier_nom_base(nom_base)
    role = preparer_role_entreprise(nom_base, entreprise_id)
    creer_base_entreprise(nom_base, proprietaire=role)
    if not _schema_existe(nom_base):
        initialiser_schema_entreprise(nom_base)
    if not _admin_existe(nom_base, email_admin):
        creer_administrateur_entreprise(nom_base, nom_admin, email_admin, mot_de_passe_hash)
    appliquer_seed_rbac(nom_base)
    indexer_compte_central(email_admin, entreprise_id, nom_base)
