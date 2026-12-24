import hashlib
import hmac
import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr


class PaymentStatusTests(unittest.TestCase):
    def test_paystack_read_only_probe_checks_only_sandbox_bank_directory(self):
        from app.paystack.client import connectivity_probe

        seen = []
        def handle(request):
            seen.append(request)
            return httpx.Response(200, json={"status": True, "data": []})

        with patch("app.core.config.settings.PAYSTACK_SECRET_KEY", SecretStr("sk_test_synthetic")), \
             patch("app.core.config.settings.PAYSTACK_BASE_URL", "https://api.paystack.co"):
            result = connectivity_probe(httpx.MockTransport(handle))
        self.assertEqual(result["connectivity"], "reachable")
        self.assertEqual(result["credential_acceptance"], "accepted")
        self.assertEqual(seen[0].method, "GET")
        self.assertEqual(seen[0].url.path, "/bank")
        self.assertNotIn("sk_test_synthetic", repr(result))

    def test_topify_webhook_signature_uses_raw_body_hmac_sha512(self):
        from app.services.topify import valid_signature

        body = b'{"event":"charge.success","data":{"reference":"test-ref"}}'
        secret = "synthetic-topify-webhook-secret"
        signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
        with patch("app.core.config.settings.TOPIFY_WEBHOOK_SECRET", SecretStr(secret)):
            self.assertTrue(valid_signature(body, signature))
            self.assertFalse(valid_signature(body + b" ", signature))
            self.assertFalse(valid_signature(body, "0" * 128))

    def test_topify_documented_virtual_account_identity_fields_are_optional(self):
        from app.services.topify import TopifyClient

        captured = {}
        def handle(request):
            captured.update(__import__("json").loads(request.content))
            return httpx.Response(200, json={"status": True, "data": {"accounts": []}})

        transport = httpx.MockTransport(handle)
        with patch("app.core.config.settings.TOPIFY_SANDBOX_ENABLED", True), \
             patch("app.core.config.settings.TOPIFY_SECRET_KEY", SecretStr("sk_test_synthetic")):
            TopifyClient(transport).reserve(
                email="customer@example.test", name="Test Customer", phone="08000000000",
                business_id="synthetic-business", bank_code="20946",
            )
        self.assertEqual(captured["bankCode"], ["20946"])
        self.assertNotIn("identity_document_type", captured)
        self.assertNotIn("identity_number", captured)

    def test_topify_reserve_rejects_partial_customer_identity(self):
        from app.services.topify import TopifyClient

        with self.assertRaises(ValueError):
            TopifyClient().reserve(
                email="customer@example.test", name="Test Customer", phone="08000000000",
                business_id="synthetic-business", bank_code="30901", identity_type="bvn",
            )

    def test_topify_read_only_probe_never_claims_merchant_entitlement(self):
        from app.services.topify import TopifyClient

        requested = []
        def handle(request):
            requested.append((request.method, str(request.url)))
            return httpx.Response(404, json={"status": False, "message": "not found"})

        with patch("app.core.config.settings.TOPIFY_SANDBOX_ENABLED", True), \
             patch("app.core.config.settings.TOPIFY_SECRET_KEY", SecretStr("sk_test_synthetic")):
            result = TopifyClient(httpx.MockTransport(handle)).connectivity_probe()
        self.assertEqual(result["connectivity"], "reachable")
        self.assertEqual(requested[0][0], "GET")
        self.assertIn("READONLY-CONNECTIVITY-PROBE", requested[0][1])
        self.assertNotIn("merchant_entitlement", result)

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
             patch.object(settings, "TOPIFY_WEBHOOK_SECRET", SecretStr("synthetic-webhook")), \
             patch.object(settings, "TOPIFY_SANDBOX_ENABLED", True), \
             patch.object(settings, "TOPIFY_BUSINESS_ID", ""):
            report = safe_provider_status()

        self.assertEqual(report["paystack"]["mode"], "test")
        self.assertTrue(report["paystack"]["enabled"])
        self.assertEqual(report["paystack"]["api_connectivity"], "not_probed")
        self.assertEqual(report["paystack"]["merchant_verification"], "not_confirmed")
        self.assertEqual(report["paystack"]["dedicated_account_availability"], "not_confirmed")
        self.assertEqual(report["topify"]["mode"], "test")
        self.assertFalse(report["topify"]["enabled"])
        self.assertEqual(report["topify"]["availability_reason"], "approved_business_id_required")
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

    def test_topify_status_reports_safe_sandbox_configuration_blockers(self):
        from app.api.v1.routes.payment_capabilities import safe_provider_status
        from app.core.config import settings

        with patch.object(settings, "TOPIFY_SANDBOX_ENABLED", False), \
             patch.object(settings, "TOPIFY_SECRET_KEY", SecretStr("")), \
             patch.object(settings, "TOPIFY_WEBHOOK_SECRET", SecretStr("")), \
             patch.object(settings, "TOPIFY_BUSINESS_ID", ""):
            report = safe_provider_status()["topify"]
        self.assertEqual(report["availability_reason"], "sandbox_disabled")
        self.assertFalse(report["credential_configured"])
        self.assertFalse(report["webhook_verification_configured"])

        with patch.object(settings, "TOPIFY_SANDBOX_ENABLED", True), \
             patch.object(settings, "TOPIFY_SECRET_KEY", SecretStr("sk_live_redacted")), \
             patch.object(settings, "TOPIFY_WEBHOOK_SECRET", SecretStr("configured")), \
             patch.object(settings, "TOPIFY_BUSINESS_ID", "TPYBIZ-test"):
            report = safe_provider_status()["topify"]
        self.assertEqual(report["availability_reason"], "sandbox_credentials_unavailable")


if __name__ == "__main__":
    unittest.main()
