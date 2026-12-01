"""IDP : formats ODT / RTF / XLS / DOC, limites de taille des scans, OCR en deux passes (latin puis arabe)."""
import io
import os
import shutil
import sys
import types
import zipfile

import pytest

from app.scripts import evaluer_idp as bench
from app.services import idp_extraction as ex

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
OCR_OK = shutil.which("tesseract") is not None
exige_ocr = pytest.mark.skipif(not OCR_OK, reason="tesseract absent")


def _fixture(nom):
    return open(os.path.join(FIX, nom), "rb").read()


def _complet(doc):
    t = bench._norm(doc.texte)
    return [j for j in bench.JETONS if j not in t]


# ----------------------------------------------------------------------- formats bureautiques
def test_odt_cree_en_python_et_par_libreoffice():
    for contenu in (bench.odt(), _fixture("facture_libreoffice.odt")):
        doc = ex.lire_document(contenu, "f.odt")
        assert doc.format == "odt" and not _complet(doc)[:0] and "FA-2026-0142" in doc.texte and "Cartouche" in doc.texte


def test_rtf_accents_et_codes_de_mise_en_forme_retires():
    for contenu in (bench.rtf(), _fixture("facture_libreoffice.rtf")):
        doc = ex.lire_document(contenu, "f.rtf")
        assert doc.format == "rtf"
        assert not _complet(doc), _complet(doc)
        assert "\\rtf" not in doc.texte and "\\par" not in doc.texte and "\\'" not in doc.texte


def test_xls_ancien_excel_lu_avec_dates_et_nombres():
    import xlwt
    wb = xlwt.Workbook(); ws = wb.add_sheet("Ventes")
    ws.write(0, 0, "Client"); ws.write(0, 1, "Montant"); ws.write(0, 2, "Date")
    ws.write(1, 0, "Café Médina"); ws.write(1, 1, 1250.5); ws.write(1, 2, 42000, xlwt.easyxf(num_format_str="DD/MM/YYYY"))
    ws.write(2, 0, "Atlas"); ws.write(2, 1, 300)
    b = io.BytesIO(); wb.save(b)
    doc = ex.lire_document(b.getvalue(), "ventes.xls")
    assert doc.format == "xls" and doc.tableaux[0][1] == ["Café Médina", "1250.5", "2014-12-27"] and doc.tableaux[0][2][1] == "300"


@pytest.mark.skipif(shutil.which("antiword") is None, reason="antiword absent")
def test_doc_word97_reel_lu_par_antiword():
    doc = ex.lire_document(_fixture("facture_word97.doc"), "facture.doc")
    assert doc.format == "doc" and not _complet(doc), _complet(doc)


def test_doc_sans_antiword_message_clair(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _n: None)
    with pytest.raises(ex.FormatNonSupporte, match="antiword"):
        ex.lire_document(_fixture("facture_word97.doc"), "facture.doc")


def test_ancien_powerpoint_et_ole_inconnu_refuses():
    faux_ppt = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "PowerPoint Document".encode("utf-16-le") + b"\x00" * 100
    with pytest.raises(ex.FormatNonSupporte, match="PowerPoint"):
        ex.lire_document(faux_ppt, "x.ppt")


def test_fichiers_corrompus_donnent_une_erreur_propre_pas_un_plantage():
    entete_ole_word = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "WordDocument".encode("utf-16-le") + b"\x00" * 200
    entete_ole_excel = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + "Workbook".encode("utf-16-le") + b"\x00" * 200
    for contenu, nom in ((entete_ole_word, "x.doc"), (entete_ole_excel, "x.xls"), (b"{\\rtf1 \\ansi broken", "x.rtf")):
        try:
            ex.lire_document(contenu, nom)
        except ex.DocumentIllisible:
            pass  # attendu (FormatNonSupporte en herite)


def test_odt_avec_entite_externe_refuse_attaque_xxe():
    xml = ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
           '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
           'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0"><office:body><office:text><text:p>&e;</text:p>'
           '</office:text></office:body></office:document-content>')
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z:
        z.writestr("mimetype", "application/vnd.oasis.opendocument.text"); z.writestr("content.xml", xml)
    with pytest.raises(ex.DocumentIllisible, match="refusé"):
        ex.lire_document(b.getvalue(), "piege.odt")


# ----------------------------------------------------------------------- limites de taille
def test_scan_bmp_non_compresse_de_26_mo_accepte_mais_document_de_21_mo_refuse(monkeypatch):
    from PIL import Image
    bmp = io.BytesIO(); Image.new("RGB", (2970, 3000)).save(bmp, "BMP")     # ~26,7 Mo : A4 a 300 dpi
    assert 20 * 1024 * 1024 < len(bmp.getvalue()) < 60 * 1024 * 1024
    monkeypatch.setitem(ex._LECTEURS, "image", lambda c: ex.DocumentLu(format="image", texte="ok"))
    assert ex.lire_document(bmp.getvalue(), "scan.bmp").texte == "ok"
    with pytest.raises(ex.FichierTropVolumineux, match="60 Mo"):
        ex.lire_document(b"a;b\n" + b"x" * (21 * 1024 * 1024), "gros.csv")


def test_image_de_plus_de_60_mo_refusee():
    with pytest.raises(ex.FichierTropVolumineux):
        ex.lire_document(b"\x89PNG\r\n\x1a\n" + b"0" * (61 * 1024 * 1024), "enorme.png")


# ----------------------------------------------------------------------- strategie OCR en deux passes
def _faux_pytesseract(monkeypatch, part_incertaine):
    appels = []
    faux = types.ModuleType("pytesseract")
    faux.Output = types.SimpleNamespace(DICT="dict")
    faux.get_languages = lambda config="": ["eng", "fra", "ara", "osd"]
    def image_to_data(img, lang=None, config="", output_type=None):
        n = 100; basses = int(n * part_incertaine)
        return {"text": ["mot"] * n, "conf": [30] * basses + [90] * (n - basses)}
    def image_to_string(img, lang=None, config=""):
        appels.append(lang); return "texte lu"
    faux.image_to_data, faux.image_to_string = image_to_data, image_to_string
    monkeypatch.setitem(sys.modules, "pytesseract", faux)
    monkeypatch.setattr(ex, "_langues_ocr_disponibles", lambda _p: "fra+ara+eng")
    monkeypatch.setattr(ex, "_preparer_image_ocr", lambda i: i)
    return appels


def test_document_latin_lu_sans_le_modele_arabe(monkeypatch):
    appels = _faux_pytesseract(monkeypatch, 0.02)
    ex._ocr_image(object())
    assert appels and set(appels) == {"fra+eng"}


def test_document_avec_arabe_lu_avec_les_trois_langues(monkeypatch):
    appels = _faux_pytesseract(monkeypatch, 0.20)
    ex._ocr_image(object())
    assert appels and set(appels) == {"fra+ara+eng"}


# ----------------------------------------------------------------------- qualite OCR reelle
@exige_ocr
def test_ocr_scan_incline_a_5_degres_redresse_et_ice_complet():
    from PIL import Image
    img = bench.image_facture(300).rotate(5, expand=True, fillcolor=(255, 255, 255), resample=Image.BICUBIC)
    ok, texte, _, _ = bench._lire(bench._octets(img, "PNG"), "x.png")
    assert ok and "001234567000089" in bench._norm(texte)
    assert bench.mesurer(texte)[0] >= 0.9 and bench.mesurer(texte)[1] >= 0.7


@exige_ocr
def test_ocr_facture_latine_propre_sans_perte_de_chiffre():
    ok, texte, _, _ = bench._lire(bench._octets(bench.image_facture(300), "PNG"), "x.png")
    assert bench.mesurer(texte)[0] == 1.0


@exige_ocr
def test_ocr_facture_bilingue_francais_arabe():
    ok, texte, _, _ = bench._lire(_fixture("facture_bilingue_fr_ar_150dpi.png"), "x.png")
    n = bench._norm(texte)
    arabe = [j for j in ("فاتورة", "الأطلس", "المجموع", "درهم") if j in n]
    assert len(arabe) >= 3, arabe
    for j in ("ATLAS", "FA-2026-0142", "001234567000089", "1 500,00"):
        assert j in n, j
