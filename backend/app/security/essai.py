"""Essai gratuit : compteur de connexions cote serveur (atomique en SQL)."""
import logging
import os
import threading
from datetime import datetime, timezone

from fastapi.responses import JSONResponse

from app.db import get_pool_entreprise, pool_central
from app.security.audit import journaliser

_log = logging.getLogger("essai")
MARGE_ALERTE = 5  # alerte quand il reste 5 connexions, puis a la derniere


def parametres_essai() -> tuple[int, int]:
    """(connexions maximum, duree en jours) d'un nouvel essai. Configurables sans toucher au code :
    ESSAI_CONNEXIONS_MAX (defaut 30) et ESSAI_DUREE_JOURS (defaut 30 ; 0 = pas de date limite)."""
    def _entier(nom, defaut, minimum):
        try:
            return max(minimum, int(os.getenv(nom, defaut)))
        except ValueError:
            return defaut
    return _entier("ESSAI_CONNEXIONS_MAX", 30, 1), _entier("ESSAI_DUREE_JOURS", 30, 0)


def _consommer(entreprise_id, email=None, type_compte=None):
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT essai, autorise, utilisees, maximum, motif, expire_le "
                "FROM consommer_connexion_essai(%s, %s, %s)",
                (entreprise_id, email, type_compte),
            )
            ligne = cur.fetchone()
        conn.commit()  # libere le verrou de ligne et conserve le compteur
        return ligne
    except Exception:
        conn.rollback()
        raise
    finally:
        pool_central.putconn(conn)


def _statut_depuis_ligne(maximum, utilisees, expire_le):
    restantes = max(0, maximum - utilisees)
    maintenant = datetime.now(timezone.utc)
    expire = expire_le is not None and maintenant > expire_le
    jours = None
    if expire_le is not None:
        jours = max(0, (expire_le - maintenant).days) if not expire else 0
    motif = "expire" if expire else ("quota" if restantes == 0 else None)
    return {"utilisees": utilisees, "maximum": maximum, "restantes": restantes,
            "expireLe": expire_le.isoformat() if expire_le else None, "joursRestants": jours,
            "termine": motif is not None, "motif": motif}


def lire_statut_essai(entreprise_id):
    """Lecture seule : None si l'entreprise n'est pas en essai."""
    if entreprise_id is None:
        return None
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT connexions_essai_max, connexions_essai_utilisees, essai_expire_le FROM abonnement "
                "WHERE entreprise_id = %s ORDER BY id DESC LIMIT 1",
                (entreprise_id,),
            )
            ligne = cur.fetchone()
    finally:
        pool_central.putconn(conn)
    if not ligne or ligne[0] is None:
        return None
    return _statut_depuis_ligne(*ligne)


def historique_essai(entreprise_id, limite=100):
    """Suivi de la consommation : une ligne par connexion consommee (la plus recente d'abord)."""
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT numero, email, type_compte, consomme_le FROM essai_consommation "
                "WHERE entreprise_id = %s ORDER BY id DESC LIMIT %s", (entreprise_id, limite))
            return [{"numero": n, "email": e, "typeCompte": t, "consommeLe": d.isoformat()}
                    for n, e, t, d in cur.fetchall()]
    finally:
        pool_central.putconn(conn)


def _modifier_essai(entreprise_id, sql, args):
    """Applique une modification a l'abonnement le plus recent EN ESSAI. Retourne le nouveau statut."""
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM abonnement WHERE entreprise_id = %s ORDER BY id DESC LIMIT 1 FOR UPDATE",
                (entreprise_id,))
            ligne = cur.fetchone()
            if not ligne:
                raise LookupError("Aucun abonnement pour cette entreprise.")
            cur.execute(sql, (*args, ligne[0]))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool_central.putconn(conn)
    return lire_statut_essai(entreprise_id)


def prolonger_essai(entreprise_id, connexions=0, jours=0):
    """Ajoute des connexions et/ou des jours (prolongation commerciale). Debloque l'essai si besoin."""
    if connexions < 0 or jours < 0 or (connexions == 0 and jours == 0):
        raise ValueError("Indiquez un nombre de connexions et/ou de jours strictement positif.")
    if lire_statut_essai(entreprise_id) is None:
        raise ValueError("Cette entreprise n'est pas en periode d'essai.")
    return _modifier_essai(
        entreprise_id,
        """UPDATE abonnement SET
               connexions_essai_max = connexions_essai_max + %s,
               essai_expire_le = CASE WHEN essai_expire_le IS NULL THEN NULL
                                      ELSE GREATEST(essai_expire_le, NOW()) + make_interval(days => %s) END,
               essai_bloque_le = NULL
           WHERE id = %s""",
        (connexions, jours))


def reinitialiser_essai(entreprise_id):
    """Remet le compteur a zero avec le quota et la duree par defaut (geste commercial exceptionnel)."""
    if lire_statut_essai(entreprise_id) is None:
        raise ValueError("Cette entreprise n'est pas en periode d'essai.")
    maximum, jours = parametres_essai()
    return _modifier_essai(
        entreprise_id,
        """UPDATE abonnement SET connexions_essai_max = %s, connexions_essai_utilisees = 0,
               essai_expire_le = CASE WHEN %s > 0 THEN NOW() + make_interval(days => %s) END,
               essai_bloque_le = NULL
           WHERE id = %s""",
        (maximum, jours, jours))


def convertir_en_payant(entreprise_id, plan):
    """Fin de l'essai : l'abonnement passe en plan payant, sans quota ni date limite."""
    if plan not in ("standard", "premium"):
        raise ValueError("Plan inconnu (standard ou premium).")
    _modifier_essai(
        entreprise_id,
        """UPDATE abonnement SET type_plan = %s, statut = 'actif', connexions_essai_max = NULL,
               connexions_essai_utilisees = 0, essai_expire_le = NULL, essai_bloque_le = NULL
           WHERE id = %s""",
        (plan,))
    return {"plan": plan, "essai": None}


def _admins(nom_base):
    pool = get_pool_entreprise(nom_base)
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT u.id FROM utilisateur u JOIN role r ON r.id = u.role_id "
                "WHERE r.nom = 'Admin' AND u.actif = TRUE"
            )
            return [str(l[0]) for l in cur.fetchall()]
    finally:
        pool.putconn(conn)


def _email_contact(entreprise_id):
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email_contact FROM entreprise WHERE id = %s", (entreprise_id,))
            ligne = cur.fetchone()
    finally:
        pool_central.putconn(conn)
    return ligne[0] if ligne else None


def _notifier_seuil(entreprise_id, nom_base, utilisees, maximum):
    """Notification dans l'application (administrateurs) + email au contact. Ne leve jamais."""
    try:
        from app.routers.notifications import creer_notification  # import tardif : evite un cycle
        restantes = maximum - utilisees
        if restantes > 0:
            titre = "Essai gratuit : {} connexion(s) restante(s)".format(restantes)
            message = ("Votre essai gratuit a utilis\u00e9 {} connexions sur {}. Pensez \u00e0 "
                       "souscrire un abonnement pour continuer.").format(utilisees, maximum)
            categorie = "warning"
        else:
            titre = "Essai gratuit : derni\u00e8re connexion utilis\u00e9e"
            message = ("Les {} connexions de l'essai sont utilis\u00e9es : la prochaine connexion sera "
                       "refus\u00e9e. Souscrivez un abonnement pour continuer.").format(maximum)
            categorie = "error"
        for admin_id in _admins(nom_base):
            try:
                creer_notification("interne", admin_id, int(entreprise_id), titre, message,
                                   lien="/", categorie=categorie)
            except Exception:
                _log.exception("Notification d'essai impossible")
        email = _email_contact(entreprise_id)
        if email and os.getenv("ALERTES_EMAIL", "1") == "1":
            from app.utils.email_sender import envoyer_email
            envoyer_email(email, titre, message + "\n\n\u2014 BENJEDDOU ERP")
    except Exception:
        _log.exception("Alerte de fin d'essai impossible")


def controler_essai(entreprise_id, nom_base, type_compte, email, request):
    """Appele APRES la verification du mot de passe, AVANT emettre_jeton.
    Retourne (reponse_403 | None, infos_essai | None)."""
    essai, autorise, utilisees, maximum, motif, expire_le = _consommer(entreprise_id, email, type_compte)
    if not essai:
        return None, None

    if not autorise:
        journaliser("connexion_refusee", gravite="avertissement", succes=False,
                    type_compte=type_compte, email=email, entreprise_id=entreprise_id,
                    request=request, details={"raison": "essai_expire" if motif == "expire" else "essai_epuise"})
        if motif == "expire":
            message = "La p\u00e9riode d'essai est expir\u00e9e. Souscrivez un abonnement pour continuer."
        else:
            message = ("La p\u00e9riode d'essai ({} connexions) est termin\u00e9e. "
                       "Souscrivez un abonnement pour continuer.").format(maximum)
        return JSONResponse(status_code=403, content={
            "message": message, "essaiEpuise": True, "essaiMotif": motif}), None

    if utilisees in (maximum - MARGE_ALERTE, maximum):
        threading.Thread(target=_notifier_seuil,
                         args=(entreprise_id, nom_base, utilisees, maximum), daemon=True).start()
    return None, _statut_depuis_ligne(maximum, utilisees, expire_le)
