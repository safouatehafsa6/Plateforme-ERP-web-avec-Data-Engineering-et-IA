import test from "node:test";
import assert from "node:assert/strict";
import { peutVoirModule, resumeEssai } from "../src/api/contexteLogique.js";

test("sans contexte ou profil externe : comportement historique (tout visible)", () => {
  assert.equal(peutVoirModule(null, "ventes"), true);
  assert.equal(peutVoirModule({ profil: "externe" }, "ventes"), true);
});

test("l'administrateur voit tous les modules", () => {
  assert.equal(peutVoirModule({ estAdmin: true, permissions: {} }, "comptabilite"), true);
});

test("un collaborateur ne voit que les modules où il peut consulter", () => {
  const ctx = { estAdmin: false, permissions: { ventes: ["consulter", "creer"], stock: ["creer"] } };
  assert.equal(peutVoirModule(ctx, "ventes"), true);
  assert.equal(peutVoirModule(ctx, "stock"), false);
  assert.equal(peutVoirModule(ctx, "comptabilite"), false);
});

test("résumé d'essai : null hors essai, alerte quand il reste peu", () => {
  assert.equal(resumeEssai(null), null);
  assert.equal(resumeEssai({ restantes: 20, maximum: 30, joursRestants: 25, termine: false }).alerte, false);
  assert.equal(resumeEssai({ restantes: 5, maximum: 30, joursRestants: 25, termine: false }).alerte, true);
  assert.equal(resumeEssai({ restantes: 20, maximum: 30, joursRestants: 3, termine: false }).alerte, true);
  assert.equal(resumeEssai({ restantes: 0, maximum: 30, joursRestants: null, termine: true }).alerte, true);
  assert.equal(resumeEssai({ restantes: 10, maximum: 30, joursRestants: null, termine: false }).joursRestants, null);
});
