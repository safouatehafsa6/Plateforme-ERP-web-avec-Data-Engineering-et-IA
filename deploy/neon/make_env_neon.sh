#!/usr/bin/env bash
# Genere .env.neon (DB_HOST, DB_USER, DB_PASSWORD...) a partir de NEON_URL, sans afficher le mot de passe.
# Usage :
#   read -rs -p "Chaine Neon (connexion DIRECTE) : " NEON_URL; echo; export NEON_URL
#   bash deploy/neon/make_env_neon.sh
set -euo pipefail
: "${NEON_URL:?Definir NEON_URL}"
python3 - <<'PY'
import os, sys
from urllib.parse import urlparse, unquote
u = urlparse(os.environ["NEON_URL"])
if u.scheme not in ("postgresql", "postgres") or not u.hostname or not u.username or not u.password:
    sys.exit("ERREUR : chaine invalide (attendu : postgresql://utilisateur:motdepasse@hote/base?sslmode=require)")
if "-pooler" in u.hostname:
    sys.exit("ERREUR : utiliser la connexion DIRECTE (hote sans -pooler) : CREATE DATABASE et pg_dump l'exigent.")
lines = [
    "# Genere par deploy/neon/make_env_neon.sh - NE PAS VERSIONNER",
    f"DB_HOST={u.hostname}",
    f"DB_PORT={u.port or 5432}",
    f"DB_USER={unquote(u.username)}",
    f"DB_PASSWORD={unquote(u.password)}",
    "DB_CENTRAL_NAME=erp_db",
    "DB_SSLMODE=require",
    "PGSSLMODE=require",
    "DB_POOL_PRE_PING=true",
    "POOL_CENTRAL_MAX=5",
    "POOL_ENTREPRISE_MAX=3",
]
fd = os.open(".env.neon", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write("\n".join(lines) + "\n")
print(".env.neon cree (droits 600). Hote :", u.hostname)
PY
