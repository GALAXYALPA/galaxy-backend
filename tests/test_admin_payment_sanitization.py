import unittest
from types import SimpleNamespace
from uuid import uuid4

from app.api.v1.routes.admin_paystack_withdrawals import beneficiary_review_summary


class AdminPaymentSanitizationTests(unittest.TestCase):
    def test_beneficiary_review_exposes_only_the_masked_account_suffix(self):
        account_number = "0123456789"
        row = SimpleNamespace(
            id=uuid4(),
            user_id=uuid4(),
            bank_code="999992",
            bank_name="OPay",
            account_number=account_number,
            account_name="Synthetic Customer",
            ownership_review_status="pending_review",
            ngn_approval_id=None,
            recipient_code=None,
            recipient_id=None,
            kyc_attempt_id=None,
        )

        result = beneficiary_review_summary(row, None)

        self.assertEqual(result["account_last4"], "6789")
        self.assertNotIn("account_number", result)
        self.assertNotIn(account_number, repr(result))


if __name__ == "__main__":
    unittest.main()
