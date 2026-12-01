"""Import guide (apercu puis execution) sur PostgreSQL reel, via l'API."""
import io
import json

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import provisioning
from tests.integration.conftest import MOT_DE_PASSE, connexion_directe


@pytest.fixture(scope="module")
def ctx(fabrique):
    e = fabrique.creer("Imp")
    mail = f"sansdroit@{e['nom_base']}.test"
    h = bcrypt.hashpw(MOT_DE_PASSE.encode(), bcrypt.gensalt(rounds=4)).decode()
    c = connexion_directe(e["nom_base"])
    with c.cursor() as cur:
        cur.execute("INSERT INTO role(nom) VALUES('Sans droit') RETURNING id"); rid = cur.fetchone()[0]
        cur.execute("INSERT INTO utilisateur(nom,prenom,email,mot_de_passe,role_id) VALUES('No','Body',%s,%s,%s)", (mail, h, rid))
    c.commit(); c.close()
    provisioning.indexer_compte_central(mail, e["id"], e["nom_base"])
    with TestClient(app) as cl:
        def jeton(m):
            r = cl.post("/api/auth/login", json={"email": m, "motDePasse": MOT_DE_PASSE}); assert r.status_code == 200, r.text
            return {"Authorization": "Bearer " + r.json()["token"]}
        yield {"cl": cl, "admin": jeton(e["email"]), "sans_droit": jeton(mail), "base": e["nom_base"]}


def sql(ctx, requete, args=()):
    c = connexion_directe(ctx["base"])
    try:
        with c.cursor() as cur:
            cur.execute(requete, args)
            r = cur.fetchall() if cur.description else None
        c.commit(); return r
    finally:
        c.close()


def csv_bytes(texte, enc="utf-8"):
    return texte.encode(enc)


def post(ctx, chemin, contenu, nom="f.csv", acteur="admin", **form):
    return ctx["cl"].post(f"/api/transferts/import/{chemin}", headers=ctx[acteur],
                          files={"fichier": (nom, contenu)}, data={k: v for k, v in form.items() if v is not None})


@pytest.fixture(autouse=True)
def vider(ctx):
    sql(ctx, "DELETE FROM client"); sql(ctx, "DELETE FROM produit")


def test_apercu_ne_modifie_rien_et_detecte_format_mapping_et_doublons_en_base(ctx):
    sql(ctx, "INSERT INTO client(nom,email) VALUES('Existant','deja@x.ma')")
    contenu = csv_bytes("Nom Complet;E-mail;Tel\nAli;ali@x.ma;0600000001\nExistant bis;DEJA@x.ma;0600000002\nSara;sara@x.ma;0600000003\n", "cp1252")
    r = post(ctx, "client/apercu", contenu, "clients.csv")
    assert r.status_code == 200, r.text
    rap = r.json()
    assert rap["format"] == "csv" and rap["lignes_total"] == 3 and rap["pret"] is True
    assert rap["mapping"] == {"Nom Complet": "nom", "E-mail": "email", "Tel": "telephone"}
    assert rap["nb_doublons"] == 1 and rap["doublons"][0]["type"] == "base" and rap["doublons"][0]["ligne"] == 2
    assert sql(ctx, "SELECT count(*) FROM client")[0][0] == 1  # aucune ecriture


def test_doublons_dans_le_fichier_detectes(ctx):
    r = post(ctx, "client/apercu", csv_bytes("nom,email\nA,a@x.ma\nB,A@X.MA\nC,c@x.ma\n"))
    rap = r.json()
    assert rap["nb_doublons"] == 1 and rap["doublons"][0] == {"ligne": 2, "type": "fichier", "cle": {"email": "a@x.ma"}, "meme_que_ligne": 1}


def test_erreurs_ligne_par_ligne_toutes_listees_pas_seulement_la_premiere(ctx):
    r = post(ctx, "produit/apercu", csv_bytes("reference,nom,prix_unitaire,stock_actuel\nP1,Stylo,abc,5\nP2,,12,x\nP3,Cahier,3,1\n"))
    rap = r.json()
    assert rap["pret"] is False and rap["lignes_valides"] == 1 and rap["nb_erreurs"] == 3
    assert {(e["ligne"], e["colonne"]) for e in rap["erreurs"]} == {(1, "prix_unitaire"), (2, "nom"), (2, "stock_actuel")}


def test_colonne_obligatoire_non_associee_bloque(ctx):
    rap = post(ctx, "produit/apercu", csv_bytes("reference,prix_unitaire\nP1,5\n")).json()
    assert rap["colonnes_obligatoires_manquantes"] == ["nom"] and rap["pret"] is False
    r = post(ctx, "produit/executer", csv_bytes("reference,prix_unitaire\nP1,5\n"))
    assert r.status_code == 422 and "nom" in r.json()["message"]


def test_mapping_manuel_remplace_la_suggestion(ctx):
    contenu = csv_bytes("Societe;Contact\nACME;acme@x.ma\n")
    mapping = json.dumps({"Societe": "nom", "Contact": "email"})
    r = post(ctx, "client/executer", contenu, mapping=mapping)
    assert r.status_code == 200 and r.json()["importees"] == 1
    assert sql(ctx, "SELECT nom,email FROM client") == [("ACME", "acme@x.ma")]
    r = post(ctx, "client/apercu", contenu, mapping=json.dumps({"Societe": "id"}))
    assert r.status_code == 422 and "interdite" in r.text
    assert post(ctx, "client/apercu", contenu, mapping="pas du json").status_code == 422


def test_import_ignore_les_doublons_par_defaut_et_evite_de_dupliquer(ctx):
    sql(ctx, "INSERT INTO client(nom,email) VALUES('Existant','deja@x.ma')")
    r = post(ctx, "client/executer", csv_bytes("nom,email\nExistant,deja@x.ma\nNeuf,neuf@x.ma\nNeuf2,neuf@x.ma\n"))
    assert r.status_code == 200, r.text
    assert (r.json()["importees"], r.json()["ignorees"], r.json()["mises_a_jour"]) == (1, 2, 0)
    assert sql(ctx, "SELECT count(*) FROM client")[0][0] == 2


def test_mode_mettre_a_jour_modifie_la_ligne_existante(ctx):
    sql(ctx, "INSERT INTO client(nom,email,telephone) VALUES('Ancien nom','deja@x.ma','0')")
    r = post(ctx, "client/executer", csv_bytes("nom,email,telephone\nNouveau nom,deja@x.ma,0612\n"), doublons="mettre_a_jour")
    assert r.json()["mises_a_jour"] == 1 and r.json()["importees"] == 0
    assert sql(ctx, "SELECT nom,telephone FROM client WHERE email='deja@x.ma'") == [("Nouveau nom", "0612")]


def test_mode_refuser_annule_tout_en_cas_de_doublon(ctx):
    sql(ctx, "INSERT INTO client(nom,email) VALUES('Existant','deja@x.ma')")
    r = post(ctx, "client/executer", csv_bytes("nom,email\nNeuf,neuf@x.ma\nExistant,deja@x.ma\n"), doublons="refuser")
    assert r.status_code == 422 and sql(ctx, "SELECT count(*) FROM client")[0][0] == 1


def test_mode_strict_tout_ou_rien(ctx):
    r = post(ctx, "produit/executer", csv_bytes("reference,nom,prix_unitaire\nP1,Stylo,5\nP2,Cahier,abc\n"))
    assert r.status_code == 422 and r.json()["rapport"]["nb_erreurs"] == 1
    assert sql(ctx, "SELECT count(*) FROM produit")[0][0] == 0  # la ligne valide n'est pas integree


def test_mode_partiel_integre_les_lignes_valides_et_rapporte_le_reste(ctx):
    r = post(ctx, "produit/executer", csv_bytes("reference,nom,prix_unitaire\nP1,Stylo,5\nP2,Cahier,abc\nP3,Regle,2,5\n"), erreurs="partiel")
    assert r.status_code == 200, r.text
    # ligne 2 : prix illisible ; ligne 3 : "2,5" non protege dans un CSV a virgules = champ en trop (jamais tronque en silence)
    assert r.json()["importees"] == 1 and r.json()["rejetees"] == 2
    assert {e["ligne"] for e in r.json()["erreurs"]} == {2, 3}
    assert "plus de champs" in [e for e in r.json()["erreurs"] if e["ligne"] == 3][0]["message"]
    assert sql(ctx, "SELECT reference FROM produit") == [("P1",)]


def test_reference_produit_en_double_ne_provoque_plus_d_erreur_base(ctx):
    sql(ctx, "INSERT INTO produit(reference,nom,prix_unitaire) VALUES('P1','Stylo',5)")
    r = post(ctx, "produit/executer", csv_bytes("reference,nom,prix_unitaire\nP1,Autre,9\nP2,Gomme,1\n"))
    assert r.status_code == 200 and (r.json()["ignorees"], r.json()["importees"]) == (1, 1)
    r = post(ctx, "produit/executer", csv_bytes("reference,nom,prix_unitaire\nP1,Autre,9\n"), doublons="mettre_a_jour")
    assert sql(ctx, "SELECT nom,prix_unitaire FROM produit WHERE reference='P1'")[0][0] == "Autre"


def test_formats_json_xlsx_et_xls_importes_via_detection(ctx):
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active; ws.append(["nom", "email"]); ws.append(["Xl", "xl@x.ma"])
    b = io.BytesIO(); wb.save(b)
    assert post(ctx, "client/executer", b.getvalue(), "donnees.dat").json()["format"] == "xlsx"
    assert post(ctx, "client/executer", json.dumps([{"nom": "Js", "email": "js@x.ma"}]).encode(), "d.txt").json()["format"] == "json"
    assert sql(ctx, "SELECT count(*) FROM client")[0][0] == 2


def test_fichiers_non_conformes_donnent_un_message_clair(ctx):
    for contenu, nom in ((b"", "vide.csv"), (b"%PDF-1.4 xx", "doc.pdf"), (b"PK\x03\x04corrompu", "x.xlsx"), (b"nom\n", "entete_seul.csv")):
        r = post(ctx, "client/apercu", contenu, nom)
        assert r.status_code == 422 and r.json()["detail"], nom
    assert post(ctx, "table_secrete/apercu", b"a\n1").status_code == 403
    assert post(ctx, "utilisateur/executer", b"nom\nx").status_code == 403  # table non autorisee


def test_acces_reserve_a_l_administrateur(ctx):
    for chemin in ("client/apercu", "client/executer"):
        assert post(ctx, chemin, b"nom\nx", acteur="sans_droit").status_code == 403
        assert ctx["cl"].post(f"/api/transferts/import/{chemin}", files={"fichier": ("f.csv", b"nom\nx")}).status_code in (401, 403)


def test_import_trace_dans_le_journal_de_securite_sans_donnees_personnelles(ctx):
    post(ctx, "client/executer", csv_bytes("nom,email\nTrace Unique,trace.unique@x.ma\n"))
    from tests.integration.conftest import _central
    ligne = _central("SELECT succes, details::text FROM evenement_securite WHERE type_evenement='import_donnees' "
                     "ORDER BY id DESC LIMIT 1", fetch=True)
    assert ligne[0] is True
    assert '"importees": 1' in ligne[1] and '"table": "client"' in ligne[1]
    assert "trace.unique" not in ligne[1] and "Trace Unique" not in ligne[1]  # le contenu du fichier n'est jamais journalise
