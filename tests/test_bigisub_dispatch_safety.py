import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException, Response
from pydantic import SecretStr

from app.api.v1.routes.utilities import ConfirmBody, confirm
from app.bigisub.purchases import dispatch, reserve
from app.core.config import settings
from app.bigisub.reconciliation import retry_delay
from app.bigisub.adapter import BigisubAdapter
from app.bigisub.errors import ProviderUncertain
from app.api.v1.routes.admin_bigisub import _build_wallet_response


class BigiSubLiquidityTests(unittest.TestCase):
    def adapter_for(self, data):
        class Wire:
            def request(self, method, path, **kwargs):
                self.last_request = (method, path)
                return data

        wire = Wire()
        adapter = BigisubAdapter(wire, "1234", lambda *_: None, lambda *_: {})
        return adapter, wire

    def test_available_balance_subtracts_documented_pending_commitments_exactly(self):
        adapter, wire = self.adapter_for({"balance": "15430.50", "pending_amount": "30.25"})
        self.assertEqual(adapter.available_balance_kobo(), 1_540_025)
        self.assertEqual(wire.last_request, ("GET", "/financial/wallet/balance/"))

    def test_zero_supplier_balance_is_valid_but_negative_available_balance_fails_closed(self):
        adapter, _ = self.adapter_for({"balance": "0", "pending_amount": "0"})
        self.assertEqual(adapter.available_balance_kobo(), 0)
        adapter, _ = self.adapter_for({"balance": "12.00", "pending_amount": "12.01"})
        with self.assertRaises(ProviderUncertain):
            adapter.available_balance_kobo()

    def test_malformed_supplier_balance_fails_closed(self):
        for data in (
            {"balance": None, "pending_amount": "0"},
            {"balance": "1.001", "pending_amount": "0"},
            {"balance": "NaN", "pending_amount": "0"},
            {"balance": "1", "pending_amount": "-1"},
        ):
            adapter, _ = self.adapter_for(data)
            with self.subTest(data=data), self.assertRaises(ProviderUncertain):
                adapter.available_balance_kobo()

    def test_admin_wallet_reports_spendable_balance_separately(self):
        response = _build_wallet_response({
            "id": 1, "username": "merchant", "email": "merchant@example.invalid",
            "full_name": "Synthetic Merchant", "balance": "1000.00",
            "pending_amount": "125.50", "referal_balance": "0", "user_type": "Corporate",
        })
        self.assertEqual(response.available_balance, Decimal("874.50"))

    def test_admin_wallet_rejects_inconsistent_provider_balance(self):
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as caught:
            _build_wallet_response({
                "id": 1, "username": "merchant", "email": "merchant@example.invalid",
                "full_name": "Synthetic Merchant", "balance": "100.00",
                "pending_amount": "101.00", "referal_balance": "0", "user_type": "Corporate",
            })
        self.assertEqual(caught.exception.status_code, 502)


class BigiSubDispatchSafetyTests(unittest.TestCase):
    def test_reservation_fails_closed_before_pin_or_wallet_work_when_dispatch_is_paused(self):
        with patch.object(settings, "BIGISUB_LIVE_DISPATCH_ENABLED", False):
            with self.assertRaises(HTTPException) as caught:
                reserve(None, None, uuid4(), "1234", Mock())
        self.assertEqual(caught.exception.status_code, 503)

    def test_confirm_endpoint_reports_paused_live_dispatch(self):
        body = ConfirmBody(transaction_pin=SecretStr("1234"))
        with patch.object(settings, "BIGISUB_LIVE_DISPATCH_ENABLED", False):
            with self.assertRaises(HTTPException) as caught:
                confirm(uuid4(), body, Response(), None, None, Mock())
        self.assertEqual(caught.exception.status_code, 503)
        self.assertIn("wallet will not be debited", caught.exception.detail)

    def test_pausing_dispatch_preserves_prior_reservation_for_reconciliation(self):
        intent = SimpleNamespace(id=uuid4(), state="dispatching")

        class Database:
            def __init__(self):
                self.commits = 0

            def scalar(self, _query):
                return intent

            def commit(self):
                self.commits += 1

        database = Database()
        provider = Mock()
        with patch.object(settings, "BIGISUB_LIVE_DISPATCH_ENABLED", False):
            result = dispatch(database, intent, provider)
        self.assertEqual(result.state, "uncertain")
        self.assertEqual(database.commits, 1)
        provider.submit.assert_not_called()

    def test_utility_retry_backoff_is_exponential_and_bounded(self):
        with patch.object(settings, "BIGISUB_RECONCILIATION_BASE_SECONDS", 30):
            self.assertEqual([retry_delay(value) for value in (0, 1, 2, 3, 8)],
                             [30, 30, 60, 120, 3600])


if __name__ == "__main__":
    unittest.main()
