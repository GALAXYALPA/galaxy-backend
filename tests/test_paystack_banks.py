import unittest
from unittest.mock import patch

import httpx
from fastapi import HTTPException

from app.paystack import banks


def envelope(data, next_cursor=None):
    return {"status": True, "data": data, "meta": {"next": next_cursor}}


def bank(code, name, identifier):
    return {
        "code": code,
        "name": name,
        "id": identifier,
        "active": True,
        "is_deleted": False,
        "currency": "NGN",
        "country": "Nigeria",
        "type": "nuban",
    }


class PaystackBankDirectoryTests(unittest.TestCase):
    def test_cursor_pages_keep_codes_as_strings_and_include_supported_institutions(self):
        pages = [
            envelope([bank("001", "First Bank", 10)], "next-page"),
            envelope([bank("999992", "OPay", 11)]),
        ]
        params_seen = []

        def request(method, path, **kwargs):
            params_seen.append(dict(kwargs["params"]))
            return pages.pop(0)

        with patch("app.paystack.banks.enabled", return_value="live"), patch(
            "app.paystack.banks.api", side_effect=request
        ) as request:
            directory = banks.fetch_banks()

        self.assertEqual([row.code for row in directory], ["001", "999992"])
        self.assertEqual([row.name for row in directory], ["First Bank", "OPay"])
        self.assertEqual(request.call_count, 2)
        self.assertNotIn("next", params_seen[0])
        self.assertEqual(params_seen[1]["next"], "next-page")
        self.assertTrue(all(call.kwargs["retry_safe"] for call in request.call_args_list))

    def test_duplicate_bank_codes_are_retained_and_resolved_by_provider_bank_id(self):
        page = envelope([
            bank("50840", "U and C MFB", 919),
            bank("50840", "U&C Microfinance Bank Ltd", 690),
        ])
        with patch("app.paystack.banks.api", return_value=page):
            directory = banks.fetch_banks()
        self.assertEqual(
            [(item.name, item.code, item.id) for item in directory],
            [("U and C MFB", "50840", 919), ("U&C Microfinance Bank Ltd", "50840", 690)],
        )
        with patch("app.paystack.banks.directory", return_value=(directory, False)), patch(
            "app.paystack.banks.api",
            return_value={"account_number": "0123456789", "bank_id": 690, "account_name": "Test Customer"},
        ):
            selected, account_name = banks.resolve("50840", "0123456789")
        self.assertEqual(selected.name, "U&C Microfinance Bank Ltd")
        self.assertEqual(account_name, "Test Customer")

    def test_duplicate_provider_bank_id_with_conflicting_details_is_rejected(self):
        page = envelope([
            bank("50840", "U and C MFB", 919),
            bank("51253", "Different Bank", 919),
        ])
        with patch("app.paystack.banks.api", return_value=page):
            with self.assertRaises(HTTPException) as failure:
                banks.fetch_banks()
        self.assertEqual(failure.exception.status_code, 502)

    def test_account_resolution_rejects_provider_bank_id_outside_selected_code(self):
        directory = (banks.Bank("50840", "U and C MFB", 919),)
        with patch("app.paystack.banks.directory", return_value=(directory, False)), patch(
            "app.paystack.banks.api",
            return_value={"account_number": "0123456789", "bank_id": 690, "account_name": "Test Customer"},
        ):
            with self.assertRaises(HTTPException) as failure:
                banks.resolve("50840", "0123456789")
        self.assertEqual(failure.exception.status_code, 502)
    def test_malformed_or_incomplete_provider_response_is_not_empty_success(self):
        with patch("app.paystack.banks.api", return_value={"data": "bad", "meta": {}}):
            with self.assertRaises(HTTPException) as failure:
                banks.fetch_banks()
        self.assertEqual(failure.exception.status_code, 502)

    def test_empty_directory_without_cursor_is_reported_as_provider_failure(self):
        with patch("app.paystack.banks.api", return_value=envelope([])):
            with self.assertRaises(HTTPException) as failure:
                banks.fetch_banks()
        self.assertEqual(failure.exception.status_code, 502)

    def test_repeated_cursor_is_rejected_without_looping(self):
        with patch("app.paystack.banks.api", return_value=envelope([], "same")) as request:
            with self.assertRaises(HTTPException) as failure:
                banks.fetch_banks()
        self.assertEqual(failure.exception.status_code, 502)
        self.assertEqual(request.call_count, 2)

    def test_directory_cache_coalesces_retrieval_and_preserves_stale_status(self):
        fetched = (banks.Bank("001", "First Bank", 10),)
        cache = {"live": (0.0, fetched)}
        with patch("app.paystack.banks._cache", cache), patch(
            "app.paystack.banks.enabled", return_value="live"
        ), patch("app.paystack.banks.time.monotonic", return_value=400.0), patch(
            "app.paystack.banks.fetch_banks", side_effect=HTTPException(502, "unavailable")
        ):
            value, stale = banks.directory()
        self.assertEqual(value, fetched)
        self.assertTrue(stale)


if __name__ == "__main__":
    unittest.main()
