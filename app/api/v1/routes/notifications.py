"""Customer inbox and independently permissioned announcements."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, StrictBool, StringConstraints
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.database.database import get_db
from app.models.admin import Admin
from app.models.user import User
from app.services.admin_audit import create_admin_audit_log

router = APIRouter(tags=["Notifications"])
Category = Literal["account", "verification", "wallet", "withdrawal", "utility", "exchange", "refund", "security", "announcement"]
VISIBLE = """user_id = :owner AND (expires_at IS NULL OR expires_at > now())
 AND (category <> 'announcement' OR COALESCE((SELECT enabled FROM announcement_preferences WHERE user_id = :owner), true))"""


@router.get("/notifications")
def inbox(response: Response, before: int | None = Query(None, ge=1), category: Category | None = None,
          limit: int = Query(30, ge=1, le=100),
          user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    where = VISIBLE
    params = {"owner": user.id, "before": before, "category": category, "limit": limit + 1}
    if before is not None:
        where += " AND id < :before"
    if category is not None:
        where += " AND category = :category"
    rows = db.execute(text(f"""
        SELECT id, category, title, message, target_kind, target_id, created_at, read_at
        FROM customer_notifications WHERE {where} ORDER BY id DESC LIMIT :limit
    """), params).mappings().all()
    unread = db.scalar(text(f"SELECT count(*) FROM customer_notifications WHERE {VISIBLE} AND read_at IS NULL"), params)
    return {"items": [{**dict(row), "id": str(row["id"])} for row in rows[:limit]],
            "next_before": str(rows[limit - 1]["id"]) if len(rows) > limit else None,
            "unread_count": unread}


@router.post("/notifications/read-all")
def read_all(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(text(f"UPDATE customer_notifications SET read_at = now() WHERE {VISIBLE} AND read_at IS NULL"),
               {"owner": user.id})
    db.commit()
    return {"read": True}


@router.post("/notifications/{identifier}/read")
def mark_read(identifier: int, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not 1 <= identifier <= 2**63 - 1:
        raise HTTPException(404, "Notification not found.")
    result = db.execute(text(f"""UPDATE customer_notifications SET read_at = COALESCE(read_at, now())
                    WHERE {VISIBLE} AND id = :id"""), {"owner": user.id, "id": identifier})
    if not result.rowcount:
        raise HTTPException(404, "Notification not found.")
    db.commit()
    return {"read": True}


class Preferences(BaseModel):
    model_config = ConfigDict(extra="forbid")
    announcements: StrictBool


@router.get("/notification-preferences")
def preferences(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    value = db.scalar(text("SELECT enabled FROM announcement_preferences WHERE user_id = :owner"), {"owner": user.id})
    return {"announcements": value is not False}


@router.put("/notification-preferences")
def update_preferences(body: Preferences, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.execute(text("""INSERT INTO announcement_preferences (user_id, enabled) VALUES (:owner, :value)
                       ON CONFLICT (user_id) DO UPDATE SET enabled = EXCLUDED.enabled"""),
               {"owner": user.id, "value": body.announcements})
    db.commit()
    return body


class Announcement(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=120)]
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=1200)]
    audience: Literal["all", "verified"]
    expires_at: AwareDatetime | None = None


@router.get("/admin/announcements")
def announcements(offset: int = Query(0, ge=0), admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    rows = db.execute(text("""SELECT id,title,message,audience,created_at,published_at,expires_at
                           FROM customer_announcements ORDER BY created_at DESC,id LIMIT 50 OFFSET :offset"""),
                      {"offset": offset}).mappings()
    return [dict(row) for row in rows]


@router.post("/admin/announcements", status_code=201)
def draft(body: Announcement, request: Request, admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    if body.expires_at is not None and body.expires_at <= datetime.now(timezone.utc):
        raise HTTPException(422, "Use a future expiration.")
    identifier = uuid4()
    db.execute(text("""INSERT INTO customer_announcements (id,title,message,audience,expires_at,created_by)
                       VALUES (:id,:title,:message,:audience,:expires_at,:admin)"""),
               {**body.model_dump(), "id": identifier, "admin": admin.id})
    create_admin_audit_log(db, admin, "announcement_drafted", "announcement", str(identifier), request=request)
    db.commit()
    return {"id": identifier}


@router.post("/admin/announcements/{identifier}/publish")
def publish(identifier: UUID, request: Request,
            admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    row = db.execute(text("""UPDATE customer_announcements SET published_at=now()
        WHERE id=CAST(:id AS uuid) AND published_at IS NULL AND (expires_at IS NULL OR expires_at > now())
        RETURNING title,message,audience,published_at,expires_at"""), {"id": identifier}).mappings().one_or_none()
    if row is None:
        raise HTTPException(409, "Announcement is unavailable, expired, or already published.")
    db.execute(text("""INSERT INTO customer_notifications (user_id,event_key,category,title,message,expires_at)
        SELECT u.id,:event,'announcement',:title,:message,:expires_at FROM users u
        WHERE u.is_active AND (:audience='all' OR
          (SELECT status FROM kyc_attempts WHERE user_id=u.id AND environment='live'
           ORDER BY created_at DESC,id DESC LIMIT 1)='approved')
        ON CONFLICT (user_id,event_key) DO NOTHING"""), {**dict(row), "event": f"announcement:{identifier}"})
    create_admin_audit_log(db, admin, "announcement_published", "announcement", str(identifier), request=request)
    db.commit()
    return {"published_at": row["published_at"]}
