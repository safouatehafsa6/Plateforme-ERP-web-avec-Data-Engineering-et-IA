// importLogique.js — règles pures de l'import guidé (testables avec `node --test`).

/** Mapping à envoyer au serveur : suggestion du serveur + modifications manuelles de l'utilisateur. */
export function construireMapping(rapport, modifs = {}) {
  return { ...(rapport?.mapping || {}), ...modifs };
}

/** Peut-on lancer l'import ? Retourne { ok, raison }. */
export function peutImporter(rapport, modeErreurs) {
  if (!rapport) return { ok: false, raison: "Analysez d'abord le fichier." };
  if (rapport.colonnes_obligatoires_manquantes?.length) {
    return { ok: false, raison: `Colonnes obligatoires non associées : ${rapport.colonnes_obligatoires_manquantes.join(", ")}.` };
  }
  if (rapport.nb_erreurs > 0 && modeErreurs === "strict") {
    return { ok: false, raison: "Des lignes contiennent des erreurs : corrigez le fichier ou choisissez l'import partiel." };
  }
  if (rapport.lignes_valides === 0) return { ok: false, raison: "Aucune ligne valide à importer." };
  return { ok: true, raison: "" };
}

/** Phrase de synthèse affichée après l'analyse. */
export function resumeRapport(rapport) {
  if (!rapport) return "";
  const p = (n, s, pl) => `${n} ${n > 1 ? pl : s}`;
  return `${rapport.format.toUpperCase()} · ${p(rapport.lignes_total, "ligne", "lignes")} · ${p(rapport.lignes_valides, "valide", "valides")} · ${p(rapport.nb_erreurs, "erreur", "erreurs")} · ${p(rapport.nb_doublons, "doublon", "doublons")}`;
}

/** Libellé lisible d'un doublon. */
export function libelleDoublon(d) {
  const cle = Object.entries(d.cle || {}).map(([k, v]) => (k === "ligne_identique" ? "ligne identique" : `${k} = ${v}`)).join(", ");
  return d.type === "base" ? `Ligne ${d.ligne} : existe déjà (${cle})` : `Ligne ${d.ligne} : répétée dans le fichier (${cle}), déjà vue ligne ${d.meme_que_ligne}`;
}
