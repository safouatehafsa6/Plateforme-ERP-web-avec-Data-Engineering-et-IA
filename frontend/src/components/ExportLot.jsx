import { useState } from "react";
import { Archive, ShieldCheck } from "lucide-react";
import { API_BASE_URL } from "../api/config";
import { FORMATS_LOT, TABLES, peutExporterLot, resumeExport, resumeVerification } from "../api/exportLogique";

const authHeaders = () => ({ Authorization: `Bearer ${localStorage.getItem("token")}` });

// Sauvegarde selective (plusieurs tables dans une archive ZIP avec manifeste SHA-256) et controle d'integrite d'une archive.
export default function ExportLot() {
  const [choix, setChoix] = useState(["client", "produit"]);
  const [format, setFormat] = useState("csv");
  const [message, setMessage] = useState("");
  const [verif, setVerif] = useState(null);
  const [busy, setBusy] = useState(false);

  const basculer = (t) => setChoix((c) => (c.includes(t) ? c.filter((x) => x !== t) : [...c, t]));

  async function exporterLot() {
    setBusy(true); setMessage("");
    try {
      const params = new URLSearchParams({ tables: choix.join(","), format });
      const res = await fetch(`${API_BASE_URL}/transferts/export-lot?${params}`, { headers: authHeaders() });
      if (!res.ok) { const d = await res.json().catch(() => ({})); throw new Error(d.detail || `Erreur ${res.status}`); }
      const r = resumeExport(res.headers);
      const url = URL.createObjectURL(await res.blob());
      const a = document.createElement("a"); a.href = url; a.download = "export_lot.zip"; a.click(); URL.revokeObjectURL(url);
      setMessage(`Archive téléchargée : ${choix.length} table(s), ${r.lignes ?? "?"} ligne(s) — SHA-256 ${r.court ?? "?"}.`);
    } catch (e) { setMessage(e.message); } finally { setBusy(false); }
  }

  async function verifier(fichier) {
    if (!fichier) return;
    setBusy(true); setVerif(null); setMessage("");
    try {
      const fd = new FormData(); fd.append("fichier", fichier);
      const res = await fetch(`${API_BASE_URL}/transferts/verifier-integrite`, { method: "POST", headers: authHeaders(), body: fd });
      const d = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(d.detail || `Erreur ${res.status}`);
      setVerif(resumeVerification(d));
    } catch (e) { setMessage(e.message); } finally { setBusy(false); }
  }

  return (
    <section className="panel parametres-section">
      <h2><Archive size={19} /> Sauvegarde sélective et contrôle d'intégrité</h2>
      <p>Exportez plusieurs tables d'un coup dans une archive ZIP. Un manifeste y enregistre la somme SHA-256 de chaque fichier : l'archive peut être vérifiée plus tard.</p>
      <fieldset className="export-lot__tables">
        {TABLES.map((t) => (
          <label key={t}><input type="checkbox" checked={choix.includes(t)} onChange={() => basculer(t)} /> {t}</label>
        ))}
      </fieldset>
      <label>Format des fichiers de l'archive
        <select value={format} onChange={(e) => setFormat(e.target.value)}>
          {FORMATS_LOT.map((f) => <option key={f} value={f}>{f.toUpperCase()}</option>)}
        </select>
      </label>
      <button className="app-header__bouton app-header__bouton--primaire" disabled={busy || !peutExporterLot(choix, format)} onClick={exporterLot}>
        <Archive size={16} /> Exporter {choix.length} table(s)
      </button>
      <h3 style={{ marginTop: 18 }}><ShieldCheck size={17} /> Vérifier une archive exportée</h3>
      <input type="file" accept=".zip" disabled={busy} onChange={(e) => verifier(e.target.files?.[0])} />
      {verif && (
        <div role="status" style={{ marginTop: 10 }}>
          <strong>{verif.valide ? "Archive intègre" : "Archive altérée ou incomplète"}</strong>
          <span> — {verif.ok} fichier(s) conforme(s){verif.ko ? `, ${verif.ko} anomalie(s)` : ""}.</span>
          {verif.anomalies.length > 0 && <ul>{verif.anomalies.map((a) => <li key={a}>{a}</li>)}</ul>}
        </div>
      )}
      {message && <p role="status">{message}</p>}
    </section>
  );
}
