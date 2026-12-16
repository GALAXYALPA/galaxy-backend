from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.auth.dependencies import get_current_user
from app.auth.ngn import has_ngn_eligibility, ngn_approval
from app.bytid import has_approved_kyc, latest_attempt, lock_user
from app.core.config import settings
from app.database.database import get_db
from app.models.user import User
from app.services.admin_audit import create_admin_audit_log

router = APIRouter(tags=["Verification capabilities"])


class WalletDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: StrictBool
    evidence_reference: str = Field(pattern=r"^[A-Za-z0-9._:/-]{5,100}$")


def describe(db, user):
    attempt = latest_attempt(db, user.id)
    status = attempt.status if attempt else "not_started"
    if status in {"expired", "revoked"} or (status == "approved" and not has_approved_kyc(db, user.id)):
        status = "resubmission_required"
    ngn = has_ngn_eligibility(db, user.id)
    crypto = user.is_active and has_approved_kyc(db, user.id)
    return {
        "account_status": "active" if user.is_active else "restricted",
        "legacy_account_verified": user.is_verified,
        "email_verified": user.email_verified_at is not None,
        "ngn_wallet_status": "approved" if ngn else "review_required",
        "crypto_verification_status": status,
        "deposit_eligible": ngn and settings.PAYSTACK_ENABLED and settings.PAYSTACK_LIVE_ENABLED,
        "withdrawal_eligible": ngn and settings.PAYSTACK_ENABLED and settings.PAYSTACK_WITHDRAWALS_ENABLED and settings.PAYSTACK_LIVE_ENABLED,
        "bank_account_management_eligible": user.is_active,
        "utility_purchase_eligible": ngn and settings.BIGISUB_PURCHASES_ENABLED,
        "crypto_trading_eligible": crypto and settings.CHANGENOW_LIVE_ENABLED,
        "restrictions": [reason for reason, blocked in [
            ("account_restricted", not user.is_active),
            ("independent_ngn_review_required", not ngn),
            ("crypto_verification_required", not crypto),
        ] if blocked],
    }


@router.get("/auth/capabilities")
def capabilities(response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return describe(db, user)


@router.get("/admin/users/{identifier}/capabilities")
def admin_capabilities(identifier: UUID, response: Response, admin=Depends(get_current_admin), db: Session = Depends(get_db)):
    user = db.get(User, identifier)
    if user is None:
        raise HTTPException(404, "Customer not found.")
    response.headers["Cache-Control"] = "no-store"
    return describe(db, user)


@router.post("/admin/users/{identifier}/ngn-eligibility")
def decide(identifier: UUID, body: WalletDecision, request: Request,
           admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    active = lock_user(db, identifier)
    if body.approved and not active:
        raise HTTPException(409, "An inactive account cannot receive NGN approval.")
    action = "ngn_eligibility_approved" if body.approved else "ngn_eligibility_revoked"
    create_admin_audit_log(db, admin, action, "ngn_eligibility", str(identifier), request=request,
                           extra_data={"evidence_reference": body.evidence_reference})
    if body.approved:
        from app.api.v1.routes.payment_capabilities import paystack_capabilities
        from app.paystack.provisioning import queue_account

        mode, dedicated = paystack_capabilities()
        if dedicated and has_ngn_eligibility(db, identifier):
            queue_account(db, identifier, mode)
    db.commit()
    return {"approval_id": ngn_approval(db, identifier)}
