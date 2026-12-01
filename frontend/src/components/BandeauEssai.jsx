import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { chargerStatutEssai } from "../api/contexte";
import { resumeEssai } from "../api/contexteLogique";
import { estAdminEntreprise, lireSession } from "../api/session";

// Compteur d'essai gratuit (connexions restantes, expiration). Invisible hors période d'essai.
export default function BandeauEssai() {
  const { t } = useTranslation();
  const [essai, setEssai] = useState(null);
  const visible = estAdminEntreprise(lireSession());

  useEffect(() => {
    if (!visible) return undefined;
    let actif = true;
    chargerStatutEssai().then((e) => actif && setEssai(resumeEssai(e))).catch(() => {});
    return () => { actif = false; };
  }, [visible]);

  if (!visible || !essai) return null;
  return (
    <div className={`bandeau-essai${essai.alerte ? " bandeau-essai--alerte" : ""}`} role="status">
      <strong>{t("essai_titre")}</strong>
      <span>{essai.termine ? t("essai_termine") : t("essai_connexions", { restantes: essai.restantes, maximum: essai.maximum })}</span>
      {!essai.termine && essai.joursRestants !== null && <span>{t("essai_jours", { jours: essai.joursRestants })}</span>}
    </div>
  );
}
