import test from "node:test";
import assert from "node:assert/strict";
import { construireMapping, libelleDoublon, peutImporter, resumeRapport } from "../src/api/importLogique.js";

const base = { format: "csv", lignes_total: 5, lignes_valides: 2, nb_erreurs: 3, nb_doublons: 1, colonnes_obligatoires_manquantes: [], mapping: { Nom: "nom", Mail: "email" } };

test("le mapping manuel remplace la suggestion du serveur", () => {
  assert.deepEqual(construireMapping(base, { Mail: null, Tel: "telephone" }), { Nom: "nom", Mail: null, Tel: "telephone" });
});

test("import impossible sans analyse, avec colonnes manquantes, ou en mode strict avec erreurs", () => {
  assert.equal(peutImporter(null, "strict").ok, false);
  assert.match(peutImporter({ ...base, colonnes_obligatoires_manquantes: ["prix_unitaire"] }, "partiel").raison, /prix_unitaire/);
  assert.equal(peutImporter(base, "strict").ok, false);
  assert.equal(peutImporter(base, "partiel").ok, true);
  assert.equal(peutImporter({ ...base, lignes_valides: 0 }, "partiel").ok, false);
  assert.equal(peutImporter({ ...base, nb_erreurs: 0 }, "strict").ok, true);
});

test("résumé et libellés de doublons", () => {
  assert.equal(resumeRapport(base), "CSV · 5 lignes · 2 valides · 3 erreurs · 1 doublon");
  assert.match(libelleDoublon({ ligne: 4, type: "base", cle: { email: "a@x.ma" } }), /existe déjà \(email = a@x.ma\)/);
  assert.match(libelleDoublon({ ligne: 3, type: "fichier", cle: { email: "a@x.ma" }, meme_que_ligne: 1 }), /déjà vue ligne 1/);
});
