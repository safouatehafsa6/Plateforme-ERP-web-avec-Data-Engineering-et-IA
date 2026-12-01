"""Moteur d'import : detection du format, lecture CSV francais, mapping, conversion des valeurs (sans base)."""
import gzip
import io
import json
import sqlite3
import unittest
import zipfile
from decimal import Decimal

from app.services import import_donnees as imp
from app.services import transferts


def _xlsx():
    from openpyxl import Workbook
    wb = Workbook(); ws = wb.active
    ws.append(["nom", "email"]); ws.append(["Ali", "ali@x.ma"])
    b = io.BytesIO(); wb.save(b); return b.getvalue()


class DetectionFormat(unittest.TestCase):
    def test_le_contenu_prime_sur_l_extension(self):
        fmt, avert = imp.detecter_format("clients.csv", _xlsx())
        self.assertEqual(fmt, "xlsx")
        self.assertIn("ne correspond pas", avert)

    def test_formats_reconnus_par_signature(self):
        con = sqlite3.connect(":memory:"); con.execute("create table t(a)"); 
        self.assertEqual(imp.detecter_format("x.bin", con.serialize())[0], "sqlite")
        self.assertEqual(imp.detecter_format("x", gzip.compress(b"a,b\n1,2"))[0], "gz")
        self.assertEqual(imp.detecter_format("x", b'[{"nom": "A"}]')[0], "json")
        self.assertEqual(imp.detecter_format("x", b"<rows><row><nom>A</nom></row></rows>")[0], "xml")
        self.assertEqual(imp.detecter_format("x.yaml", b"- nom: A")[0], "yaml")
        self.assertEqual(imp.detecter_format("x.txt", b"nom;email\nA;a@x.ma")[0], "csv")
        self.assertEqual(imp.detecter_format("x.zip", self._zip())[0], "zip")
        self.assertEqual(imp.detecter_format("x.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 50)[0], "xls")

    @staticmethod
    def _zip():
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z: z.writestr("a.csv", "a,b\n1,2")
        return b.getvalue()

    def test_documents_images_et_formats_techniques_orientes_ou_refuses(self):
        for contenu, nom, mot in ((b"%PDF-1.7 ...", "f.pdf", "IDP"), (b"\x89PNG\r\n\x1a\n", "f.png", "IDP"),
                                  (b"\xff\xd8\xff\xe0" + b"0" * 20, "f.jpg", "IDP"), (b"TAPE" + b"0" * 30, "f.bak", ".bak"),
                                  (b"a" * 10, "f.cdx", ".cdx"), (b"INSERT INTO x", "f.sql", ".sql")):
            with self.assertRaises(ValueError) as e:
                imp.detecter_format(nom, contenu)
            self.assertIn(mot, str(e.exception), nom)

    def test_word_et_vieux_office_refuses_avec_message_clair(self):
        b = io.BytesIO()
        with zipfile.ZipFile(b, "w") as z:
            z.writestr("[Content_Types].xml", "<x/>"); z.writestr("word/document.xml", "<x/>")
        with self.assertRaises(ValueError) as e: imp.detecter_format("f.docx", b.getvalue())
        self.assertIn("IDP", str(e.exception))
        with self.assertRaises(ValueError): imp.detecter_format("f.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 50)

    def test_fichier_vide(self):
        with self.assertRaises(ValueError): imp.detecter_format("a.csv", b"")


class LectureCsvFrancais(unittest.TestCase):
    def test_point_virgule_et_windows_1252(self):
        data = "nom;email;ville\nÉlodie Martin;e@x.ma;Fès\nHassan;h@x.ma;Tétouan\n".encode("cp1252")
        lignes = transferts.decoder(data, "csv")
        self.assertEqual(lignes[0]["nom"], "Élodie Martin")
        self.assertEqual(lignes[1]["ville"], "Tétouan")

    def test_tabulation_pipe_et_virgule(self):
        for sep in (",", "\t", "|", ";"):
            data = f"a{sep}b{sep}c\n1{sep}2{sep}3\n".encode()
            self.assertEqual(transferts.decoder(data, "csv"), [{"a": "1", "b": "2", "c": "3"}], repr(sep))

    def test_utf8_avec_bom_et_txt(self):
        data = "\ufeffnom;prix\nCafé;12,5\n".encode("utf-8")
        self.assertEqual(transferts.decoder(data, "txt")[0]["nom"], "Café")

    def test_virgule_dans_un_champ_entre_guillemets_avec_point_virgule(self):
        data = 'nom;adresse\nAli;"12, rue X"\n'.encode()
        self.assertEqual(transferts.decoder(data, "csv")[0]["adresse"], "12, rue X")

    def test_xls_ancien_format_lu(self):
        xlwt = __import__("pytest").importorskip("xlwt")
        wb = xlwt.Workbook(); ws = wb.add_sheet("S")
        for j, v in enumerate(["nom", "stock"]): ws.write(0, j, v)
        ws.write(1, 0, "Stylo"); ws.write(1, 1, 12)
        b = io.BytesIO(); wb.save(b)
        self.assertEqual(transferts.decoder(b.getvalue(), "xls"), [{"nom": "Stylo", "stock": 12}])


class Mapping(unittest.TestCase):
    def test_noms_identiques_accents_et_synonymes(self):
        m = imp.suggerer_mapping(["Nom Complet", "E-mail", "Téléphone", "Adresse", "Divers"],
                                 ["nom", "email", "telephone", "adresse"])
        self.assertEqual(m, {"Nom Complet": "nom", "E-mail": "email", "Téléphone": "telephone",
                             "Adresse": "adresse", "Divers": None})

    def test_une_cible_n_est_utilisee_qu_une_fois(self):
        m = imp.suggerer_mapping(["nom", "name"], ["nom"])
        self.assertEqual(list(m.values()).count("nom"), 1)

    def test_produit(self):
        m = imp.suggerer_mapping(["Réf", "Désignation", "PU", "Qté"], ["reference", "nom", "prix_unitaire", "stock_actuel"])
        self.assertEqual(m["PU"], "prix_unitaire"); self.assertEqual(m["Qté"], "stock_actuel")


class ConversionValeurs(unittest.TestCase):
    def meta(self, t, **kw): return {"type": t, "obligatoire": False, "longueur": kw.get("longueur")}

    def test_nombres_formats_francais(self):
        c = lambda v: imp.coercer(v, self.meta("numeric"))
        self.assertEqual(c("1 250,50"), Decimal("1250.50")); self.assertEqual(c("1,250.50"), Decimal("1250.50"))
        self.assertEqual(c(12), Decimal("12")); self.assertIsNone(c("  "))
        with self.assertRaises(ValueError): c("douze")

    def test_entiers(self):
        c = lambda v: imp.coercer(v, self.meta("integer"))
        self.assertEqual(c("1 200"), 1200); self.assertEqual(c("5.0"), 5); self.assertEqual(c(7.0), 7)
        for mauvais in ("5.5", "abc", True): 
            with self.assertRaises(ValueError): c(mauvais)

    def test_dates_booleens_et_longueur(self):
        self.assertEqual(str(imp.coercer("25/11/2026", self.meta("date"))), "2026-11-25")
        self.assertEqual(imp.coercer("oui", self.meta("boolean")), True); self.assertEqual(imp.coercer("Non", self.meta("boolean")), False)
        with self.assertRaises(ValueError): imp.coercer("31/02/2026", self.meta("date"))
        with self.assertRaises(ValueError): imp.coercer("x" * 11, self.meta("character varying", longueur=10))
        with self.assertRaises(ValueError): imp.coercer("peut-etre", self.meta("boolean"))


if __name__ == "__main__":
    unittest.main()
