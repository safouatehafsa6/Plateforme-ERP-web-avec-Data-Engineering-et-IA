"""Axe 1 - Architecture SaaS multi-entreprises / multi-base : preuves sur PostgreSQL reel."""
import psycopg2
import pytest

from app.db import identifiants_entreprise
from app.services import provisioning
from tests.integration.conftest import _central, connexion_directe


def _q(nom_base, sql, args=()):
    c = connexion_directe(nom_base)
    try:
        with c.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall() if cur.description else None
    finally:
        c.rollback()
        c.close()


def test_une_base_physique_distincte_par_entreprise(deux_entreprises):
    a, b = deux_entreprises
    assert a["nom_base"] != b["nom_base"]
    noms = {r[0] for r in _q(a["nom_base"], "SELECT datname FROM pg_database")}
    assert {a["nom_base"], b["nom_base"]} <= noms


def test_creation_automatique_des_tables_identiques(deux_entreprises):
    a, b = deux_entreprises
    req = "SELECT table_name FROM information_schema.tables WHERE table_schema='public' ORDER BY 1"
    ta, tb = _q(a["nom_base"], req), _q(b["nom_base"], req)
    assert ta == tb and len(ta) >= 40
    noms = {t[0] for t in ta}
    for t in ("utilisateur", "role", "permission", "role_permission", "client", "facture", "commande"):
        assert t in noms, t


def test_donnees_initiales_roles_permissions_et_admin(deux_entreprises):
    a, _ = deux_entreprises
    assert _q(a["nom_base"], "SELECT count(*) FROM permission")[0][0] >= 50
    assert _q(a["nom_base"], "SELECT count(*) FROM role")[0][0] >= 4
    admin = _q(a["nom_base"], "SELECT u.email, r.nom FROM utilisateur u JOIN role r ON r.id=u.role_id")
    assert admin == [(a["email"], "Admin")]
    nb_perm_admin = _q(a["nom_base"], "SELECT count(*) FROM role_permission rp JOIN role r ON r.id=rp.role_id WHERE r.nom='Admin'")[0][0]
    assert nb_perm_admin == _q(a["nom_base"], "SELECT count(*) FROM permission")[0][0]


def test_isolation_des_donnees_entre_entreprises(deux_entreprises):
    a, b = deux_entreprises
    c = connexion_directe(a["nom_base"])
    with c.cursor() as cur:
        cur.execute("INSERT INTO client(nom, email) VALUES ('Client secret Alpha', 'secret@alpha.test')")
    c.commit(); c.close()
    assert _q(a["nom_base"], "SELECT count(*) FROM client WHERE nom='Client secret Alpha'")[0][0] == 1
    assert _q(b["nom_base"], "SELECT count(*) FROM client WHERE nom='Client secret Alpha'")[0][0] == 0


def test_role_dedie_non_superuser_proprietaire_de_sa_base(deux_entreprises):
    a, _ = deux_entreprises
    ligne = _q(a["nom_base"], "SELECT current_user, (SELECT rolsuper FROM pg_roles WHERE rolname=current_user), "
                              "(SELECT rolcreatedb FROM pg_roles WHERE rolname=current_user), "
                              "(SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=current_database())")[0]
    assert ligne == (a["role"], False, False, a["role"])


def test_un_role_entreprise_ne_peut_pas_ouvrir_la_base_d_une_autre(deux_entreprises):
    a, b = deux_entreprises
    user_a, pwd_a = identifiants_entreprise(a["nom_base"])
    with pytest.raises(psycopg2.OperationalError) as err:
        connexion_directe(b["nom_base"], user_a, pwd_a)
    assert "permission denied" in str(err.value).lower()


def test_un_role_entreprise_ne_voit_pas_la_base_centrale(deux_entreprises):
    a, _ = deux_entreprises
    user_a, pwd_a = identifiants_entreprise(a["nom_base"])
    import os
    with pytest.raises(psycopg2.OperationalError):
        connexion_directe(os.getenv("DB_CENTRAL_NAME", "erp_db"), user_a, pwd_a)


def test_mot_de_passe_du_role_stocke_chiffre(deux_entreprises):
    a, _ = deux_entreprises
    role, secret = _central("SELECT db_role, db_secret FROM entreprise WHERE id=%s", (a["id"],), fetch=True)
    _, pwd = identifiants_entreprise(a["nom_base"])
    assert role == a["role"] and secret and pwd not in secret and len(pwd) >= 40


def test_provisioning_rejouable_sans_doublon_ni_rotation_du_mot_de_passe(deux_entreprises):
    a, _ = deux_entreprises
    avant = _central("SELECT db_secret FROM entreprise WHERE id=%s", (a["id"],), fetch=True)[0]
    nb_roles = _q(a["nom_base"], "SELECT count(*) FROM role")[0][0]
    nb_perm = _q(a["nom_base"], "SELECT count(*) FROM permission")[0][0]
    provisioning.provisionner_entreprise(a["nom_base"], "Admin Test", a["email"], "hash", a["id"])
    assert _central("SELECT db_secret FROM entreprise WHERE id=%s", (a["id"],), fetch=True)[0] == avant
    assert _q(a["nom_base"], "SELECT count(*) FROM role")[0][0] == nb_roles
    assert _q(a["nom_base"], "SELECT count(*) FROM permission")[0][0] == nb_perm
    assert _q(a["nom_base"], "SELECT count(*) FROM utilisateur")[0][0] == 1


def test_ddl_a_l_execution_fonctionne_avec_le_role_dedie(deux_entreprises):
    """Le backend cree certaines tables a la demande (IDP, support...) : le role dedie, proprietaire
    de sa base, doit pouvoir le faire."""
    a, _ = deux_entreprises
    c = connexion_directe(a["nom_base"])
    with c.cursor() as cur:
        cur.execute("CREATE TABLE IF NOT EXISTS test_ddl_runtime (id SERIAL PRIMARY KEY)")
        cur.execute("ALTER TABLE test_ddl_runtime ADD COLUMN IF NOT EXISTS x INT")
    c.commit(); c.close()


@pytest.mark.parametrize("mauvais", ['x"; DROP DATABASE erp_db; --', "Majuscule", "a" * 61, "", "espace x"])
def test_noms_de_base_dangereux_refuses(mauvais):
    with pytest.raises(ValueError):
        provisioning._verifier_nom_base(mauvais)
