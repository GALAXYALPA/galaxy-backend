import unittest

from pydantic import SecretStr

from app.core.config import Settings
from app.core.deployment import hosted_provider_unavailability, validate_hosted, validate_preview


def hosted_settings(**overrides):
    values = {
        "DEBUG": False,
        "SECRET_KEY": "a" * 48,
        "ALPA_HOSTED_SECURITY": True,
        "ALPA_DEPLOYMENT_PREVIEW": False,
        "ALPA_CORS_ORIGINS": "https://customer.example,https://admin.example",
        "ALPA_TRUSTED_HOSTS": "api.example",
        "DATABASE_URL": "postgresql://app:encoded%40secret@pg.railway.internal:5432/alpa",
        "PAYSTACK_ENABLED": False,
        "PAYSTACK_LIVE_ENABLED": False,
        "PAYSTACK_DVA_ENABLED": False,
        "PAYSTACK_WITHDRAWALS_ENABLED": False,
        "BIGISUB_PURCHASES_ENABLED": False,
        "CHANGENOW_LIVE_ENABLED": False,
        "MONNIFY_WITHDRAWALS_ENABLED": False,
        "REFERRALS_MONETARY_ENABLED": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class DeploymentModeTests(unittest.TestCase):
    def test_hosted_startup_rejects_sandbox_wallet_credit_flag(self):
        config = hosted_settings(PAYSTACK_TEST_WALLET_CREDIT_ENABLED=True)
        with self.assertRaisesRegex(RuntimeError, "test-mode wallet credits"):
            validate_hosted(config)

    def test_hosted_security_is_mandatory(self):
        config = hosted_settings(ALPA_HOSTED_SECURITY=False)
        with self.assertRaisesRegex(RuntimeError, "ALPA_HOSTED_SECURITY"):
            validate_hosted(config)

    def test_preview_mode_rejects_financial_initiation(self):
        config = hosted_settings(
            ALPA_DEPLOYMENT_PREVIEW=True,
            PAYSTACK_ENABLED=True,
        )
        with self.assertRaisesRegex(RuntimeError, "Preview startup"):
            validate_preview(config)

    def test_preview_mode_allows_safe_nonfinancial_startup(self):
        config = hosted_settings(ALPA_DEPLOYMENT_PREVIEW=True)
        validate_preview(config)

    def test_valid_production_hosted_security_starts_with_optional_providers_off(self):
        config = hosted_settings()
        validate_hosted(config)

    def test_bigisub_live_dispatch_is_paused_by_default(self):
        config = hosted_settings()
        validate_hosted(config)
        self.assertFalse(config.BIGISUB_LIVE_DISPATCH_ENABLED)

    def test_bigisub_dispatch_cannot_be_enabled_without_provider_purchase_enablement(self):
        config = hosted_settings(BIGISUB_LIVE_DISPATCH_ENABLED=True)
        validate_hosted(config)
        self.assertFalse(config.BIGISUB_LIVE_DISPATCH_ENABLED)

    def test_bigisub_reconciliation_is_bounded_by_validated_settings(self):
        config = hosted_settings(BIGISUB_RECONCILIATION_BATCH=5,
                                 BIGISUB_RECONCILIATION_MAX_ATTEMPTS=8,
                                 BIGISUB_RECONCILIATION_BASE_SECONDS=30)
        self.assertEqual(config.BIGISUB_RECONCILIATION_MAX_ATTEMPTS, 8)
        self.assertEqual(config.BIGISUB_RECONCILIATION_BASE_SECONDS, 30)
        with self.assertRaises(ValueError):
            hosted_settings(BIGISUB_RECONCILIATION_BATCH=51)

    def test_missing_optional_provider_credentials_do_not_block_hosted_startup_when_disabled(self):
        config = hosted_settings(
            PAYSTACK_SECRET_KEY=SecretStr(""),
            PAYSTACK_ENABLED=False,
            BIGISUB_API_KEY="",
            BIGISUB_PURCHASES_ENABLED=False,
        )
        validate_hosted(config)

    def test_invalid_provider_credentials_cannot_activate_provider(self):
        config = hosted_settings(
            PAYSTACK_ENABLED=True,
            PAYSTACK_SECRET_KEY=SecretStr("not-a-paystack-key"),
        )
        validate_hosted(config)
        self.assertFalse(config.PAYSTACK_ENABLED)
        self.assertFalse(config.PAYSTACK_LIVE_ENABLED)
        self.assertEqual(hosted_provider_unavailability()["paystack"], "hosted_live_credentials_required")

    def test_sandbox_paystack_is_disabled_for_hosted_wallets(self):
        config = hosted_settings(
            PAYSTACK_ENABLED=True,
            PAYSTACK_SECRET_KEY=SecretStr("sk_test_synthetic"),
            PAYSTACK_LIVE_ENABLED=True,
            PAYSTACK_DVA_ENABLED=True,
            PAYSTACK_DVA_BANK_SLUG="wema-bank",
        )
        validate_hosted(config)
        self.assertFalse(config.PAYSTACK_ENABLED)
        self.assertFalse(config.PAYSTACK_DVA_ENABLED)

    def test_malformed_optional_provider_is_disabled_without_api_startup_failure(self):
        config = hosted_settings(
            BIGISUB_PURCHASES_ENABLED=True,
            BIGISUB_BASE_URL="https://unverified.example",
            BIGISUB_API_KEY="configured-but-unverified",
            CHANGENOW_LIVE_ENABLED=True,
            CHANGENOW_BASE_URL="https://unverified.example",
            CHANGENOW_API_KEY="configured-but-unverified",
            CHANGENOW_WEBHOOK_SECRET="configured-but-unverified",
            MONNIFY_WITHDRAWALS_ENABLED=True,
            MONNIFY_BASE_URL="https://unverified.example",
            MONNIFY_API_KEY="configured-but-unverified",
            MONNIFY_SECRET_KEY="configured-but-unverified",
            MONNIFY_CONTRACT_CODE="configured-but-unverified",
        )
        validate_hosted(config)
        self.assertFalse(config.BIGISUB_PURCHASES_ENABLED)
        self.assertFalse(config.CHANGENOW_LIVE_ENABLED)
        self.assertFalse(config.MONNIFY_WITHDRAWALS_ENABLED)
        reasons = hosted_provider_unavailability()
        self.assertEqual(reasons["bigisub"], "provider_configuration_unverified")
        self.assertEqual(reasons["changenow"], "provider_configuration_unverified")
        self.assertEqual(reasons["monnify_withdrawals"], "provider_configuration_unverified")

    def test_core_hosted_security_remains_fatal(self):
        config = hosted_settings(ALPA_CORS_ORIGINS="*")
        with self.assertRaisesRegex(RuntimeError, "explicit HTTPS origins"):
            validate_hosted(config)


if __name__ == "__main__":
    unittest.main()
