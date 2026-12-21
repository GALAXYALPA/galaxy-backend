import unittest
from unittest.mock import patch

from fastapi.middleware.trustedhost import TrustedHostMiddleware


def secure_hosted_settings(**overrides):
    from app.core.config import Settings

    values = {
        "_env_file": None,
        "ALPA_HOSTED_SECURITY": True,
        "DEBUG": False,
        "SECRET_KEY": "isolated-hosted-signing-secret-with-over-32-bytes",
        "ALPA_CORS_ORIGINS": "https://portal.example.invalid",
        "ALPA_TRUSTED_HOSTS": "api.example.invalid",
        "DATABASE_URL": "postgresql+psycopg2://app:synthetic@db.railway.internal:5432/alpa",
        "CHANGENOW_BASE_URL": "https://api.changenow.io",
    }
    values.update(overrides)
    return Settings(**values)


class HostedDeploymentSecurityTests(unittest.TestCase):
    def test_settings_normalize_generic_railway_postgres_url(self):
        from app.core.config import Settings
        from sqlalchemy.engine import make_url

        config = Settings(
            DATABASE_URL="postgresql://user:p%40ss%3Aword@db.railway.internal:5432/alpa?sslmode=require"
        )
        parsed = make_url(config.DATABASE_URL)
        self.assertEqual(parsed.drivername, "postgresql+psycopg2")
        self.assertEqual(parsed.password, "p@ss:word")
        self.assertEqual(parsed.query["sslmode"], "require")

    def test_hosted_security_requires_signing_cors_database_and_trusted_hosts(self):
        from app.core.deployment import validate_hosted

        validate_hosted(secure_hosted_settings())

        with self.assertRaisesRegex(RuntimeError, "ALPA_HOSTED_SECURITY"):
            validate_hosted(secure_hosted_settings(ALPA_HOSTED_SECURITY=False))
        with self.assertRaisesRegex(RuntimeError, "signing secret"):
            validate_hosted(secure_hosted_settings(SECRET_KEY="CHANGE_THIS_IN_PRODUCTION"))
        with self.assertRaisesRegex(RuntimeError, "HTTPS origins"):
            validate_hosted(secure_hosted_settings(ALPA_CORS_ORIGINS="*"))
        with self.assertRaisesRegex(RuntimeError, "trusted hostnames"):
            validate_hosted(secure_hosted_settings(ALPA_TRUSTED_HOSTS=""))
        with self.assertRaisesRegex(RuntimeError, "local development"):
            validate_hosted(secure_hosted_settings(ALPA_TRUSTED_HOSTS="api.example.invalid,localhost"))
        with self.assertRaisesRegex(RuntimeError, "private PostgreSQL"):
            validate_hosted(secure_hosted_settings(DATABASE_URL="postgresql+psycopg2://app:secret@localhost/alpa"))

    def test_preview_restrictions_remain_separate_from_hosted_capabilities(self):
        from app.core.deployment import cors_origins, validate_hosted, validate_preview

        from app.core.config import Settings

        preview = Settings(
            _env_file=None,
            ALPA_DEPLOYMENT_PREVIEW=True,
            DEBUG=False,
            SECRET_KEY="isolated-preview-signing-secret-with-over-32-bytes",
            ALPA_CORS_ORIGINS="https://preview.example.invalid",
        )
        validate_preview(preview)
        self.assertEqual(cors_origins(preview), ["https://preview.example.invalid"])
        with self.assertRaisesRegex(RuntimeError, "financial initiation"):
            validate_preview(preview.model_copy(update={"PAYSTACK_ENABLED": True}))
        with self.assertRaisesRegex(RuntimeError, "financial initiation"):
            validate_preview(preview.model_copy(update={"MONNIFY_SECRET_KEY": "synthetic-secret"}))

        production = secure_hosted_settings(ACCOUNTING_POSTING_ENABLED=True)
        validate_hosted(production)

    def test_production_capabilities_are_off_by_default_and_require_valid_provider_config(self):
        from app.core.deployment import validate_hosted

        defaults = secure_hosted_settings()
        self.assertFalse(defaults.PAYSTACK_ENABLED)
        self.assertFalse(defaults.PAYSTACK_LIVE_ENABLED)
        self.assertFalse(defaults.PAYSTACK_DVA_ENABLED)
        self.assertFalse(defaults.PAYSTACK_WITHDRAWALS_ENABLED)
        self.assertFalse(defaults.BIGISUB_PURCHASES_ENABLED)
        self.assertFalse(defaults.CHANGENOW_LIVE_ENABLED)
        self.assertFalse(defaults.MONNIFY_WITHDRAWALS_ENABLED)
        validate_hosted(defaults)

        paystack_test = secure_hosted_settings(PAYSTACK_ENABLED=True, PAYSTACK_SECRET_KEY="sk_test_synthetic")
        validate_hosted(paystack_test)
        self.assertFalse(paystack_test.PAYSTACK_ENABLED)
        paystack_invalid = secure_hosted_settings(PAYSTACK_ENABLED=True)
        validate_hosted(paystack_invalid)
        self.assertFalse(paystack_invalid.PAYSTACK_ENABLED)
        withdrawal_invalid = secure_hosted_settings(PAYSTACK_WITHDRAWALS_ENABLED=True)
        validate_hosted(withdrawal_invalid)
        self.assertFalse(withdrawal_invalid.PAYSTACK_WITHDRAWALS_ENABLED)
        changenow_invalid = secure_hosted_settings(CHANGENOW_LIVE_ENABLED=True)
        validate_hosted(changenow_invalid)
        self.assertFalse(changenow_invalid.CHANGENOW_LIVE_ENABLED)
        with self.assertRaisesRegex(RuntimeError, "unsigned ChangeNOW"):
            validate_hosted(secure_hosted_settings(CHANGENOW_WEBHOOK_ALLOW_UNSIGNED=True))

    def test_trusted_host_middleware_rejects_untrusted_host_headers(self):
        from app.core.deployment import trusted_hosts

        config = secure_hosted_settings()
        middleware = TrustedHostMiddleware(lambda *_: None, allowed_hosts=trusted_hosts(config))
        self.assertFalse(middleware.allow_any)
        self.assertIn("api.example.invalid", middleware.allowed_hosts)
        self.assertNotIn("attacker.invalid", middleware.allowed_hosts)

    def test_railway_public_hostname_is_added_without_trusting_forwarded_host_headers(self):
        from app.core.deployment import trusted_hosts

        with patch.dict("os.environ", {"RAILWAY_PUBLIC_DOMAIN": "backend-production.up.railway.app"}):
            result = trusted_hosts(secure_hosted_settings(ALPA_TRUSTED_HOSTS=""))
        self.assertEqual(result, ["backend-production.up.railway.app"])


if __name__ == "__main__":
    unittest.main()
