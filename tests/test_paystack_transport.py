import unittest
from unittest.mock import patch

import httpx
from pydantic import SecretStr

from app.core.config import settings
from app.paystack import client


class PaystackTransportTests(unittest.TestCase):
    def setUp(self):
        self.enabled_patch = patch("app.paystack.client.enabled", return_value="live")
        self.enabled_patch.start()
        self.addCleanup(self.enabled_patch.stop)
        self.base_patch = patch.object(settings, "PAYSTACK_BASE_URL", "https://api.paystack.co")
        self.base_patch.start()
        self.addCleanup(self.base_patch.stop)
        self.key_patch = patch.object(settings, "PAYSTACK_SECRET_KEY", SecretStr("sk_live_synthetic_test_only"))
        self.key_patch.start()
        self.addCleanup(self.key_patch.stop)

    def test_paystack_calls_ignore_host_proxy_environment(self):
        response = httpx.Response(
            200, json={"status": True, "data": {"accepted": True}},
            request=httpx.Request("GET", "https://api.paystack.co/bank"),
        )
        with patch("app.paystack.client.httpx.request", return_value=response) as request:
            self.assertEqual(client.api("GET", "/bank"), {"accepted": True})
        self.assertFalse(request.call_args.kwargs["trust_env"])

    def test_read_only_get_retries_transport_failure_with_bounded_attempts(self):
        response = httpx.Response(
            200, json={"status": True, "data": []},
            request=httpx.Request("GET", "https://api.paystack.co/bank"),
        )
        with patch("app.paystack.client.httpx.request", side_effect=[httpx.ConnectTimeout("fixture"), response]) as request:
            self.assertEqual(client.api("GET", "/bank", retry_safe=True), [])
        self.assertEqual(request.call_count, 2)
        self.assertFalse(request.call_args.kwargs["trust_env"])

    def test_read_only_get_retries_transient_provider_status(self):
        transient = httpx.Response(
            503, request=httpx.Request("GET", "https://api.paystack.co/bank")
        )
        response = httpx.Response(
            200, json={"status": True, "data": []},
            request=httpx.Request("GET", "https://api.paystack.co/bank"),
        )
        with patch(
            "app.paystack.client.httpx.request", side_effect=[transient, response]
        ) as request:
            self.assertEqual(client.api("GET", "/bank", retry_safe=True), [])
        self.assertEqual(request.call_count, 2)

    def test_non_read_only_operations_do_not_retry_provider_status(self):
        transient = httpx.Response(
            503, request=httpx.Request("POST", "https://api.paystack.co/transfer")
        )
        with patch("app.paystack.client.httpx.request", return_value=transient) as request:
            with self.assertRaises(client.HTTPException):
                client.api("POST", "/transfer", json={"amount": 100})
        self.assertEqual(request.call_count, 1)

    def test_non_read_only_operations_are_not_retried_after_transport_failure(self):
        with patch("app.paystack.client.httpx.request", side_effect=httpx.ConnectTimeout("fixture")) as request:
            with self.assertRaises(client.HTTPException) as error:
                client.api("POST", "/transfer", json={"amount": 100})
        self.assertEqual(error.exception.status_code, 502)
        self.assertEqual(request.call_count, 1)


if __name__ == "__main__":
    unittest.main()
