"""Moteur d'importation : detection du format, apercu, correspondance des champs, validation,
detection des doublons et rapport d'erreurs ligne par ligne.

Principe : `preparer()` ne modifie JAMAIS la base (apercu). `executer()` applique le plan dans la
transaction de l'appelant. Tout ce qui est lu depuis un fichier est traite comme une donnee non fiable.
"""
from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from psycopg2 import errors as pg_errors
from psycopg2 import sql

from app.services import transferts

TAILLE_MAX_OCTETS = 25 * 1024 * 1024
LIGNES_MAX = 10_000
ERREURS_MAX_AFFICHEES = 200
CLE_EXCEDENT = "__extra__"  # champs en trop d'une ligne CSV (decimale avec virgule non protegee, guillemets manquants)

# Colonnes qui identifient une ligne deja existante, par ordre de priorite (la premiere non vide sert de cle).
CLES_DOUBLON = {
    "client": ("email", "nom"),
    "fournisseur": ("email", "nom"),
    "produit": ("reference",),
    "departement": ("nom",),
    "facture": ("numero",),
    "devis": ("numero",),
    "commande": ("numero",),
}

# Noms alternatifs courants (apres normalisation) -> colonne cible.
SYNONYMES = {
    "nom": {"name", "nom_complet", "raison_sociale", "societe", "entreprise", "designation", "libelle", "client", "fournisseur"},
    "email": {"mail", "e_mail", "courriel", "adresse_email", "adresse_mail", "email_address"},
    "telephone": {"tel", "phone", "mobile", "gsm", "numero_telephone", "n_tel", "portable"},
    "adresse": {"address", "adr", "adresse_postale", "localisation"},
    "reference": {"ref", "code", "sku", "code_article", "reference_produit", "code_produit"},
    "prix_unitaire": {"prix", "prix_unitaire_ht", "pu", "price", "prix_ht", "tarif"},
    "stock_actuel": {"stock", "quantite", "qte", "quantite_stock", "qty"},
    "taux_tva": {"tva", "taux_de_tva", "vat"},
    "categorie": {"category", "famille", "type_produit"},
    "numero": {"n", "num", "numero_facture", "no"},
}


class ImportRefuse(Exception):
    """Import refuse : porte le rapport complet (erreurs ligne par ligne) pour le client."""

    def __init__(self, message: str, rapport: dict):
        super().__init__(message)
        self.message, self.rapport = message, rapport


# ---------------------------------------------------------------- detection du format
def detecter_format(nom_fichier: str | None, data: bytes) -> tuple[str, str | None]:
    """(format detecte, avertissement). Le CONTENU tranche ; l'extension n'est qu'un indice."""
    ext = nom_fichier.rsplit(".", 1)[-1].lower() if nom_fichier and "." in nom_fichier else ""
    if not data:
        raise ValueError("Le fichier est vide.")
    detecte = None
    if data.startswith(b"SQLite format 3\x00"):
        detecte = "sqlite"
    elif data[:2] == b"\x1f\x8b":
        detecte = "gz"
    elif data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                noms = set(z.namelist())
                if "[Content_Types].xml" in noms and any(n.startswith("xl/") for n in noms):
                    detecte = "xlsx"
                elif "mimetype" in noms and b"opendocument.spreadsheet" in z.read("mimetype"):
                    detecte = "ods"
                elif "mimetype" in noms or "[Content_Types].xml" in noms:
                    raise ValueError("Ce document (Word, texte...) n'est pas un tableau : utilisez le module IDP pour l'extraire.")
                else:
                    detecte = "zip"
        except zipfile.BadZipFile:
            raise ValueError("Archive ZIP corrompue.")
    elif data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        if ext in ("xls", ""):
            detecte = "xls"
        else:
            raise ValueError("Ancien document Office (.doc/.ppt) : non importable comme tableau.")
    elif data[257:262] == b"ustar":
        detecte = "tar"
    elif ext == "dbf" and data[0] in (0x02, 0x03, 0x30, 0x31, 0x43, 0x83, 0x8B, 0xF5, 0xE5):
        detecte = "dbf"
    elif data[:4] in (b"RIFF", b"\x89PNG", b"\xff\xd8\xff\xe0", b"\xff\xd8\xff\xe1") or data[:2] in (b"BM",) or data[:4] in (b"II*\x00", b"MM\x00*"):
        raise ValueError("Image detectee : utilisez le module IDP (OCR) pour extraire les donnees d'un document numerise.")
    elif data[:5] == b"%PDF-":
        raise ValueError("PDF detecte : utilisez le module IDP pour extraire les donnees d'un document PDF.")
    elif ext in ("bak", "cdx", "sql"):
        raise ValueError(f"Le format .{ext} n'est pas importable ici (sauvegardes techniques / scripts SQL).")
    else:
        debut = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
        if debut[:1] in (b"{", b"["):
            detecte = "json"
        elif debut[:1] == b"<":
            detecte = "xml"
        elif ext in ("yaml", "yml"):
            detecte = "yaml"
        else:
            detecte = "csv"  # CSV, TXT delimite : separateur et encodage detectes a la lecture
    avertissement = None
    attendu = {"yml": "yaml", "txt": "csv"}.get(ext, ext)
    if ext and attendu != detecte and not (attendu in ("csv",) and detecte == "csv"):
        if not (detecte == "csv" and ext in ("txt", "csv", "tsv")):
            avertissement = f"L'extension .{ext} ne correspond pas au contenu : fichier traite comme {detecte.upper()}."
    return detecte, avertissement


# ---------------------------------------------------------------- lecture
def lire_fichier(nom_fichier: str | None, data: bytes, format_force: str | None = None):
    if len(data) > TAILLE_MAX_OCTETS:
        raise ValueError("Fichier limite a 25 Mo.")
    avertissement = None
    if format_force:
        fmt = format_force.lower()
    else:
        fmt, avertissement = detecter_format(nom_fichier, data)
    if fmt not in transferts.FORMATS_IMPORT:
        raise ValueError("Format non pris en charge : " + fmt)
    records = transferts.decoder(data, fmt)
    if not isinstance(records, list):
        raise ValueError("Structure de fichier non reconnue (liste de lignes attendue).")
    if not records:
        raise ValueError("Le fichier ne contient aucune ligne de donnees.")
    if len(records) > LIGNES_MAX:
        raise ValueError(f"Maximum {LIGNES_MAX} lignes par import.")
    if not all(isinstance(r, dict) for r in records):
        raise ValueError("Chaque ligne doit etre un objet (cle: valeur).")
    colonnes: list[str] = []
    for r in records:
        for k in r:
            if k is not None and str(k) != CLE_EXCEDENT and str(k) not in colonnes:
                colonnes.append(str(k))
    records = [{str(k): v for k, v in r.items() if k is not None} for r in records]
    return fmt, avertissement, colonnes, records


# ---------------------------------------------------------------- mapping
def normaliser_nom(texte) -> str:
    t = unicodedata.normalize("NFKD", str(texte)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "_", t.lower()).strip("_")


def suggerer_mapping(colonnes_fichier: list[str], cibles: list[str]) -> dict:
    """Correspondance automatique : nom identique (apres normalisation) puis synonymes. Une cible = une seule colonne."""
    normal_cibles = {normaliser_nom(c): c for c in cibles}
    mapping, prises = {}, set()
    for col in colonnes_fichier:
        n = normaliser_nom(col)
        cible = normal_cibles.get(n)
        if cible is None:
            cible = next((c for c in cibles if n in SYNONYMES.get(c, ())), None)
        if cible is None and len(n) == 10:   # nom tronque a 10 caracteres par le format DBF : accepte s'il est sans ambiguite
            candidats = [c for k, c in normal_cibles.items() if k.startswith(n) and len(k) > 10]
            cible = candidats[0] if len(candidats) == 1 else None
        if cible is None and len(n) == 10:
            # DBF tronque les noms de champs a 10 caracteres : correspondance par prefixe si non ambigue
            candidats = [c for c in cibles if normaliser_nom(c).startswith(n) and len(c) > 10]
            cible = candidats[0] if len(candidats) == 1 else None
        if cible and cible not in prises:
            mapping[col] = cible
            prises.add(cible)
        else:
            mapping[col] = None
    return mapping


# ---------------------------------------------------------------- validation des valeurs
_VRAI, _FAUX = {"1", "true", "vrai", "oui", "yes", "y", "o", "t"}, {"0", "false", "faux", "non", "no", "n", "f"}


def _vide(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def coercer(valeur, meta: dict):
    """Convertit une valeur de fichier vers le type de la colonne. ValueError(message) si impossible."""
    if _vide(valeur):
        return None
    t = meta["type"]
    s = valeur.strip() if isinstance(valeur, str) else valeur
    if t in ("integer", "bigint", "smallint"):
        if isinstance(s, bool):
            raise ValueError("entier attendu")
        if isinstance(s, (int,)):
            return s
        if isinstance(s, float) and s.is_integer():
            return int(s)
        if isinstance(s, str):
            propre = s.replace("\u00a0", "").replace(" ", "")
            if re.fullmatch(r"[+-]?\d+", propre):
                return int(propre)
            if re.fullmatch(r"[+-]?\d+[.,]0+", propre):
                return int(re.split(r"[.,]", propre)[0])
        raise ValueError("entier attendu")
    if t in ("numeric", "double precision", "real"):
        if isinstance(s, bool):
            raise ValueError("nombre attendu")
        if isinstance(s, (int, float, Decimal)):
            return Decimal(str(s))
        propre = str(s).replace("\u00a0", "").replace(" ", "")
        if propre.count(",") == 1 and "." not in propre:
            propre = propre.replace(",", ".")
        elif propre.count(",") >= 1 and "." in propre:
            propre = propre.replace(",", "")
        try:
            return Decimal(propre)
        except InvalidOperation:
            raise ValueError("nombre attendu (ex. 1250,50)")
    if t == "boolean":
        if isinstance(s, bool):
            return s
        m = str(s).strip().lower()
        if m in _VRAI:
            return True
        if m in _FAUX:
            return False
        raise ValueError("booleen attendu (oui/non, vrai/faux, 1/0)")
    if t in ("date", "timestamp without time zone", "timestamp with time zone"):
        if isinstance(s, datetime):
            return s.date() if t == "date" else s
        if isinstance(s, date):
            return s if t == "date" else datetime(s.year, s.month, s.day)
        txt = str(s)
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%d/%m/%Y %H:%M"):
            try:
                d = datetime.strptime(txt, fmt)
                return d.date() if t == "date" else d
            except ValueError:
                continue
        raise ValueError("date attendue (AAAA-MM-JJ ou JJ/MM/AAAA)")
    # texte
    texte = str(s)
    maxi = meta.get("longueur")
    if maxi and len(texte) > maxi:
        raise ValueError(f"texte trop long ({len(texte)} > {maxi} caracteres)")
    return texte


def lire_meta_colonnes(cur, table: str) -> dict:
    cur.execute(
        "SELECT column_name, data_type, is_nullable, column_default, character_maximum_length, is_generated, is_identity "
        "FROM information_schema.columns WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position", (table,))
    meta = {}
    for nom, type_, nullable, defaut, longueur, genere, identite in cur.fetchall():
        if genere != "NEVER" or identite != "NO" or nom == "id":
            continue  # colonnes calculees / identifiants : jamais importees
        meta[nom] = {"type": type_, "obligatoire": nullable == "NO" and defaut is None, "longueur": longueur}
    return meta


# ---------------------------------------------------------------- doublons
def _cle(table: str, ligne: dict, colonnes_dispo):
    for col in CLES_DOUBLON.get(table, ()):
        if col in colonnes_dispo and not _vide(ligne.get(col)):
            return col, str(ligne[col]).strip().lower()
    return None


def _doublons_en_base(cur, table: str, cles: list) -> dict:
    """{(colonne, valeur): id_existant} pour les cles deja presentes dans la table."""
    par_col: dict[str, set] = {}
    for col, val in cles:
        par_col.setdefault(col, set()).add(val)
    trouves = {}
    for col, valeurs in par_col.items():
        cur.execute(sql.SQL("SELECT MIN(id), lower(btrim({c}::text)) FROM {t} WHERE lower(btrim({c}::text)) = ANY(%s) GROUP BY 2")
                    .format(c=sql.Identifier(col), t=sql.Identifier(table)), (list(valeurs),))
        for id_, val in cur.fetchall():
            trouves[(col, val)] = id_
    return trouves


# ---------------------------------------------------------------- analyse (apercu, sans ecriture)
def preparer(cur, table: str, nom_fichier, data: bytes, mapping_force: dict | None = None, format_force: str | None = None):
    if table not in transferts.TABLES_AUTORISEES:
        raise PermissionError("Table non autorisee.")
    meta = lire_meta_colonnes(cur, table)
    if not meta:
        raise LookupError("Table inexistante.")
    fmt, avertissement, colonnes, records = lire_fichier(nom_fichier, data, format_force)

    mapping = suggerer_mapping(colonnes, list(meta))
    if mapping_force:
        for col, cible in mapping_force.items():
            if col not in colonnes:
                raise ValueError(f"Colonne du fichier inconnue dans le mapping : {col}")
            if cible is not None and cible not in meta:
                raise ValueError(f"Colonne cible interdite ou inconnue : {cible}")
            mapping[col] = cible
        cibles_prises = [c for c in mapping.values() if c]
        if len(cibles_prises) != len(set(cibles_prises)):
            raise ValueError("Deux colonnes du fichier ne peuvent pas viser la meme colonne cible.")

    cibles_utilisees = {c for c in mapping.values() if c}
    manquantes = sorted(c for c, m in meta.items() if m["obligatoire"] and c not in cibles_utilisees)

    erreurs, lignes = [], []
    for i, rec in enumerate(records, 1):
        ligne, ok = {}, True
        if rec.get(CLE_EXCEDENT):
            ok = False
            erreurs.append({"ligne": i, "colonne": None, "valeur": ";".join(map(str, rec[CLE_EXCEDENT]))[:80],
                            "message": "plus de champs que l'en-tete (decimale avec virgule ou guillemets manquants ?)"})
        for col_fichier, cible in mapping.items():
            if not cible:
                continue
            brut = rec.get(col_fichier)
            try:
                ligne[cible] = coercer(brut, meta[cible])
            except ValueError as e:
                ok = False
                erreurs.append({"ligne": i, "colonne": col_fichier, "valeur": None if brut is None else str(brut)[:80], "message": str(e)})
        for col, m in meta.items():
            if m["obligatoire"] and col in cibles_utilisees and ligne.get(col) is None and ok_col(erreurs, i, col, mapping):
                ok = False
                col_f = next(k for k, v in mapping.items() if v == col)
                erreurs.append({"ligne": i, "colonne": col_f, "valeur": None, "message": "valeur obligatoire manquante"})
        lignes.append({"ligne": i, "valeurs": ligne, "ok": ok})

    # doublons : dans le fichier puis en base
    dispo = set(cibles_utilisees)
    vus: dict = {}
    cles_lignes = []
    doublons = []
    for l in lignes:
        k = _cle(table, l["valeurs"], dispo) if l["ok"] else None
        l["cle"] = k
        l["doublon"] = None
        if k is not None:
            cles_lignes.append(k)
            if k in vus:
                l["doublon"] = ("fichier", vus[k])
                doublons.append({"ligne": l["ligne"], "type": "fichier", "cle": {k[0]: k[1]}, "meme_que_ligne": vus[k]})
            else:
                vus[k] = l["ligne"]
        elif l["ok"] and not CLES_DOUBLON.get(table):
            signature = tuple(sorted((c, str(v)) for c, v in l["valeurs"].items()))
            if signature in vus:
                l["doublon"] = ("fichier", vus[signature])
                doublons.append({"ligne": l["ligne"], "type": "fichier", "cle": {"ligne_identique": True}, "meme_que_ligne": vus[signature]})
            else:
                vus[signature] = l["ligne"]
    en_base = _doublons_en_base(cur, table, list(set(cles_lignes))) if cles_lignes else {}
    for l in lignes:
        if l["cle"] in en_base and l["doublon"] is None:
            l["doublon"] = ("base", en_base[l["cle"]])
            doublons.append({"ligne": l["ligne"], "type": "base", "cle": {l["cle"][0]: l["cle"][1]}, "id_existant": en_base[l["cle"]]})

    rapport = {
        "format": fmt, "avertissement": avertissement, "table": table,
        "lignes_total": len(records), "lignes_valides": sum(1 for l in lignes if l["ok"]),
        "colonnes_fichier": colonnes, "mapping": mapping,
        "colonnes_ignorees": [c for c, v in mapping.items() if not v],
        "colonnes_cible": [{"nom": c, "type": m["type"], "obligatoire": m["obligatoire"]} for c, m in meta.items()],
        "colonnes_obligatoires_manquantes": manquantes,
        "cle_doublon": list(CLES_DOUBLON.get(table, ())),
        "apercu": [l["valeurs"] for l in lignes[:5]],
        "nb_erreurs": len(erreurs), "erreurs": erreurs[:ERREURS_MAX_AFFICHEES],
        "nb_doublons": len(doublons), "doublons": doublons[:ERREURS_MAX_AFFICHEES],
    }
    rapport["pret"] = not manquantes and not erreurs
    return rapport, lignes


def ok_col(erreurs, i, col, mapping) -> bool:
    """Evite de doubler une erreur deja signalee pour cette ligne et cette colonne."""
    col_f = next((k for k, v in mapping.items() if v == col), None)
    return not any(e["ligne"] == i and e["colonne"] == col_f for e in erreurs)


# ---------------------------------------------------------------- execution
def executer(cur, table: str, rapport: dict, lignes: list, doublons: str = "ignorer", erreurs: str = "strict") -> dict:
    if doublons not in ("ignorer", "mettre_a_jour", "refuser"):
        raise ValueError("Mode doublons invalide (ignorer, mettre_a_jour ou refuser).")
    if erreurs not in ("strict", "partiel"):
        raise ValueError("Mode erreurs invalide (strict ou partiel).")
    if rapport["colonnes_obligatoires_manquantes"]:
        raise ImportRefuse("Colonnes obligatoires non associees : " + ", ".join(rapport["colonnes_obligatoires_manquantes"]), rapport)

    a_inserer, a_mettre_a_jour, ignorees = [], [], 0
    rejets = list(rapport["erreurs"])
    nb_rejets = rapport["nb_erreurs"]
    for l in lignes:
        if not l["ok"]:
            continue
        if l["doublon"] is None:
            a_inserer.append(l)
        elif doublons == "refuser":
            nb_rejets += 1
            rejets.append({"ligne": l["ligne"], "colonne": None, "valeur": None, "message": "doublon refuse"})
        elif doublons == "ignorer" or l["doublon"][0] == "fichier":
            ignorees += 1
        else:
            a_mettre_a_jour.append(l)

    if nb_rejets and erreurs == "strict":
        rapport2 = dict(rapport, erreurs=(rejets)[:ERREURS_MAX_AFFICHEES], nb_erreurs=nb_rejets, pret=False)
        raise ImportRefuse(f"Import refuse : {nb_rejets} anomalie(s). Aucune ligne n'a ete integree.", rapport2)

    importees = mises_a_jour = echecs_base = 0
    for l in a_inserer:
        cols = [c for c, v in l["valeurs"].items() if v is not None]
        if not cols:
            continue
        cur.execute("SAVEPOINT ligne_import")
        try:
            cur.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(table), sql.SQL(",").join(map(sql.Identifier, cols)), sql.SQL(",").join(sql.Placeholder() * len(cols))),
                [l["valeurs"][c] for c in cols])
            importees += 1
        except (pg_errors.UniqueViolation, pg_errors.CheckViolation, pg_errors.ForeignKeyViolation, pg_errors.NotNullViolation) as e:
            cur.execute("ROLLBACK TO SAVEPOINT ligne_import")
            if erreurs == "strict":
                raise ImportRefuse(f"Ligne {l['ligne']} refusee par la base : {type(e).__name__}.", dict(rapport, pret=False))
            echecs_base += 1
            rejets.append({"ligne": l["ligne"], "colonne": None, "valeur": None, "message": f"refusee par la base ({type(e).__name__})"})
        cur.execute("RELEASE SAVEPOINT ligne_import")
    for l in a_mettre_a_jour:
        champs = [c for c, v in l["valeurs"].items() if v is not None and c != l["cle"][0]]
        if not champs:
            ignorees += 1
            continue
        cur.execute(sql.SQL("UPDATE {} SET {} WHERE id = %s").format(
            sql.Identifier(table), sql.SQL(",").join(sql.SQL("{} = %s").format(sql.Identifier(c)) for c in champs)),
            [l["valeurs"][c] for c in champs] + [l["doublon"][1]])
        mises_a_jour += 1
    return {
        "importees": importees, "mises_a_jour": mises_a_jour, "ignorees": ignorees,
        "rejetees": nb_rejets + echecs_base, "erreurs": rejets[:ERREURS_MAX_AFFICHEES],
    }
