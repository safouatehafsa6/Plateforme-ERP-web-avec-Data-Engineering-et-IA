-- 022_parametres_entreprise.sql  (a executer sur CHAQUE base entreprise)
-- Parametres propres a l'entreprise, charges a la connexion (GET /api/contexte).
-- Idempotent : ne reecrase jamais une valeur deja modifiee par l'entreprise.
CREATE TABLE IF NOT EXISTS parametre_entreprise (
    cle             VARCHAR(100) PRIMARY KEY,
    valeur          TEXT NOT NULL,
    date_modif      TIMESTAMP NOT NULL DEFAULT NOW()
);

INSERT INTO parametre_entreprise (cle, valeur) VALUES
    ('devise', 'MAD'),
    ('langue', 'fr'),
    ('fuseau_horaire', 'Africa/Casablanca'),
    ('format_date', 'DD/MM/YYYY')
ON CONFLICT (cle) DO NOTHING;
