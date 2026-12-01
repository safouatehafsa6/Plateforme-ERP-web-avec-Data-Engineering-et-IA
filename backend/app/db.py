import os
import socket
import threading
import time

import psycopg2

from psycopg2 import extensions, pool

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = os.getenv("DB_PORT", "5432")
DB_USER = os.getenv("DB_USER", "erp_user")
DB_PASSWORD = os.getenv("DB_PASSWORD", "erp_password")
DB_CENTRAL_NAME = os.getenv("DB_CENTRAL_NAME", "erp_db")

POOL_CENTRAL_MAX = int(os.getenv("POOL_CENTRAL_MAX", "20"))
POOL_ENTREPRISE_MAX = int(os.getenv("POOL_ENTREPRISE_MAX", "10"))
POOL_ATTENTE_MAX = float(os.getenv("POOL_ATTENTE_MAX", "5"))
# Bases serverless (Neon) : le serveur ferme les connexions inactives. Avec
# DB_POOL_PRE_PING=true, une connexion perimee est remplacee avant usage.
POOL_PRE_PING = os.getenv("DB_POOL_PRE_PING", "false").lower() == "true"


class PoolIPv4(pool.ThreadedConnectionPool):
    """Pool PostgreSQL privilegiant IPv4 sans figer les IP de Neon."""

    def _connect(self, key=None):
        kwargs = self._kwargs.copy()
        host = kwargs.get("host")

        if not host or kwargs.get("hostaddr"):
            return super()._connect(key)

        try:
            infos = socket.getaddrinfo(
                host, kwargs.get("port", 5432),
                socket.AF_INET, socket.SOCK_STREAM
            )
            adresses = list(dict.fromkeys(info[4][0] for info in infos))
        except socket.gaierror:
            return super()._connect(key)

        derniere_erreur = None

        for adresse in adresses:
            try:
                conn = psycopg2.connect(
                    *self._args, **kwargs, hostaddr=adresse
                )

                # Enregistrer la connexion comme le fait le pool psycopg2.
                if key is None:
                    self._pool.append(conn)
                else:
                    self._used[key] = conn
                    self._rused[id(conn)] = key

                return conn

            except psycopg2.OperationalError as erreur:
                derniere_erreur = erreur

        if derniere_erreur:
            raise derniere_erreur

        return super()._connect(key)


class PoolParesseux:
    """Pool de connexions PostgreSQL, thread-safe, cree a la premiere utilisation.

    - threadpool FastAPI = plusieurs threads : on utilise ThreadedConnectionPool ;
    - si le pool est sature, on attend un peu au lieu d'echouer immediatement ;
    - une connexion rendue avec une transaction ouverte est annulee (rollback)
      pour ne jamais contaminer la requete suivante.
    L'interface reste celle d'un pool psycopg2 (getconn, putconn, closeall...).
    """

    def __init__(self, maxconn: int, attente_max: float = POOL_ATTENTE_MAX, **connexion):
        self._maxconn = maxconn
        self._attente_max = attente_max
        self._connexion = connexion
        self._pool = None
        self._verrou = threading.Lock()

    def _obtenir_pool(self):
        if self._pool is None:
            with self._verrou:
                if self._pool is None:
                    self._pool = PoolIPv4(1, self._maxconn, **self._connexion)
        return self._pool

    @staticmethod
    def _vivante(conn):
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            conn.rollback()
            return True
        except Exception:
            return False

    def getconn(self):
        p = self._obtenir_pool()
        fin = time.monotonic() + self._attente_max
        remplacements = 0
        while True:
            try:
                conn = p.getconn()
            except pool.PoolError:
                if time.monotonic() >= fin:
                    raise
                time.sleep(0.05)
                continue
            if POOL_PRE_PING and not self._vivante(conn) and remplacements < 3:
                remplacements += 1
                p.putconn(conn, close=True)      # connexion morte : on la ferme, le pool en rouvre une
                continue
            return conn

    def putconn(self, conn, *args, **kwargs):
        try:
            if not conn.closed and conn.status != extensions.STATUS_READY:
                conn.rollback()
        except Exception:
            pass
        return self._obtenir_pool().putconn(conn, *args, **kwargs)

    def __getattr__(self, nom):
        if nom.startswith("_"):
            raise AttributeError(nom)
        return getattr(self._obtenir_pool(), nom)


# Pool permanent vers la base centrale.
def _options_tls():
    """TLS PostgreSQL configurable ; verify-full + CA recommandé en production."""
    options = {"sslmode": os.getenv("DB_SSLMODE", "prefer")}
    ca = os.getenv("DB_SSLROOTCERT")
    if ca:
        options["sslrootcert"] = ca
    cert = os.getenv("DB_SSLCERT")
    key = os.getenv("DB_SSLKEY")
    if cert and key:
        options["sslcert"] = cert
        options["sslkey"] = key
    return options

pool_central = PoolParesseux(POOL_CENTRAL_MAX, host=DB_HOST, port=DB_PORT, user=DB_USER,
                             password=DB_PASSWORD, dbname=DB_CENTRAL_NAME, **_options_tls())

# Cache des pools vers les bases entreprise (une base = un pool reutilise, cree
# a la demande selon le mecanisme de routage multi-tenant).
_pools_entreprise = {}
_verrou_pools = threading.Lock()


# Identifiants PostgreSQL propres a chaque entreprise (isolation renforcee, voir
# database/central/017_isolation_tenant.sql). Absents = compte partage historique.
_identifiants_entreprise_cache = {}
_AAD_IDENTIFIANTS = b"erp-tenant-db-v1"


def chiffrer_secret_entreprise(mot_de_passe: str) -> str:
    """Mot de passe du role d'une entreprise -> texte base64 chiffre (AES-256-GCM)."""
    import base64
    from app.security.crypto import chiffrer
    return base64.b64encode(chiffrer(mot_de_passe.encode("utf-8"), _AAD_IDENTIFIANTS)).decode("ascii")


def _dechiffrer_secret_entreprise(secret: str) -> str:
    import base64
    from app.security.crypto import dechiffrer
    return dechiffrer(base64.b64decode(secret), _AAD_IDENTIFIANTS).decode("utf-8")


def oublier_identifiants_entreprise(nom_base: str | None = None) -> None:
    """Vide le cache (apres creation ou rotation d'un role) et ferme le pool concerne."""
    with _verrou_pools:
        cles = [nom_base] if nom_base else list(_identifiants_entreprise_cache)
        for cle in cles:
            _identifiants_entreprise_cache.pop(cle, None)
            ancien = _pools_entreprise.pop(cle, None)
            if ancien is not None and ancien._pool is not None:
                try:
                    ancien._pool.closeall()
                except Exception:
                    pass


def identifiants_entreprise(nom_base: str) -> tuple[str, str]:
    """(utilisateur, mot_de_passe) a utiliser pour se connecter a la base d'une entreprise.

    - role dedie present en base centrale  -> ce role (mot de passe dechiffre) ;
    - aucun role dedie (entreprise historique) -> compte partage DB_USER ;
    - role dedie present mais indechiffrable -> ERREUR (jamais de repli silencieux sur le
      compte partage : ce serait contourner l'isolation).
    """
    en_cache = _identifiants_entreprise_cache.get(nom_base)
    if en_cache is not None:
        return en_cache
    conn = pool_central.getconn()
    try:
        with conn.cursor() as cur:
            try:
                cur.execute("SELECT db_role, db_secret FROM entreprise WHERE nom_base = %s", (nom_base,))
                ligne = cur.fetchone()
            except Exception:
                conn.rollback()  # colonnes absentes : migration 017 pas encore appliquee
                ligne = None
    finally:
        pool_central.putconn(conn)
    if ligne and ligne[0] and ligne[1]:
        resultat = (ligne[0], _dechiffrer_secret_entreprise(ligne[1]))
    else:
        resultat = (DB_USER, DB_PASSWORD)
        if ligne is None:
            return resultat  # entreprise inconnue : ne pas memoriser
    _identifiants_entreprise_cache[nom_base] = resultat
    return resultat


def get_pool_entreprise(nom_base: str):
    existant = _pools_entreprise.get(nom_base)
    if existant is not None:
        return existant
    with _verrou_pools:
        existant = _pools_entreprise.get(nom_base)
        if existant is None:
            utilisateur, mot_de_passe = identifiants_entreprise(nom_base)
            existant = PoolParesseux(POOL_ENTREPRISE_MAX, host=DB_HOST, port=DB_PORT, user=utilisateur,
                                     password=mot_de_passe, dbname=nom_base, **_options_tls())
            _pools_entreprise[nom_base] = existant
        return existant
