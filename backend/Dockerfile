# Etape 1 : récupérer les outils PostgreSQL 18 depuis l'image officielle
FROM postgres:18-bookworm AS pgclient

# Etape 2 : image Python du backend
FROM python:3.12-slim-bookworm

WORKDIR /app

# Installer les dépendances système et les bibliothèques PostgreSQL
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq5 libpq-dev curl ca-certificates `n    tesseract-ocr tesseract-ocr-fra tesseract-ocr-ara tesseract-ocr-eng antiword `n    && rm -rf /var/lib/apt/lists/*

# Copier les exécutables PostgreSQL 18
COPY --from=pgclient /usr/lib/postgresql/18/bin/pg_dump /usr/local/bin/pg_dump
COPY --from=pgclient /usr/lib/postgresql/18/bin/pg_restore /usr/local/bin/pg_restore

# Copier la bibliothèque libpq correspondante
COPY --from=pgclient /usr/lib/x86_64-linux-gnu/libpq.so.5* /usr/lib/x86_64-linux-gnu/

# Vérifier les versions
RUN pg_dump --version \
    && pg_restore --version

COPY requirements.txt ./
RUN pip install --no-cache-dir --timeout=120 --retries=10 -r requirements.txt

COPY . .

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
