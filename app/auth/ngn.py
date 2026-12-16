from uuid import UUID

from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.bytid import lock_user
from app.database.database import get_db
from app.models.admin_audit_log import AdminAuditLog
from app.models.user import User
from app.models.wallet import Wallet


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


def has_ngn_eligibility(db: Session, user_id: UUID) -> bool:
    active = db.scalar(select(User.is_active).where(User.id == user_id))
    wallet = db.scalar(select(Wallet.status).where(Wallet.user_id == user_id, Wallet.currency == "NGN"))
    return bool(active and wallet and wallet.lower() == "active" and ngn_approval(db, user_id))


def require_ngn_wallet_eligible(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "Independent NGN wallet verification is required.")
    return user
