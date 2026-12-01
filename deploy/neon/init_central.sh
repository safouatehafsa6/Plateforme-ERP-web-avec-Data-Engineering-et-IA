#!/usr/bin/env bash
# Initialise la base centrale (erp_db) sur Neon : cree la base si besoin, puis applique
# backend/database/central/*.sql (equivalent de /docker-entrypoint-initdb.d en local).
# Idempotent : ne fait rien si la base centrale est deja initialisee.
#
# Usage (depuis la racine du projet, VM avec Docker) :
#   read -rs -p "Chaine Neon (connexion DIRECTE, sans -pooler) : " NEON_URL; echo; export NEON_URL
#   bash deploy/neon/init_central.sh
set -euo pipefail

: "${NEON_URL:?Definir NEON_URL (chaine de connexion Neon directe)}"
CENTRAL_DB="${ERP_DB_NAME:-erp_db}"
SQL_DIR="$(cd "$(dirname "$0")/../../backend/database/central" && pwd)"

case "$NEON_URL" in *-pooler*) echo "ERREUR : utiliser la connexion directe (sans -pooler)." >&2; exit 1;; esac

PREFIX="${NEON_URL%/*}"                       # postgresql://user:mdp@hote
QUERY=""; case "$NEON_URL" in *\?*) QUERY="?${NEON_URL#*\?}";; esac
url_of() { printf '%s/%s%s' "$PREFIX" "$1" "$QUERY"; }

psql_run() {  # psql_run <base> [args psql...]
  local db="$1"; shift
  docker run --rm -i -v "$SQL_DIR:/sql:ro" postgres:16 psql "$(url_of "$db")" -v ON_ERROR_STOP=1 "$@"
}

echo "1/3 Base centrale '$CENTRAL_DB'..."
if [ "$(psql_run postgres -tAc "SELECT 1 FROM pg_database WHERE datname='$CENTRAL_DB'")" != "1" ]; then
  psql_run postgres -c "CREATE DATABASE \"$CENTRAL_DB\""
  echo "    creee."
else
  echo "    existe deja."
fi

echo "2/3 Schema central..."
if [ "$(psql_run "$CENTRAL_DB" -tAc "SELECT to_regclass('public.entreprise') IS NOT NULL")" = "t" ]; then
  echo "    deja initialise (table 'entreprise' presente) : rien a faire."
else
  for f in $(ls "$SQL_DIR"/*.sql | sort); do
    echo "    -> $(basename "$f")"
    psql_run "$CENTRAL_DB" -q -f "/sql/$(basename "$f")"
  done
fi

echo "3/3 Verification..."
psql_run "$CENTRAL_DB" -c "SELECT count(*) AS tables FROM information_schema.tables WHERE table_schema='public'"
echo "OK."
