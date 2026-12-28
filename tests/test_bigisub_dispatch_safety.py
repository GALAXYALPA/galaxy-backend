import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from fastapi import HTTPException, Response
from pydantic import SecretStr

from app.api.v1.routes.utilities import ConfirmBody, confirm
from app.bigisub.purchases import dispatch, reserve
from app.core.config import settings
from app.bigisub.reconciliation import retry_delay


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
