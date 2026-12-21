import unittest
from unittest.mock import patch

from pydantic import SecretStr


class PaymentStatusTests(unittest.TestCase):
    def test_provider_status_is_safe_and_does_not_claim_connectivity_or_entitlement(self):
        from app.api.v1.routes.payment_capabilities import safe_provider_status
        from app.core.config import settings

        with patch.object(settings, "PAYSTACK_SECRET_KEY", SecretStr("sk_test_synthetic")), \
             patch.object(settings, "PAYSTACK_PUBLIC_KEY", "pk_test_synthetic"), \
             patch.object(settings, "PAYSTACK_WEBHOOK_SECRET", SecretStr("")), \
             patch.object(settings, "PAYSTACK_ENABLED", True), \
             patch.object(settings, "PAYSTACK_LIVE_ENABLED", False), \
             patch.object(settings, "PAYSTACK_DVA_ENABLED", True), \
             patch.object(settings, "PAYSTACK_DVA_BANK_SLUG", "wema-bank"), \
             patch.object(settings, "TOPIFY_SECRET_KEY", SecretStr("sk_test_topify_synthetic")), \
             patch.object(settings, "TOPIFY_WEBHOOK_SECRET", SecretStr("synthetic-webhook")):
            report = safe_provider_status()

        self.assertEqual(report["paystack"]["mode"], "test")
        self.assertTrue(report["paystack"]["enabled"])
        self.assertEqual(report["paystack"]["api_connectivity"], "not_probed")
        self.assertEqual(report["paystack"]["merchant_verification"], "not_confirmed")
        self.assertEqual(report["paystack"]["dedicated_account_availability"], "not_confirmed")
        self.assertEqual(report["topify"]["mode"], "test")
        self.assertFalse(report["topify"]["enabled"])
        serialized = repr(report)
        self.assertNotIn("sk_test_synthetic", serialized)
        self.assertNotIn("sk_test_topify_synthetic", serialized)
        self.assertNotIn("pk_test_synthetic", serialized)

    def test_paystack_reason_does_not_hide_known_configuration_blocker(self):
        from app.api.v1.routes.payment_capabilities import paystack_unavailable_reason
        from app.core.config import settings

        with patch.object(settings, "PAYSTACK_ENABLED", False), \
             patch.object(settings, "PAYSTACK_SECRET_KEY", SecretStr("sk_test_synthetic")), \
             patch.object(settings, "PAYSTACK_BASE_URL", "https://api.paystack.co"):
            self.assertEqual(paystack_unavailable_reason(), "provider_disabled_by_configuration")
        with patch.object(settings, "PAYSTACK_ENABLED", True), \
             patch.object(settings, "PAYSTACK_SECRET_KEY", SecretStr("sk_live_synthetic")), \
             patch.object(settings, "PAYSTACK_LIVE_ENABLED", False), \
             patch.object(settings, "PAYSTACK_BASE_URL", "https://api.paystack.co"):
            self.assertEqual(paystack_unavailable_reason(), "live_operations_disabled")


if __name__ == "__main__":
    unittest.main()
