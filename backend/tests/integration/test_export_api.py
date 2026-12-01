"""Export via l'API sur PostgreSQL reel : formats, filtres, integrite, aller-retour (reimport), securite."""
import hashlib
import io
import json
import zipfile

import bcrypt
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import provisioning
from tests.integration.conftest import MOT_DE_PASSE, _central, connexion_directe

FORMATS = ["csv", "txt", "xls", "xlsx", "ods", "json", "xml", "yaml", "sqlite", "dbf", "sql", "pdf", "docx", "odt", "rtf", "zip", "tar", "gz"]
REIMPORTABLES = ["csv", "txt", "xls", "xlsx", "ods", "json", "xml", "yaml", "sqlite", "dbf", "zip", "tar", "gz"]

CLIENTS = [
    ("Élodie Martin", "elodie@exp.ma", "0600000001", "12 rue de l'Atlas\nCasablanca"),
    ("Société « Éclair », SARL", "contact@eclair.exp.ma", "0522334455", "Av. Mohammed V; Rabat"),
    ("محمد العلوي", "mohamed@exp.ma", "0611223344", None),
    ("100% Bio_Maroc", "bio@exp.ma", "0699887766", ""),
]


@pytest.fixture(scope="module")
def ctx(fabrique):
    e = fabrique.creer("Exp")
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
        yield {"cl": cl, "admin": jeton(e["email"]), "sans_droit": jeton(mail), "base": e["nom_base"], "eid": e["id"]}


def sql(ctx, requete, args=()):
    c = connexion_directe(ctx["base"])
    try:
        with c.cursor() as cur:
            cur.execute(requete, args)
            r = cur.fetchall() if cur.description else None
        c.commit(); return r
    finally:
        c.close()


def charger_clients(ctx):
    sql(ctx, "DELETE FROM client")
    for nom, email, tel, adr in CLIENTS:
        sql(ctx, "INSERT INTO client(nom,email,telephone,adresse) VALUES(%s,%s,%s,%s)", (nom, email, tel, adr))


@pytest.fixture(autouse=True)
def donnees(ctx):
    sql(ctx, "DELETE FROM commande"); sql(ctx, "DELETE FROM produit")   # d'abord les tables qui referencent client
    charger_clients(ctx)


def exporter(ctx, table="client", acteur="admin", **params):
    return ctx["cl"].get(f"/api/transferts/export/{table}", headers=ctx[acteur], params=params)


def contenu_clients(ctx):
    return sorted(sql(ctx, "SELECT nom,email,telephone,COALESCE(adresse,''),archive FROM client"))


@pytest.mark.parametrize("fmt", FORMATS)
def test_chaque_format_s_exporte_avec_somme_de_controle_et_nombre_de_lignes(ctx, fmt):
    filtre = {"recherche": "Atlas"} if fmt == "pdf" else {}      # le PDF refuse l'alphabet arabe (test dedie ci-dessous)
    r = exporter(ctx, format=fmt, **filtre)
    assert r.status_code == 200, (fmt, r.text[:200])
    assert r.headers["x-checksum-sha256"] == hashlib.sha256(r.content).hexdigest()
    assert r.headers["x-lignes-exportees"] == ("1" if fmt == "pdf" else "4") and len(r.content) > 50
    assert f'client_export.{fmt}' in r.headers["content-disposition"]


def test_pdf_refuse_les_donnees_arabes_avec_un_message_clair_et_docx_les_accepte(ctx):
    r = exporter(ctx, format="pdf")                                # contient « محمد العلوي »
    assert r.status_code == 422 and "DOCX" in r.json()["detail"]
    assert exporter(ctx, format="docx").status_code == 200


def test_pdf_et_docx_sont_de_vrais_documents(ctx):
    assert exporter(ctx, format="pdf", recherche="Atlas").content.startswith(b"%PDF-")
    z = zipfile.ZipFile(io.BytesIO(exporter(ctx, format="docx").content))
    assert "word/document.xml" in z.namelist()


@pytest.mark.parametrize("fmt", REIMPORTABLES)
def test_aller_retour_complet_exporter_vider_reimporter_donnees_identiques(ctx, fmt):
    avant = contenu_clients(ctx)
    r = exporter(ctx, format=fmt)
    sql(ctx, "DELETE FROM client")
    assert sql(ctx, "SELECT count(*) FROM client")[0][0] == 0
    rep = ctx["cl"].post("/api/transferts/import/client/executer", headers=ctx["admin"], files={"fichier": (f"c.{fmt}", r.content)})
    assert rep.status_code == 200, (fmt, rep.text[:400])
    assert rep.json()["importees"] == 4 and rep.json()["rejetees"] == 0, (fmt, rep.json())
    assert contenu_clients(ctx) == avant, fmt


def test_selection_de_colonnes_et_colonne_inconnue(ctx):
    r = exporter(ctx, format="csv", colonnes="nom,email")
    entete = r.content.decode("utf-8-sig").splitlines()[0]
    assert entete == "nom,email"
    assert exporter(ctx, format="csv", colonnes="nom,mot_de_passe_inexistant").status_code == 422


def test_recherche_texte_ne_traite_pas_pour_cent_et_souligne_comme_des_jokers(ctx):
    noms = lambda **p: [x["nom"] for x in exporter(ctx, format="json", **p).json()]
    assert noms(recherche="100%") == ["100% Bio_Maroc"]
    assert noms(recherche="Bio_M") == ["100% Bio_Maroc"]
    assert noms(recherche="%") == ["100% Bio_Maroc"]          # '%' est cherche litteralement, pas un joker
    assert noms(recherche="B_o") == []                         # '_' n'est pas un joker : "Bio" ne correspond pas a "B_o"
    assert noms(recherche="eclair") == ["Société « Éclair », SARL"]   # insensible a la casse
    assert noms(recherche="introuvable") == []
    assert len(noms(recherche="exp.ma")) == 4


def test_filtre_par_periode_sur_une_table_datee_et_erreur_explicite_sinon(ctx):
    cid = sql(ctx, "SELECT id FROM client LIMIT 1")[0][0]
    for d in ("2026-01-10", "2026-02-15", "2026-03-20"):
        sql(ctx, "INSERT INTO commande(client_id, date_commande) VALUES(%s,%s)", (cid, d))
    tout = exporter(ctx, "commande", format="json").json()
    fev = exporter(ctx, "commande", format="json", date_debut="2026-02-01", date_fin="2026-02-28").json()
    assert len(tout) == 3 and len(fev) == 1 and fev[0]["date_commande"].startswith("2026-02-15")
    # derniere journee incluse
    assert len(exporter(ctx, "commande", format="json", date_debut="2026-03-20", date_fin="2026-03-20").json()) == 1
    assert exporter(ctx, "commande", format="json", date_debut="2026-05-01", date_fin="2026-01-01").status_code == 422
    r = exporter(ctx, "client", format="json", date_debut="2026-01-01")   # client n'a pas de colonne de date
    assert r.status_code == 422 and "date" in r.text.lower()


def test_filtre_par_categorie(ctx):
    sql(ctx, "INSERT INTO produit(reference,nom,prix_unitaire,categorie) VALUES('A1','Stylo',2,'Papeterie'),('B1','Pc',900,'Informatique')")
    r = exporter(ctx, "produit", format="json", categorie="Papeterie")
    assert [p["reference"] for p in r.json()] == ["A1"]


def test_sql_exporte_est_rejouable_et_restaure_les_memes_identifiants(ctx):
    script = exporter(ctx, format="sql").content.decode()
    ids = sql(ctx, "SELECT id FROM client ORDER BY id")
    c = connexion_directe(ctx["base"])
    with c.cursor() as cur:
        cur.execute(script)                                # rejeu sur donnees existantes : aucun doublon
        cur.execute("SELECT count(*) FROM client"); assert cur.fetchone()[0] == 4
        cur.execute("DELETE FROM client")
        cur.execute(script)                                # rejeu sur table vide : tout est restaure
        cur.execute("SELECT id FROM client ORDER BY id"); assert cur.fetchall() == ids
    c.commit(); c.close()
    assert contenu_clients(ctx) == sorted((n, e, t, a or "", False) for n, e, t, a in CLIENTS)


def test_export_multi_tables_avec_manifeste_et_verification_d_integrite(ctx):
    sql(ctx, "INSERT INTO produit(reference,nom,prix_unitaire) VALUES('A1','Stylo',2)")
    r = ctx["cl"].get("/api/transferts/export-lot", headers=ctx["admin"], params={"tables": "client,produit", "format": "csv"})
    assert r.status_code == 200 and r.headers["x-lignes-exportees"] == "5"
    assert r.headers["x-checksum-sha256"] == hashlib.sha256(r.content).hexdigest()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert sorted(z.namelist()) == ["client.csv", "manifest.json", "produit.csv"]
    ok = ctx["cl"].post("/api/transferts/verifier-integrite", headers=ctx["admin"], files={"fichier": ("lot.zip", r.content)})
    assert ok.status_code == 200 and ok.json()["valide"] is True and len(ok.json()["fichiers"]) == 2
    # alteration d'un seul octet du contenu -> detectee
    b = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(r.content)) as zi, zipfile.ZipFile(b, "w") as zo:
        for n in zi.namelist():
            zo.writestr(n, zi.read(n).replace(b"Stylo", b"Styl0") if n == "produit.csv" else zi.read(n))
    ko = ctx["cl"].post("/api/transferts/verifier-integrite", headers=ctx["admin"], files={"fichier": ("lot.zip", b.getvalue())})
    assert ko.status_code == 200 and ko.json()["valide"] is False
    assert [f["fichier"] for f in ko.json()["fichiers"] if not f["ok"]] == ["produit.csv"]
    assert ctx["cl"].post("/api/transferts/verifier-integrite", headers=ctx["admin"], files={"fichier": ("x.zip", b"pas un zip")}).status_code == 422


def test_export_multi_tables_refuse_tables_interdites_et_trop_nombreuses(ctx):
    for tables in ("utilisateur", "client,utilisateur", "role"):
        assert ctx["cl"].get("/api/transferts/export-lot", headers=ctx["admin"], params={"tables": tables}).status_code == 422, tables
    assert ctx["cl"].get("/api/transferts/export-lot", headers=ctx["admin"], params={"tables": ",".join(["client"] * 3 + [f"t{i}" for i in range(25)])}).status_code == 422
    assert ctx["cl"].get("/api/transferts/export-lot", headers=ctx["admin"], params={"tables": "client", "format": "zip"}).status_code == 422


def test_acces_reserve_a_l_administrateur(ctx):
    for chemin, params in (("export/client", {"format": "csv"}), ("export-lot", {"tables": "client"})):
        assert ctx["cl"].get(f"/api/transferts/{chemin}", headers=ctx["sans_droit"], params=params).status_code == 403
        assert ctx["cl"].get(f"/api/transferts/{chemin}", params=params).status_code in (401, 403)
    assert ctx["cl"].post("/api/transferts/verifier-integrite", headers=ctx["sans_droit"], files={"fichier": ("x.zip", b"x")}).status_code == 403
    assert exporter(ctx, "utilisateur", format="csv").status_code in (403, 422)         # table hors perimetre


def test_export_trace_dans_le_journal_sans_donnees_personnelles(ctx):
    exporter(ctx, format="csv")
    ligne = _central("SELECT succes, details::text FROM evenement_securite WHERE type_evenement='export_donnees' ORDER BY id DESC LIMIT 1", fetch=True)
    assert ligne[0] is True and '"table": "client"' in ligne[1] and '"nb": 4' in ligne[1]
    assert "elodie" not in ligne[1].lower() and "Éclair" not in ligne[1]
