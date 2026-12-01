import test from "node:test";
import assert from "node:assert/strict";
import { FORMATS_EXPORT, FORMATS_LOT, TABLES, colonnesDepuisTexte, libelleExport, peutExporterLot, resumeExport, resumeVerification } from "../src/api/exportLogique.js";

const entetes = (o) => ({ get: (k) => (k in o ? o[k] : null) });

test("les formats exposes couvrent le courriel et les archives sont exclues de l'export multi-tables", () => {
  for (const f of ["csv", "xls", "xlsx", "ods", "pdf", "docx", "odt", "rtf", "txt", "json", "xml", "yaml", "sql", "sqlite", "dbf"]) assert.ok(FORMATS_EXPORT.includes(f), f);
  assert.ok(!FORMATS_LOT.includes("zip") && FORMATS_LOT.includes("csv"));
  assert.ok(TABLES.includes("client") && !TABLES.includes("utilisateur"));
});

test("colonnes saisies : espaces et virgules en trop ignores", () => {
  assert.deepEqual(colonnesDepuisTexte(" nom, email ,,telephone "), ["nom", "email", "telephone"]);
  assert.deepEqual(colonnesDepuisTexte(""), []);
});

test("resume d'export : lignes, somme de controle abregee, avertissement de format de lecture", () => {
  const r = resumeExport(entetes({ "X-Lignes-Exportees": "42", "X-Checksum-SHA256": "a".repeat(64) }));
  assert.equal(r.lignes, 42); assert.equal(r.court, "aaaaaaaaaaaa…");
  assert.match(libelleExport(r, "csv"), /42 lignes — SHA-256 aaaaaaaaaaaa…\.$/);
  assert.match(libelleExport(r, "pdf"), /non réimportable/);
  assert.equal(resumeExport(entetes({})).lignes, null);
  assert.match(libelleExport(resumeExport(entetes({ "X-Lignes-Exportees": "1" })), "csv"), /1 ligne\.$/);
});

test("verification d'integrite : anomalies et fichiers non declares remontes", () => {
  const ok = resumeVerification({ valide: true, fichiers: [{ fichier: "a.csv", ok: true }], fichiers_non_declares: [] });
  assert.deepEqual([ok.valide, ok.ok, ok.ko, ok.anomalies.length], [true, 1, 0, 0]);
  const ko = resumeVerification({ valide: false, fichiers: [{ fichier: "a.csv", ok: false, motif: "somme de controle differente" }], fichiers_non_declares: ["intrus.csv"] });
  assert.equal(ko.valide, false); assert.equal(ko.anomalies.length, 2);
  assert.equal(resumeVerification(null).valide, false);
});

test("export multi-tables : au moins une table, au plus 20, format sans archive", () => {
  assert.equal(peutExporterLot([], "csv"), false);
  assert.equal(peutExporterLot(["client"], "csv"), true);
  assert.equal(peutExporterLot(["client"], "zip"), false);
  assert.equal(peutExporterLot(Array(21).fill("client"), "csv"), false);
});
