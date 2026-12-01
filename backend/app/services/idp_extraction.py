"""Traitement intelligent de documents (IDP) - étape 1 : lecture des formats.

Entrée  : les octets d'un fichier + son nom.
Sortie  : un `DocumentLu` (texte brut + tableaux) quel que soit le format :
          PDF (texte ou numérisé), images, Word, Excel, CSV, PowerPoint,
          XML, JSON, ODS (tableur OpenDocument), texte.

Principes de sécurité :
- le format est déterminé par le CONTENU (signature du fichier), jamais par
  la seule extension, qui peut mentir ;
- taille maximale du fichier, et protection contre les archives Office
  piégées (bombes de décompression) ;
- XML lu avec defusedxml (refuse les entités externes : attaque XXE) ;
- .doc (via antiword) et .xls (via xlrd) anciens sont lus ; l'ancien .ppt est
  refusé avec un message clair plutôt que mal lu.

Les bibliothèques lourdes sont importées à la demande : ce module reste
importable même si l'une d'elles manque, et l'erreur n'apparaît que pour le
format concerné.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from dataclasses import dataclass, field

TAILLE_MAX_OCTETS = 20 * 1024 * 1024            # 20 Mo par fichier
TAILLE_MAX_IMAGE_OCTETS = 60 * 1024 * 1024      # scans TIFF/BMP non compresses (A4 a 300 dpi = environ 26 Mo) ; MAX_PIXELS_IMAGE borne la memoire
TAILLE_MAX_DECOMPRESSEE = 200 * 1024 * 1024     # protection bombe zip
NB_MAX_ENTREES_ZIP = 5000
MAX_PAGES_OCR = 15
MAX_LIGNES_TABLEUR = 5000
MAX_CARACTERES = 200_000
MAX_PIXELS_IMAGE = 50_000_000
SEUIL_TEXTE_PAR_PAGE = 40                       # en dessous : PDF considéré numérisé
LANGUES_OCR = "fra+ara+eng"
# Strategie en deux passes : le modele arabe degrade la lecture des chiffres (identifiants, montants) sur les
# documents latins. On lit donc d'abord en langues latines ; l'arabe n'est ajoute que si la part de mots peu surs
# depasse ce seuil (mesure : 0 % sur documents latins, 19-22 % sur factures bilingues FR/AR).
SEUIL_MOTS_INCERTAINS = 0.10
CONFIANCE_MOT_SURE = 60


class DocumentIllisible(Exception):
    """Le fichier ne peut pas être lu (message destiné à l'utilisateur)."""


class FormatNonSupporte(DocumentIllisible):
    pass


class FichierTropVolumineux(DocumentIllisible):
    pass


@dataclass
class DocumentLu:
    format: str
    texte: str = ""
    tableaux: list = field(default_factory=list)   # liste de tableaux : [lignes][cellules]
    pages: int | None = None
    ocr_utilise: bool = False
    avertissements: list = field(default_factory=list)


def empreinte_fichier(contenu: bytes) -> str:
    """SHA-256 du fichier : sert à détecter qu'un même fichier est importé deux fois."""
    return hashlib.sha256(contenu).hexdigest()


# --------------------------------------------------------------------------
# Détection du format (par le contenu)
# --------------------------------------------------------------------------

_SIGNATURES_IMAGE = (
    b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a",
    b"II*\x00", b"MM\x00*", b"BM",
)
_SIGNATURE_OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"   # .doc / .xls / .ppt anciens


def est_image(contenu: bytes) -> bool:
    """Reconnait une image par sa signature (PNG, JPEG, GIF, TIFF, BMP, WebP) sans rien decoder."""
    return (contenu[:4] == b"RIFF" and contenu[8:12] == b"WEBP") or any(contenu.startswith(sig) for sig in _SIGNATURES_IMAGE)


def _extension(nom: str) -> str:
    return nom.lower().rsplit(".", 1)[-1] if "." in nom else ""


def decoder_texte(contenu: bytes) -> str:
    if contenu.startswith(b"\xff\xfe") or contenu.startswith(b"\xfe\xff"):
        return contenu.decode("utf-16", errors="replace")
    for encodage in ("utf-8-sig", "cp1252"):
        try:
            return contenu.decode(encodage)
        except UnicodeDecodeError:
            continue
    return contenu.decode("latin-1", errors="replace")


def _verifier_zip(contenu: bytes) -> zipfile.ZipFile:
    try:
        archive = zipfile.ZipFile(io.BytesIO(contenu))
    except zipfile.BadZipFile as exc:
        raise DocumentIllisible("Fichier Office corrompu ou illisible.") from exc
    infos = archive.infolist()
    if len(infos) > NB_MAX_ENTREES_ZIP or sum(i.file_size for i in infos) > TAILLE_MAX_DECOMPRESSEE:
        raise FichierTropVolumineux("Fichier Office refusé : contenu décompressé anormalement volumineux.")
    return archive


def _detecter_ole(contenu: bytes) -> str:
    """Anciens formats Office (conteneur OLE2) : distingue Word, Excel et PowerPoint par le nom de leurs flux."""
    if "WordDocument".encode("utf-16-le") in contenu:
        return "doc"
    if "Workbook".encode("utf-16-le") in contenu or b"B\x00o\x00o\x00k\x00" in contenu:
        return "xls"
    raise FormatNonSupporte(
        "Format Office ancien non pris en charge (PowerPoint .ppt ou autre). "
        "Enregistrez le fichier en .docx, .xlsx ou .pptx."
    )


def detecter_format(contenu: bytes, nom_fichier: str = "") -> str:
    if not contenu:
        raise DocumentIllisible("Le fichier est vide.")

    if contenu.startswith(b"%PDF"):
        return "pdf"
    if contenu.startswith(_SIGNATURE_OLE):
        return _detecter_ole(contenu)
    if contenu[:512].lstrip().startswith(b"{\\rtf"):
        return "rtf"
    if contenu[:4] == b"RIFF" and contenu[8:12] == b"WEBP":
        return "image"
    if any(contenu.startswith(sig) for sig in _SIGNATURES_IMAGE):
        return "image"

    if contenu.startswith(b"PK\x03\x04"):
        noms = set(_verifier_zip(contenu).namelist())
        if "word/document.xml" in noms:
            return "docx"
        if "xl/workbook.xml" in noms:
            return "xlsx"
        if "ppt/presentation.xml" in noms:
            return "pptx"
        if "mimetype" in noms:
            try:
                mimetype = _verifier_zip(contenu).read("mimetype").decode("ascii", errors="ignore").strip()
            except (KeyError, UnicodeDecodeError, zipfile.BadZipFile):
                mimetype = ""
            if mimetype == "application/vnd.oasis.opendocument.spreadsheet" and "content.xml" in noms:
                return "ods"
            if mimetype == "application/vnd.oasis.opendocument.text" and "content.xml" in noms:
                return "odt"
        raise FormatNonSupporte("Archive non reconnue : formats acceptés : Word, Excel, PowerPoint, ODS et ODT (.docx, .xlsx, .pptx, .ods, .odt).")

    # Formats texte : l'extension sert d'indice, le contenu tranche.
    if b"\x00" in contenu[:2048] and not contenu.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise FormatNonSupporte("Format de fichier non reconnu.")
    debut = decoder_texte(contenu[:4096]).lstrip()
    ext = _extension(nom_fichier)

    if debut.startswith("<"):
        return "xml"
    if debut.startswith(("{", "[")):
        try:
            json.loads(decoder_texte(contenu))
            return "json"
        except ValueError:
            pass
    if ext in ("csv", "tsv"):
        return "csv"
    if ext == "txt":
        return "txt"
    if ext in ("json", "xml"):
        raise DocumentIllisible(f"Le fichier .{ext} est invalide ou corrompu.")
    if debut and (debut.count(";") + debut.count("\t") + debut.count(",")) >= 3 and "\n" in debut:
        return "csv"
    return "txt"


# --------------------------------------------------------------------------
# OCR
# --------------------------------------------------------------------------

def _langues_ocr_disponibles(pytesseract) -> str:
    """N'active que les packs réellement installés dans l'image Docker."""
    try:
        disponibles = set(pytesseract.get_languages(config=""))
    except Exception:
        disponibles = {"eng"}
    choisies = [langue for langue in ("fra", "ara", "eng") if langue in disponibles]
    return "+".join(choisies) or "eng"


def _angle_inclinaison(gris) -> float:
    """Angle (degres, -10 a +10, pas de 0,5) qui aligne les lignes de texte a l'horizontale.

    Methode du profil de projection : une fois redresse, le nombre de pixels d'encre par ligne alterne
    fortement (lignes de texte / interlignes), donc la variance du profil est maximale. PIL seul, sur une vignette."""
    from PIL import Image

    mini = gris.resize((700, max(1, int(gris.height * 700 / max(gris.width, 1)))), Image.Resampling.BILINEAR)
    encre = mini.point(lambda p: 255 if p < 140 else 0)
    if encre.getbbox() is None:
        return 0.0
    meilleur, score_max = 0.0, -1.0
    for dixiemes in range(-20, 21):
        a = dixiemes * 0.5
        r = encre.rotate(a, resample=Image.Resampling.NEAREST, fillcolor=0)
        profil = list(r.resize((1, r.height), Image.Resampling.BOX).getdata())
        moyenne = sum(profil) / len(profil)
        variance = sum((p - moyenne) ** 2 for p in profil)
        if variance > score_max * 1.0001:      # a egalite, on garde l'angle le plus proche de 0
            meilleur, score_max = a, variance
    return meilleur


def _preparer_image_ocr(image):
    """Améliore le contraste et la résolution sans modifier le fichier original."""
    from PIL import Image, ImageOps, ImageFilter

    image = ImageOps.exif_transpose(image).convert("L")
    image = ImageOps.autocontrast(image)
    angle = _angle_inclinaison(image)
    if abs(angle) >= 0.5:
        image = image.rotate(angle, expand=True, fillcolor=255, resample=Image.Resampling.BICUBIC)
    # Tesseract lit mieux les petits caractères lorsque la largeur est suffisante.
    if image.width < 1600:
        facteur = min(2.0, 1600 / max(image.width, 1))
        image = image.resize(
            (int(image.width * facteur), int(image.height * facteur)),
            Image.Resampling.LANCZOS,
        )
    image = image.filter(ImageFilter.SHARPEN)
    return image


def _part_mots_incertains(pytesseract, image, langues: str) -> float:
    """Part (0 a 1) des mots dont la confiance OCR est faible ; 1.0 si aucun texte n'est lu."""
    d = pytesseract.image_to_data(image, lang=langues, config="--oem 1 --psm 6", output_type=pytesseract.Output.DICT)
    confiances = [float(c) for mot, c in zip(d["text"], d["conf"]) if len(mot.strip()) >= 2 and float(c) >= 0]
    if not confiances:
        return 1.0
    return sum(1 for c in confiances if c < CONFIANCE_MOT_SURE) / len(confiances)


def _ocr_image(image) -> str:
    import pytesseract

    preparee = _preparer_image_ocr(image)
    langues = _langues_ocr_disponibles(pytesseract)
    liste = langues.split("+")
    if "ara" in liste and len(liste) > 1:
        latines = "+".join(l for l in liste if l != "ara")
        if _part_mots_incertains(pytesseract, preparee, latines) <= SEUIL_MOTS_INCERTAINS:
            langues = latines   # document latin : meilleure lecture des chiffres, plus rapide
    # Les modes 6 et 11 couvrent respectivement les blocs de texte et les
    # documents à mise en page libre. On conserve le résultat le plus fourni.
    resultats = []
    for psm in (6, 11):
        texte = pytesseract.image_to_string(
            preparee, lang=langues, config=f"--oem 1 --psm {psm}"
        ).strip()
        if texte:
            resultats.append(texte)
    return max(resultats, key=len) if resultats else ""


def _ocr_disponible() -> bool:
    try:
        import pytesseract
        pytesseract.get_tesseract_version()
        return True
    except Exception:
        return False


# --------------------------------------------------------------------------
# Lecteurs par format
# --------------------------------------------------------------------------

def _lire_pdf(contenu: bytes) -> DocumentLu:
    from pypdf import PdfReader

    try:
        lecteur = PdfReader(io.BytesIO(contenu))
        if lecteur.is_encrypted:
            try:
                lecteur.decrypt("")
            except Exception as exc:
                raise DocumentIllisible("PDF protégé par mot de passe : impossible de le lire.") from exc
        textes = [(page.extract_text() or "").strip() for page in lecteur.pages]
    except DocumentIllisible:
        raise
    except Exception as exc:
        raise DocumentIllisible("PDF corrompu ou illisible.") from exc

    nb_pages = len(textes)
    doc = DocumentLu(format="pdf", texte="\n\n".join(t for t in textes if t), pages=nb_pages)

    moyenne = (sum(len(t) for t in textes) / nb_pages) if nb_pages else 0
    if nb_pages and moyenne < SEUIL_TEXTE_PAR_PAGE:
        doc.avertissements.append("PDF numérisé (peu ou pas de texte) : lecture par OCR.")
        if not _ocr_disponible():
            doc.avertissements.append("OCR indisponible sur ce serveur : le contenu n'a pas pu être lu.")
        else:
            try:
                import pypdfium2 as pdfium

                pages_ocr = []
                pdf = pdfium.PdfDocument(contenu)
                try:
                    for i in range(len(pdf)):
                        if i >= MAX_PAGES_OCR:
                            doc.avertissements.append(f"OCR limité aux {MAX_PAGES_OCR} premières pages.")
                            break
                        image = pdf[i].render(scale=200 / 72).to_pil()
                        pages_ocr.append(_ocr_image(image).strip())
                finally:
                    pdf.close()
                texte_ocr = "\n\n".join(t for t in pages_ocr if t)
                if texte_ocr:
                    doc.texte = texte_ocr
                    doc.ocr_utilise = True
            except Exception:
                doc.avertissements.append("Échec de l'OCR sur ce PDF.")
    return doc


def _lire_image(contenu: bytes) -> DocumentLu:
    from PIL import Image, ImageSequence

    try:
        image = Image.open(io.BytesIO(contenu))
        image.load()
    except Exception as exc:
        raise DocumentIllisible("Image corrompue ou illisible.") from exc
    if image.width * image.height > MAX_PIXELS_IMAGE:
        raise FichierTropVolumineux("Image trop grande (résolution excessive).")

    doc = DocumentLu(format="image", pages=getattr(image, "n_frames", 1))
    if not _ocr_disponible():
        doc.avertissements.append("OCR indisponible sur ce serveur : l'image n'a pas pu être lue.")
        return doc

    textes = []
    for i, cadre in enumerate(ImageSequence.Iterator(image)):
        if i >= MAX_PAGES_OCR:
            doc.avertissements.append(f"OCR limité aux {MAX_PAGES_OCR} premières pages.")
            break
        textes.append(_ocr_image(cadre.convert("L")).strip())
    doc.texte = "\n\n".join(t for t in textes if t)
    doc.ocr_utilise = True
    return doc


def _lire_docx(contenu: bytes) -> DocumentLu:
    from docx import Document

    try:
        document = Document(io.BytesIO(contenu))
    except Exception as exc:
        raise DocumentIllisible("Document Word corrompu ou illisible.") from exc

    lignes = [p.text.strip() for p in document.paragraphs if p.text.strip()]
    tableaux = []
    for tableau in document.tables:
        rangees = [[cellule.text.strip() for cellule in rangee.cells] for rangee in tableau.rows]
        tableaux.append(rangees)
        lignes.extend(" | ".join(r) for r in rangees if any(r))
    return DocumentLu(format="docx", texte="\n".join(lignes), tableaux=tableaux)


def _texte_cellule(valeur) -> str:
    if valeur is None:
        return ""
    if hasattr(valeur, "isoformat"):
        return valeur.isoformat()
    return str(valeur).strip()


def _lire_xlsx(contenu: bytes) -> DocumentLu:
    from openpyxl import load_workbook

    try:
        classeur = load_workbook(io.BytesIO(contenu), read_only=True, data_only=True)
    except Exception as exc:
        raise DocumentIllisible("Classeur Excel corrompu ou illisible.") from exc

    doc = DocumentLu(format="xlsx")
    lignes_texte = []
    for feuille in classeur.worksheets:
        rangees = []
        for i, rangee in enumerate(feuille.iter_rows(values_only=True)):
            if i >= MAX_LIGNES_TABLEUR:
                doc.avertissements.append(f"Feuille « {feuille.title} » tronquée à {MAX_LIGNES_TABLEUR} lignes.")
                break
            cellules = [_texte_cellule(c) for c in rangee]
            if any(cellules):
                rangees.append(cellules)
        if rangees:
            doc.tableaux.append(rangees)
            lignes_texte.append(f"## Feuille : {feuille.title}")
            lignes_texte.extend(" | ".join(r) for r in rangees)
    classeur.close()
    doc.texte = "\n".join(lignes_texte)
    return doc


def _nom_balise_xml(balise: str) -> str:
    return balise.rsplit("}", 1)[-1]


def _texte_ods_cellule(cellule) -> str:
    """Récupère le texte affiché ou la valeur typée d'une cellule OpenDocument."""
    paragraphes = []
    for element in cellule.iter():
        if _nom_balise_xml(element.tag) == "p":
            texte = "".join(element.itertext()).strip()
            if texte:
                paragraphes.append(texte)
    if paragraphes:
        return " ".join(paragraphes)

    # Les cellules numériques, dates et booléennes peuvent stocker leur valeur
    # dans les attributs XML sans élément text:p.
    attributs = {_nom_balise_xml(k): v for k, v in cellule.attrib.items()}
    for cle in ("date-value", "time-value", "boolean-value", "string-value", "value"):
        if attributs.get(cle) is not None:
            return str(attributs[cle]).strip()
    return ""


def _lire_ods(contenu: bytes) -> DocumentLu:
    """Lit les feuilles d'un ODS avec XML durci et limites de répétition."""
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException

    try:
        archive = _verifier_zip(contenu)
        xml = archive.read("content.xml")
        racine = ElementTree.fromstring(xml)
    except (KeyError, zipfile.BadZipFile) as exc:
        raise DocumentIllisible("Classeur ODS corrompu ou incomplet.") from exc
    except DefusedXmlException as exc:
        raise DocumentIllisible("Classeur ODS refusé : entités ou DTD externes interdites.") from exc
    except ElementTree.ParseError as exc:
        raise DocumentIllisible("Contenu XML du classeur ODS invalide.") from exc

    doc = DocumentLu(format="ods")
    textes = []
    nb_lignes_total = 0
    for table in (e for e in racine.iter() if _nom_balise_xml(e.tag) == "table"):
        nom_feuille = next((v for k, v in table.attrib.items() if _nom_balise_xml(k) == "name"), "Feuille")
        rangees = []
        for ligne in (e for e in table.iter() if _nom_balise_xml(e.tag) == "table-row"):
            repetitions_ligne = next((v for k, v in ligne.attrib.items() if _nom_balise_xml(k) == "number-rows-repeated"), "1")
            try:
                repetitions_ligne = max(1, min(int(repetitions_ligne), MAX_LIGNES_TABLEUR - nb_lignes_total))
            except (TypeError, ValueError):
                repetitions_ligne = 1
            cellules = []
            for cellule in ligne:
                type_cellule = _nom_balise_xml(cellule.tag)
                if type_cellule not in ("table-cell", "covered-table-cell"):
                    continue
                valeur = _texte_ods_cellule(cellule)
                repetitions_colonne = next((v for k, v in cellule.attrib.items() if _nom_balise_xml(k) == "number-columns-repeated"), "1")
                try:
                    repetitions_colonne = max(1, min(int(repetitions_colonne), 256 - len(cellules)))
                except (TypeError, ValueError):
                    repetitions_colonne = 1
                cellules.extend([valeur] * repetitions_colonne)
                if len(cellules) >= 256:
                    cellules = cellules[:256]
                    doc.avertissements.append("Certaines colonnes ODS ont été limitées à 256 cellules par ligne.")
                    break
            if any(cellules):
                repetitions_reelles = min(repetitions_ligne, MAX_LIGNES_TABLEUR - nb_lignes_total)
                rangees.extend([cellules.copy() for _ in range(repetitions_reelles)])
                nb_lignes_total += repetitions_reelles
            if nb_lignes_total >= MAX_LIGNES_TABLEUR:
                doc.avertissements.append(f"Classeur ODS tronqué à {MAX_LIGNES_TABLEUR} lignes.")
                break
        if rangees:
            doc.tableaux.append(rangees)
            textes.append(f"## Feuille : {nom_feuille}")
            textes.extend(" | ".join(r) for r in rangees)
        if nb_lignes_total >= MAX_LIGNES_TABLEUR:
            break
    doc.texte = "\n".join(textes)
    return doc


def _lire_csv(contenu: bytes) -> DocumentLu:
    texte = decoder_texte(contenu)
    echantillon = texte[:4096]
    try:
        dialecte = csv.Sniffer().sniff(echantillon, delimiters=",;\t|")
    except csv.Error:
        premiere = echantillon.splitlines()[0] if echantillon else ""
        dialecte = csv.excel_tab if "\t" in premiere else csv.excel
        if premiere.count(";") > premiere.count(","):
            dialecte = type("PointVirgule", (csv.excel,), {"delimiter": ";"})

    doc = DocumentLu(format="csv")
    rangees = []
    for i, rangee in enumerate(csv.reader(io.StringIO(texte), dialecte)):
        if i >= MAX_LIGNES_TABLEUR:
            doc.avertissements.append(f"CSV tronqué à {MAX_LIGNES_TABLEUR} lignes.")
            break
        cellules = [c.strip() for c in rangee]
        if any(cellules):
            rangees.append(cellules)
    doc.tableaux = [rangees] if rangees else []
    doc.texte = "\n".join(" | ".join(r) for r in rangees)
    return doc


def _parcourir_formes(formes, lignes, tableaux):
    for forme in formes:
        if getattr(forme, "has_text_frame", False) and forme.text_frame.text.strip():
            lignes.append(forme.text_frame.text.strip())
        if getattr(forme, "has_table", False) and forme.has_table:
            rangees = [[c.text.strip() for c in r.cells] for r in forme.table.rows]
            tableaux.append(rangees)
            lignes.extend(" | ".join(r) for r in rangees if any(r))
        if hasattr(forme, "shapes"):          # groupe de formes
            _parcourir_formes(forme.shapes, lignes, tableaux)


def _lire_pptx(contenu: bytes) -> DocumentLu:
    from pptx import Presentation

    try:
        presentation = Presentation(io.BytesIO(contenu))
    except Exception as exc:
        raise DocumentIllisible("Présentation PowerPoint corrompue ou illisible.") from exc

    lignes, tableaux = [], []
    for numero, diapo in enumerate(presentation.slides, start=1):
        lignes.append(f"## Diapositive {numero}")
        _parcourir_formes(diapo.shapes, lignes, tableaux)
    return DocumentLu(format="pptx", texte="\n".join(lignes), tableaux=tableaux, pages=len(presentation.slides))


def _nom_sans_espace_de_noms(balise: str) -> str:
    return balise.rsplit("}", 1)[-1]


def _lire_xml(contenu: bytes) -> DocumentLu:
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException

    try:
        racine = ElementTree.fromstring(contenu)
    except DefusedXmlException as exc:
        raise DocumentIllisible("XML refusé : entités ou DTD externes interdites (sécurité).") from exc
    except ElementTree.ParseError as exc:
        raise DocumentIllisible("Fichier XML invalide.") from exc

    lignes = []

    def descendre(element, chemin):
        nom = f"{chemin}/{_nom_sans_espace_de_noms(element.tag)}"
        for attribut, valeur in element.attrib.items():
            lignes.append(f"{nom}@{_nom_sans_espace_de_noms(attribut)}: {valeur}")
        enfants = list(element)
        valeur = (element.text or "").strip()
        if valeur and not enfants:
            lignes.append(f"{nom}: {valeur}")
        for enfant in enfants:
            if len(lignes) < MAX_CARACTERES // 20:
                descendre(enfant, nom)

    descendre(racine, "")
    return DocumentLu(format="xml", texte="\n".join(lignes))


def _lire_json(contenu: bytes) -> DocumentLu:
    try:
        donnees = json.loads(decoder_texte(contenu))
    except ValueError as exc:
        raise DocumentIllisible("Fichier JSON invalide.") from exc
    return DocumentLu(format="json", texte=json.dumps(donnees, indent=2, ensure_ascii=False))


def _lire_txt(contenu: bytes) -> DocumentLu:
    return DocumentLu(format="txt", texte=decoder_texte(contenu).strip())



def _lire_xls(contenu: bytes) -> DocumentLu:
    """Ancien classeur Excel (.xls) : lecture seule avec xlrd."""
    import xlrd

    try:
        classeur = xlrd.open_workbook(file_contents=contenu, on_demand=True)
    except Exception as exc:
        raise DocumentIllisible("Classeur Excel (.xls) corrompu, protégé ou illisible.") from exc
    doc = DocumentLu(format="xls")
    lignes_texte = []
    for feuille in classeur.sheets():
        rangees = []
        for i in range(feuille.nrows):
            if i >= MAX_LIGNES_TABLEUR:
                doc.avertissements.append(f"Feuille « {feuille.name} » tronquée à {MAX_LIGNES_TABLEUR} lignes.")
                break
            cellules = []
            for c in feuille.row(i):
                try:
                    if c.ctype == xlrd.XL_CELL_DATE:
                        valeur = xlrd.xldate.xldate_as_datetime(c.value, classeur.datemode).date().isoformat()
                    elif c.ctype == xlrd.XL_CELL_NUMBER:
                        valeur = str(int(c.value)) if float(c.value).is_integer() else str(c.value)
                    else:
                        valeur = _texte_cellule(c.value)
                except Exception:
                    valeur = str(c.value)
                cellules.append(valeur)
            if any(cellules):
                rangees.append(cellules)
        if rangees:
            doc.tableaux.append(rangees)
            lignes_texte.append(f"## Feuille : {feuille.name}")
            lignes_texte.extend(" | ".join(r) for r in rangees)
    classeur.release_resources()
    doc.texte = "\n".join(lignes_texte)
    return doc


def _lire_doc(contenu: bytes) -> DocumentLu:
    """Ancien document Word (.doc) : texte extrait par antiword (processus isole, delai borne)."""
    import shutil
    import subprocess
    import tempfile

    exe = shutil.which("antiword")
    if not exe:
        raise FormatNonSupporte(
            "La lecture des anciens .doc n'est pas disponible sur ce serveur (antiword absent). "
            "Enregistrez le fichier en .docx."
        )
    with tempfile.NamedTemporaryFile(suffix=".doc") as f:
        f.write(contenu)
        f.flush()
        try:
            r = subprocess.run([exe, "-m", "UTF-8.txt", "-w", "0", f.name], capture_output=True, timeout=30)
        except subprocess.TimeoutExpired as exc:
            raise DocumentIllisible("Lecture du document .doc abandonnée (trop longue).") from exc
    if r.returncode != 0:
        raise DocumentIllisible("Document Word (.doc) illisible, protégé ou corrompu.")
    return DocumentLu(format="doc", texte=r.stdout.decode("utf-8", errors="replace").strip())


def _lire_rtf(contenu: bytes) -> DocumentLu:
    """Texte enrichi RTF : les codes de mise en forme sont retires (accents et caracteres Unicode conserves)."""
    from striprtf.striprtf import rtf_to_text

    try:
        texte = rtf_to_text(contenu.decode("latin-1"), encoding="cp1252", errors="ignore")
    except Exception as exc:
        raise DocumentIllisible("Document RTF corrompu ou illisible.") from exc
    return DocumentLu(format="rtf", texte="\n".join(l.rstrip() for l in texte.splitlines() if l.strip()))


_NS_ODF_TEXTE = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"


def _texte_odf(noeud) -> str:
    morceaux = [noeud.text or ""]
    for e in noeud:
        balise = e.tag.rsplit("}", 1)[-1]
        if balise == "s":
            try:
                morceaux.append(" " * max(1, min(int(e.get(_NS_ODF_TEXTE + "c", "1")), 100)))
            except ValueError:
                morceaux.append(" ")
        elif balise == "tab":
            morceaux.append("\t")
        elif balise == "line-break":
            morceaux.append("\n")
        else:
            morceaux.append(_texte_odf(e))
        morceaux.append(e.tail or "")
    return "".join(morceaux)


def _lire_odt(contenu: bytes) -> DocumentLu:
    """Document texte OpenDocument (.odt) : paragraphes, titres, listes et tableaux, XML durci."""
    from defusedxml import ElementTree
    from defusedxml.common import DefusedXmlException

    try:
        racine = ElementTree.fromstring(_verifier_zip(contenu).read("content.xml"))
    except (KeyError, zipfile.BadZipFile) as exc:
        raise DocumentIllisible("Document ODT corrompu ou incomplet.") from exc
    except DefusedXmlException as exc:
        raise DocumentIllisible("Document ODT refusé : entités ou DTD externes interdites.") from exc
    except ElementTree.ParseError as exc:
        raise DocumentIllisible("Contenu XML du document ODT invalide.") from exc

    doc = DocumentLu(format="odt")
    lignes = []

    def paragraphes(noeud):
        for e in noeud:
            balise = e.tag.rsplit("}", 1)[-1]
            if balise in ("p", "h"):
                t = _texte_odf(e).strip()
                if t:
                    lignes.append(t)
            elif balise == "table":
                rangees = []
                for rangee in e.iter():
                    if rangee.tag.rsplit("}", 1)[-1] == "table-row":
                        cellules = [_texte_odf(c).strip() for c in rangee if c.tag.rsplit("}", 1)[-1] == "table-cell"]
                        if any(cellules):
                            rangees.append(cellules)
                if rangees:
                    doc.tableaux.append(rangees)
                    lignes.extend(" | ".join(r) for r in rangees)
            elif balise in ("list", "list-item", "section", "text", "body"):
                paragraphes(e)

    paragraphes(racine)
    doc.texte = "\n".join(lignes)
    return doc


_LECTEURS = {
    "pdf": _lire_pdf, "image": _lire_image, "docx": _lire_docx, "xlsx": _lire_xlsx,
    "csv": _lire_csv, "ods": _lire_ods, "pptx": _lire_pptx, "xml": _lire_xml, "json": _lire_json, "txt": _lire_txt,
    "doc": _lire_doc, "xls": _lire_xls, "odt": _lire_odt, "rtf": _lire_rtf,
}


def lire_document(contenu: bytes, nom_fichier: str = "") -> DocumentLu:
    """Point d'entrée : détecte le format par le contenu puis extrait texte et tableaux."""
    if len(contenu) > TAILLE_MAX_IMAGE_OCTETS:
        raise FichierTropVolumineux(
            f"Fichier trop volumineux (maximum {TAILLE_MAX_IMAGE_OCTETS // (1024 * 1024)} Mo)."
        )
    format_detecte = detecter_format(contenu, nom_fichier)
    if format_detecte != "image" and len(contenu) > TAILLE_MAX_OCTETS:
        raise FichierTropVolumineux(
            f"Fichier trop volumineux (maximum {TAILLE_MAX_OCTETS // (1024 * 1024)} Mo ; "
            f"{TAILLE_MAX_IMAGE_OCTETS // (1024 * 1024)} Mo pour les images et scans)."
        )
    doc = _LECTEURS[format_detecte](contenu)

    if len(doc.texte) > MAX_CARACTERES:
        doc.texte = doc.texte[:MAX_CARACTERES]
        doc.avertissements.append("Texte tronqué : document très long.")
    if not doc.texte.strip() and not doc.tableaux:
        doc.avertissements.append("Aucun texte détecté dans le document.")
    return doc
