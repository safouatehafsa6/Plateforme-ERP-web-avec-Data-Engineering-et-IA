// exportLogique.js - regles pures (sans reseau) de l'exportation : formats, resume, verification d'integrite.
export const TABLES = ["client","fournisseur","produit","commande","achat","bon_livraison","devis","facture","ligne_achat","ligne_bon_livraison","ligne_commande","ligne_devis","ligne_facture","mouvement_stock","paiement","departement"];
export const FORMATS_EXPORT = ["csv", "txt", "xls", "xlsx", "ods", "json", "xml", "yaml", "sql", "pdf", "docx", "odt", "rtf", "dbf", "sqlite", "zip", "tar", "gz"];
// Export de plusieurs tables : une archive ZIP contient un fichier par table, donc pas d'archive imbriquee.
export const FORMATS_LOT = FORMATS_EXPORT.filter((f) => !["zip", "tar", "gz"].includes(f));
// PDF et DOCX sont des documents de lecture, limites cote serveur ; XLS est limite a 65 535 lignes.
export const FORMATS_NON_REIMPORTABLES = ["pdf", "docx", "sql"];

export function colonnesDepuisTexte(texte) {
  return (texte || "").split(",").map((c) => c.trim()).filter(Boolean);
}

/** Resume affichable d'un export a partir des en-tetes de la reponse. */
export function resumeExport(headers) {
  const lignes = Number(headers.get("X-Lignes-Exportees"));
  const sha256 = headers.get("X-Checksum-SHA256");
  return {
    lignes: Number.isFinite(lignes) && headers.get("X-Lignes-Exportees") !== null ? lignes : null,
    sha256: sha256 || null,
    court: sha256 ? `${sha256.slice(0, 12)}…` : null,
  };
}

export function libelleExport(resume, format) {
  const morceaux = ["Export généré et téléchargé"];
  if (resume.lignes !== null) morceaux.push(`${resume.lignes} ligne${resume.lignes > 1 ? "s" : ""}`);
  if (resume.court) morceaux.push(`SHA-256 ${resume.court}`);
  if (FORMATS_NON_REIMPORTABLES.includes(format)) morceaux.push("format de lecture : non réimportable");
  return morceaux.join(" — ") + ".";
}

/** Resultat de POST /verifier-integrite -> {valide, ok, ko, anomalies[]} */
export function resumeVerification(resultat) {
  const fichiers = resultat?.fichiers || [];
  const ko = fichiers.filter((f) => !f.ok);
  const intrus = resultat?.fichiers_non_declares || [];
  return {
    valide: Boolean(resultat?.valide),
    ok: fichiers.length - ko.length,
    ko: ko.length,
    anomalies: [
      ...ko.map((f) => `${f.fichier} : ${f.motif || "anomalie"}`),
      ...intrus.map((n) => `${n} : fichier non déclaré dans le manifeste`),
    ],
  };
}

export function peutExporterLot(tables, format) {
  return tables.length > 0 && tables.length <= 20 && FORMATS_LOT.includes(format);
}
