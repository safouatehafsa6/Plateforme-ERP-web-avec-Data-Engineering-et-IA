"""Axe 3 - Periode d'essai et quotas : quota, consommation, expiration, administration."""
import threading
import uuid

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.routers import entreprises as routeur_entreprises
from app.security import essai
from tests.integration.conftest import MOT_DE_PASSE, _central


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def login(client, email):
    return client.post("/api/auth/login", json={"email": email, "motDePasse": MOT_DE_PASSE})


def auth(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture()
def ent(fabrique):
    """Une entreprise en essai neuve par test (quota 30, aucune date limite)."""
    e = fabrique.creer("Essai")
    _central("UPDATE abonnement SET essai_expire_le=NULL WHERE entreprise_id=%s", (e["id"],))
    return e


@pytest.fixture(scope="module")
def super_admin_token(client):
    h = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
    _central("INSERT INTO super_admin(nom,email,mot_de_passe) VALUES('Root','root3@it.test',%s) "
             "ON CONFLICT (email) DO UPDATE SET mot_de_passe=EXCLUDED.mot_de_passe", (h,))
    token = login(client, "root3@it.test").json()["token"]
    yield token
    _central("DELETE FROM super_admin WHERE email='root3@it.test'")


def test_parametres_par_defaut_et_configurables(monkeypatch):
    monkeypatch.delenv("ESSAI_CONNEXIONS_MAX", raising=False)
    monkeypatch.delenv("ESSAI_DUREE_JOURS", raising=False)
    assert essai.parametres_essai() == (30, 30)
    monkeypatch.setenv("ESSAI_CONNEXIONS_MAX", "50"); monkeypatch.setenv("ESSAI_DUREE_JOURS", "0")
    assert essai.parametres_essai() == (50, 0)
    monkeypatch.setenv("ESSAI_CONNEXIONS_MAX", "abc"); monkeypatch.setenv("ESSAI_DUREE_JOURS", "-4")
    assert essai.parametres_essai() == (30, 0)


def test_activation_applique_quota_et_expiration_configures(fabrique, monkeypatch):
    """Chemin reel d'inscription : activation -> provisioning (role dedie) -> essai parametre."""
    monkeypatch.setenv("ESSAI_CONNEXIONS_MAX", "7"); monkeypatch.setenv("ESSAI_DUREE_JOURS", "10")
    suffixe = uuid.uuid4().hex[:8]; nom_base = f"it_{suffixe}"; email = f"admin@{nom_base}.test"
    hash_mdp = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
    eid = _central("INSERT INTO entreprise(type_compte,nom,identifiant_unique,nom_base,statut,email_contact) "
                   "VALUES('entreprise',%s,%s,%s,'valide',%s) RETURNING id",
                   (f"Act {suffixe}", nom_base.upper(), nom_base, email), fetch=True)[0]
    _central("INSERT INTO abonnement(entreprise_id,type_plan,statut) VALUES(%s,'essai','en_attente')", (eid,))
    fabrique.creees.append({"id": eid, "nom_base": nom_base, "email": email, "role": "r_" + nom_base})
    monkeypatch.setattr(routeur_entreprises, "recuperer_admin_temporaire",
                        lambda _id: {"nom": "Admin", "email": email, "mot_de_passe_hash": hash_mdp})
    monkeypatch.setattr(routeur_entreprises, "email_verifie", lambda _id: True)
    monkeypatch.setattr(routeur_entreprises, "supprimer_admin_temporaire", lambda _id: None)
    rep = routeur_entreprises._activer_entreprise(eid, "test")
    assert rep["nomBase"] == nom_base
    st = essai.lire_statut_essai(eid)
    assert (st["maximum"], st["utilisees"], st["restantes"]) == (7, 0, 7)
    assert 9 <= st["joursRestants"] <= 10 and st["expireLe"]
    assert _central("SELECT db_role FROM entreprise WHERE id=%s", (eid,), fetch=True)[0] == "r_" + nom_base


def test_les_30_connexions_passent_la_31e_est_refusee_et_tout_est_trace(client, ent):
    for i in range(1, 31):
        r = login(client, ent["email"])
        assert r.status_code == 200, (i, r.text)
        assert r.json()["essai"]["utilisees"] == i and r.json()["essai"]["restantes"] == 30 - i
    r = login(client, ent["email"])
    assert r.status_code == 403
    assert r.json()["essaiEpuise"] is True and r.json()["essaiMotif"] == "quota"
    st = essai.lire_statut_essai(ent["id"])
    assert (st["utilisees"], st["restantes"], st["termine"], st["motif"]) == (30, 0, True, "quota")
    histo = essai.historique_essai(ent["id"], 100)
    assert len(histo) == 30 and histo[0]["numero"] == 30 and histo[-1]["numero"] == 1
    assert histo[0]["email"] == ent["email"] and histo[0]["typeCompte"] == "interne"


def test_un_mauvais_mot_de_passe_ne_consomme_pas_le_quota(client, ent):
    r = client.post("/api/auth/login", json={"email": ent["email"], "motDePasse": "Faux123!x"})
    assert r.status_code == 401
    assert essai.lire_statut_essai(ent["id"])["utilisees"] == 0


def test_le_jeton_emis_ne_reconsomme_pas_le_quota(client, ent):
    token = login(client, ent["email"]).json()["token"]
    for _ in range(5):
        assert client.get("/api/contexte", headers=auth(token)).status_code == 200
    assert essai.lire_statut_essai(ent["id"])["utilisees"] == 1


def test_concurrence_jamais_plus_que_le_maximum(ent):
    """Test deterministe : chaque connexion garde sa transaction ouverte 50 ms avant de valider.
    Sans verrou de ligne, toutes liraient le meme compteur et seraient autorisees (verifie par
    mutation : retirer FOR UPDATE de la fonction SQL fait echouer ce test)."""
    import os
    import time

    import psycopg2
    _central("UPDATE abonnement SET connexions_essai_max=5 WHERE entreprise_id=%s", (ent["id"],))
    resultats, barriere = [], threading.Barrier(25)

    def tentative():
        c = psycopg2.connect(host=os.getenv("DB_HOST", "localhost"), port=os.getenv("DB_PORT", "5432"),
                             user=os.getenv("DB_USER"), password=os.getenv("DB_PASSWORD"),
                             dbname=os.getenv("DB_CENTRAL_NAME", "erp_db"))
        try:
            barriere.wait()
            with c.cursor() as cur:
                cur.execute("SELECT autorise FROM consommer_connexion_essai(%s, 'x@y.z', 'interne')", (ent["id"],))
                resultats.append(cur.fetchone()[0])
                time.sleep(0.05)  # transaction toujours ouverte : force le chevauchement
            c.commit()
        finally:
            c.close()

    fils = [threading.Thread(target=tentative) for _ in range(25)]
    [f.start() for f in fils]; [f.join() for f in fils]
    assert len(resultats) == 25 and sum(resultats) == 5
    assert essai.lire_statut_essai(ent["id"])["utilisees"] == 5
    assert len(essai.historique_essai(ent["id"])) == 5


def test_expiration_par_date(client, ent):
    _central("UPDATE abonnement SET essai_expire_le = NOW() - INTERVAL '1 hour' WHERE entreprise_id=%s", (ent["id"],))
    r = login(client, ent["email"])
    assert r.status_code == 403 and r.json()["essaiMotif"] == "expire"
    st = essai.lire_statut_essai(ent["id"])
    assert st["termine"] and st["motif"] == "expire" and st["joursRestants"] == 0
    assert st["utilisees"] == 0  # un refus ne consomme rien


def test_super_admin_prolonge_apres_epuisement(client, ent, super_admin_token):
    _central("UPDATE abonnement SET connexions_essai_utilisees=30 WHERE entreprise_id=%s", (ent["id"],))
    assert login(client, ent["email"]).status_code == 403
    r = client.post(f"/api/admin/entreprises/{ent['id']}/essai/prolonger", json={"connexions": 10},
                    headers=auth(super_admin_token))
    assert r.status_code == 200 and r.json()["essai"]["maximum"] == 40 and r.json()["essai"]["restantes"] == 10
    assert login(client, ent["email"]).status_code == 200


def test_prolongation_de_jours_repart_de_maintenant_si_expire(client, ent, super_admin_token):
    _central("UPDATE abonnement SET essai_expire_le = NOW() - INTERVAL '5 days' WHERE entreprise_id=%s", (ent["id"],))
    r = client.post(f"/api/admin/entreprises/{ent['id']}/essai/prolonger", json={"jours": 7},
                    headers=auth(super_admin_token))
    assert r.status_code == 200 and 6 <= r.json()["essai"]["joursRestants"] <= 7
    assert login(client, ent["email"]).status_code == 200


def test_reinitialisation_remet_le_compteur_a_zero(client, ent, super_admin_token):
    _central("UPDATE abonnement SET connexions_essai_utilisees=30 WHERE entreprise_id=%s", (ent["id"],))
    r = client.post(f"/api/admin/entreprises/{ent['id']}/essai/reinitialiser", headers=auth(super_admin_token))
    assert r.status_code == 200 and r.json()["essai"]["utilisees"] == 0
    assert login(client, ent["email"]).status_code == 200


def test_conversion_en_abonnement_payant_supprime_toute_limite(client, ent, super_admin_token):
    _central("UPDATE abonnement SET connexions_essai_utilisees=30 WHERE entreprise_id=%s", (ent["id"],))
    r = client.post(f"/api/admin/entreprises/{ent['id']}/essai/convertir", json={"plan": "standard"},
                    headers=auth(super_admin_token))
    assert r.status_code == 200 and r.json() == {"plan": "standard", "essai": None}
    for _ in range(35):
        assert login(client, ent["email"]).status_code == 200
    assert essai.lire_statut_essai(ent["id"]) is None


def test_actions_admin_refusees_aux_non_super_admin_et_entrees_invalides(client, ent, super_admin_token):
    token = login(client, ent["email"]).json()["token"]
    for chemin, corps in (("prolonger", {"connexions": 99}), ("reinitialiser", None), ("convertir", {"plan": "standard"})):
        r = client.post(f"/api/admin/entreprises/{ent['id']}/essai/{chemin}", json=corps, headers=auth(token))
        assert r.status_code in (401, 403), chemin
    assert client.get(f"/api/admin/entreprises/{ent['id']}/essai", headers=auth(token)).status_code in (401, 403)
    h = auth(super_admin_token)
    assert client.post(f"/api/admin/entreprises/{ent['id']}/essai/prolonger", json={}, headers=h).status_code == 400
    assert client.post(f"/api/admin/entreprises/{ent['id']}/essai/convertir", json={"plan": "gratuit"}, headers=h).status_code == 400
    assert client.post(f"/api/admin/entreprises/{ent['id']}/essai/prolonger", json={"connexions": -1}, headers=h).status_code == 422
    suivi = client.get(f"/api/admin/entreprises/{ent['id']}/essai", headers=h).json()
    assert suivi["essai"]["maximum"] == 30 and isinstance(suivi["historique"], list)
