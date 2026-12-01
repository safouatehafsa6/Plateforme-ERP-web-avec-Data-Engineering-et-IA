"""Import guide (apercu -> execution) : preuves sur PostgreSQL reel via l'API."""
import io
import json

import pytest
from fastapi.testclient import TestClient

from app.main import app
from tests.integration.conftest import MOT_DE_PASSE, connexion_directe


@pytest.fixture(scope="module")
def env(fabrique):
    e = fabrique.creer("Imp")
    with TestClient(app) as cl:
        r = cl.post("/api/auth/login", json={"email": e["email"], "motDePasse": MOT_DE_PASSE})
        assert r.status_code == 200, r.text
        yield {"cl": cl, "h": {"Authorization": "Bearer " + r.json()["token"]}, "e": e}


def sql(env, requete, args=()):
    c = connexion_directe(env["e"]["nom_base"])
    try:
        with c.cursor() as cur:
            cur.execute(requete, args)
            res = cur.fetchall() if cur.description else None
        c.commit()
        return res
    finally:
        c.close()


def compter(env, table):
    return sql(env, f"SELECT count(*) FROM {table}")[0][0]


def envoyer(env, chemin, contenu, nom="f.csv", **champs):
    return env["cl"].post(f"/api/transferts/import/{chemin}", headers=env["h"],
                          files={"fichier": (nom, contenu)}, data=champs)


CLIENTS_FR = ("Nom complet;Courriel;Tél\n"
              "Élodie Alaoui;elodie@x.ma;0612345678\n"
              "Karim Benali;karim@x.ma;0600000000\n"
              "Doublon Fichier;elodie@x.ma;0611111111\n"
              "Déjà Existant;existant@x.ma;0699999999\n").encode("cp1252")


@pytest.fixture()
def clients_propres(env):
    sql(env, "DELETE FROM client")
    sql(env, "INSERT INTO client(nom,email,telephone) VALUES ('Existant Ancien','existant@x.ma','0500000000')")


def test_apercu_ne_modifie_rien_et_detecte_format_mapping_doublons(env, clients_propres):
    avant = compter(env, "client")
    r = envoyer(env, "client/apercu", CLIENTS_FR)
    assert r.status_code == 200, r.text
    rap = r.json()
    assert rap["format"] == "csv" and rap["lignes_total"] == 4 and rap["nb_erreurs"] == 0 and rap["pret"] is True
    assert rap["mapping"] == {"Nom complet": "nom", "Courriel": "email", "Tél": "telephone"}
    assert rap["apercu"][0]["nom"] == "Élodie Alaoui"  # accents Windows-1252 correctement lus
    types = {(d["ligne"], d["type"]) for d in rap["doublons"]}
    assert types == {(3, "fichier"), (4, "base")}
    assert next(d for d in rap["doublons"] if d["type"] == "base")["id_existant"] >= 1
    assert compter(env, "client") == avant  # AUCUNE ecriture


def test_execution_doublons_ignores(env, clients_propres):
    r = envoyer(env, "client/executer", CLIENTS_FR, doublons="ignorer")
    assert r.status_code == 200, r.text
    assert (r.json()["importees"], r.json()["ignorees"], r.json()["rejetees"]) == (2, 2, 0)
    assert compter(env, "client") == 3
    assert sql(env, "SELECT telephone FROM client WHERE email='existant@x.ma'")[0][0] == "0500000000"  # inchange


def test_execution_mise_a_jour_des_doublons_de_la_base(env, clients_propres):
    r = envoyer(env, "client/executer", CLIENTS_FR, doublons="mettre_a_jour")
    assert r.status_code == 200, r.text
    assert (r.json()["importees"], r.json()["mises_a_jour"], r.json()["ignorees"]) == (2, 1, 1)
    assert sql(env, "SELECT nom, telephone FROM client WHERE email='existant@x.ma'")[0] == ("Déjà Existant", "0699999999")
    assert compter(env, "client") == 3


def test_doublons_refuses_en_mode_strict_rien_n_est_ecrit(env, clients_propres):
    r = envoyer(env, "client/executer", CLIENTS_FR, doublons="refuser")
    assert r.status_code == 422
    assert "Aucune ligne n'a ete integree" in r.json()["message"]
    assert {e["ligne"] for e in r.json()["rapport"]["erreurs"]} == {3, 4}
    assert compter(env, "client") == 1


PRODUITS = ("reference,nom,prix_unitaire,stock_actuel\n"
            "R1,Stylo,12.5,10\n"
            "R2,Cahier,abc,5\n"
            ",Sans reference,3,1\n"
            "R4,Classeur,\"1 250,50\",x\n"
            "R5,Gomme,2,7\n")


@pytest.fixture()
def produits_propres(env):
    sql(env, "DELETE FROM produit")


def test_rapport_d_erreurs_ligne_par_ligne_avec_toutes_les_anomalies(env, produits_propres):
    rap = envoyer(env, "produit/apercu", PRODUITS.encode()).json()
    assert rap["pret"] is False and rap["lignes_total"] == 5 and rap["lignes_valides"] == 2
    erreurs = {(e["ligne"], e["colonne"]) for e in rap["erreurs"]}
    assert erreurs == {(2, "prix_unitaire"), (3, "reference"), (4, "stock_actuel")}
    assert next(e for e in rap["erreurs"] if e["ligne"] == 2)["valeur"] == "abc"


def test_mode_strict_tout_ou_rien(env, produits_propres):
    r = envoyer(env, "produit/executer", PRODUITS.encode(), erreurs="strict")
    assert r.status_code == 422 and r.json()["rapport"]["nb_erreurs"] == 3
    assert compter(env, "produit") == 0


def test_mode_partiel_importe_les_lignes_valides_et_rapporte_le_reste(env, produits_propres):
    r = envoyer(env, "produit/executer", PRODUITS.encode(), erreurs="partiel")
    assert r.status_code == 200, r.text
    assert (r.json()["importees"], r.json()["rejetees"]) == (2, 3)
    assert {x[0] for x in sql(env, "SELECT reference FROM produit")} == {"R1", "R5"}


def test_reference_produit_deja_existante_n_est_plus_une_erreur_500(env, produits_propres):
    sql(env, "INSERT INTO produit(reference,nom,prix_unitaire) VALUES ('R1','Ancien',1)")
    contenu = "reference,nom,prix_unitaire\nR1,Nouveau,2\nR9,Autre,3\n"
    rap = envoyer(env, "produit/apercu", contenu.encode()).json()
    assert [(d["ligne"], d["type"]) for d in rap["doublons"]] == [(1, "base")]
    r = envoyer(env, "produit/executer", contenu.encode(), doublons="mettre_a_jour")
    assert r.status_code == 200 and (r.json()["importees"], r.json()["mises_a_jour"]) == (1, 1)
    assert sql(env, "SELECT nom, prix_unitaire FROM produit WHERE reference='R1'")[0][0] == "Nouveau"


def test_mapping_manuel_prioritaire(env, clients_propres):
    contenu = "Societe,Contact mail,Info\nACME,acme@x.ma,zzz\n"
    mapping = json.dumps({"Societe": "nom", "Contact mail": "email", "Info": "adresse"})
    rap = envoyer(env, "client/apercu", contenu.encode(), mapping=mapping).json()
    assert rap["mapping"] == {"Societe": "nom", "Contact mail": "email", "Info": "adresse"}
    r = envoyer(env, "client/executer", contenu.encode(), mapping=mapping)
    assert r.status_code == 200
    assert sql(env, "SELECT adresse FROM client WHERE email='acme@x.ma'")[0][0] == "zzz"


def test_colonne_obligatoire_non_associee_refusee(env, produits_propres):
    contenu = "reference,nom\nR1,Stylo\n"  # prix_unitaire (obligatoire) absent
    rap = envoyer(env, "produit/apercu", contenu.encode()).json()
    assert rap["colonnes_obligatoires_manquantes"] == ["prix_unitaire"] and rap["pret"] is False
    r = envoyer(env, "produit/executer", contenu.encode())
    assert r.status_code == 422 and "prix_unitaire" in r.json()["message"]


def test_xlsx_et_extension_trompeuse(env, clients_propres):
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append(["nom", "email"]); ws.append(["Via Excel", "excel@x.ma"])
    b = io.BytesIO(); wb.save(b)
    r = envoyer(env, "client/executer", b.getvalue(), nom="clients.csv")  # contenu XLSX, extension .csv
    assert r.status_code == 200, r.text
    assert r.json()["format"] == "xlsx" and "ne correspond pas" in r.json()["avertissement"]
    assert sql(env, "SELECT 1 FROM client WHERE email='excel@x.ma'")


def test_json_xml_yaml(env, clients_propres):
    assert envoyer(env, "client/executer", json.dumps([{"nom": "J", "email": "j@x.ma"}]).encode(), nom="a.json").status_code == 200
    assert envoyer(env, "client/executer", b"<rows><row><nom>X</nom><email>x@x.ma</email></row></rows>", nom="a.xml").status_code == 200
    assert envoyer(env, "client/executer", b"- nom: Y\n  email: y@x.ma\n", nom="a.yaml").status_code == 200
    assert {r[0] for r in sql(env, "SELECT email FROM client")} >= {"j@x.ma", "x@x.ma", "y@x.ma"}


def test_pdf_image_et_formats_techniques_refuses_avec_explication(env):
    for contenu, nom, mot in ((b"%PDF-1.4 xxx", "a.pdf", "IDP"), (b"\x89PNG\r\n\x1a\nxx", "a.png", "IDP"), (b"abc", "a.bak", ".bak")):
        r = envoyer(env, "client/apercu", contenu, nom=nom)
        assert r.status_code == 422 and mot in r.json()["detail"], (nom, r.text)


def test_securite_table_interdite_mapping_hostile_taille_et_acces(env, clients_propres):
    assert envoyer(env, "utilisateur/apercu", b"nom\nx\n").status_code == 403  # mots de passe : jamais importables
    assert envoyer(env, "client/apercu", b"nom\nx\n", mapping=json.dumps({"nom": "id; DROP TABLE client"})).status_code == 422
    assert envoyer(env, "client/apercu", b"nom\nx\n", mapping="pas du json").status_code == 422
    assert envoyer(env, "client/apercu", b"nom\nx\n", mapping=json.dumps({"inconnue": "nom"})).status_code == 422
    assert envoyer(env, "client/apercu", b"a" * (26 * 1024 * 1024)).status_code == 413
    lignes = "nom\n" + "x\n" * 10001
    assert envoyer(env, "client/apercu", lignes.encode()).status_code == 422
    sans_jeton = env["cl"].post("/api/transferts/import/client/executer", files={"fichier": ("a.csv", b"nom\nx\n")})
    assert sans_jeton.status_code in (401, 403)
    assert compter(env, "client") == 1


def test_en_tete_malicieux_est_traite_comme_donnee(env, clients_propres):
    contenu = "nom,\"'; DROP TABLE client; --\"\nSafe,boom\n"
    r = envoyer(env, "client/executer", contenu.encode())
    assert r.status_code == 200 and r.json()["importees"] == 1
    assert compter(env, "client") == 2


def test_import_est_journalise(env, clients_propres):
    envoyer(env, "client/executer", b"nom\nTrace\n")
    from tests.integration.conftest import _central
    n = _central("SELECT count(*) FROM evenement_securite WHERE type_evenement='import_donnees' AND entreprise_id::text=%s",
                 (str(env["e"]["id"]),), fetch=True)[0]
    assert n >= 1
