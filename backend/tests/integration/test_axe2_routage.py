"""Axe 2 - Routage dynamique : identification de l'entreprise apres login, selection de SA base,
chargement des droits et parametres. Vrais appels HTTP, vrai PostgreSQL."""
import base64
import json
import uuid

import bcrypt
import jwt as pyjwt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import provisioning
from tests.integration.conftest import MOT_DE_PASSE, _central, connexion_directe


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:  # declenche les evenements de demarrage (schemas)
        yield c


def login(client, email, mdp=MOT_DE_PASSE):
    return client.post("/api/auth/login", json={"email": email, "motDePasse": mdp})


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def charge(token):
    return json.loads(base64.urlsafe_b64decode(token.split(".")[1] + "=="))


@pytest.fixture(scope="module")
def tokens(client, deux_entreprises):
    a, b = deux_entreprises
    ra, rb = login(client, a["email"]), login(client, b["email"])
    assert ra.status_code == 200, ra.text
    assert rb.status_code == 200, rb.text
    return ra.json()["token"], rb.json()["token"]


def test_le_jeton_porte_l_entreprise_et_sa_base_sans_saisie_utilisateur(deux_entreprises, tokens):
    a, b = deux_entreprises
    ca, cb = charge(tokens[0]), charge(tokens[1])
    assert (ca["entrepriseId"], ca["nomBase"]) == (a["id"], a["nom_base"])
    assert (cb["entrepriseId"], cb["nomBase"]) == (b["id"], b["nom_base"])
    assert ca["type"] == "interne" and ca["role"] == "Admin"


def test_contexte_charge_roles_permissions_et_parametres_de_la_bonne_entreprise(client, deux_entreprises, tokens):
    a, b = deux_entreprises
    rep = client.get("/api/contexte", headers=auth(tokens[0]))
    assert rep.status_code == 200, rep.text
    ctx = rep.json()
    assert ctx["profil"] == "interne" and ctx["estAdmin"] is True
    assert ctx["entreprise"]["id"] == a["id"]
    assert ctx["utilisateur"]["email"] == a["email"] and ctx["utilisateur"]["role"] == "Admin"
    assert set(ctx["permissions"]["ventes"]) == {"consulter", "creer", "modifier", "supprimer", "valider", "exporter"}
    assert ctx["parametres"]["devise"] == "MAD" and ctx["parametres"]["fuseau_horaire"] == "Africa/Casablanca"
    assert ctx["abonnement"]["plan"] == "essai" and ctx["abonnement"]["essai"]["maximum"] == 30
    brut = json.dumps(ctx)  # pas de fuite d'infrastructure (nom de base, role PostgreSQL)
    assert "nomBase" not in brut and "db_role" not in brut and a["role"] not in brut
    assert client.get("/api/contexte", headers=auth(tokens[1])).json()["entreprise"]["id"] == b["id"]


def test_parametres_propres_a_chaque_entreprise(client, deux_entreprises, tokens):
    a, b = deux_entreprises
    c = connexion_directe(a["nom_base"])
    with c.cursor() as cur:
        cur.execute("UPDATE parametre_entreprise SET valeur='EUR' WHERE cle='devise'")
    c.commit(); c.close()
    assert client.get("/api/contexte", headers=auth(tokens[0])).json()["parametres"]["devise"] == "EUR"
    assert client.get("/api/contexte", headers=auth(tokens[1])).json()["parametres"]["devise"] == "MAD"


def test_collaborateur_avec_role_limite_recoit_uniquement_ses_permissions(client, deux_entreprises):
    a, _ = deux_entreprises
    email = "commercial@" + a["nom_base"] + ".test"
    c = connexion_directe(a["nom_base"])
    with c.cursor() as cur:
        cur.execute("SELECT id FROM role WHERE nom='Responsable Commercial'")
        rid = cur.fetchone()[0]
        h = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
        cur.execute("INSERT INTO utilisateur(nom,prenom,email,mot_de_passe,role_id) VALUES('Com','Marie',%s,%s,%s)", (email, h, rid))
    c.commit(); c.close()
    provisioning.indexer_compte_central(email, a["id"], a["nom_base"])
    rep = login(client, email)
    assert rep.status_code == 200, rep.text
    ctx = client.get("/api/contexte", headers=auth(rep.json()["token"])).json()
    assert ctx["estAdmin"] is False and ctx["utilisateur"]["role"] == "Responsable Commercial"
    assert "supprimer" not in ctx["permissions"]["ventes"]
    assert "consulter" in ctx["permissions"]["ventes"]
    assert "comptabilite" not in ctx["permissions"]  # aucun droit => module absent


def test_cloisonnement_api_une_entreprise_ne_voit_pas_les_clients_de_l_autre(client, deux_entreprises, tokens):
    c = connexion_directe(deux_entreprises[0]["nom_base"])
    with c.cursor() as cur:
        cur.execute("INSERT INTO client(nom,email) VALUES('Client Visible Alpha','va@alpha.test') ON CONFLICT DO NOTHING")
    c.commit(); c.close()
    ra = client.get("/api/clients", headers=auth(tokens[0]))
    rb = client.get("/api/clients", headers=auth(tokens[1]))
    assert ra.status_code == 200 and rb.status_code == 200, (ra.text, rb.text)
    assert "Client Visible Alpha" in ra.text
    assert "Client Visible Alpha" not in rb.text


def test_jeton_falsifie_pour_viser_une_autre_entreprise_est_refuse(client, deux_entreprises, tokens):
    a, b = deux_entreprises
    en_tete, corps, signature = tokens[0].split(".")
    pirate = charge(tokens[0]); pirate["nomBase"] = b["nom_base"]; pirate["entrepriseId"] = b["id"]
    corps_pirate = base64.urlsafe_b64encode(json.dumps(pirate).encode()).decode().rstrip("=")
    rep = client.get("/api/contexte", headers=auth(f"{en_tete}.{corps_pirate}.{signature}"))
    assert rep.status_code == 401


def test_jeton_signe_mais_base_incoherente_avec_l_index_central_est_refuse(client, deux_entreprises, tokens):
    """Cas defense en profondeur : meme un jeton valide ne peut pas viser une base qui n'est pas
    celle enregistree pour son entreprise."""
    a, b = deux_entreprises
    from app.main import app as application
    from app.security.auth_dependency import utilisateur_connecte
    application.dependency_overrides[utilisateur_connecte] = lambda: {
        "id": 1, "email": a["email"], "type": "interne", "role": "Admin",
        "entrepriseId": a["id"], "nomBase": b["nom_base"]}
    try:
        rep = client.get("/api/contexte")
    finally:
        application.dependency_overrides.pop(utilisateur_connecte, None)
    assert rep.status_code == 403


def test_abonnement_suspendu_bloque_login_et_contexte(client, deux_entreprises, tokens):
    a, _ = deux_entreprises
    _central("UPDATE abonnement SET statut='suspendu' WHERE entreprise_id=%s", (a["id"],))
    try:
        assert client.get("/api/contexte", headers=auth(tokens[0])).status_code == 403
        assert login(client, a["email"]).status_code == 403
    finally:
        _central("UPDATE abonnement SET statut='actif' WHERE entreprise_id=%s", (a["id"],))
    assert client.get("/api/contexte", headers=auth(tokens[0])).status_code == 200


def test_email_inconnu_et_mauvais_mot_de_passe_meme_reponse(client, deux_entreprises):
    a, _ = deux_entreprises
    r1 = login(client, f"inconnu-{uuid.uuid4().hex[:8]}@it.test")  # unique : evite le cumul d'echecs anti-force-brute
    r2 = login(client, a["email"], "MauvaisMdp1!")
    assert r1.status_code == r2.status_code == 401
    assert r1.json()["message"] == r2.json()["message"]


def test_super_admin_obtient_un_contexte_plateforme_sans_base_entreprise(client):
    h = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
    _central("INSERT INTO super_admin(nom,email,mot_de_passe) VALUES('Root','root@it.test',%s) ON CONFLICT (email) DO UPDATE SET mot_de_passe=EXCLUDED.mot_de_passe", (h,))
    try:
        rep = login(client, "root@it.test")
        assert rep.status_code == 200, rep.text
        assert "nomBase" not in charge(rep.json()["token"])
        ctx = client.get("/api/contexte", headers=auth(rep.json()["token"])).json()
        assert ctx["profil"] == "plateforme"
    finally:
        _central("DELETE FROM super_admin WHERE email='root@it.test'")


def test_deux_entreprises_ne_peuvent_pas_partager_le_meme_email(deux_entreprises):
    a, b = deux_entreprises
    assert provisioning.email_disponible_pour(a["email"], b["id"]) is False
    with pytest.raises(provisioning.CompteDejaIndexeError):
        provisioning.indexer_compte_central(a["email"], b["id"], b["nom_base"])
