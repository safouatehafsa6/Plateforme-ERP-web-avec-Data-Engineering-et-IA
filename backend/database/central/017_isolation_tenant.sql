-- 017_isolation_tenant.sql  (base CENTRALE)
-- Isolation renforcee : chaque nouvelle entreprise possede son propre role
-- PostgreSQL (NOSUPERUSER), proprietaire exclusif de sa base. Les identifiants
-- sont stockes CHIFFRES (AES-256-GCM, voir app/security/crypto.py ; compatible
-- AWS KMS). NULL = entreprise historique qui utilise encore le compte partage.
ALTER TABLE entreprise
    ADD COLUMN IF NOT EXISTS db_role   VARCHAR(63),
    ADD COLUMN IF NOT EXISTS db_secret TEXT;

COMMENT ON COLUMN entreprise.db_role   IS 'Role PostgreSQL dedie a la base de cette entreprise (NULL = compte partage historique)';
COMMENT ON COLUMN entreprise.db_secret IS 'Mot de passe du role, chiffre AES-GCM puis encode base64 (jamais en clair)';
