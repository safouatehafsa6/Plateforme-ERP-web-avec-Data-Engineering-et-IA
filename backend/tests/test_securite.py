"""Securite transverse : routes publiques (liste blanche), en-tetes HTTP, documentation en production."""
import os
import unittest
from unittest.mock import patch

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

os.environ.setdefault("JWT_SECRET", "x" * 64)
from app.main import app, docs_actives  # noqa: E402

# Routes volontairement accessibles SANS jeton de session. Toute nouvelle route publique doit etre
# ajoutee ici apres revue : ce test echoue sinon (empeche l'exposition accidentelle d'un endpoint).
ROUTES_PUBLIQUES_ATTENDUES = {
    ("GET", "/api/auth/captcha"), ("GET", "/api/auth/captcha-reinitialisation"),
    ("POST", "/api/auth/login"), ("POST", "/api/auth/mot-de-passe-oublie"),
    ("POST", "/api/auth/reinitialiser-mot-de-passe"), ("POST", "/api/auth/renvoyer-code-reinitialisation"),
    ("POST", "/api/auth/verifier-code-reinitialisation"),
    ("GET", "/api/boutons-flottants"),
    ("POST", "/api/entreprises/abonnement"), ("GET", "/api/entreprises/captcha"),
    ("POST", "/api/entreprises/inscription"), ("POST", "/api/entreprises/kyc"),
    ("POST", "/api/entreprises/renvoyer-otp"), ("POST", "/api/entreprises/verifier-otp"),
    ("GET", "/api/health"), ("POST", "/api/public/contact"),
    ("GET", "/api/verifier/{nom_base}/{code_verification}"),
}


def _dependances(dependant, acc=None):
    acc = acc if acc is not None else []
    for d in dependant.dependencies:
        acc.append(getattr(d.call, "__name__", str(d.call)))
        _dependances(d, acc)
    return acc


class RoutesPubliques(unittest.TestCase):
    def test_aucune_route_publique_non_revue(self):
        publiques = set()
        for r in app.routes:
            if not isinstance(r, APIRoute) or not r.path.startswith("/api"):
                continue
            noms = _dependances(r.dependant)
            garde = any("exiger" in n or "connecte" in n or "permission" in n or "super_admin" in n for n in noms)
            if not garde:
                publiques |= {(m, r.path) for m in r.methods - {"HEAD", "OPTIONS"}}
        self.assertEqual(publiques, ROUTES_PUBLIQUES_ATTENDUES,
                         "Route publique ajoutee ou retiree : verifier qu'elle est voulue puis mettre a jour la liste.")


class EntetesHttp(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def test_entetes_de_securite_presents(self):
        h = self.client.get("/api/health").headers
        self.assertEqual(h["x-content-type-options"], "nosniff")
        self.assertEqual(h["x-frame-options"], "DENY")
        self.assertEqual(h["referrer-policy"], "no-referrer")
        self.assertIn("camera=(self)", h["permissions-policy"])

    def test_hsts_uniquement_en_https(self):
        self.assertNotIn("strict-transport-security", self.client.get("/api/health").headers)
        h = self.client.get("/api/health", headers={"X-Forwarded-Proto": "https"}).headers
        self.assertIn("max-age=31536000", h["strict-transport-security"])

    def test_reponses_api_json_non_mises_en_cache(self):
        self.assertEqual(self.client.get("/api/health").headers["cache-control"], "no-store")


class DocumentationApi(unittest.TestCase):
    def test_docs_desactivees_en_production(self):
        with patch.dict(os.environ, {"ERP_ENV": "production"}):
            self.assertFalse(docs_actives())
        with patch.dict(os.environ, {"ERP_ENV": "dev"}):
            self.assertTrue(docs_actives())


if __name__ == "__main__":
    unittest.main()
