// contexteLogique.js — règles pures (sans réseau) sur le contexte chargé après connexion.
// Séparé de contexte.js pour être testable avec `node --test`.

/** Vrai si le menu/module doit être affiché. Sans contexte (ou profil externe) : comportement historique. */
export function peutVoirModule(contexte, module) {
  if (!contexte || !contexte.permissions) return true;
  if (contexte.estAdmin) return true;
  return (contexte.permissions[module] || []).includes("consulter");
}

/** Résumé d'affichage du quota d'essai ; null si l'entreprise n'est pas en essai. */
export function resumeEssai(essai) {
  if (!essai) return null;
  const { restantes, maximum, joursRestants, termine } = essai;
  const alerte = Boolean(termine) || restantes <= 5 || (joursRestants !== null && joursRestants !== undefined && joursRestants <= 3);
  return { restantes, maximum, joursRestants: joursRestants ?? null, termine: Boolean(termine), alerte };
}
