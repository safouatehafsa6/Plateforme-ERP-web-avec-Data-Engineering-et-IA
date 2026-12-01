// contexte.js — chargement du contexte d'entreprise juste après la connexion.
// Le backend (GET /api/contexte) revérifie le routage et renvoie droits, paramètres et état d'essai.
// Ces données servent uniquement à l'affichage : toute autorisation reste contrôlée côté serveur.
import { api } from "./http";

const CLE = "contexte";

export async function chargerContexte() {
  const contexte = await api("/contexte");
  localStorage.setItem(CLE, JSON.stringify(contexte));
  return contexte;
}

export function lireContexte() {
  try {
    return JSON.parse(localStorage.getItem(CLE) || "null");
  } catch {
    return null;
  }
}

export function effacerContexte() {
  localStorage.removeItem(CLE);
}

export async function chargerStatutEssai() {
  const data = await api("/auth/essai");
  return data?.essai ?? null;
}
