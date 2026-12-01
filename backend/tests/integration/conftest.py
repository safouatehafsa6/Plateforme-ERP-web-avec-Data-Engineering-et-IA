"""Tests d'integration : necessitent un PostgreSQL reel (base centrale deja migree).

Activation :  ERP_INTEGRATION=1 pytest tests/integration
Variables :   DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_CENTRAL_NAME, JWT_SECRET, ERP_ENCRYPTION_KEY
Le compte DB_USER doit pouvoir creer des bases et des roles. Tout ce qui est cree est
supprime en fin de session (prefixe `it_`).
"""
import base64
import os
import secrets
import uuid

import psycopg2
import pytest

if os.getenv("ERP_INTEGRATION") != "1":
    pytest.skip("tests d'integration desactives (ERP_INTEGRATION=1 pour les lancer)", allow_module_level=True)

os.environ.setdefault("JWT_SECRET", secrets.token_hex(32))
os.environ.setdefault("ERP_ENCRYPTION_KEY", base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())
os.environ.setdefault("DASHBOARD_TOKEN_SECRET", "test")

import bcrypt  # noqa: E402

from app.db import oublier_identifiants_entreprise, pool_central  # noqa: E402
from app.services import provisioning  # noqa: E402

MOT_DE_PASSE = "Passw0rd!x"


def _central(sql, args=(), fetch=False):
    c = pool_central.getconn()
    try:
        with c.cursor() as cur:
            cur.execute(sql, args)
            r = cur.fetchone() if fetch else None
        c.commit()
        return r
    finally:
        pool_central.putconn(c)


class FabriqueEntreprises:
    """Cree de vraies entreprises (base + role + schema + admin) et les nettoie ensuite."""

    def __init__(self):
        self.creees = []

    def creer(self, nom="Entreprise", plan="essai", essai_max=30):
        suffixe = uuid.uuid4().hex[:8]
        nom_base = f"it_{suffixe}"
        email = f"admin@{nom_base}.test"
        eid = _central(
            "INSERT INTO entreprise(type_compte,nom,identifiant_unique,nom_base,statut,email_contact) "
            "VALUES('entreprise',%s,%s,%s,'valide',%s) RETURNING id",
            (f"{nom} {suffixe}", nom_base.upper(), nom_base, email), fetch=True)[0]
        _central("INSERT INTO abonnement(entreprise_id,type_plan,statut) VALUES(%s,%s,'en_attente')", (eid, plan))
        hash_mdp = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
        provisioning.provisionner_entreprise(nom_base, "Admin Test", email, hash_mdp, eid)
        _central("UPDATE abonnement SET statut='actif', connexions_essai_max=%s, connexions_essai_utilisees=0 "
                 "WHERE entreprise_id=%s", (essai_max if plan == "essai" else None, eid))
        _central("UPDATE entreprise SET statut='actif' WHERE id=%s", (eid,))
        info = {"id": eid, "nom_base": nom_base, "email": email, "role": provisioning.nom_role_entreprise(nom_base)}
        self.creees.append(info)
        return info

    def nettoyer(self):
        admin = provisioning._connexion_maintenance()
        try:
            with admin.cursor() as cur:
                for e in self.creees:
                    oublier_identifiants_entreprise(e["nom_base"])
                    cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname=%s", (e["nom_base"],))
                    cur.execute(f'DROP DATABASE IF EXISTS "{e["nom_base"]}"')
                    cur.execute(f'DROP ROLE IF EXISTS "{e["role"]}"')
        finally:
            admin.close()
        for e in self.creees:
            if _has_col("session_utilisateur", "entreprise_id"):
                _central("DELETE FROM session_utilisateur WHERE entreprise_id::text=%s", (str(e["id"]),))
            _central("DELETE FROM compte_index WHERE entreprise_id=%s", (e["id"],))
            _central("DELETE FROM entreprise WHERE id=%s", (e["id"],))


def _has_col(table, col):
    return bool(_central("SELECT 1 FROM information_schema.columns WHERE table_name=%s AND column_name=%s",
                         (table, col), fetch=True))


def _purger_tentatives_de_test():
    """Les echecs de login des tests (IP `testclient`, emails *@it_*.test / *.it.test) s'accumulent dans
    limite_tentative et finissent par declencher le captcha anti-force-brute : on les purge, eux seuls."""
    _central("DELETE FROM limite_tentative WHERE cle LIKE '%%testclient%%' OR cle LIKE '%%@it\\_%%.test%%' "
             "OR cle LIKE '%%@it.test%%'")


@pytest.fixture(scope="session", autouse=True)
def _hygiene_tentatives():
    _purger_tentatives_de_test()
    yield
    _purger_tentatives_de_test()


@pytest.fixture(scope="session")
def fabrique():
    f = FabriqueEntreprises()
    yield f
    f.nettoyer()


@pytest.fixture(scope="session")
def deux_entreprises(fabrique):
    return fabrique.creer("Alpha"), fabrique.creer("Beta")


def connexion_directe(nom_base, utilisateur=None, mot_de_passe=None):
    from app.db import identifiants_entreprise
    u, p = (utilisateur, mot_de_passe) if utilisateur else identifiants_entreprise(nom_base)
    return psycopg2.connect(host=os.getenv("DB_HOST", "localhost"), port=os.getenv("DB_PORT", "5432"),
                            user=u, password=p, dbname=nom_base)
