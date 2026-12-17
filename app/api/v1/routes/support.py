"""Persistent customer support conversations with short-lived websocket tickets."""
from __future__ import annotations

import hashlib
import json
import secrets
import asyncio
import logging
import os
import hashlib as _hashlib
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin
from app.auth.dependencies import get_current_user
from app.core.config import settings
from app.core.rate_limits import enforce_websocket_rate_limit
from app.database.database import SessionLocal, get_db
from app.models.admin import Admin
from app.models.user import User
from app.services.admin_audit import create_admin_audit_log

router = APIRouter(tags=["Customer Support"])
admin_router = APIRouter(prefix="/admin/support", tags=["Admin Support"])
ws_router = APIRouter(
    tags=["Support WebSocket"],
    dependencies=[Depends(enforce_websocket_rate_limit)],
)
logger = logging.getLogger(__name__)

WELCOME = "Welcome to ALPA GALAXY Support. Your conversation has been forwarded to our customer support team. A support representative will respond as soon as possible."
SECURITY = "For your security, never share your password, transaction PIN or OTP with anyone."
MAX_MESSAGE = 4000
_local_subscribers: dict[str, set[asyncio.Queue[str]]] = {}


class StartConversation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    category: str = Field(min_length=2, max_length=60)
    subject: str = Field(min_length=3, max_length=160)
    message: str = Field(min_length=1, max_length=MAX_MESSAGE)
    transaction_reference: str | None = Field(default=None, max_length=120)
    idempotency_key: str = Field(min_length=12, max_length=100)


class SendMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    content: str = Field(min_length=1, max_length=MAX_MESSAGE)
    client_message_id: str = Field(min_length=12, max_length=100)


def _message(row):
    return {**dict(row), "id": str(row["id"]), "conversation_id": str(row["conversation_id"]),
            "sender_id": str(row["sender_id"]) if row["sender_id"] else None}


def _conversation(row):
    return {**dict(row), "id": str(row["id"]), "customer_id": str(row["customer_id"]),
            "assigned_agent_id": str(row["assigned_agent_id"]) if row["assigned_agent_id"] else None}


def _insert_message(db: Session, conversation_id: UUID, sender_id: UUID | None, sender_type: str,
                    content: str, client_id: str, message_type: str = "text"):
    mid = uuid4()
    db.execute(text("""INSERT INTO support_messages
        (id,conversation_id,sender_id,sender_type,message_type,content,client_message_id,created_at)
        VALUES (:id,:cid,:sid,:stype,:mtype,:content,:client,clock_timestamp())
        ON CONFLICT (conversation_id,sender_type,client_message_id) DO NOTHING"""),
        {"id": mid, "cid": conversation_id, "sid": sender_id, "stype": sender_type,
         "mtype": message_type, "content": content, "client": client_id})
    return db.execute(text("""SELECT id,conversation_id,sender_id,sender_type,message_type,content,
      created_at,client_message_id FROM support_messages
      WHERE conversation_id=:cid AND sender_type=:stype AND client_message_id=:client"""),
      {"cid": conversation_id, "stype": sender_type, "client": client_id}).mappings().one()


def _ticket(db: Session, owner_id: UUID, realm: str, conversation_id: UUID | None) -> str:
    value = secrets.token_urlsafe(32)
    db.execute(text("""INSERT INTO support_ws_tickets (token_hash,owner_id,realm,conversation_id,expires_at)
      VALUES (:hash,:owner,:realm,:cid,:expiry)"""), {"hash": hashlib.sha256(value.encode()).hexdigest(),
      "owner": owner_id, "realm": realm, "cid": conversation_id,
      "expiry": datetime.now(timezone.utc) + timedelta(seconds=60)})
    db.commit()
    return value


@router.get("/support/categories")
def categories(db: Session = Depends(get_db)):
    return [dict(row) for row in db.execute(text("SELECT id,name,description FROM support_categories WHERE enabled ORDER BY sort_order,name")).mappings()]


@router.get("/support/contact-details")
def contact_details(db: Session = Depends(get_db)):
    row = db.execute(text("SELECT email,email_enabled,email_instructions,phone,phone_enabled,phone_instructions FROM support_settings WHERE id=1")).mappings().one()
    return dict(row)


@router.get("/support/availability")
def availability(db: Session = Depends(get_db)):
    row = db.execute(text("SELECT live_chat_enabled,expected_response_minutes,time_zone,offline_message FROM support_settings WHERE id=1")).mappings().one()
    online = db.scalar(text("SELECT count(*) FROM support_agent_availability a JOIN admins d ON d.id=a.admin_id WHERE a.available AND d.is_active")) or 0
    return {**dict(row), "agents_available": bool(online), "accepting_conversations": row["live_chat_enabled"]}


@router.get("/support/conversations")
def customer_conversations(user: User = Depends(get_current_user), db: Session = Depends(get_db),
                           limit: int = Query(30, ge=1, le=100), before: datetime | None = None):
    rows = db.execute(text("""SELECT id,reference,customer_id,assigned_agent_id,category,subject,status,priority,
      transaction_reference,created_at,last_message_at,first_response_at,resolved_at,closed_at
      FROM support_conversations WHERE customer_id=:owner AND (:before IS NULL OR last_message_at < :before)
      ORDER BY last_message_at DESC LIMIT :limit"""), {"owner": user.id, "before": before, "limit": limit}).mappings()
    return [_conversation(r) for r in rows]


@router.post("/support/conversations", status_code=201)
async def start_conversation(body: StartConversation, request: Request, response: Response,
                             user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    prior = db.execute(text("SELECT conversation_id FROM support_idempotency WHERE customer_id=:owner AND idempotency_key=:key"),
                       {"owner": user.id, "key": body.idempotency_key}).scalar_one_or_none()
    if prior:
        row = db.execute(text("SELECT * FROM support_conversations WHERE id=:id"), {"id": prior}).mappings().one()
        response.status_code = 200
        return _conversation(row)
    category_row = db.execute(text("SELECT id,name FROM support_categories WHERE id=:id AND enabled"),
                              {"id": body.category}).mappings().one_or_none()
    if not category_row:
        raise HTTPException(422, "Select an available support category.")
    # support_conversations.category is a foreign key to support_categories.id.
    # Keep the stable identifier in the journal row and use the display name only
    # for human-readable administrative notifications.
    category_id = category_row["id"]
    category_name = category_row["name"]
    if body.transaction_reference:
        owned = db.scalar(text("""SELECT 1 FROM transactions t JOIN wallets w ON w.id=t.wallet_id
          WHERE w.user_id=:owner AND t.reference=:ref"""), {"owner": user.id, "ref": body.transaction_reference})
        if not owned:
            raise HTTPException(404, "Related transaction not found.")
    identifier = uuid4()
    reference = f"AG-{datetime.now(timezone.utc):%y%m%d}-{secrets.token_hex(4).upper()}"
    db.execute(text("""INSERT INTO support_conversations(id,reference,customer_id,category,subject,status,
      priority,transaction_reference,last_message_at) VALUES (:id,:ref,:owner,:category,:subject,'waiting',
      'normal',:transaction,now())"""), {"id": identifier, "ref": reference, "owner": user.id,
      "category": category_id, "subject": body.subject.strip(), "transaction": body.transaction_reference})
    _insert_message(db, identifier, user.id, "customer", body.message.strip(), f"initial:{body.idempotency_key}")
    support_settings = db.execute(text("SELECT welcome_message,security_notice,offline_message FROM support_settings WHERE id=1")).mappings().one()
    online = db.scalar(text("SELECT count(*) FROM support_agent_availability a JOIN admins d ON d.id=a.admin_id WHERE a.available AND d.is_active")) or 0
    welcome = support_settings["welcome_message"] + "\n\n" + support_settings["security_notice"]
    if not online:
        welcome += "\n\n" + support_settings["offline_message"]
    _insert_message(db, identifier, None, "system", welcome, f"welcome:{identifier}", "system")
    inserted = db.execute(text("""INSERT INTO support_idempotency(customer_id,idempotency_key,conversation_id)
      VALUES (:owner,:key,:id) ON CONFLICT DO NOTHING RETURNING conversation_id"""),
      {"owner": user.id, "key": body.idempotency_key, "id": identifier}).scalar_one_or_none()
    if inserted is None:
        db.rollback()
        prior = db.execute(text("SELECT conversation_id FROM support_idempotency WHERE customer_id=:owner AND idempotency_key=:key"), {"owner":user.id,"key":body.idempotency_key}).scalar_one_or_none()
        if not prior: raise HTTPException(409,"Conversation request is being processed. Retry shortly.")
        response.status_code = 200
        return _conversation(db.execute(text("SELECT * FROM support_conversations WHERE id=:id"),{"id":prior}).mappings().one())
    db.execute(text("""INSERT INTO customer_notifications(user_id,event_key,category,title,message,target_kind,target_id)
      SELECT id,:event,'account','Support request received',:message,'support',:target FROM users WHERE id=:owner
      ON CONFLICT (user_id,event_key) DO NOTHING"""), {"event": f"support:{identifier}:created", "message": f"Your support reference is {reference}.", "target": str(identifier), "owner": user.id})
    db.execute(text("""INSERT INTO admin_support_notifications(event_key,conversation_id,title,message)
      VALUES (:event,:conversation,'New customer support request',:message) ON CONFLICT(event_key) DO NOTHING"""),
      {"event":f"support:{identifier}:created","conversation":identifier,"message":f"{reference} · {category_name}: {body.subject.strip()}"})
    db.commit()
    result = _conversation(db.execute(text("SELECT * FROM support_conversations WHERE id=:id"), {"id": identifier}).mappings().one())
    await publish("queue", {"type": "conversation_created", "conversation": result})
    return result


@router.get("/support/conversations/{conversation_id}")
def customer_conversation(conversation_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.execute(text("SELECT * FROM support_conversations WHERE id=:id AND customer_id=:owner"), {"id": conversation_id, "owner": user.id}).mappings().one_or_none()
    if not row: raise HTTPException(404, "Conversation not found.")
    return _conversation(row)


@router.get("/support/conversations/{conversation_id}/messages")
def customer_messages(conversation_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db),
                      limit: int = Query(50, ge=1, le=100), before: datetime | None = None):
    allowed = db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id AND customer_id=:owner"), {"id": conversation_id, "owner": user.id})
    if not allowed: raise HTTPException(404, "Conversation not found.")
    rows = db.execute(text("""SELECT id,conversation_id,sender_id,sender_type,message_type,content,created_at,client_message_id
      FROM support_messages WHERE conversation_id=:id AND (:before IS NULL OR created_at < :before)
      ORDER BY created_at DESC LIMIT :limit"""), {"id": conversation_id, "before": before, "limit": limit}).mappings().all()
    return [_message(r) for r in reversed(rows)]


@router.post("/support/conversations/{conversation_id}/messages")
async def customer_send(conversation_id: UUID, body: SendMessage, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conv = db.execute(text("SELECT status FROM support_conversations WHERE id=:id AND customer_id=:owner FOR UPDATE"), {"id": conversation_id, "owner": user.id}).mappings().one_or_none()
    if not conv: raise HTTPException(404, "Conversation not found.")
    if conv["status"] in ("resolved", "closed"): raise HTTPException(409, "Reopen this conversation before messaging.")
    row = _insert_message(db, conversation_id, user.id, "customer", body.content.strip(), body.client_message_id)
    db.execute(text("UPDATE support_conversations SET status=CASE WHEN assigned_agent_id IS NOT NULL THEN 'active' ELSE status END,last_message_at=now() WHERE id=:id"), {"id": conversation_id})
    db.commit()
    await publish(conversation_id, {"type": "message", "message": _message(row)})
    await publish("queue", {"type": "conversation_updated", "conversation_id": str(conversation_id)})
    return _message(row)


@router.post("/support/conversations/{conversation_id}/read")
def customer_read(conversation_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id AND customer_id=:owner"), {"id": conversation_id, "owner": user.id}): raise HTTPException(404, "Conversation not found.")
    db.execute(text("INSERT INTO support_read_receipts(conversation_id,reader_type,reader_id,last_read_at) VALUES (:id,'customer',:owner,now()) ON CONFLICT (conversation_id,reader_type,reader_id) DO UPDATE SET last_read_at=now()"), {"id": conversation_id, "owner": user.id})
    db.commit(); return {"read": True}


ALLOWED_FILE_SIGNATURES = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/webp": (b"RIFF",),
    "application/pdf": (b"%PDF-",),
}


async def _save_attachment(db: Session, conversation_id: UUID, sender_id: UUID, file: UploadFile, sender_type: str):
    if settings.ALPA_HOSTED_SECURITY and not settings.SUPPORT_ATTACHMENTS_ENABLED:
        raise HTTPException(503, "Support attachments are not enabled for this deployment.")
    if settings.ALPA_HOSTED_SECURITY and not os.environ.get("ALPA_PRIVATE_UPLOAD_DIR"):
        raise HTTPException(503, "Persistent private attachment storage is not configured.")
    content_type = (file.content_type or "").lower()
    if content_type not in ALLOWED_FILE_SIGNATURES:
        raise HTTPException(415, "Only JPEG, PNG, WebP and PDF attachments are supported.")
    content = await file.read(10 * 1024 * 1024 + 1)
    if not content or len(content) > 10 * 1024 * 1024:
        raise HTTPException(413, "Attachment size must not exceed 10 MB.")
    signatures = ALLOWED_FILE_SIGNATURES[content_type]
    if not any(content.startswith(signature) for signature in signatures):
        raise HTTPException(415, "Attachment content does not match its declared file type.")
    if content_type == "image/webp" and content[8:12] != b"WEBP":
        raise HTTPException(415, "Invalid WebP file.")
    original = re.sub(r"[^A-Za-z0-9._ -]", "_", Path(file.filename or "attachment").name)[:255] or "attachment"
    key = secrets.token_hex(24)
    digest = _hashlib.sha256(content).hexdigest()
    base = Path(os.environ.get("ALPA_PRIVATE_UPLOAD_DIR", str(Path(__file__).resolve().parents[4] / "private-data" / "support"))).resolve()
    base.mkdir(parents=True, exist_ok=True)
    target = (base / key).resolve()
    if base not in target.parents:
        raise HTTPException(500, "Private attachment storage is unavailable.")
    temporary = base / f".{key}.part"
    temporary.write_bytes(content)
    temporary.replace(target)
    attachment_id = uuid4()
    message = _insert_message(db, conversation_id, sender_id, sender_type, f"Attachment: {original}", f"attachment:{key}", "file")
    db.execute(text("""INSERT INTO support_attachments(id,conversation_id,message_id,uploaded_by,original_name,
      storage_key,content_type,size_bytes,sha256) VALUES (:id,:cid,:mid,:owner,:name,:key,:type,:size,:sha)"""),
      {"id": attachment_id, "cid": conversation_id, "mid": message["id"], "owner": sender_id,
       "name": original, "key": key, "type": content_type, "size": len(content), "sha": digest})
    db.execute(text("UPDATE support_conversations SET last_message_at=now() WHERE id=:id"), {"id": conversation_id})
    return {"id": str(attachment_id), "message": _message(message), "content_type": content_type, "size_bytes": len(content)}


@router.post("/support/conversations/{conversation_id}/attachments", status_code=201)
async def customer_attachment(conversation_id: UUID, file: UploadFile = File(...), user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    conv = db.execute(text("SELECT status FROM support_conversations WHERE id=:id AND customer_id=:owner FOR UPDATE"), {"id": conversation_id, "owner": user.id}).mappings().one_or_none()
    if not conv: raise HTTPException(404, "Conversation not found.")
    if conv["status"] in ("resolved", "closed"): raise HTTPException(409, "Reopen this conversation before attaching a file.")
    result = await _save_attachment(db, conversation_id, user.id, file, "customer")
    db.commit(); await publish(conversation_id, {"type":"message","message":result["message"]}); await publish("queue", {"type":"conversation_updated","conversation_id":str(conversation_id)})
    return result


def _attachment_path(db: Session, attachment_id: UUID, conversation_id: UUID, owner_id: UUID | None, is_agent: bool):
    row = db.execute(text("""SELECT a.storage_key,a.original_name,a.content_type,c.customer_id,c.assigned_agent_id
      FROM support_attachments a JOIN support_conversations c ON c.id=a.conversation_id
      WHERE a.id=:attachment AND a.conversation_id=:conversation"""), {"attachment":attachment_id,"conversation":conversation_id}).mappings().one_or_none()
    if not row or (not is_agent and row["customer_id"] != owner_id): raise HTTPException(404,"Attachment not found.")
    if is_agent and row["assigned_agent_id"] != owner_id:
        raise HTTPException(403,"Conversation is assigned to another agent.")
    base = Path(os.environ.get("ALPA_PRIVATE_UPLOAD_DIR", str(Path(__file__).resolve().parents[4] / "private-data" / "support"))).resolve()
    target = (base / row["storage_key"]).resolve()
    if base not in target.parents or not target.is_file(): raise HTTPException(404,"Attachment not found.")
    return target, row


@router.get("/support/conversations/{conversation_id}/attachments/{attachment_id}")
def customer_attachment_download(conversation_id: UUID, attachment_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    target,row = _attachment_path(db,attachment_id,conversation_id,user.id,False)
    return FileResponse(target, media_type=row["content_type"], filename=row["original_name"], headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Content-Security-Policy":"sandbox"})


@router.post("/support/conversations/{conversation_id}/reopen")
def reopen(conversation_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    result = db.execute(text("UPDATE support_conversations SET status='waiting',resolved_at=NULL,closed_at=NULL WHERE id=:id AND customer_id=:owner AND status IN ('resolved','closed')"), {"id": conversation_id, "owner": user.id})
    if not result.rowcount: raise HTTPException(409, "Conversation cannot be reopened.")
    db.commit(); return {"status": "waiting"}


class Rating(BaseModel):
    score: int = Field(ge=1, le=5)
    comment: str | None = Field(default=None, max_length=1000)


@router.post("/support/conversations/{conversation_id}/rating")
def rate(conversation_id: UUID, body: Rating, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id AND customer_id=:owner AND status IN ('resolved','closed')"), {"id": conversation_id, "owner": user.id}): raise HTTPException(409, "Resolve the conversation before rating.")
    db.execute(text("INSERT INTO support_ratings(conversation_id,customer_id,score,comment) VALUES (:id,:owner,:score,:comment) ON CONFLICT (conversation_id) DO UPDATE SET score=EXCLUDED.score,comment=EXCLUDED.comment,updated_at=now()"), {"id": conversation_id, "owner": user.id, **body.model_dump()})
    db.commit(); return {"submitted": True}


@router.get("/support/unread-count")
def unread_count(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    count = db.scalar(text("""SELECT count(*) FROM support_messages m JOIN support_conversations c ON c.id=m.conversation_id
      LEFT JOIN support_read_receipts r ON r.conversation_id=c.id AND r.reader_type='customer' AND r.reader_id=:owner
      WHERE c.customer_id=:owner AND m.sender_type IN ('agent','system') AND (r.last_read_at IS NULL OR m.created_at>r.last_read_at)"""), {"owner": user.id})
    return {"unread_count": count or 0}


@router.post("/support/websocket-ticket")
def customer_ws_ticket(conversation_id: UUID, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id AND customer_id=:owner"), {"id": conversation_id, "owner": user.id}): raise HTTPException(404, "Conversation not found.")
    return {"ticket": _ticket(db, user.id, "customer", conversation_id), "expires_in_seconds": 60}


def support_agent(admin: Admin = Depends(get_current_admin)) -> Admin:
    if admin.role not in ("support_agent", "support_supervisor", "super_admin"):
        raise HTTPException(403, "Support access is required.")
    return admin


@admin_router.get("/dashboard")
def admin_dashboard(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    counts = db.execute(text("SELECT status,count(*) AS count FROM support_conversations GROUP BY status")).mappings()
    return {"counts": {r["status"]: r["count"] for r in counts}, "unassigned": db.scalar(text("SELECT count(*) FROM support_conversations WHERE status='waiting' AND assigned_agent_id IS NULL")) or 0,
      "unread_count": db.scalar(text("SELECT count(*) FROM admin_support_notifications WHERE read_at IS NULL")) or 0}


@admin_router.get("/notifications")
def admin_notifications(admin: Admin = Depends(support_agent), db: Session = Depends(get_db), limit: int = Query(50,ge=1,le=100)):
    rows=db.execute(text("SELECT id,event_key,conversation_id,title,message,created_at,read_at FROM admin_support_notifications ORDER BY id DESC LIMIT :limit"),{"limit":limit}).mappings()
    return {"items":[dict(r) for r in rows],"unread_count":db.scalar(text("SELECT count(*) FROM admin_support_notifications WHERE read_at IS NULL")) or 0}


@admin_router.post("/notifications/{notification_id}/read")
def admin_notification_read(notification_id:int,admin:Admin=Depends(support_agent),db:Session=Depends(get_db)):
    result=db.execute(text("UPDATE admin_support_notifications SET read_at=COALESCE(read_at,now()) WHERE id=:id RETURNING id"),{"id":notification_id})
    if not result.rowcount:raise HTTPException(404,"Support notification not found.")
    db.commit();return {"read":True}


@admin_router.post("/notifications/read-all")
def admin_notifications_read_all(admin:Admin=Depends(support_agent),db:Session=Depends(get_db)):
    result=db.execute(text("UPDATE admin_support_notifications SET read_at=now() WHERE read_at IS NULL"));db.commit();return {"read":result.rowcount}


@admin_router.get("/conversations")
def admin_conversations(status_filter: str | None = None, search: str | None = None,
                        limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0),
                        admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    rows = db.execute(text("""SELECT c.*,u.email AS customer_email,u.first_name AS customer_first_name,
       u.last_name AS customer_last_name FROM support_conversations c JOIN users u ON u.id=c.customer_id
       WHERE (:status IS NULL OR c.status=:status) AND (:search IS NULL OR c.reference ILIKE :term OR c.subject ILIKE :term OR u.email ILIKE :term)
       ORDER BY CASE c.status WHEN 'waiting' THEN 0 ELSE 1 END,c.last_message_at DESC LIMIT :limit OFFSET :offset"""),
       {"status": status_filter, "search": search, "term": f"%{search}%" if search else None, "limit": limit, "offset": offset}).mappings()
    return [_conversation(r) for r in rows]


@admin_router.get("/conversations/{conversation_id}")
def admin_get_conversation(conversation_id: UUID, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    row = db.execute(text("""SELECT c.*,u.email AS customer_email,u.first_name AS customer_first_name,
      u.last_name AS customer_last_name FROM support_conversations c JOIN users u ON u.id=c.customer_id WHERE c.id=:id"""), {"id": conversation_id}).mappings().one_or_none()
    if not row: raise HTTPException(404, "Conversation not found.")
    return _conversation(row)


@admin_router.get("/conversations/{conversation_id}/messages")
def admin_messages(conversation_id: UUID, admin: Admin = Depends(support_agent), db: Session = Depends(get_db), limit: int = Query(100, ge=1, le=200)):
    if not db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id"), {"id": conversation_id}): raise HTTPException(404, "Conversation not found.")
    rows = db.execute(text("SELECT id,conversation_id,sender_id,sender_type,message_type,content,created_at,client_message_id FROM support_messages WHERE conversation_id=:id ORDER BY created_at DESC LIMIT :limit"), {"id": conversation_id, "limit": limit}).mappings().all()
    return [_message(r) for r in reversed(rows)]


@admin_router.post("/conversations/{conversation_id}/accept")
async def accept(conversation_id: UUID, request: Request, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    row = db.execute(text("UPDATE support_conversations SET assigned_agent_id=:agent,status='active',first_response_at=COALESCE(first_response_at,now()) WHERE id=:id AND status='waiting' AND assigned_agent_id IS NULL RETURNING id"), {"agent": admin.id, "id": conversation_id}).one_or_none()
    if not row: raise HTTPException(409, "Conversation has already been accepted or assigned.")
    db.execute(text("INSERT INTO support_assignments(conversation_id,agent_id,assigned_by,action) VALUES (:id,:agent,:agent,'accepted')"), {"id": conversation_id, "agent": admin.id})
    db.execute(text("INSERT INTO support_agent_availability(admin_id,available) VALUES (:id,true) ON CONFLICT (admin_id) DO NOTHING"), {"id": admin.id})
    db.execute(text("""INSERT INTO customer_notifications(user_id,event_key,category,title,message,target_kind,target_id)
      SELECT customer_id,:event,'account','Support representative joined','A support representative has joined your conversation.','support',:target
      FROM support_conversations WHERE id=:id ON CONFLICT (user_id,event_key) DO NOTHING"""), {"event": f"support:{conversation_id}:accepted", "target": str(conversation_id), "id": conversation_id})
    create_admin_audit_log(db, admin, "support_conversation_accepted", "support_conversation", str(conversation_id), request=request)
    db.commit(); await publish(conversation_id, {"type": "status", "status": "active", "agent_id": str(admin.id)})
    return {"status": "active", "assigned_agent_id": str(admin.id)}


@admin_router.post("/conversations/{conversation_id}/messages")
async def agent_send(conversation_id: UUID, body: SendMessage, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    conv = db.execute(text("SELECT assigned_agent_id,status FROM support_conversations WHERE id=:id FOR UPDATE"), {"id": conversation_id}).mappings().one_or_none()
    if not conv: raise HTTPException(404, "Conversation not found.")
    if conv["assigned_agent_id"] != admin.id and admin.role != "super_admin": raise HTTPException(403, "Conversation is assigned to another agent.")
    if conv["status"] in ("resolved", "closed"): raise HTTPException(409, "Conversation is resolved.")
    row = _insert_message(db, conversation_id, admin.id, "agent", body.content.strip(), body.client_message_id)
    db.execute(text("UPDATE support_conversations SET status='pending_customer_response',last_message_at=now() WHERE id=:id"), {"id": conversation_id})
    db.execute(text("""INSERT INTO customer_notifications(user_id,event_key,category,title,message,target_kind,target_id)
      SELECT customer_id,:event,'account','New support reply',:message,'support',:target FROM support_conversations
      WHERE id=:id ON CONFLICT (user_id,event_key) DO NOTHING"""), {"event": f"support:{row['id']}:agent-message", "message": "A support representative replied to your conversation.", "target": str(conversation_id), "id": conversation_id})
    db.commit(); await publish(conversation_id, {"type": "message", "message": _message(row)})
    await publish("queue", {"type":"conversation_updated","conversation_id":str(conversation_id)})
    return _message(row)


@admin_router.post("/conversations/{conversation_id}/attachments", status_code=201)
async def agent_attachment(conversation_id: UUID, file: UploadFile = File(...), admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    conv = db.execute(text("SELECT assigned_agent_id,status FROM support_conversations WHERE id=:id FOR UPDATE"), {"id":conversation_id}).mappings().one_or_none()
    if not conv: raise HTTPException(404,"Conversation not found.")
    if conv["assigned_agent_id"] != admin.id: raise HTTPException(403,"Conversation is assigned to another agent.")
    if conv["status"] in ("resolved","closed"): raise HTTPException(409,"Conversation is resolved.")
    result=await _save_attachment(db,conversation_id,admin.id,file,"agent")
    db.commit();await publish(conversation_id,{"type":"message","message":result["message"]});await publish("queue",{"type":"conversation_updated","conversation_id":str(conversation_id)})
    return result


@admin_router.get("/conversations/{conversation_id}/attachments/{attachment_id}")
def agent_attachment_download(conversation_id: UUID, attachment_id: UUID, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    target,row=_attachment_path(db,attachment_id,conversation_id,admin.id,True)
    return FileResponse(target,media_type=row["content_type"],filename=row["original_name"],headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff","Content-Security-Policy":"sandbox"})


class Note(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


@admin_router.post("/conversations/{conversation_id}/notes")
def note(conversation_id: UUID, body: Note, request: Request, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    db.execute(text("INSERT INTO support_internal_notes(conversation_id,admin_id,content) VALUES (:id,:admin,:content)"), {"id": conversation_id, "admin": admin.id, "content": body.content})
    create_admin_audit_log(db, admin, "support_internal_note_added", "support_conversation", str(conversation_id), request=request)
    db.commit(); return {"saved": True}


@admin_router.post("/conversations/{conversation_id}/resolve")
async def resolve(conversation_id: UUID, request: Request, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    result = db.execute(text("UPDATE support_conversations SET status='resolved',resolved_at=now() WHERE id=:id AND assigned_agent_id=:agent AND status NOT IN ('resolved','closed') RETURNING id"), {"id": conversation_id, "agent": admin.id})
    if not result.rowcount: raise HTTPException(409, "Only the assigned agent can resolve this conversation.")
    create_admin_audit_log(db, admin, "support_conversation_resolved", "support_conversation", str(conversation_id), request=request)
    db.commit(); await publish(conversation_id, {"type": "status", "status": "resolved"}); return {"status": "resolved"}


@admin_router.post("/conversations/{conversation_id}/close")
async def close(conversation_id: UUID, request: Request, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    result = db.execute(text("UPDATE support_conversations SET status='closed',closed_at=now() WHERE id=:id AND assigned_agent_id=:agent AND status='resolved' RETURNING id"), {"id": conversation_id, "agent": admin.id})
    if not result.rowcount: raise HTTPException(409, "Only a resolved conversation can be closed by its assigned agent.")
    create_admin_audit_log(db, admin, "support_conversation_closed", "support_conversation", str(conversation_id), request=request)
    db.commit(); await publish(conversation_id, {"type": "status", "status": "closed"}); return {"status": "closed"}


@admin_router.get("/agents")
def agents(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return [dict(row) for row in db.execute(text("""SELECT a.id,a.email,a.first_name,a.last_name,a.role,
      COALESCE(v.available,false) AS available,(SELECT count(*) FROM support_conversations c WHERE c.assigned_agent_id=a.id AND c.status IN ('active','pending_customer_response')) AS active_count
      FROM admins a LEFT JOIN support_agent_availability v ON v.admin_id=a.id WHERE a.role IN ('support_agent','support_supervisor','super_admin') AND a.is_active ORDER BY a.email""")).mappings()]


class AgentInvite(BaseModel):
    email: str = Field(min_length=5,max_length=255)
    first_name: str | None = Field(default=None,max_length=100)
    last_name: str | None = Field(default=None,max_length=100)
    manager: bool = False


@admin_router.post("/agents/invite",status_code=201)
def invite_agent(body:AgentInvite,request:Request,admin:Admin=Depends(get_current_admin),db:Session=Depends(get_db)):
    if admin.role != "super_admin":raise HTTPException(403,"Only a super administrator may provision support agents.")
    email=body.email.strip().lower()
    if db.scalar(text("SELECT id FROM admins WHERE email=:email"),{"email":email}):raise HTTPException(409,"An administrator already uses this email.")
    from app.auth.security import hash_password
    raw=secrets.token_urlsafe(32)
    agent=Admin(email=email,password_hash=hash_password(secrets.token_urlsafe(48)),first_name=body.first_name,last_name=body.last_name,
                role="support_supervisor" if body.manager else "support_agent",is_active=False)
    db.add(agent);db.flush()
    db.execute(text("INSERT INTO support_agent_invites(admin_id,token_hash,expires_at,created_by) VALUES (:id,:hash,now()+interval '24 hours',:actor)"),
               {"id":agent.id,"hash":hashlib.sha256(raw.encode()).hexdigest(),"actor":admin.id})
    create_admin_audit_log(db,admin,"support_agent_invited","admin",str(agent.id),request=request)
    db.commit()
    return {"admin_id":str(agent.id),"invitation_token":raw,"expires_in_hours":24}


class AgentActivation(BaseModel):
    active: bool


@admin_router.patch("/agents/{agent_id}/status")
def update_agent_status(agent_id:UUID,body:AgentActivation,request:Request,admin:Admin=Depends(get_current_admin),db:Session=Depends(get_db)):
    if admin.role != "super_admin":raise HTTPException(403,"Only a super administrator may change support agent status.")
    result=db.execute(text("UPDATE admins SET is_active=:active WHERE id=:id AND role IN ('support_agent','support_supervisor') RETURNING id"),{"id":agent_id,"active":body.active})
    if not result.rowcount:raise HTTPException(404,"Support agent not found.")
    create_admin_audit_log(db,admin,"support_agent_status_updated","admin",str(agent_id),request=request,extra_data={"active":body.active})
    db.commit();return {"active":body.active}


class AgentAcceptInvite(BaseModel):
    token: str = Field(min_length=32,max_length=128)
    password: str = Field(min_length=12,max_length=128)


@router.post("/support/agent-invites/accept")
def accept_agent_invite(body:AgentAcceptInvite,db:Session=Depends(get_db)):
    digest=hashlib.sha256(body.token.encode()).hexdigest()
    invite=db.execute(text("UPDATE support_agent_invites SET used_at=now() WHERE token_hash=:hash AND used_at IS NULL AND expires_at>now() RETURNING admin_id"),{"hash":digest}).scalar_one_or_none()
    if not invite:raise HTTPException(400,"Invitation is invalid or expired.")
    from app.auth.security import hash_password
    db.execute(text("UPDATE admins SET password_hash=:password,is_active=true WHERE id=:id AND role IN ('support_agent','support_supervisor')"),{"password":hash_password(body.password),"id":invite})
    db.commit();return {"activated":True}


@admin_router.get("/reports")
def reports(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    rows = db.execute(text("SELECT status,count(*) AS count FROM support_conversations WHERE created_at >= now()-interval '30 days' GROUP BY status")).mappings()
    return {"period_days": 30, "statuses": {r["status"]: r["count"] for r in rows},
      "avg_first_response_seconds": db.scalar(text("SELECT avg(extract(epoch FROM first_response_at-created_at)) FROM support_conversations WHERE first_response_at IS NOT NULL")),
      "avg_resolution_seconds": db.scalar(text("SELECT avg(extract(epoch FROM resolved_at-created_at)) FROM support_conversations WHERE resolved_at IS NOT NULL"))}


@admin_router.get("/audit")
def support_audit(offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200), admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return [dict(r) for r in db.execute(text("SELECT id,conversation_id,actor_id,actor_type,action,metadata,created_at FROM support_audit_events ORDER BY id DESC LIMIT :limit OFFSET :offset"),{"limit":limit,"offset":offset}).mappings()]


@admin_router.get("/categories")
def admin_categories(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return [dict(r) for r in db.execute(text("SELECT id,name,description,enabled,sort_order FROM support_categories ORDER BY sort_order,name")).mappings()]


class CategoryEdit(BaseModel):
    name: str = Field(min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    enabled: bool = True
    sort_order: int = Field(default=0, ge=0, le=1000)


@admin_router.patch("/categories/{category_id}")
def edit_category(category_id: str, body: CategoryEdit, request: Request, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    if admin.role not in ("super_admin","support_supervisor"): raise HTTPException(403,"Support category management permission required.")
    result=db.execute(text("UPDATE support_categories SET name=:name,description=:description,enabled=:enabled,sort_order=:sort WHERE id=:id RETURNING id"),{"id":category_id,"name":body.name,"description":body.description,"enabled":body.enabled,"sort":body.sort_order})
    if not result.rowcount: raise HTTPException(404,"Category not found.")
    create_admin_audit_log(db,admin,"support_category_updated","support_category",category_id,request=request)
    db.commit();return {"updated":True}


@admin_router.get("/quick-replies")
def quick_replies(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return [dict(r) for r in db.execute(text("SELECT id,title,content FROM support_quick_replies WHERE enabled ORDER BY title")).mappings()]


class QuickReply(BaseModel):
    title: str = Field(min_length=2,max_length=100)
    content: str = Field(min_length=2,max_length=2000)


@admin_router.post("/quick-replies",status_code=201)
def add_quick_reply(body: QuickReply,request:Request,admin:Admin=Depends(get_current_admin),db:Session=Depends(get_db)):
    if admin.role not in ("super_admin","support_supervisor"):raise HTTPException(403,"Quick reply management permission required.")
    result=db.execute(text("INSERT INTO support_quick_replies(title,content,created_by) VALUES (:title,:content,:admin) RETURNING id"),{"title":body.title,"content":body.content,"admin":admin.id}).scalar_one()
    create_admin_audit_log(db,admin,"support_quick_reply_created","support_quick_reply",str(result),request=request)
    db.commit();return {"id":result}


@admin_router.get("/settings")
def get_settings(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return dict(db.execute(text("SELECT * FROM support_settings WHERE id=1")).mappings().one())


class SupportSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str | None = Field(default=None, max_length=255)
    email_enabled: bool
    email_instructions: str | None = Field(default=None, max_length=1000)
    phone: str | None = Field(default=None, max_length=30)
    phone_enabled: bool
    phone_instructions: str | None = Field(default=None, max_length=1000)
    live_chat_enabled: bool
    expected_response_minutes: int = Field(ge=1, le=10080)
    opening_time: str = Field(default="09:00", pattern="^([01][0-9]|2[0-3]):[0-5][0-9]$")
    closing_time: str = Field(default="17:00", pattern="^([01][0-9]|2[0-3]):[0-5][0-9]$")
    working_days: list[int] = Field(default_factory=lambda: [1,2,3,4,5], max_length=7)
    emergency_support_enabled: bool = False
    assignment_mode: str = Field(default="manual", pattern="^(manual|round_robin|least_active|department)$")
    email_subject_template: str = Field(default="ALPA GALAXY Support {reference}", max_length=200)


@admin_router.patch("/settings")
def update_settings(body: SupportSettings, request: Request, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    if admin.role not in ("super_admin", "support_supervisor"):
        raise HTTPException(403, "Support settings permission required.")
    if body.email_enabled and not body.email: raise HTTPException(422, "Configure an email address before enabling email support.")
    if body.phone_enabled and not body.phone: raise HTTPException(422, "Configure a phone number before enabling telephone support.")
    if any(day not in range(7) for day in body.working_days) or len(set(body.working_days)) != len(body.working_days):
        raise HTTPException(422,"Working days must be unique values from 0 to 6.")
    data = body.model_dump()
    db.execute(text("""UPDATE support_settings SET email=:email,email_enabled=:email_enabled,email_instructions=:email_instructions,
      phone=:phone,phone_enabled=:phone_enabled,phone_instructions=:phone_instructions,live_chat_enabled=:live_chat_enabled,
      expected_response_minutes=:expected_response_minutes,opening_time=:opening_time,closing_time=:closing_time,
      working_days=CAST(:working_days AS jsonb),emergency_support_enabled=:emergency_support_enabled,
      assignment_mode=:assignment_mode,email_subject_template=:email_subject_template,updated_by=:admin,updated_at=now() WHERE id=1"""),
      {**data,"working_days":json.dumps(data["working_days"]),"admin":admin.id})
    create_admin_audit_log(db, admin, "support_settings_updated", "support_settings", "1", request=request)
    db.commit(); return {"updated": True}


@admin_router.post("/conversations/{conversation_id}/assign")
async def assign(conversation_id: UUID, agent_id: UUID, request: Request, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    if admin.role not in ("super_admin", "support_supervisor"): raise HTTPException(403, "Assignment permission required.")
    target = db.scalar(text("SELECT 1 FROM admins WHERE id=:id AND is_active AND role IN ('support_agent','support_supervisor','super_admin')"), {"id":agent_id})
    if not target: raise HTTPException(422,"Agent is unavailable.")
    result=db.execute(text("UPDATE support_conversations SET assigned_agent_id=:agent,status='assigned' WHERE id=:id AND status IN ('waiting','assigned') RETURNING id"),{"agent":agent_id,"id":conversation_id})
    if not result.rowcount: raise HTTPException(409,"Conversation cannot be assigned.")
    db.execute(text("INSERT INTO support_assignments(conversation_id,agent_id,assigned_by,action) VALUES (:id,:agent,:admin,'assigned')"),{"id":conversation_id,"agent":agent_id,"admin":admin.id})
    create_admin_audit_log(db,admin,"support_conversation_assigned","support_conversation",str(conversation_id),request=request)
    db.commit(); await publish(conversation_id,{"type":"status","status":"assigned","agent_id":str(agent_id)});return {"status":"assigned"}


@admin_router.post("/conversations/{conversation_id}/transfer")
async def transfer(conversation_id: UUID, agent_id: UUID, request: Request, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    if admin.role not in ("super_admin","support_supervisor"): raise HTTPException(403,"Transfer permission required.")
    target=db.scalar(text("SELECT 1 FROM admins WHERE id=:id AND is_active AND role IN ('support_agent','support_supervisor','super_admin')"),{"id":agent_id})
    if not target: raise HTTPException(422,"Agent is unavailable.")
    result=db.execute(text("UPDATE support_conversations SET assigned_agent_id=:agent,status='assigned' WHERE id=:id AND status IN ('assigned','active','pending_customer_response') RETURNING id"),{"id":conversation_id,"agent":agent_id})
    if not result.rowcount: raise HTTPException(409,"Conversation cannot be transferred.")
    db.execute(text("INSERT INTO support_assignments(conversation_id,agent_id,assigned_by,action) VALUES (:id,:agent,:admin,'transferred')"),{"id":conversation_id,"agent":agent_id,"admin":admin.id})
    create_admin_audit_log(db,admin,"support_conversation_transferred","support_conversation",str(conversation_id),request=request)
    db.commit();await publish(conversation_id,{"type":"status","status":"assigned","agent_id":str(agent_id)});await publish("queue",{"type":"conversation_updated","conversation_id":str(conversation_id)});return {"status":"assigned"}


class Priority(BaseModel):
    priority: str = Field(pattern="^(low|normal|high|urgent)$")


@admin_router.patch("/conversations/{conversation_id}/priority")
def update_priority(conversation_id: UUID, body: Priority, request: Request, admin: Admin = Depends(get_current_admin), db: Session = Depends(get_db)):
    if admin.role not in ("super_admin","support_supervisor"): raise HTTPException(403,"Priority management permission required.")
    result=db.execute(text("UPDATE support_conversations SET priority=:priority WHERE id=:id RETURNING id"),{"priority":body.priority,"id":conversation_id})
    if not result.rowcount: raise HTTPException(404,"Conversation not found.")
    create_admin_audit_log(db,admin,"support_priority_updated","support_conversation",str(conversation_id),request=request,extra_data={"priority":body.priority})
    db.commit();return {"priority":body.priority}


class Availability(BaseModel):
    available: bool


@admin_router.put("/availability")
def update_availability(body: Availability, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    db.execute(text("INSERT INTO support_agent_availability(admin_id,available,updated_at) VALUES (:id,:available,now()) ON CONFLICT(admin_id) DO UPDATE SET available=EXCLUDED.available,updated_at=now()"),{"id":admin.id,"available":body.available})
    db.commit();return {"available":body.available}


@admin_router.get("/conversations/{conversation_id}/internal-notes")
def notes(conversation_id: UUID, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return [dict(r) for r in db.execute(text("SELECT id,admin_id,content,created_at FROM support_internal_notes WHERE conversation_id=:id ORDER BY created_at"),{"id":conversation_id}).mappings()]


@admin_router.post("/websocket-ticket")
def admin_ws_ticket(conversation_id: UUID, admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    if not db.scalar(text("SELECT 1 FROM support_conversations WHERE id=:id AND (assigned_agent_id=:agent OR :super)") ,{"id":conversation_id,"agent":admin.id,"super":admin.role in ("super_admin","support_supervisor")}): raise HTTPException(403,"Conversation is not assigned to this support agent.")
    return {"ticket":_ticket(db,admin.id,"admin",conversation_id),"expires_in_seconds":60}


async def publish(conversation_id: UUID | str, event: dict):
    channel = f"alpa:support:{conversation_id}"
    event.setdefault("event_id", secrets.token_hex(12))
    payload = json.dumps(event, default=str)
    for queue in tuple(_local_subscribers.get(channel, set())):
        try:
            queue.put_nowait(payload)
        except asyncio.QueueFull:
            pass
    try:
        from redis.asyncio import Redis
        client = Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=0.5)
        await client.publish(channel, payload)
        await client.aclose()
    except Exception:
        # Messages are already committed to PostgreSQL; clients recover through REST.
        return


async def websocket_endpoint(websocket: WebSocket, conversation_id: UUID | None, ticket: str, queue_scope: bool = False):
    db = SessionLocal()
    realm = None
    owner = None
    stage = "ticket verification"
    try:
        digest = hashlib.sha256(ticket.encode()).hexdigest()
        row = db.execute(text("""UPDATE support_ws_tickets SET used_at=now() WHERE token_hash=:hash
          AND conversation_id IS NOT DISTINCT FROM :cid AND used_at IS NULL AND expires_at>now() RETURNING owner_id,realm"""),
          {"hash":digest,"cid":conversation_id}).mappings().one_or_none()
        if not row:
            await websocket.close(code=4401); return
        # Persist single-use consumption before authorization/connection setup so
        # closing the socket cannot roll the ticket back and permit replay.
        db.commit()
        owner, realm = row["owner_id"], row["realm"]
        stage = "conversation authorization"
        if queue_scope:
            allowed = db.scalar(text("""SELECT EXISTS(
                SELECT 1 FROM admins
                WHERE id=:owner AND is_active
                  AND role IN ('support_agent','support_supervisor','super_admin')
            )"""), {"owner": owner})
        else:
            allowed = db.scalar(text("""SELECT EXISTS(
                SELECT 1 FROM support_conversations c
                WHERE c.id=:id AND (
                    (:realm='customer' AND c.customer_id=:owner)
                    OR (:realm='admin' AND (
                        c.assigned_agent_id=:owner
                        OR EXISTS (
                            SELECT 1 FROM admins a
                            WHERE a.id=:owner AND a.is_active
                              AND a.role IN ('support_supervisor','super_admin')
                        )
                    ))
                )
            )"""), {"id": conversation_id, "realm": realm, "owner": owner})
        if not allowed:
            await websocket.close(code=4403); return
        await websocket.accept()
        stage = "event subscription"
        channel = "alpa:support:queue" if queue_scope else f"alpa:support:{conversation_id}"
        local_queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        seen_event_ids: set[str] = set()
        _local_subscribers.setdefault(channel, set()).add(local_queue)
        client = None
        pubsub = None
        relay_tasks = []
        async def relay_local():
            while True:
                payload = await local_queue.get()
                try:
                    event_id = json.loads(payload).get("event_id", "")
                except (TypeError, ValueError):
                    event_id = ""
                if event_id and event_id in seen_event_ids:
                    continue
                if event_id:
                    seen_event_ids.add(event_id)
                await websocket.send_text(payload)
        relay_tasks.append(asyncio.create_task(relay_local()))
        try:
            from redis.asyncio import Redis
            client = Redis.from_url(settings.REDIS_URL, decode_responses=True, socket_connect_timeout=0.5)
            pubsub = client.pubsub()
            await pubsub.subscribe(channel)
            async def relay_redis():
                async for event in pubsub.listen():
                    if event.get("type") == "message":
                        decoded = json.loads(event["data"])
                        if decoded.get("event_id") not in seen_event_ids:
                            if decoded.get("event_id"):
                                seen_event_ids.add(decoded["event_id"])
                            await websocket.send_text(event["data"])
            relay_tasks.append(asyncio.create_task(relay_redis()))
        except Exception:
            if pubsub:
                await pubsub.aclose()
            if client:
                await client.aclose()
            client = None
            pubsub = None
        try:
            stage = "websocket receive loop"
            while True:
                data = await websocket.receive_json()
                if data.get("type") == "ping":
                    await websocket.send_json({"type":"pong"}); continue
                if data.get("type") == "typing":
                    await publish(conversation_id,{"type":"typing","sender":realm,"active":bool(data.get("active"))})
        finally:
            for task in relay_tasks:
                task.cancel()
            _local_subscribers.get(channel, set()).discard(local_queue)
            if not _local_subscribers.get(channel):
                _local_subscribers.pop(channel, None)
            if pubsub:
                await pubsub.unsubscribe(channel)
                await pubsub.aclose()
            if client:
                await client.aclose()
    except WebSocketDisconnect:
        return
    except Exception as exc:
        # Keep provider credentials, connection strings, tickets, and chat text out of logs.
        sqlstate = getattr(getattr(exc, "orig", None), "pgcode", None)
        logger.error("Support WebSocket failed during %s (%s; SQLSTATE %s).",
                     stage, type(exc).__name__, sqlstate or "n/a")
        reason = f"{type(exc).__name__}:{stage}:{sqlstate or 'n/a'}" if settings.DEBUG else ""
        try: await websocket.close(code=1011, reason=reason)
        except Exception: pass
    finally:
        db.close()


@ws_router.websocket("/support/ws/{conversation_id}")
async def support_ws(websocket: WebSocket, conversation_id: UUID, ticket: str = Query(..., min_length=32, max_length=128)):
    await websocket_endpoint(websocket, conversation_id, ticket)


@admin_router.post("/queue-ticket")
def admin_queue_ticket(admin: Admin = Depends(support_agent), db: Session = Depends(get_db)):
    return {"ticket": _ticket(db, admin.id, "admin_queue", None), "expires_in_seconds": 60}


@ws_router.websocket("/support/admin/queue")
async def support_queue_ws(websocket: WebSocket, ticket: str = Query(..., min_length=32, max_length=128)):
    await websocket_endpoint(websocket, None, ticket, queue_scope=True)
