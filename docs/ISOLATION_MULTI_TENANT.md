# Isolation multi-entreprises : fonctionnement et migration des bases historiques

## Nouvelles entreprises (automatique)
Le provisioning crée, pour chaque entreprise : un rôle PostgreSQL dédié (`r_<nom_base>`, sans droit
superutilisateur), une base propriétaire de ce rôle, fermée à `PUBLIC`, puis le schéma, les rôles/permissions
et l'administrateur. Le mot de passe du rôle est stocké chiffré (AES-256-GCM) dans `entreprise.db_secret`.
`TENANT_ROLES=0` désactive ce mode (retour au compte partagé).

## Règle d'exploitation critique
`ERP_ENCRYPTION_KEY` chiffre ces mots de passe. **Perdue, elle rend les bases dédiées inaccessibles** (le backend
refuse volontairement de se rabattre sur le compte partagé). La sauvegarder hors serveur (coffre / AWS KMS).

## Entreprises historiques (compte partagé)
1. `python -m app.scripts.durcir_isolation` (simulation) puis `--appliquer` : retire `CONNECT` à `PUBLIC`.
2. Migration complète vers un rôle dédié, par entreprise, en fenêtre de maintenance et après sauvegarde :
   créer le rôle, `ALTER DATABASE <base> OWNER TO <rôle>`, `REASSIGN OWNED BY <compte_partagé> TO <rôle>`
   **exécuté connecté à la base de l'entreprise** (jamais depuis la base centrale), renseigner
   `entreprise.db_role` / `db_secret` (via `chiffrer_secret_entreprise`), puis redémarrer le backend.
3. Les jobs Data (Airflow/Spark) utilisent le compte d'administration : non concernés par ce changement.

## Inventaire
`python -m app.scripts.lister_entreprises [--csv]` : entreprises, bases, rôles, quotas, nombre de tables
(aucun secret affiché).
