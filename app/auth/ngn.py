from uuid import UUID

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.bytid import lock_user
from app.bytid import has_approved_kyc
from app.core.config import settings
from app.database.database import get_db
from app.models.admin_audit_log import AdminAuditLog
from app.models.user import User
from app.models.wallet import Wallet
from app.models.ngn_policy import NgnVerificationPolicy


def _latest_ngn_decision(column, resource_id):
    return select(column).where(
        AdminAuditLog.resource_type == "ngn_eligibility",
        AdminAuditLog.resource_id == resource_id,
    ).order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc()).limit(1)


def ngn_approval(db: Session, user_id: UUID):
    decision = db.scalar(_latest_ngn_decision(AdminAuditLog, str(user_id)))
    return decision.id if decision and decision.action == "ngn_eligibility_approved" else None


def ngn_review_action(user_id):
    return _latest_ngn_decision(AdminAuditLog.action, user_id).scalar_subquery()


def ngn_bytid_required(db: Session) -> bool:
    policy = db.get(NgnVerificationPolicy, 1)
    # Deployment policy is a mandatory floor. An administrator can enable the
    # optional requirement in the database, but cannot override a deployment
    # or compliance requirement back to false.
    return settings.NGN_BYTID_REQUIRED or bool(policy and policy.require_bytid)


def has_ngn_eligibility(db: Session, user_id: UUID) -> bool:
    active = db.scalar(select(User.is_active).where(User.id == user_id))
    wallet = db.scalar(select(Wallet.status).where(Wallet.user_id == user_id, Wallet.currency == "NGN"))
    if not active or not wallet or wallet.lower() != "active":
        return False
    # A recorded NGN restriction is authoritative. An approval remains valid,
    # while an unreviewed active account is eligible when the optional BytID
    # policy is disabled.
    action = db.scalar(_latest_ngn_decision(AdminAuditLog.action, str(user_id)))
    if action == "ngn_eligibility_revoked":
        return False
    return not ngn_bytid_required(db) or has_approved_kyc(db, user_id)


def require_ngn_wallet_eligible(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    return user
