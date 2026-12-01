import { useLocation, Link, useNavigate } from "react-router-dom";
import { useState } from "react";
import {
  LayoutDashboard, ShoppingCart, Truck, Boxes, Users,
  FileText, Wallet, Settings, LogOut, CreditCard, UserCog, UserPlus, MousePointerClick, ShieldCheck, Contact, Bot, Activity, Monitor, Calculator, Video, ScanText,
} from "lucide-react";
import { useTranslation } from "react-i18next";
import { lireSession, estAdminEntreprise, estSuperAdmin, estProfilEntreprise } from "../api/session";
import { deconnecter } from "../api/sessionsApi";
import AssistantIA from "./AssistantIA";
import BandeauEssai from "./BandeauEssai";
import { lireContexte } from "../api/contexte";
import { peutVoirModule } from "../api/contexteLogique";

// `visible` décide si l'entrée apparaît selon le profil connecté.
// Par défaut (pas de `visible`), l'entrée est toujours affichée.
//
// Les pages Collaborateurs et Rôles & Permissions agissent DANS la base
// d'une entreprise : elles ne concernent donc que l'Administrateur Client.
// La page Abonnements est à l'inverse une page de pilotage de la
// plateforme, réservée au Super Administrateur.
// Module métier visible : profil entreprise ET droit « consulter » (l'Admin voit tout).
const moduleVisible = (module) => (session) => estProfilEntreprise(session) && peutVoirModule(lireContexte(), module);

const ITEMS = [
  { icon: LayoutDashboard, label: "tableau_de_bord", chemin: "/dashboard" },
  { icon: Activity, label: "dashboard_data", chemin: "/dashboard-data", visible: estAdminEntreprise },
  { icon: ShoppingCart, label: "ventes", chemin: "/ventes", visible: moduleVisible("ventes") },
  { icon: Truck, label: "achats", chemin: "/achats", visible: moduleVisible("achats") },
  { icon: Truck, label: "fournisseurs", chemin: "/fournisseurs", visible: moduleVisible("fournisseurs") },
  { icon: Boxes, label: "stock", chemin: "/stock", visible: moduleVisible("stock") },
  { icon: UserPlus, label: "prospects", chemin: "/prospects", visible: moduleVisible("prospects") },
  { icon: Users, label: "clients", chemin: "/clients", visible: moduleVisible("clients") },
  { icon: FileText, label: "facturation", chemin: "/facturation", visible: moduleVisible("facturation") },
  { icon: Wallet, label: "comptabilite", chemin: "/comptabilite", visible: moduleVisible("comptabilite") },
  { icon: Calculator, label: "calculs", chemin: "/calculs", visible: moduleVisible("calculs") },
  { icon: Video, label: "room_live", chemin: "/room-live", visible: estProfilEntreprise },
  { icon: ScanText, label: "idp_documents", chemin: "/documents-ia", visible: moduleVisible("documents") },
  { icon: UserCog, label: "collaborateurs_titre", chemin: "/collaborateurs", visible: estAdminEntreprise },
  { icon: ShieldCheck, label: "roles_permissions_titre", chemin: "/roles-permissions", visible: estAdminEntreprise },
  { icon: Contact, label: "utilisateurs_externes_titre", chemin: "/utilisateurs-externes", visible: estAdminEntreprise },
  { icon: CreditCard, label: "admin_abonnements_titre", chemin: "/admin/abonnements", visible: estSuperAdmin },
  { icon: MousePointerClick, label: "admin_boutons_titre", chemin: "/admin/boutons-flottants", visible: estSuperAdmin },
];

export default function Sidebar() {
  const { t } = useTranslation();
  const location = useLocation();
  const navigate = useNavigate();
  const session = lireSession();
  const [assistantOuvert, setAssistantOuvert] = useState(false);

  let featureState = {};
  try { featureState = JSON.parse(localStorage.getItem("erp_features") || "{}"); } catch {}
  const items = ITEMS.filter(({ visible, label }) => {
    if (visible && !visible(session)) return false;
    return featureState[label] !== false;
  });

  // Déconnexion réelle : la session est fermée côté serveur (le jeton
  // devient inutilisable), puis le jeton local est supprimé.
  async function deconnexion(e) {
    e.preventDefault();
    await deconnecter();
    navigate("/");
  }

  return (
    <aside className="app-sidebar">
      <div className="app-sidebar__logo">BENJEDDOU ERP</div>

      <nav className="app-sidebar__nav">
        {items.map(({ icon: Icon, label, chemin }) => (
          <Link
            key={label}
            to={chemin}
            className={`app-sidebar__item${location.pathname === chemin ? " app-sidebar__item--actif" : ""}`}
          >
            <Icon size={18} strokeWidth={1.75} />
            <span>{t(label)}</span>
          </Link>
        ))}
      </nav>

      <BandeauEssai />

      <div className="app-sidebar__assistant-wrap">
        <button type="button" className={`app-sidebar__item app-sidebar__assistant-trigger${assistantOuvert ? " app-sidebar__item--actif" : ""}`} onClick={() => setAssistantOuvert((v) => !v)} aria-expanded={assistantOuvert}>
          <Bot size={18} strokeWidth={1.75} />
          <span>{t("assistant_ia")}</span>
        </button>
        <AssistantIA open={assistantOuvert} onClose={() => setAssistantOuvert(false)} />
      </div>

      <div className="app-sidebar__bas">
        <Link
          to="/appareils"
          className={`app-sidebar__item${location.pathname === "/appareils" ? " app-sidebar__item--actif" : ""}`}
        >
          <Monitor size={18} strokeWidth={1.75} />
          <span>Mes appareils</span>
        </Link>
        <Link
          to="/parametres"
          className={`app-sidebar__item${location.pathname === "/parametres" ? " app-sidebar__item--actif" : ""}`}
        >
          <Settings size={18} strokeWidth={1.75} />
          <span>{t("parametres")}</span>
        </Link>
        <a href="#" className="app-sidebar__item" onClick={deconnexion}>
          <LogOut size={18} strokeWidth={1.75} />
          <span>{t("deconnexion")}</span>
        </a>
      </div>
    </aside>
  );
}
