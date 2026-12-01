import { useState } from "react";
import { FileUp, Search, AlertTriangle, CheckCircle2 } from "lucide-react";
import { API_BASE_URL } from "../api/config";
import { construireMapping, libelleDoublon, peutImporter, resumeRapport } from "../api/importLogique";

const authHeaders = () => ({ Authorization: `Bearer ${localStorage.getItem("token")}` });
const ACCEPT = ".csv,.txt,.xls,.xlsx,.ods,.json,.xml,.yaml,.yml,.sqlite,.db,.dbf,.zip,.tar,.gz";

// Import guidé : 1) analyse sans écriture  2) vérification du mapping, des erreurs et des doublons  3) import.
export default function ImportGuide({ tables }) {
  const [table, setTable] = useState("client");
  const [fichier, setFichier] = useState(null);
  const [rapport, setRapport] = useState(null);
  const [modifs, setModifs] = useState({});
  const [doublons, setDoublons] = useState("ignorer");
  const [erreurs, setErreurs] = useState("strict");
  const [message, setMessage] = useState({ type: "", texte: "" });
  const [busy, setBusy] = useState(false);

  function corps(mapping) {
    const body = new FormData();
    body.append("fichier", fichier);
    if (mapping) body.append("mapping", JSON.stringify(mapping));
    return body;
  }

  async function lire(res) {
    const d = await res.json().catch(() => ({}));
    if (!res.ok) {
      const err = new Error(d.message || d.detail || `Erreur ${res.status}`);
      err.rapport = d.rapport;
      throw err;
    }
    return d;
  }

  async function analyser(nouvellesModifs = modifs) {
    if (!fichier) { setMessage({ type: "erreur", texte: "Sélectionnez un fichier à importer." }); return; }
    setBusy(true); setMessage({ type: "", texte: "" });
    try {
      const mapping = Object.keys(nouvellesModifs).length ? construireMapping(rapport, nouvellesModifs) : null;
      const d = await lire(await fetch(`${API_BASE_URL}/transferts/import/${encodeURIComponent(table)}/apercu`, { method: "POST", headers: authHeaders(), body: corps(mapping) }));
      setRapport(d);
    } catch (e) { setRapport(null); setMessage({ type: "erreur", texte: e.message }); } finally { setBusy(false); }
  }

  function changerColonne(colFichier, cible) {
    const next = { ...modifs, [colFichier]: cible || null };
    setModifs(next);
    analyser(next);
  }

  async function importer() {
    setBusy(true); setMessage({ type: "", texte: "" });
    try {
      const body = corps(construireMapping(rapport, modifs));
      body.append("doublons", doublons); body.append("erreurs", erreurs);
      const d = await lire(await fetch(`${API_BASE_URL}/transferts/import/${encodeURIComponent(table)}/executer`, { method: "POST", headers: authHeaders(), body }));
      setMessage({ type: "ok", texte: `Import terminé : ${d.importees} créée(s), ${d.mises_a_jour} mise(s) à jour, ${d.ignorees} ignorée(s), ${d.rejetees} rejetée(s).` });
      setRapport(null); setModifs({}); setFichier(null);
    } catch (e) {
      setMessage({ type: "erreur", texte: e.message });
      if (e.rapport) setRapport(e.rapport);
    } finally { setBusy(false); }
  }

  const verdict = peutImporter(rapport, erreurs);
  const cibles = rapport?.colonnes_cible || [];

  return (
    <section className="panel parametres-section import-guide">
      <h2><FileUp size={19} /> Importation en masse</h2>
      <p>Le format est détecté automatiquement (CSV, TXT, XLS, XLSX, ODS, JSON, XML, YAML, DBF, SQLite, ZIP, TAR, GZ). Maximum 25 Mo et 10 000 lignes. Rien n'est écrit tant que vous n'avez pas validé l'analyse.</p>
      <div className="parametres-grid">
        <label>Table de destination
          <select value={table} onChange={(e) => { setTable(e.target.value); setRapport(null); setModifs({}); }}>
            {tables.map((t) => <option key={t}>{t}</option>)}
          </select>
        </label>
        <label>Fichier à importer
          <input type="file" accept={ACCEPT} onChange={(e) => { setFichier(e.target.files?.[0] || null); setRapport(null); setModifs({}); setMessage({ type: "", texte: "" }); }} />
        </label>
      </div>
      <button className="app-header__bouton app-header__bouton--secondaire" disabled={busy || !fichier} onClick={() => analyser()}>
        <Search size={16} /> Analyser le fichier
      </button>

      {rapport && (
        <div className="import-guide__rapport">
          <p className="import-guide__resume"><strong>{resumeRapport(rapport)}</strong></p>
          {rapport.avertissement && <p className="import-guide__alerte"><AlertTriangle size={15} /> {rapport.avertissement}</p>}

          <h3>Correspondance des champs</h3>
          <table className="import-guide__table">
            <thead><tr><th>Colonne du fichier</th><th>Colonne de l'ERP</th></tr></thead>
            <tbody>
              {rapport.colonnes_fichier.map((col) => (
                <tr key={col}>
                  <td>{col}</td>
                  <td>
                    <select value={rapport.mapping[col] || ""} disabled={busy} onChange={(e) => changerColonne(col, e.target.value)}>
                      <option value="">— ignorer —</option>
                      {cibles.map((c) => <option key={c.nom} value={c.nom}>{c.nom}{c.obligatoire ? " *" : ""}</option>)}
                    </select>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {rapport.colonnes_obligatoires_manquantes.length > 0 && (
            <p className="import-guide__alerte"><AlertTriangle size={15} /> Colonnes obligatoires non associées : {rapport.colonnes_obligatoires_manquantes.join(", ")}</p>
          )}

          {rapport.nb_erreurs > 0 && (
            <>
              <h3>Erreurs ({rapport.nb_erreurs})</h3>
              <ul className="import-guide__liste">
                {rapport.erreurs.slice(0, 50).map((e, i) => (
                  <li key={i}>Ligne {e.ligne}{e.colonne ? ` · ${e.colonne}` : ""}{e.valeur ? ` · « ${e.valeur} »` : ""} : {e.message}</li>
                ))}
              </ul>
            </>
          )}

          {rapport.nb_doublons > 0 && (
            <>
              <h3>Doublons ({rapport.nb_doublons})</h3>
              <ul className="import-guide__liste">{rapport.doublons.slice(0, 50).map((d, i) => <li key={i}>{libelleDoublon(d)}</li>)}</ul>
            </>
          )}

          <div className="parametres-grid">
            <label>Si une ligne existe déjà
              <select value={doublons} onChange={(e) => setDoublons(e.target.value)}>
                <option value="ignorer">L'ignorer</option>
                <option value="mettre_a_jour">Mettre à jour la fiche existante</option>
                <option value="refuser">Refuser (bloque l'import)</option>
              </select>
            </label>
            <label>En cas d'erreur
              <select value={erreurs} onChange={(e) => setErreurs(e.target.value)}>
                <option value="strict">Tout ou rien (rien n'est importé)</option>
                <option value="partiel">Importer les lignes valides</option>
              </select>
            </label>
          </div>
          {!verdict.ok && <p className="import-guide__alerte"><AlertTriangle size={15} /> {verdict.raison}</p>}
          <button className="app-header__bouton app-header__bouton--primaire" disabled={busy || !verdict.ok} onClick={importer}>
            <FileUp size={16} /> Importer les données
          </button>
        </div>
      )}

      {message.texte && (
        <p className={message.type === "ok" ? "import-guide__ok" : "import-guide__alerte"} role="status">
          {message.type === "ok" ? <CheckCircle2 size={15} /> : <AlertTriangle size={15} />} {message.texte}
        </p>
      )}
    </section>
  );
}
