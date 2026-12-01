"""Securite - controle d'acces reel : utilisateur SANS droit et compte EXTERNE (portail) face aux routes metier."""
import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import provisioning
from tests.integration.conftest import MOT_DE_PASSE, connexion_directe

ROUTES_METIER = [
    "/api/clients", "/api/fournisseurs", "/api/stock", "/api/ventes/factures", "/api/ventes/commandes",
    "/api/ventes/devis", "/api/achats/bons-commande", "/api/achats/demandes", "/api/comptabilite/synthese",
    "/api/prospects", "/api/idp/documents", "/api/calculs", "/api/calculs/regles-metier",
    "/api/assistant/documents", "/api/transferts/formats", "/api/utilisateurs", "/api/roles",
]


@pytest.fixture(scope="module")
def ctx(fabrique):
    e = fabrique.creer("Secu")
    hash_mdp = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
    mail_nd, mail_ext = f"sansdroit@{e['nom_base']}.test", f"portail@{e['nom_base']}.test"
    c = connexion_directe(e["nom_base"])
    with c.cursor() as cur:
        cur.execute("INSERT INTO role(nom) VALUES('Sans droit') RETURNING id")
        rid = cur.fetchone()[0]
        cur.execute("INSERT INTO utilisateur(nom,prenom,email,mot_de_passe,role_id) VALUES('No','Body',%s,%s,%s)", (mail_nd, hash_mdp, rid))
        cur.execute("INSERT INTO client(nom,email) VALUES('Client Portail',%s) RETURNING id", (mail_ext,))
        cid = cur.fetchone()[0]
        cur.execute("INSERT INTO utilisateur_externe(client_id,email,mot_de_passe,mot_de_passe_a_changer) VALUES(%s,%s,%s,false)", (cid, mail_ext, hash_mdp))
    c.commit(); c.close()
    provisioning.indexer_compte_central(mail_nd, e["id"], e["nom_base"])
    provisioning.indexer_compte_central(mail_ext, e["id"], e["nom_base"], "externe")
    with TestClient(app) as cl:
        def jeton(email):
            r = cl.post("/api/auth/login", json={"email": email, "motDePasse": MOT_DE_PASSE})
            assert r.status_code == 200, r.text
            return {"Authorization": "Bearer " + r.json()["token"]}
        yield {"client": cl, "admin": jeton(e["email"]), "sans_droit": jeton(mail_nd), "externe": jeton(mail_ext)}


@pytest.mark.parametrize("route", ROUTES_METIER)
def test_admin_acces_et_utilisateur_sans_droit_refuse(ctx, route):
    assert ctx["client"].get(route, headers=ctx["admin"]).status_code == 200
    assert ctx["client"].get(route, headers=ctx["sans_droit"]).status_code == 403


@pytest.mark.parametrize("route", ROUTES_METIER)
def test_compte_externe_du_portail_refuse_sur_les_routes_internes(ctx, route):
    assert ctx["client"].get(route, headers=ctx["externe"]).status_code == 403


def test_sans_jeton_ou_jeton_invalide_refuse(ctx):
    for route in ROUTES_METIER:
        assert ctx["client"].get(route).status_code in (401, 403)
        assert ctx["client"].get(route, headers={"Authorization": "Bearer abc.def.ghi"}).status_code == 401


def test_export_reserve_a_l_administrateur(ctx):
    assert ctx["client"].get("/api/transferts/export/client?format=csv", headers=ctx["sans_droit"]).status_code == 403
    assert ctx["client"].get("/api/transferts/export/client?format=csv", headers=ctx["externe"]).status_code == 403
    assert ctx["client"].get("/api/transferts/export/client?format=csv", headers=ctx["admin"]).status_code == 200


def test_fonctions_personnelles_restent_accessibles_mais_cloisonnees(ctx):
    for route in ("/api/notifications", "/api/support/demandes", "/api/sessions"):
        assert ctx["client"].get(route, headers=ctx["sans_droit"]).status_code == 200
