import re
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bytid import lock_user
from app.auth.ngn import has_ngn_eligibility, ngn_approval
from app.core.config import settings
from app.models.paystack_withdrawal import PaystackBeneficiary
from app.paystack.banks import resolve
from app.paystack.client import api, enabled
from app.paystack.customers import provider_id


RECIPIENT_CODE = re.compile(r"RCP_[A-Za-z0-9]{1,90}")


def withdrawals_enabled() -> None:
    if enabled() != "live" or not settings.PAYSTACK_WITHDRAWALS_ENABLED:
        raise HTTPException(503, "Paystack withdrawals are disabled.")
    if settings.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co":
        raise HTTPException(503, "Invalid Paystack API origin.")
    if settings.PAYSTACK_WITHDRAWAL_PROVIDER_RESERVE_KOBO is None:
        raise HTTPException(503, "Paystack transfer charge reserve is not configured.")


def get_beneficiary(
    db: Session, identifier: UUID, user_id: UUID | None = None, *, lock: bool = False,
) -> PaystackBeneficiary:
    row = db.get(PaystackBeneficiary, identifier, populate_existing=True, with_for_update=lock)
    if row is None or (user_id is not None and row.user_id != user_id):
        raise HTTPException(404, "Beneficiary not found.")
    return row


def beneficiary_summary(row: PaystackBeneficiary, approved_attempt: UUID | None) -> dict:
    reason = beneficiary_ineligibility_reason(row, approved_attempt)
    ready = reason is None
    ownership_status = row.ownership_review_status or "pending_review"
    return {
        "id": row.id, "bank_code": row.bank_code, "bank_name": row.bank_name,
        "account_last4": row.account_number[-4:], "account_name": row.account_name,
        "ownership_review_status": ownership_status,
        "withdrawal_eligible": ready,
        "withdrawal_eligibility_reason": reason,
        "status": (
            "verified" if ownership_status == "verified" else
            ownership_status if ownership_status in {"rejected", "revoked"} else
            "pending_review"
        ),
    }


def beneficiary_ineligibility_reason(row: PaystackBeneficiary, approved_attempt: UUID | None) -> str | None:
    ownership_status = row.ownership_review_status or "pending_review"
    if ownership_status == "pending_review":
        return "ownership_review_pending"
    if ownership_status == "rejected":
        return "ownership_review_rejected"
    if ownership_status == "revoked":
        return "ownership_review_revoked"
    if ownership_status != "verified":
        return "ownership_review_required"
    # Both values can legitimately be null when optional NGN BytID is off and
    # no separate NGN approval decision exists. Eligibility is enforced by the
    # caller's independent has_ngn_eligibility check.
    if row.ngn_approval_id != approved_attempt:
        return "ngn_approval_changed"
    if not row.recipient_code or row.recipient_id is None:
        return "provider_recipient_unavailable"
    return None


def save_beneficiary(db: Session, user_id: UUID, bank_code: str, account_number: str) -> PaystackBeneficiary:
    row = db.scalar(select(PaystackBeneficiary).where(
        PaystackBeneficiary.user_id == user_id, PaystackBeneficiary.bank_code == bank_code,
        PaystackBeneficiary.account_number == account_number,
    ))
    if row is None:
        bank, name = resolve(bank_code, account_number)
        row = PaystackBeneficiary(
            id=uuid4(), user_id=user_id, bank_code=bank.code, bank_name=bank.name,
            account_number=account_number, account_name=name,
            ownership_review_status="pending_review",
        )
        db.add(row)
    return row


def bind_recipient(row: PaystackBeneficiary, data, *, expected_code: str | None = None) -> None:
    details = data.get("details") if isinstance(data, dict) else None
    code = data.get("recipient_code") if isinstance(data, dict) else None
    identifier = provider_id(data.get("id")) if isinstance(data, dict) else None
    if (
        not isinstance(details, dict) or details.get("account_number") != row.account_number
        or details.get("bank_code") != row.bank_code or not isinstance(code, str) or not RECIPIENT_CODE.fullmatch(code)
        or identifier is None or data.get("domain") != "live" or data.get("currency") != "NGN"
        or data.get("type") != "nuban" or data.get("active") is not True or data.get("is_deleted") is True
        or (expected_code is not None and expected_code != code)
        or row.recipient_id not in (None, identifier)
    ):
        raise HTTPException(409, "Paystack could not confirm the recipient mapping.")
    row.recipient_code = code
    row.recipient_id = identifier


def approve_beneficiary(db: Session, row: PaystackBeneficiary, confirmed_name: str) -> None:
    withdrawals_enabled()
    if not lock_user(db, row.user_id) or not has_ngn_eligibility(db, row.user_id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    row = get_beneficiary(db, row.id, lock=True)
    _, verified_name = resolve(row.bank_code, row.account_number)
    if verified_name != confirmed_name:
        raise HTTPException(409, "The bank returned a different account name. Review ownership again.")
    # Paystack retrieves the existing recipient when the account has already been created.
    if row.recipient_code:
        data = api("GET", f"/transferrecipient/{row.recipient_code}")
    else:
        data = api("POST", "/transferrecipient", json={
            "type": "nuban", "currency": "NGN", "name": verified_name,
            "account_number": row.account_number, "bank_code": row.bank_code,
        })
    bind_recipient(row, data, expected_code=row.recipient_code)
    row.account_name = verified_name
    row.ngn_approval_id = ngn_approval(db, row.user_id)
    row.ownership_review_status = "verified"


def eligible_recipient(db: Session, row: PaystackBeneficiary) -> None:
    approval = ngn_approval(db, row.user_id)
    reason = beneficiary_ineligibility_reason(row, approval)
    if reason is not None:
        messages = {
            "ownership_review_pending": "Bank beneficiary ownership review is pending.",
            "ownership_review_rejected": "Bank beneficiary ownership review was rejected.",
            "ownership_review_revoked": "Bank beneficiary ownership approval was revoked.",
            "ownership_review_required": "Bank beneficiary ownership review is required.",
            "ngn_approval_changed": "NGN wallet approval changed. Review this beneficiary again.",
            "provider_recipient_unavailable": "Paystack recipient mapping is unavailable.",
        }
        raise HTTPException(403, messages[reason])
