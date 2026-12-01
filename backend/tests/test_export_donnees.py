"""Export : aller-retour sur tous les formats reimportables, formats documents, SQL, integrite (sans base)."""
import io
import json
import re
import zipfile

import pytest

from app.services import transferts

COLS = ["id", "nom", "email", "telephone", "adresse", "actif", "prix"]
ROWS = [
    [1, "Élodie Martin", "elodie@x.ma", "0600000001", "12 rue de l'Atlas\nCasablanca", True, 12.5],
    [2, "Société « Éclair », SARL", "contact@eclair.ma", "0522334455", "Av. Mohammed V; Rabat", False, 1250.0],
    [3, 'Karim "Le Grand"', None, "0699887766", None, True, 0.0],
    [4, "Zoë <Test> & Cie", "zoe@x.ma", "0611223344", "", False, 7],
]


def norm(v):
    if v is None or v == "":
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    s = str(v).strip().replace("\r\n", "\n")
    if re.fullmatch(r"-?\d+\.0+", s):      # 1250.0 et 1250 designent la meme valeur
        s = s.split(".")[0]
    return {"true": "true", "false": "false", "oui": "true", "non": "false"}.get(s.lower(), s)


def normaliser(records, cols):
    """Compare valeur par valeur. Le DBF renvoie des noms en majuscules ; SQLite stocke les booleens en 0/1."""
    lignes = []
    for r in records:
        bas = {str(k).lower(): v for k, v in r.items()}
        ligne = []
        for c in cols:
            v = bas.get(c.lower())
            if c == "actif" and str(v) in ("0", "1"):
                v = str(v) == "1"
            ligne.append(norm(v))
        lignes.append(ligne)
    return lignes


ATTENDU = [[norm(v) for v in r] for r in ROWS]
FORMATS_ALLER_RETOUR = ["csv", "txt", "xlsx", "xls", "ods", "json", "xml", "yaml", "sqlite", "dbf", "zip", "tar", "gz"]


@pytest.mark.parametrize("fmt", FORMATS_ALLER_RETOUR)
def test_export_puis_reimport_redonne_les_memes_donnees(fmt):
    payload, mime = transferts.encoder(COLS, ROWS, fmt, "client")
    relu = transferts.decoder(payload, fmt)
    assert len(relu) == len(ROWS), fmt
    # les colonnes relues portent les memes noms (le DBF limite les noms a 10 caracteres : ici tous <= 10)
    assert normaliser(relu, COLS) == ATTENDU, fmt


def test_sql_est_rejouable_et_echappe_les_apostrophes():
    payload, mime = transferts.encoder(COLS, ROWS, "sql", "client")
    texte = payload.decode()
    assert texte.startswith("-- Export de la table client : 4 ligne(s)") and texte.rstrip().endswith("COMMIT;")
    assert texte.count("INSERT INTO") == 4 and texte.count(" ON CONFLICT DO NOTHING;\n") == 4
    assert "'12 rue de l''Atlas\nCasablanca'" in texte and "NULL" in texte and "TRUE" in texte
    assert '"client"' in texte and '"nom"' in texte


def test_sql_neutralise_un_nom_de_table_hostile():
    texte = transferts.encoder(["a"], [[1]], "sql", 'x"; DROP TABLE client; --')[0].decode()
    assert '"x""; DROP TABLE client; --"' in texte  # identifiant entierement entre guillemets, rien d'executable


def test_pdf_est_un_pdf_valide_avec_les_donnees():
    payload, mime = transferts.encoder(COLS, ROWS, "pdf", "client")
    assert mime == "application/pdf" and payload.startswith(b"%PDF-") and payload.rstrip().endswith(b"%%EOF")
    pdfplumber = pytest.importorskip("pdfplumber")
    with pdfplumber.open(io.BytesIO(payload)) as pdf:
        texte = "\n".join(p.extract_text() or "" for p in pdf.pages)
    assert "Export client - 4 ligne(s)" in texte and "Élodie Martin" in texte and "contact@eclair.ma" in texte


def test_docx_est_un_document_valide_avec_un_tableau():
    from docx import Document
    payload, mime = transferts.encoder(COLS, ROWS, "docx", "client")
    doc = Document(io.BytesIO(payload))
    t = doc.tables[0]
    assert [c.text for c in t.rows[0].cells] == COLS
    assert t.rows[1].cells[1].text == "Élodie Martin" and len(t.rows) == 5


def test_pdf_et_docx_refuses_au_dela_de_la_limite_avec_message_clair():
    gros = [[i, "x", "x", "x", "x", True, 1] for i in range(transferts.EXPORT_LIGNES_MAX_DOCUMENT + 1)]
    for fmt in ("pdf", "docx"):
        with pytest.raises(ValueError, match="limite"):
            transferts.encoder(COLS, gros, fmt, "client")


def test_xls_limite_signalee():
    with pytest.raises(ValueError, match="XLSX"):
        transferts.encoder(["a"], [[1]] * 65536, "xls")


def test_format_inconnu():
    with pytest.raises(ValueError):
        transferts.encoder(COLS, ROWS, "exe")


def test_zip_contient_un_manifeste_correct_et_reste_reimportable():
    payload, _ = transferts.encoder(COLS, ROWS, "zip", "client")
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        assert sorted(z.namelist()) == ["donnees.csv", "manifest.json"]
        m = json.loads(z.read("manifest.json"))
        f = m["fichiers"][0]
        assert f["table"] == "client" and f["lignes"] == 4 and f["colonnes"] == COLS
        assert f["sha256"] == transferts.sha256_hex(z.read("donnees.csv"))
    assert len(transferts.decoder(payload, "zip")) == 4


def test_verification_integrite_detecte_toute_alteration():
    payload, _ = transferts.encoder(COLS, ROWS, "zip", "client")
    ok = transferts.verifier_integrite(payload)
    assert ok["valide"] is True and ok["fichiers"][0]["ok"] is True
    # 1) contenu modifie
    b = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as z, zipfile.ZipFile(b, "w") as o:
        o.writestr("donnees.csv", z.read("donnees.csv").replace(b"Martin", b"Martyn")); o.writestr("manifest.json", z.read("manifest.json"))
    r = transferts.verifier_integrite(b.getvalue())
    assert r["valide"] is False and "differente" in r["fichiers"][0]["motif"]
    # 2) fichier supprime
    b = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as z, zipfile.ZipFile(b, "w") as o:
        o.writestr("manifest.json", z.read("manifest.json"))
    assert transferts.verifier_integrite(b.getvalue())["fichiers"][0]["motif"] == "fichier absent"
    # 3) fichier ajoute hors manifeste
    b = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(payload)) as z, zipfile.ZipFile(b, "w") as o:
        for n in z.namelist(): o.writestr(n, z.read(n))
        o.writestr("intrus.csv", "a,b")
    r = transferts.verifier_integrite(b.getvalue())
    assert r["valide"] is False and r["fichiers_non_declares"] == ["intrus.csv"]


def test_verification_refuse_les_archives_sans_manifeste_ou_corrompues():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as o: o.writestr("a.csv", "a")
    with pytest.raises(ValueError, match="manifeste"): transferts.verifier_integrite(b.getvalue())
    with pytest.raises(ValueError, match="illisible"): transferts.verifier_integrite(b"pas un zip")


# ----------------------------------------------------------------------- DBF : noms, taille, encodage, limites
def test_dbf_conserve_les_noms_de_colonnes_et_reste_compact():
    payload, _ = transferts.encoder(COLS, ROWS, "dbf", "client")
    assert list(transferts.decoder(payload, "dbf")[0]) == [c.upper() for c in COLS]
    assert len(payload) < 1500          # largeur de champ ajustee au contenu (avant : 254 octets par champ)


def test_dbf_noms_longs_tronques_a_10_et_reassocies_automatiquement():
    from app.services import import_donnees as imp
    cols = ["id", "nom", "archive_motif", "archive_le", "archive_par"]
    payload, _ = transferts.encoder(cols, [[1, "A", "m", "2026-01-01", "3"]], "dbf", "client")
    relus = list(transferts.decoder(payload, "dbf")[0])
    assert relus == ["ID", "NOM", "ARCHIVE_MO", "ARCHIVE_LE", "ARCHIVE_PA"]
    assert imp.suggerer_mapping(relus, cols) == dict(zip(relus, cols))


def test_dbf_deux_noms_qui_collisionnent_apres_troncature_restent_distincts():
    payload, _ = transferts.encoder(["adresse_livraison", "adresse_facturation"], [["a", "b"]], "dbf")
    cles = list(transferts.decoder(payload, "dbf")[0])
    assert len(set(cles)) == 2 and all(len(c) <= 10 for c in cles)


def test_dbf_texte_arabe_conserve_sans_point_d_interrogation():
    payload, _ = transferts.encoder(["nom"], [["محمد العلوي"], ["Société Éclair"]], "dbf")
    assert [r["NOM"] for r in transferts.decoder(payload, "dbf")] == ["محمد العلوي", "Société Éclair"]


def test_dbf_texte_multilingue_arabe_et_majuscules_accentuees_sans_perte():
    valeurs = ["محمد العلوي", "Société Éclair", "日本語"]
    payload, _ = transferts.encoder(["nom"], [[v] for v in valeurs], "dbf")
    assert [r["NOM"] for r in transferts.decoder(payload, "dbf")] == valeurs


def test_dbf_ancien_fichier_windows_1252_accentue_reste_lisible():
    import dbf, os, tempfile
    with tempfile.TemporaryDirectory() as tmp:
        p = os.path.join(tmp, "ancien.dbf"); t = dbf.Table(p, "NOM C(30)", codepage="cp1252"); t.open(mode=dbf.READ_WRITE)
        t.append(("Société Éclair",)); t.close()
        assert transferts.decoder(open(p, "rb").read(), "dbf")[0]["NOM"] == "Société Éclair"


def test_dbf_refuse_plutot_que_de_tronquer():
    with pytest.raises(ValueError, match="254"):
        transferts.encoder(["adresse"], [["x" * 255]], "dbf")


def test_pdf_refuse_l_arabe_au_lieu_de_produire_un_document_illisible_et_docx_le_conserve():
    from docx import Document
    with pytest.raises(ValueError, match="DOCX"):
        transferts.encoder(["nom"], [["محمد العلوي"]], "pdf", "client")
    payload, _ = transferts.encoder(["nom"], [["محمد العلوي"], ["Société Éclair"]], "docx", "client")
    assert [c.text for c in Document(io.BytesIO(payload)).tables[0].columns[0].cells] == ["nom", "محمد العلوي", "Société Éclair"]
    transferts.encoder(["nom"], [["Société « Éclair » œuvre — 12 €"]], "pdf", "client")   # typographie francaise acceptee
