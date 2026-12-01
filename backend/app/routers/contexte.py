"""Chargement du contexte d'une session : entreprise, base dediee, droits, parametres.

Appele par le frontend IMMEDIATEMENT apres la connexion, avant d'afficher l'espace de travail.
Il re-verifie, sans faire confiance au seul contenu du jeton, que :
  1. l'entreprise du jeton existe et que sa base dediee est bien celle annoncee (routage coherent) ;
  2. l'entreprise est active et son abonnement n'est pas suspendu ;
  3. le compte existe toujours et est actif dans SA base.
Puis il charge, depuis la base de cette entreprise, le role, les permissions et les parametres.
"""
import logging

from fastapi import APIRouter, Depends, HTTPException

from app.db import get_pool_entreprise, pool_central
from app.security.auth_dependency import utilisateur_connecte
from app.security.essai import lire_statut_essai
from app.security.permissions import ACTIONS_RBAC

router = APIRouter(prefix="/api/contexte", tags=["contexte"])
_log = logging.getLogger("erp.contexte")

PARAMETRES_PAR_DEFAUT = {
    "devise": "MAD",
    "langue": "fr",
    "fuseau_horaire": "Africa/Casablanca",
    "format_date": "DD/MM/YYYY",
}


def _lire_entreprise_centrale(entreprise_id):
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT e.id, e.nom, e.secteur, e.type_compte, e.identifiant_unique, e.statut, e.nom_base,
                       a.type_plan, a.statut
                FROM entreprise e
                LEFT JOIN LATERAL (
                    SELECT type_plan, statut FROM abonnement WHERE entreprise_id = e.id ORDER BY id DESC LIMIT 1
                ) a ON TRUE
                WHERE e.id = %s
                """,
                (entreprise_id,),
            )
            return cur.fetchone()
    finally:
        pool_central.putconn(conn)


def _charger_parametres(cur, conn) -> dict:
    parametres = dict(PARAMETRES_PAR_DEFAUT)
    try:
        cur.execute("SELECT cle, valeur FROM parametre_entreprise")
        parametres.update({cle: valeur for cle, valeur in cur.fetchall()})
    except Exception:
        conn.rollback()  # base anterieure a la migration 022 : valeurs par defaut
    return parametres


def _permissions_du_role(cur, role_id, est_admin) -> dict:
    cur.execute(
        """
        SELECT p.module, array_agg(p.action)
        FROM permission p
        WHERE %s OR p.id IN (SELECT permission_id FROM role_permission WHERE role_id = %s)
        GROUP BY p.module ORDER BY p.module
        """,
        (est_admin, role_id),
    )
    return {module: [a for a in ACTIONS_RBAC if a in actions] for module, actions in cur.fetchall()}


@router.get("")
def charger_contexte(utilisateur: dict = Depends(utilisateur_connecte)):
    if utilisateur.get("type") == "plateforme":
        return {"profil": "plateforme", "utilisateur": {"id": utilisateur.get("id"), "email": utilisateur.get("email"),
                                                        "role": "super_admin"}}

    nom_base, entreprise_id = utilisateur.get("nomBase"), utilisateur.get("entrepriseId")
    if not nom_base or entreprise_id is None:
        raise HTTPException(status_code=403, detail="Session sans environnement d'entreprise.")

    # 1) Routage coherent : le jeton, l'index central et la base annoncee doivent concorder.
    ligne = _lire_entreprise_centrale(entreprise_id)
    if not ligne or ligne[6] != nom_base:
        _log.warning("Contexte incoherent : entreprise=%s base_jeton=%s", entreprise_id, nom_base)
        raise HTTPException(status_code=403, detail="Environnement introuvable ou incoherent. Reconnectez-vous.")
    (e_id, e_nom, e_secteur, e_type, e_identifiant, e_statut, _, plan, statut_abo) = ligne

    # 2) Etat de l'entreprise.
    if e_statut != "actif":
        raise HTTPException(status_code=403, detail="Ce compte entreprise n'est pas (ou plus) actif.")
    if statut_abo == "suspendu":
        raise HTTPException(status_code=403, detail="L'abonnement de cette entreprise est suspendu.")

    # 3) Donnees propres a l'entreprise, lues dans SA base.
    pool = get_pool_entreprise(nom_base)
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            if utilisateur.get("type") == "externe":
                cur.execute(
                    "SELECT ue.id, ue.email, ue.actif, c.id, c.nom FROM utilisateur_externe ue "
                    "JOIN client c ON c.id = ue.client_id WHERE ue.id = %s",
                    (utilisateur["id"],),
                )
                compte = cur.fetchone()
                if not compte or not compte[2]:
                    raise HTTPException(status_code=401, detail="Compte externe invalide ou desactive.")
                profil = {"profil": "externe",
                          "utilisateur": {"id": compte[0], "email": compte[1], "role": "Utilisateur",
                                          "client": {"id": compte[3], "nom": compte[4]}}}
            else:
                cur.execute(
                    "SELECT u.id, u.nom, u.prenom, u.email, u.actif, u.role_id, r.nom "
                    "FROM utilisateur u LEFT JOIN role r ON r.id = u.role_id WHERE u.id = %s",
                    (utilisateur["id"],),
                )
                compte = cur.fetchone()
                if not compte or not compte[4]:
                    raise HTTPException(status_code=401, detail="Compte inexistant ou desactive. Reconnectez-vous.")
                est_admin = compte[6] == "Admin"
                profil = {"profil": "interne",
                          "utilisateur": {"id": compte[0], "nom": f"{compte[2]} {compte[1]}".strip(),
                                          "email": compte[3], "role": compte[6]},
                          "permissions": _permissions_du_role(cur, compte[5], est_admin),
                          "estAdmin": est_admin}
            profil["parametres"] = _charger_parametres(cur, conn)
    finally:
        pool.putconn(conn)

    profil["entreprise"] = {"id": e_id, "nom": e_nom, "secteur": e_secteur, "typeCompte": e_type,
                            "identifiantUnique": e_identifiant}
    profil["abonnement"] = {"plan": plan, "statut": statut_abo, "essai": lire_statut_essai(entreprise_id)}
    return profil
