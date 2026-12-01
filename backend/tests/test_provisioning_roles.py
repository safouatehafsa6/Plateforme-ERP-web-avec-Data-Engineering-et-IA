"""Roles PostgreSQL dedies : activation conditionnee a la presence d'une cle de chiffrement (sans base reelle)."""
import unittest
from unittest.mock import patch

from app.services import provisioning


class RolesDediesTests(unittest.TestCase):
    def test_desactive_explicitement(self):
        with patch.dict("os.environ", {"TENANT_ROLES": "0", "ERP_ENCRYPTION_KEY": "x"}):
            self.assertFalse(provisioning._roles_dedies_actifs())

    def test_sans_cle_retombe_sur_le_comportement_historique_avec_avertissement(self):
        with patch.dict("os.environ", {"TENANT_ROLES": "1"}, clear=False) as env:
            env.pop("ERP_ENCRYPTION_KEY", None); env.pop("ERP_KEY_PROVIDER", None)
            with self.assertLogs("erp.provisioning", level="WARNING"):
                self.assertFalse(provisioning._roles_dedies_actifs())
            self.assertIsNone(provisioning.preparer_role_entreprise("compte_x", 1))  # sans toucher a la base

    def test_avec_cle_ou_kms_actif(self):
        with patch.dict("os.environ", {"TENANT_ROLES": "1", "ERP_ENCRYPTION_KEY": "x"}):
            self.assertTrue(provisioning._roles_dedies_actifs())
        with patch.dict("os.environ", {"ERP_KEY_PROVIDER": "aws-kms", "AWS_KMS_KEY_ID": "k"}, clear=False):
            self.assertTrue(provisioning._roles_dedies_actifs())


if __name__ == "__main__":
    unittest.main()
