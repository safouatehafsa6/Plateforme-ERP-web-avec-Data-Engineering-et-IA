-- 018_essai_expiration_historique.sql  (base CENTRALE)
-- Periode d'essai complete : quota de connexions ET date d'expiration, avec historique de
-- consommation (qui s'est connecte, quand, quel numero du quota).
ALTER TABLE abonnement
    ADD COLUMN IF NOT EXISTS essai_expire_le TIMESTAMPTZ;

CREATE TABLE IF NOT EXISTS essai_consommation (
    id            BIGSERIAL PRIMARY KEY,
    entreprise_id INTEGER NOT NULL REFERENCES entreprise(id)  ON DELETE CASCADE,
    abonnement_id INTEGER NOT NULL REFERENCES abonnement(id)  ON DELETE CASCADE,
    numero        INTEGER NOT NULL,                       -- 1..maximum
    email         VARCHAR(150),
    type_compte   VARCHAR(20),                            -- interne | externe
    consomme_le   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_essai_consommation_entreprise
    ON essai_consommation (entreprise_id, consomme_le DESC);

-- Nouvelle signature (colonnes de sortie en plus) : l'ancienne fonction est remplacee.
DROP FUNCTION IF EXISTS consommer_connexion_essai(INTEGER);

-- Consomme UNE connexion d'essai de facon atomique (verrou de ligne : N connexions
-- simultanees ne peuvent jamais depasser le maximum). Appelee APRES verification du mot de
-- passe, AVANT emission du jeton.
--   motif : NULL (autorise) | 'quota' (maximum atteint) | 'expire' (date depassee)
CREATE OR REPLACE FUNCTION consommer_connexion_essai(
    p_entreprise_id INTEGER, p_email TEXT DEFAULT NULL, p_type_compte TEXT DEFAULT NULL)
RETURNS TABLE (essai BOOLEAN, autorise BOOLEAN, utilisees INTEGER, maximum INTEGER,
               motif TEXT, expire_le TIMESTAMPTZ) AS $$
DECLARE
    v_id     INTEGER;
    v_max    INTEGER;
    v_util   INTEGER;
    v_expire TIMESTAMPTZ;
BEGIN
    SELECT a.id, a.connexions_essai_max, a.connexions_essai_utilisees, a.essai_expire_le
      INTO v_id, v_max, v_util, v_expire
      FROM abonnement a
     WHERE a.entreprise_id = p_entreprise_id
     ORDER BY a.id DESC
     LIMIT 1
       FOR UPDATE;

    IF v_id IS NULL OR v_max IS NULL THEN            -- pas un essai : aucune limite
        RETURN QUERY SELECT FALSE, TRUE, 0, 0, NULL::TEXT, NULL::TIMESTAMPTZ;
        RETURN;
    END IF;

    IF v_expire IS NOT NULL AND NOW() > v_expire THEN
        UPDATE abonnement SET essai_bloque_le = COALESCE(essai_bloque_le, NOW()) WHERE id = v_id;
        RETURN QUERY SELECT TRUE, FALSE, v_util, v_max, 'expire'::TEXT, v_expire;
        RETURN;
    END IF;

    IF v_util >= v_max THEN
        UPDATE abonnement SET essai_bloque_le = COALESCE(essai_bloque_le, NOW()) WHERE id = v_id;
        RETURN QUERY SELECT TRUE, FALSE, v_util, v_max, 'quota'::TEXT, v_expire;
        RETURN;
    END IF;

    UPDATE abonnement SET connexions_essai_utilisees = connexions_essai_utilisees + 1 WHERE id = v_id;
    INSERT INTO essai_consommation (entreprise_id, abonnement_id, numero, email, type_compte)
         VALUES (p_entreprise_id, v_id, v_util + 1, p_email, p_type_compte);
    RETURN QUERY SELECT TRUE, TRUE, v_util + 1, v_max, NULL::TEXT, v_expire;
END;
$$ LANGUAGE plpgsql;
