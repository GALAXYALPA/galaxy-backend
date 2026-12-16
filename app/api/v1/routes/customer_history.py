"""Read-only customer history across wallet, utility and exchange records."""
from datetime import date
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.database.database import get_db
from app.models.user import User

router = APIRouter(prefix="/customer", tags=["Customer history"])

HISTORY = """
    SELECT t.id, 'wallet' AS kind, t.reference, t.transaction_type AS label,
           t.status, t.amount::text AS amount, t.currency, t.created_at
    FROM transactions t JOIN wallets w ON w.id=t.wallet_id
    WHERE w.user_id=:owner AND t.transaction_type <> 'utility_purchase'
    UNION ALL
    SELECT i.id, 'utility', CAST(i.id AS text), i.product,
           CASE WHEN EXISTS (SELECT 1 FROM transactions r
                             WHERE r.reference='utility-' || CAST(i.id AS text) || '-reversal'
                               AND r.transaction_type='utility_refund' AND r.provider='bigisub')
                THEN 'refunded' ELSE i.state END,
           ((i.selling_kobo+i.fee_kobo)::numeric/100)::numeric(20,2)::text, 'NGN', i.created_at
    FROM utility_intents i WHERE i.user_id=:owner AND i.state<>'quoted'
    UNION ALL
    SELECT c.id, 'exchange', CAST(c.id AS text), c.from_currency || ' to ' || c.to_currency,
           c.status, c.from_amount::text, upper(c.from_currency), c.created_at
    FROM crypto_exchanges c WHERE c.user_id=:owner AND c.provider='changenow'
"""


@router.get("/history")
def history(response: Response, offset: int = Query(0, ge=0, le=100000), limit: int = Query(30, ge=1, le=100),
            search: str = Query("", max_length=100), status: str | None = Query(None, max_length=24),
            start: date | None = None, end: date | None = None,
            user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if start and end and start >= end:
        raise HTTPException(422, "End date must follow start date.")
    response.headers["Cache-Control"] = "no-store"
    query = f"SELECT * FROM ({HISTORY}) history WHERE true"
    if start:
        query += " AND created_at >= (CAST(:start AS timestamp) AT TIME ZONE 'UTC')"
    if end:
        query += " AND created_at < (CAST(:end AS timestamp) AT TIME ZONE 'UTC')"
    if status:
        query += " AND status = :status"
    if search.strip():
        query += " AND (strpos(lower(reference),:search)>0 OR strpos(lower(label),:search)>0)"
    query += " ORDER BY created_at DESC, id DESC, kind LIMIT :limit OFFSET :offset"
    rows = db.execute(text(query), {"owner": user.id, "start": start, "end": end, "status": status,
                                   "search": search.strip().lower(), "offset": offset, "limit": limit + 1}).mappings().all()
    return {"items": [dict(row) for row in rows[:limit]], "next_offset": offset+limit if len(rows)>limit else None}


@router.get("/wallet-receipts/{identifier}")
def wallet_receipt(identifier: UUID, response: Response,
                   user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    row = db.execute(text("""SELECT t.id,t.reference,t.transaction_type AS label,t.status,t.direction,
                      t.amount::text AS amount,t.currency,t.created_at
                      FROM transactions t JOIN wallets w ON w.id=t.wallet_id WHERE w.user_id=:owner AND t.id=:id"""),
                     {"owner": user.id, "id": identifier}).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Transaction not found.")
    response.headers["Cache-Control"] = "no-store"
    return dict(row)
