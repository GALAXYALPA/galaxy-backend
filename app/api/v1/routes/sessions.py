from uuid import UUID

from fastapi import APIRouter, Depends, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin
from app.auth.dependencies import get_current_user, oauth2_scheme
from app.auth.sessions import authenticate
from app.database.database import get_db

router = APIRouter(tags=["Sessions"])


def inventory(db, owner, realm, current):
    rows = db.execute(text("""
        SELECT s.id, s.created_at, greatest(s.expires_at,d.expires_at) AS expires_at,
               coalesce(d.expires_at > now(),false) AS biometric_enrolled
        FROM auth_sessions s LEFT JOIN device_refresh_sessions d ON d.session_id=s.id
        WHERE s.subject=:owner AND s.realm=:realm AND s.revoked_at IS NULL
          AND greatest(s.expires_at,d.expires_at) > now()
        ORDER BY s.created_at DESC,s.id LIMIT 100
    """), {"owner": owner, "realm": realm}).mappings()
    return [{**dict(row), "current": row["id"] == current} for row in rows]


def revoke(db, owner, realm, identifier=None):
    statement = """UPDATE auth_sessions SET revoked_at=now()
        WHERE subject=:owner AND realm=:realm AND revoked_at IS NULL"""
    if identifier is not None:
        statement += " AND id=:id"
    db.execute(text(statement), {"owner": owner, "realm": realm, "id": identifier})
    db.commit()
    return Response(status_code=204)


@router.get("/auth/sessions")
def customer_sessions(response: Response, user=Depends(get_current_user), credentials=Depends(oauth2_scheme),
                      db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    _, current = authenticate(db, credentials.credentials, "customer")
    return inventory(db, user.id, "customer", current)


@router.delete("/auth/sessions/{identifier}")
def revoke_customer(identifier: UUID, user=Depends(get_current_user), db: Session = Depends(get_db)):
    return revoke(db, user.id, "customer", identifier)


@router.delete("/auth/sessions")
def revoke_all_customer(user=Depends(get_current_user), db: Session = Depends(get_db)):
    return revoke(db, user.id, "customer")


@router.get("/admin/sessions")
def admin_sessions(response: Response, admin=Depends(get_current_admin), credentials=Depends(oauth2_scheme),
                   db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    _, current = authenticate(db, credentials.credentials, "admin")
    return inventory(db, admin.id, "admin", current)


@router.delete("/admin/sessions/{identifier}")
def revoke_admin(identifier: UUID, admin=Depends(get_current_admin), db: Session = Depends(get_db)):
    return revoke(db, admin.id, "admin", identifier)


@router.delete("/admin/sessions")
def revoke_all_admin(admin=Depends(get_current_admin), db: Session = Depends(get_db)):
    return revoke(db, admin.id, "admin")


@router.post("/auth/logout")
def logout_customer(user=Depends(get_current_user), credentials=Depends(oauth2_scheme),
                    db: Session = Depends(get_db)):
    _, current = authenticate(db, credentials.credentials, "customer")
    if current is None:
        return Response(status_code=204)
    return revoke(db, user.id, "customer", current)


@router.post("/admin/logout")
def logout_admin(admin=Depends(get_current_admin), credentials=Depends(oauth2_scheme),
                 db: Session = Depends(get_db)):
    _, current = authenticate(db, credentials.credentials, "admin")
    if current is None:
        return Response(status_code=204)
    return revoke(db, admin.id, "admin", current)
