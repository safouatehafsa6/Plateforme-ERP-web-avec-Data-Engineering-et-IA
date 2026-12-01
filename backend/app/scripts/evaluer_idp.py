"""Banc d'essai de la LECTURE de documents (formats + OCR) du module IDP.

    python -m app.scripts.evaluer_idp                    # suite synthetique complete (formats + qualite OCR)
    python -m app.scripts.evaluer_idp --dossier /docs    # lit vos documents reels et rapporte : succes, duree, volume, avertissements

La suite synthetique genere UNE facture de reference (verite terrain connue) dans chaque format puis sous
plusieurs degradations d'image. Mesures :
  - rappel : part des informations cles (numero, date, ICE, montants...) retrouvees dans le texte extrait ;
  - similarite : ressemblance globale du texte extrait avec le texte attendu (0 a 100 %).
Ce banc mesure la LECTURE (texte). La structuration en champs (modele de langage) n'est pas evaluee ici.
"""
import argparse
import difflib
import io
import json
import os
import re
import sys
import time
import zipfile

from app.services import idp_extraction as ex

LIGNES = [
    "SOCIÉTÉ ATLAS FOURNITURES SARL",
    "ICE 001234567000089 - Casablanca",
    "FACTURE N° FA-2026-0142",
    "Date : 26/11/2026",
    "Client : Café Médina",
    "Désignation          Qté    PU HT     Total HT",
    "Ramette papier A4     10    45,00       450,00",
    "Cartouche d'encre      5   120,00       600,00",
    "Classeur à levier     20    10,00       200,00",
    "Total HT : 1 250,00 MAD",
    "TVA 20 % : 250,00 MAD",
    "Total TTC : 1 500,00 MAD",
]
JETONS = ["ATLAS", "FA-2026-0142", "26/11/2026", "001234567000089", "Médina", "Cartouche", "Classeur", "1 250,00", "250,00", "1 500,00"]


def _norm(t: str) -> str:
    return re.sub(r"\s+", " ", t.replace("\u00a0", " ").replace("\u202f", " ")).strip()


def mesurer(texte: str) -> tuple[float, float]:
    t = _norm(texte)
    rappel = sum(1 for j in JETONS if j in t) / len(JETONS)
    attendu = _norm(" ".join(LIGNES)).lower()
    sim = difflib.SequenceMatcher(None, _norm(texte).lower(), attendu).ratio()
    return rappel, sim


# ----------------------------------------------------------------- generateurs de documents
def _police(taille):
    from PIL import ImageFont
    for chemin in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf"):
        if os.path.exists(chemin):
            return ImageFont.truetype(chemin, taille)
    return ImageFont.load_default()


def image_facture(dpi=300, gris_texte=0, fond=255):
    from PIL import Image, ImageDraw
    l, h = int(8.27 * dpi), int(11.69 * dpi)
    img = Image.new("L", (l, h), fond)
    d = ImageDraw.Draw(img)
    taille = int(11 * dpi / 72)
    f = _police(taille)
    y = int(0.9 * dpi)
    for ligne in LIGNES:
        d.text((int(0.8 * dpi), y), ligne, fill=gris_texte, font=f)
        y += int(taille * 1.9)
    return img.convert("RGB")


def _octets(img, fmt, **kw):
    b = io.BytesIO()
    img.save(b, fmt, **kw)
    return b.getvalue()


def pdf_texte():
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    b = io.BytesIO()
    c = canvas.Canvas(b, pagesize=A4)
    y = 780
    for ligne in LIGNES:
        c.setFont("Courier", 10)
        c.drawString(50, y, ligne)
        y -= 18
    c.save()
    return b.getvalue()


def pdf_scanne(dpi=200):
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.utils import ImageReader
    from reportlab.pdfgen import canvas
    b = io.BytesIO()
    c = canvas.Canvas(b, pagesize=A4)
    c.drawImage(ImageReader(image_facture(dpi)), 0, 0, width=A4[0], height=A4[1])
    c.save()
    return b.getvalue()


def docx():
    from docx import Document
    d = Document()
    for ligne in LIGNES:
        d.add_paragraph(ligne)
    b = io.BytesIO(); d.save(b); return b.getvalue()


def xlsx():
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    for ligne in LIGNES:
        ws.append([ligne])
    b = io.BytesIO(); wb.save(b); return b.getvalue()


def ods():
    from odf.opendocument import OpenDocumentSpreadsheet
    from odf.table import Table, TableCell, TableRow
    from odf.text import P
    doc = OpenDocumentSpreadsheet(); t = Table(name="F"); doc.spreadsheet.addElement(t)
    for ligne in LIGNES:
        r = TableRow(); c = TableCell(); c.addElement(P(text=ligne)); r.addElement(c); t.addElement(r)
    b = io.BytesIO(); doc.save(b); return b.getvalue()


def odt():
    from odf.opendocument import OpenDocumentText
    from odf.text import P
    doc = OpenDocumentText()
    for ligne in LIGNES:
        doc.text.addElement(P(text=ligne))
    b = io.BytesIO(); doc.save(b); return b.getvalue()


def rtf():
    def esc(s):
        return "".join(c if ord(c) < 128 else "\\'%02x" % ord(c.encode("cp1252", "replace")[0:1] or b"?") for c in s)
    return ("{\\rtf1\\ansi\\deff0 " + "\\par ".join(esc(l) for l in LIGNES) + "}").encode("ascii")


def xls_ancien():
    import xlwt
    wb = xlwt.Workbook(); ws = wb.add_sheet("F")
    for i, l in enumerate(LIGNES):
        ws.write(i, 0, l)
    b = io.BytesIO(); wb.save(b); return b.getvalue()


def csv_():
    """Export Excel francais : separateur point-virgule, decimales a virgule, une information par cellule."""
    lignes = [
        "Fournisseur;SOCIÉTÉ ATLAS FOURNITURES SARL", "ICE;001234567000089", "Facture;FA-2026-0142", "Date;26/11/2026", "Client;Café Médina",
        "Désignation;Qté;PU HT;Total HT", "Ramette papier A4;10;45,00;450,00", "Cartouche d'encre;5;120,00;600,00", "Classeur à levier;20;10,00;200,00",
        "Total HT;1 250,00", "TVA 20 %;250,00", "Total TTC;1 500,00",
    ]
    return "\n".join(lignes).encode("utf-8")


def txt_():
    return "\n".join(LIGNES).encode("utf-8")


def json_():
    return json.dumps({"facture": LIGNES}, ensure_ascii=False).encode("utf-8")


def xml_():
    return ("<facture>" + "".join(f"<ligne>{l}</ligne>" for l in LIGNES) + "</facture>").encode("utf-8")


# ----------------------------------------------------------------- execution
def _lire(contenu, nom):
    t0 = time.time()
    try:
        doc = ex.lire_document(contenu, nom)
        texte = doc.texte + "\n" + "\n".join(" ".join(map(str, l)) for tab in (doc.tableaux or []) for l in (getattr(tab, "lignes", tab) or []))
        return True, texte, time.time() - t0, "; ".join(doc.avertissements)[:80]
    except Exception as e:
        return False, "", time.time() - t0, f"{type(e).__name__}: {str(e)[:90]}"


def _cas_libreoffice():
    """DOC / ODT / RTF produits par un vrai traitement de texte (LibreOffice), si present sur la machine."""
    import shutil
    import subprocess
    import tempfile
    exe = shutil.which("soffice")
    if not exe:
        return []
    cas = []
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "facture.docx")
        open(src, "wb").write(docx())
        for ext_, nom in (("doc", "DOC (Word 97, via LibreOffice)"), ("odt", "ODT (via LibreOffice)"), ("rtf", "RTF (via LibreOffice)")):
            try:
                subprocess.run([exe, "--headless", "--convert-to", ext_, "--outdir", tmp, src], capture_output=True, timeout=120)
                cas.append((nom, open(os.path.join(tmp, f"facture.{ext_}"), "rb").read(), f"facture.{ext_}"))
            except Exception:
                pass
    return cas


def suite_formats():
    cas = [
        ("PDF texte", pdf_texte(), "f.pdf"), ("PDF numérisé (image seule)", pdf_scanne(200), "f.pdf"),
        ("PNG", _octets(image_facture(300), "PNG"), "f.png"), ("JPG", _octets(image_facture(300), "JPEG", quality=90), "f.jpg"),
        ("JPEG", _octets(image_facture(300), "JPEG", quality=90), "f.jpeg"), ("TIFF", _octets(image_facture(300), "TIFF"), "f.tiff"),
        ("BMP", _octets(image_facture(300), "BMP"), "f.bmp"), ("WEBP", _octets(image_facture(300), "WEBP"), "f.webp"),
        ("DOCX", docx(), "f.docx"), ("XLSX", xlsx(), "f.xlsx"), ("ODS", ods(), "f.ods"), ("CSV", csv_(), "f.csv"),
        ("TXT", txt_(), "f.txt"), ("JSON", json_(), "f.json"), ("XML", xml_(), "f.xml"),
        ("ODT", odt(), "f.odt"), ("RTF", rtf(), "f.rtf"), ("XLS (ancien Excel)", xls_ancien(), "f.xls"),
    ] + _cas_libreoffice()
    return [(nom, *_lire(c, n)) for nom, c, n in cas]


def suite_qualite_ocr():
    from PIL import Image, ImageFilter
    base = image_facture(300)
    variantes = [("300 dpi, propre", base)]
    for dpi in (200, 150, 100):
        variantes.append((f"{dpi} dpi", image_facture(dpi)))
    for ang in (2, 5):
        variantes.append((f"incliné de {ang}°", base.rotate(ang, expand=True, fillcolor=(255, 255, 255), resample=Image.BICUBIC)))
    bruit = Image.effect_noise(base.size, 40).convert("RGB")
    variantes.append(("bruit (grain)", Image.blend(base, bruit, 0.25)))
    variantes.append(("flou léger", base.filter(ImageFilter.GaussianBlur(1.6))))
    variantes.append(("texte gris clair (contraste faible)", image_facture(300, gris_texte=150, fond=215)))
    out = [(nom, *_lire(_octets(img, "PNG"), "x.png")) for nom, img in variantes]
    out.append(("JPEG qualité 30", *_lire(_octets(base, "JPEG", quality=30), "x.jpg")))
    return out


def suite_bilingue():
    """Facture francais/arabe rendue par LibreOffice (ecriture arabe correctement formee), lue a 150 et 300 dpi."""
    import shutil
    import subprocess
    import tempfile
    exe = shutil.which("soffice")
    if not exe:
        return []
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import parse_xml
    from docx.shared import Pt
    import pypdfium2 as pdfium
    d = Document()
    for l in ["SOCIÉTÉ ATLAS FOURNITURES SARL", "ICE 001234567000089 - Casablanca", "FACTURE N° FA-2026-0142", "Date : 26/11/2026"]:
        d.add_paragraph(l).runs[0].font.size = Pt(13)
    for l in ["فاتورة رقم 2026/0142", "شركة الأطلس للتجهيزات المكتبية", "المجموع مع الضريبة: 1500,00 درهم"]:
        p = d.add_paragraph(); r = p.add_run(l); r.font.size = Pt(14); r.font.name = "DejaVu Sans"
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        p._p.get_or_add_pPr().append(parse_xml('<w:bidi xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"/>'))
    for l in ["Total HT : 1 250,00 MAD", "TVA 20 % : 250,00 MAD", "Total TTC : 1 500,00 MAD"]:
        d.add_paragraph(l).runs[0].font.size = Pt(13)
    out = []
    with tempfile.TemporaryDirectory() as tmp:
        d.save(os.path.join(tmp, "b.docx"))
        subprocess.run([exe, "--headless", "--convert-to", "pdf", "--outdir", tmp, os.path.join(tmp, "b.docx")], capture_output=True, timeout=120)
        page = pdfium.PdfDocument(os.path.join(tmp, "b.pdf"))[0]
        for dpi in (150, 300):
            img = page.render(scale=dpi / 72).to_pil().convert("RGB")
            ok, texte, duree, rem = _lire(_octets(img, "PNG"), "b.png")
            n = _norm(texte)
            ar = [j for j in ("فاتورة", "الأطلس", "المجموع", "درهم", "2026/0142") if j in n]
            la = [j for j in ("ATLAS", "FA-2026-0142", "001234567000089", "1 500,00") if j in n]
            out.append((f"bilingue FR/AR, {dpi} dpi", ok, f"arabe {len(ar)}/5 ; latin {len(la)}/4", duree))
    return out


def afficher(titre, resultats):
    print(f"\n### {titre}\n")
    print("| Cas | Lu | Rappel infos clés | Similarité texte | Durée | Remarque |")
    print("|---|---|---|---|---|---|")
    for nom, ok, texte, duree, remarque in resultats:
        r, s = mesurer(texte) if ok else (0, 0)
        print(f"| {nom} | {'oui' if ok else '**NON**'} | {r:.0%} | {s:.0%} | {duree:.1f} s | {remarque or ''} |")


def sur_dossier(dossier):
    print("| Fichier | Lu | Caractères | Durée | Remarque |\n|---|---|---|---|---|")
    for racine, _, fichiers in os.walk(dossier):
        for f in sorted(fichiers):
            chemin = os.path.join(racine, f)
            ok, texte, duree, remarque = _lire(open(chemin, "rb").read(), f)
            print(f"| {f} | {'oui' if ok else '**NON**'} | {len(texte.strip())} | {duree:.1f} s | {remarque} |")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dossier")
    a = ap.parse_args()
    if a.dossier:
        sur_dossier(a.dossier); return
    print("Moteur OCR :", "disponible" if ex._ocr_disponible() else "ABSENT")
    afficher("Formats pris en charge (facture de référence)", suite_formats())
    afficher("Qualité de l'OCR selon l'état du scan", suite_qualite_ocr())
    bi = suite_bilingue()
    if bi:
        print("\n### Facture bilingue français / arabe\n\n| Cas | Lu | Informations retrouvées | Durée |\n|---|---|---|---|")
        for nom, ok, detail, duree in bi:
            print(f"| {nom} | {'oui' if ok else '**NON**'} | {detail} | {duree:.1f} s |")


if __name__ == "__main__":
    main()
