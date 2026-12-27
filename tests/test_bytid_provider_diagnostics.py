import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.bytid import provider_request


class BytidProviderDiagnosticTests(unittest.TestCase):
    def test_environment_key_mismatch_fails_before_provider_request(self):
        with patch("app.bytid.settings.BYTID_ENVIRONMENT", "sandbox"), \
                patch("app.bytid.settings.BYTID_API_KEY", "uvk_live_synthetic"), \
                patch("app.bytid.httpx.request") as request:
            with self.assertRaises(HTTPException) as caught:
                provider_request("POST", "", json={"reference": "synthetic"})

        self.assertEqual(caught.exception.status_code, 503)
        request.assert_not_called()

    def test_provider_rejection_logs_only_status_and_safe_code(self):
        body = {
            "success": False,
            "error": {
                "code": "live_not_enabled",
                "message": "sensitive provider detail must not be logged",
                "details": ["synthetic customer data"],
            },
        }
        response = httpx.Response(
            403, json=body, request=httpx.Request("POST", "https://api.bytid.com/v1/kyc/requests"),
        )
        with patch("app.bytid.settings.BYTID_ENVIRONMENT", "live"), \
                patch("app.bytid.settings.BYTID_API_KEY", "uvk_live_synthetic"), \
                patch("app.bytid.httpx.request", return_value=response), \
                self.assertLogs("app.bytid", level="WARNING") as logs:
            with self.assertRaises(HTTPException) as caught:
                provider_request("POST", "", json={"reference": "synthetic"})

        self.assertEqual(caught.exception.status_code, 502)
        combined = "\n".join(logs.output)
        self.assertIn("status=403", combined)
        self.assertIn("provider_code=live_not_enabled", combined)
        self.assertNotIn("uvk_live_synthetic", combined)
        self.assertNotIn("sensitive provider detail", combined)
        self.assertNotIn("synthetic customer data", combined)

    def test_invalid_provider_error_code_is_not_logged(self):
        response = httpx.Response(
            403,
            json={"success": False, "error": {"code": "private customer detail"}},
            request=httpx.Request("POST", "https://api.bytid.com/v1/kyc/requests"),
        )
        with patch("app.bytid.settings.BYTID_ENVIRONMENT", "live"), \
                patch("app.bytid.settings.BYTID_API_KEY", "uvk_live_synthetic"), \
                patch("app.bytid.httpx.request", return_value=response), \
                self.assertLogs("app.bytid", level="WARNING") as logs:
            with self.assertRaises(HTTPException):
                provider_request("POST", "", json={"reference": "synthetic"})

        self.assertNotIn("private customer detail", "\n".join(logs.output))
        self.assertIn("provider_code=unavailable", "\n".join(logs.output))


if __name__ == "__main__":
    unittest.main()
