import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from uuid import uuid4

from app.paystack.beneficiaries import (
    beneficiary_ineligibility_reason,
    beneficiary_summary,
    save_beneficiary,
)
from app.api.v1.routes.admin_paystack_withdrawals import beneficiary_review_counts
from fastapi import Response


def row(status="pending_review", approval=None, recipient_code=None, recipient_id=None):
    return SimpleNamespace(
        id=uuid4(), bank_code="999992", bank_name="OPay", account_number="0000009999",
        account_name="Synthetic Customer", ownership_review_status=status,
        ngn_approval_id=approval, recipient_code=recipient_code, recipient_id=recipient_id,
    )


class PaystackBeneficiaryReadinessTests(unittest.TestCase):
    def test_pending_ownership_is_returned_as_a_clear_withdrawal_reason(self):
        item = row()
        summary = beneficiary_summary(item, None)
        self.assertEqual(summary["status"], "pending_review")
        self.assertFalse(summary["withdrawal_eligible"])
        self.assertEqual(summary["withdrawal_eligibility_reason"], "ownership_review_pending")
        self.assertEqual(beneficiary_ineligibility_reason(item, None), "ownership_review_pending")

    def test_missing_orm_status_is_canonicalized_before_serialization(self):
        item = row()
        item.ownership_review_status = None
        summary = beneficiary_summary(item, None)
        self.assertEqual(summary["status"], "pending_review")
        self.assertEqual(summary["ownership_review_status"], "pending_review")
        self.assertFalse(summary["withdrawal_eligible"])

    def test_verified_beneficiary_requires_current_ngn_approval_and_provider_mapping(self):
        approval = uuid4()
        missing_provider = row("verified", approval)
        self.assertEqual(
            beneficiary_ineligibility_reason(missing_provider, approval),
            "provider_recipient_unavailable",
        )

        ready = row("verified", approval, "RCP_synthetic", 123456)
        self.assertIsNone(beneficiary_ineligibility_reason(ready, approval))
        self.assertEqual(beneficiary_summary(ready, approval)["status"], "verified")
        self.assertTrue(beneficiary_summary(ready, approval)["withdrawal_eligible"])
        self.assertEqual(
            beneficiary_ineligibility_reason(ready, uuid4()),
            "ngn_approval_changed",
        )

        ownership_approved_without_provider_mapping = row("verified", approval)
        summary = beneficiary_summary(ownership_approved_without_provider_mapping, approval)
        self.assertEqual(summary["status"], "verified")
        self.assertFalse(summary["withdrawal_eligible"])
        self.assertEqual(summary["withdrawal_eligibility_reason"], "provider_recipient_unavailable")

    def test_rejected_and_revoked_beneficiaries_are_not_eligible(self):
        self.assertEqual(beneficiary_ineligibility_reason(row("rejected"), None), "ownership_review_rejected")
        self.assertEqual(beneficiary_ineligibility_reason(row("revoked"), None), "ownership_review_revoked")

    def test_independent_beneficiary_approval_accepts_matching_absent_optional_ngn_review(self):
        approved = row("verified", None, "RCP_synthetic", 123456)
        self.assertIsNone(beneficiary_ineligibility_reason(approved, None))

    def test_duplicate_registration_reuses_the_existing_customer_beneficiary(self):
        user_id = uuid4()
        existing = row()
        existing.user_id = user_id
        database = Mock()
        database.scalar.return_value = existing

        with patch("app.paystack.beneficiaries.resolve") as resolve:
            result = save_beneficiary(database, user_id, "999992", "0000009999")

        self.assertIs(result, existing)
        database.add.assert_not_called()
        resolve.assert_not_called()

    def test_admin_review_counts_include_empty_statuses_and_are_not_cached(self):
        database = Mock()
        database.execute.return_value.all.return_value = [
            ("pending_review", 3), ("verified", 2), ("rejected", 1),
        ]
        response = Response()

        counts = beneficiary_review_counts(response=response, admin=Mock(), db=database)

        self.assertEqual(counts, {
            "pending_review": 3, "verified": 2, "rejected": 1, "revoked": 0,
        })
        self.assertEqual(response.headers["cache-control"], "no-store")


if __name__ == "__main__":
    unittest.main()
