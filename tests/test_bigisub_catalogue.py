import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx


class BigisubCatalogueTests(unittest.TestCase):
    def test_legacy_website_origin_normalizes_to_documented_api_host(self):
        from app.core.config import Settings

        settings = Settings(_env_file=None, BIGISUB_BASE_URL="https://bigisub.ng/")
        self.assertEqual(settings.BIGISUB_BASE_URL, "https://api.bigisub.ng")

    def test_catalogue_uses_documented_path_token_auth_and_no_purchase_flag(self):
        from app.bigisub.client import BigisubClient
        from app.core.config import settings

        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"success": True, "data": [
                {"id": 135, "network": 1, "network_name": "MTN", "plan_disabled": False},
            ]})

        with patch.object(settings, "BIGISUB_BASE_URL", "https://api.bigisub.ng"), \
             patch.object(settings, "BIGISUB_API_KEY", "synthetic-read-token"), \
             patch.object(settings, "BIGISUB_PURCHASES_ENABLED", False):
            result = BigisubClient(httpx.MockTransport(handler)).get_data_plans()

        self.assertTrue(result["success"])
        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url), "https://api.bigisub.ng/api/v2/vtu/data/plans/")
        self.assertEqual(seen[0].headers["authorization"], "Token synthetic-read-token")

    def test_catalogue_rejects_unapproved_origins(self):
        from app.bigisub.client import BigisubClient
        from app.core.config import settings

        with patch.object(settings, "BIGISUB_BASE_URL", "http://example.invalid"):
            with self.assertRaisesRegex(RuntimeError, "Invalid BigiSub API origin"):
                BigisubClient()._url("/api/v2/vtu/data/plans/")

    def test_catalogue_retries_single_safe_provider_server_failure(self):
        from app.bigisub.client import BigisubClient
        from app.core.config import settings

        calls = 0

        def handler(request):
            nonlocal calls
            calls += 1
            if calls == 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"success": True, "data": []})

        with patch.object(settings, "BIGISUB_BASE_URL", "https://api.bigisub.ng"), \
             patch.object(settings, "BIGISUB_API_KEY", "synthetic-read-token"):
            result = BigisubClient(httpx.MockTransport(handler)).get_data_plans()

        self.assertTrue(result["success"])
        self.assertEqual(calls, 2)

    def test_data_catalogue_network_filter_uses_documented_provider_parameter(self):
        from app.bigisub.client import BigisubClient
        from app.core.config import settings

        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"success": True, "data": []})

        with patch.object(settings, "BIGISUB_BASE_URL", "https://api.bigisub.ng"), \
             patch.object(settings, "BIGISUB_API_KEY", "synthetic-read-token"):
            BigisubClient(httpx.MockTransport(handler)).get_data_plans(network=4)
            with self.assertRaisesRegex(ValueError, "Unsupported BigiSub mobile network"):
                BigisubClient(httpx.MockTransport(handler)).get_data_plans(network=5)

        self.assertEqual(len(seen), 1)
        self.assertEqual(str(seen[0].url), "https://api.bigisub.ng/api/v2/vtu/data/plans/?network=4")

    def test_data_promotion_uses_only_current_server_terms(self):
        from app.api.v1.routes.pricing import PriceTerms

        now = datetime.now(timezone.utc)
        terms = PriceTerms(
            active=True, provider_cost_kobo=400, selling_price_kobo=500,
            minimum_kobo=400, maximum_kobo=400, featured=True,
            promotion_active=True, promotion_price_kobo=450,
            promotion_starts_at=now - timedelta(minutes=1),
            promotion_expires_at=now + timedelta(minutes=1),
        )
        self.assertEqual(terms.calculate(400), (450, 450))

    def test_expired_data_promotion_returns_regular_server_price(self):
        from app.api.v1.routes.pricing import PriceTerms

        now = datetime.now(timezone.utc)
        terms = PriceTerms(
            active=True, provider_cost_kobo=400, selling_price_kobo=500,
            minimum_kobo=400, maximum_kobo=400, featured=True,
            promotion_active=True, promotion_price_kobo=450,
            promotion_starts_at=now - timedelta(days=2),
            promotion_expires_at=now - timedelta(days=1),
        )
        self.assertEqual(terms.calculate(400), (500, 500))

    def test_promotion_cannot_be_published_below_provider_cost(self):
        from app.api.v1.routes.pricing import PriceTerms
        from pydantic import ValidationError

        now = datetime.now(timezone.utc)
        with self.assertRaises(ValidationError):
            PriceTerms(
                active=True, provider_cost_kobo=400, selling_price_kobo=500,
                minimum_kobo=400, maximum_kobo=400, promotion_active=True,
                promotion_price_kobo=399, promotion_starts_at=now,
                promotion_expires_at=now + timedelta(days=1),
            )


if __name__ == "__main__":
    unittest.main()
