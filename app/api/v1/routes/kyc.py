import json
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.auth.dependencies import get_current_user
from app.bytid import create_attempt, latest_attempt, lock_user, reconcile_attempt, valid_webhook_signature
from app.core.config import settings
from app.database.database import get_db
from app.models.admin import Admin
from app.models.kyc_attempt import KycAttempt
from app.models.user import User
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(prefix="/kyc", tags=["KYC"])


def customer_status(attempt: KycAttempt | None, response: Response) -> dict:
    response.headers["Cache-Control"] = "no-store"
    if attempt is None:
        return {"status": "not_started", "verification_url": None}
    return {"status": attempt.status, "verification_url": attempt.verification_url}


@router.get("")
def get_kyc(
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return customer_status(latest_attempt(db, user.id), response)


@router.post("/submit")
def submit(
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    lock_user(db, user.id)
    attempt = latest_attempt(db, user.id)
    if attempt is None:
        attempt = create_attempt(db, user, uuid4())
    return customer_status(attempt, response)


@router.post("/reconcile")
def reconcile(
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    lock_user(db, user.id)
    attempt = latest_attempt(db, user.id)
    if attempt is not None:
        reconcile_attempt(attempt)
        db.commit()
    return customer_status(attempt, response)


@router.post("/resubmit")
def resubmit(
    response: Response,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    lock_user(db, user.id)
    attempt = latest_attempt(db, user.id)
    if attempt is not None and attempt.status == "pending":
        reconcile_attempt(attempt)
        if attempt.status in ("pending", "approved"):
            db.commit()
            return customer_status(attempt, response)
    if attempt is None or attempt.status not in ("rejected", "expired"):
        raise HTTPException(409, "Only rejected or expired KYC can be resubmitted.")
    return customer_status(create_attempt(db, user, uuid4()), response)


async def authenticated_event(
    request: Request,
    signature: str | None = Header(default=None, alias="Bytid-Signature"),
) -> dict:
    body = await request.body()
    if not valid_webhook_signature(body, signature):
        raise HTTPException(401, "Invalid BytID webhook signature.")
    try:
        event = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(400, "Invalid BytID event.") from None
    if not isinstance(event, dict) or not isinstance(event.get("id"), str):
        raise HTTPException(400, "Invalid BytID event.")
    return event


@router.post("/webhook")
def webhook(event: dict = Depends(authenticated_event), db: Session = Depends(get_db)):
    if event.get("type") != "kyc.completed" or event.get("environment") != settings.BYTID_ENVIRONMENT:
        return {"status": "ignored"}
    try:
        provider_id = UUID(event["data"]["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(400, "Invalid BytID request ID.") from None

    user_id = db.scalar(
        select(KycAttempt.user_id).where(
            KycAttempt.provider_id == provider_id,
            KycAttempt.environment == settings.BYTID_ENVIRONMENT,
        )
    )
    if user_id is None:
        return {"status": "ignored"}

    lock_user(db, user_id)
    attempt = latest_attempt(db, user_id)
    if attempt is None or attempt.provider_id != provider_id or attempt.status != "pending":
        return {"status": "ignored"}
    reconcile_attempt(attempt, completion_expected=True)
    db.commit()
    return {"status": "processed"}


class RevocationRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/users/{user_id}/revoke")
def revoke_kyc(
    user_id: UUID,
    payload: RevocationRequest,
    request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    reason = payload.reason.strip()
    if len(reason) < 5:
        raise HTTPException(422, "A compliance reason is required.")
    lock_user(db, user_id)
    attempt = latest_attempt(db, user_id, environment="live")
    if attempt is None:
        raise HTTPException(404, "Live KYC attempt not found.")
    if attempt.status != "revoked":
        attempt.status = "revoked"
        attempt.verification_url = None
        create_admin_audit_log(
            db, admin, "revoke", "kyc_attempt", str(attempt.id), description=reason, request=request,
        )
    db.commit()
    return {"status": "revoked"}


@router.get("/users/{user_id}/attempts")
def kyc_attempt_history(
    user_id: UUID, response: Response, offset: int = Query(0, ge=0),
    admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    attempts = db.scalars(select(KycAttempt).where(KycAttempt.user_id == user_id)
                          .order_by(KycAttempt.created_at.desc(), KycAttempt.id).offset(offset).limit(50))
    return [{"id": row.id, "status": row.status, "environment": row.environment,
             "created_at": row.created_at} for row in attempts]


@router.post("/users/{user_id}/reconcile")
def admin_reconcile_kyc(
    user_id: UUID, request: Request, admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    lock_user(db, user_id)
    attempt = latest_attempt(db, user_id, environment=settings.BYTID_ENVIRONMENT)
    if attempt is None:
        raise HTTPException(404, "KYC attempt not found.")
    reconcile_attempt(attempt)
    create_admin_audit_log(db, admin, "reconcile", "kyc_attempt", str(attempt.id), request=request,
                           extra_data={"status": attempt.status})
    db.commit()
    return {"status": attempt.status}
