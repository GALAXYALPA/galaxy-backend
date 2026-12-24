from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.auth.dependencies import get_current_user
from app.auth.ngn import has_ngn_eligibility, ngn_approval, ngn_bytid_required, ngn_review_action
from app.bytid import has_approved_kyc, latest_attempt, lock_user
from app.core.config import settings
from app.database.database import get_db
from app.models.user import User
from app.models.ngn_policy import NgnVerificationPolicy
from app.services.admin_audit import create_admin_audit_log

router = APIRouter(tags=["Verification capabilities"])


class WalletDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approved: StrictBool
    evidence_reference: str = Field(pattern=r"^[A-Za-z0-9._:/-]{5,100}$")


class NgnBytidPolicyUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    require_bytid: StrictBool


def describe(db, user):
    attempt = latest_attempt(db, user.id)
    status = attempt.status if attempt else "not_started"
    if status in {"expired", "revoked"} or (status == "approved" and not has_approved_kyc(db, user.id)):
        status = "resubmission_required"
    ngn = has_ngn_eligibility(db, user.id)
    require_bytid = ngn_bytid_required(db)
    action = db.scalar(select(ngn_review_action(str(user.id))))
    crypto = user.is_active and has_approved_kyc(db, user.id)
    ngn_status = (
        "restricted" if not user.is_active or action == "ngn_eligibility_revoked"
        else "review_required" if not ngn and not (require_bytid and not crypto)
        else "verification_required" if require_bytid and not crypto
        else "approved" if ngn_approval(db, user.id)
        else "eligible"
    )
    return {
        "account_status": "active" if user.is_active else "restricted",
        "legacy_account_verified": user.is_verified,
        "email_verified": user.email_verified_at is not None,
        "ngn_wallet_status": ngn_status,
        "ngn_wallet_eligible": ngn,
        "ngn_bytid_required": require_bytid,
        "crypto_verification_status": status,
        "deposit_eligible": ngn and settings.PAYSTACK_ENABLED and settings.PAYSTACK_LIVE_ENABLED,
        "withdrawal_eligible": ngn and settings.PAYSTACK_ENABLED and settings.PAYSTACK_WITHDRAWALS_ENABLED and settings.PAYSTACK_LIVE_ENABLED,
        "bank_account_management_eligible": user.is_active,
        "utility_purchase_eligible": ngn and settings.BIGISUB_PURCHASES_ENABLED,
        "crypto_trading_eligible": crypto and settings.CHANGENOW_LIVE_ENABLED,
        "restrictions": [reason for reason, blocked in [
            ("account_restricted", not user.is_active),
            ("ngn_wallet_requirements_not_met", not ngn),
            ("ngn_bytid_verification_required", require_bytid and not crypto),
            ("crypto_verification_required_for_crypto_operations", not crypto),
        ] if blocked],
    }


@router.get("/admin/settings/ngn-verification-policy")
def get_ngn_policy(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    policy = db.get(NgnVerificationPolicy, 1)
    return {
        "ngn_bytid_required": ngn_bytid_required(db),
        "source": "deployment_and_database" if settings.NGN_BYTID_REQUIRED and policy
                  else "deployment" if settings.NGN_BYTID_REQUIRED
                  else "database_override" if policy else "environment_default",
        "deployment_requirement_locked": settings.NGN_BYTID_REQUIRED,
        "mandatory_provider_and_regulatory_checks_remain_enforced": True,
    }


@router.patch("/admin/settings/ngn-verification-policy")
def update_ngn_policy(body: NgnBytidPolicyUpdate, request: Request,
                      admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    if settings.NGN_BYTID_REQUIRED and not body.require_bytid:
        raise HTTPException(409, "The deployment requires BytID for NGN services and cannot be overridden here.")
    policy = db.scalar(select(NgnVerificationPolicy).where(NgnVerificationPolicy.id == 1).with_for_update())
    previous = ngn_bytid_required(db)
    if policy is None:
        policy = NgnVerificationPolicy(id=1, require_bytid=body.require_bytid)
        db.add(policy)
    else:
        policy.require_bytid = body.require_bytid
    policy.updated_by_admin_id = admin.id
    create_admin_audit_log(
        db, admin, "ngn_bytid_requirement_updated", "platform_policy", "ngn_bytid_required",
        request=request,
        extra_data={"previous": previous, "current": body.require_bytid,
                    "mandatory_provider_and_regulatory_checks_preserved": True},
    )
    db.commit()
    return {
        "ngn_bytid_required": policy.require_bytid,
        "source": "database_override",
        "deployment_requirement_locked": settings.NGN_BYTID_REQUIRED,
        "mandatory_provider_and_regulatory_checks_remain_enforced": True,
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
