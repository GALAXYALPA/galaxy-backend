import csv
import io
from app.core.config import settings
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Response, APIRouter, Depends, HTTPException, Query, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.database.database import get_db
from app.models.admin import Admin
from app.models.finance import FinanceEntry, FinanceJournal, FinanceRequest
from app.services.admin_audit import create_admin_audit_log
from app.services.finance import balances, lock_accounts, post_journal


router = APIRouter(prefix="/admin/finance", tags=["Company finance"])
Category = Literal["operations", "personnel", "technology", "compliance", "marketing", "other"]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=500)]
Evidence = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=150)]
RequestKind = Literal["opening", "expense", "withdrawal", "expense_reversal"]


class RequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: UUID
    kind: RequestKind
    amount_kobo: int = Field(strict=True, ge=0, le=10**15)
    description: Note
    category: Category | None = None
    evidence: Evidence | None = None

    @model_validator(mode="after")
    def validate_purpose(self):
        if self.kind == "expense" and self.category is None:
            raise ValueError("Choose an expense category.")
        if self.kind != "expense" and self.category is not None:
            raise ValueError("Categories apply to expenses.")
        if self.kind in ("opening", "expense", "expense_reversal") and self.evidence is None:
            raise ValueError("Provide a reconciliation or expense reference.")
        if self.kind not in ("opening", "expense_reversal") and self.amount_kobo == 0:
            raise ValueError("Amount must be positive.")
        if self.kind == "expense_reversal" and self.amount_kobo != 0:
            raise ValueError("The reversal amount is taken from the original receipt.")
        return self


class Decision(BaseModel):
    approve: bool = Field(strict=True)
    reason: Note


class Release(BaseModel):
    evidence: Evidence


def finance_operator(admin: Admin = Depends(get_current_admin)) -> Admin:
    if admin.role not in {"finance_operator", "super_admin"}:
        raise HTTPException(403, "Finance access required.")
    return admin


def describe(row: FinanceRequest, *, decision_allowed: bool = False, release_allowed: bool = False) -> dict:
    return {
        "id": row.id, "kind": row.kind, "amount_kobo": str(row.amount_kobo),
        "description": row.description, "category": row.category, "evidence": row.evidence,
        "state": row.state, "requester": row.requester, "reviewer": row.reviewer,
        "decision_reason": row.decision_reason, "created_at": row.created_at,
        "reviewed_at": row.reviewed_at, "decision_allowed": decision_allowed,
        "release_allowed": release_allowed,
    }


def journal_headers():
    return select(FinanceJournal).order_by(FinanceJournal.posted_at.desc(), FinanceJournal.reference.desc())


def opening_recorded(db: Session) -> bool:
    return db.get(FinanceJournal, "accounting-opening") is not None or db.scalar(select(FinanceRequest.id).where(
        FinanceRequest.kind == "opening", FinanceRequest.state == "posted",
    ).limit(1)) is not None


@router.get("/statement")
def statement(
    start: AwareDatetime | None = None, end: AwareDatetime | None = None,
    admin: Admin = Depends(finance_operator), db: Session = Depends(get_db),
):
    if start and end and start >= end:
        raise HTTPException(422, "Statement start must precede end.")
    current = balances(db)
    period = balances(db, start=start, end=end) if start or end else current
    revenue = -period.get("service_revenue", 0)
    costs = period.get("provider_cost", 0)
    has_opening = opening_recorded(db)
    return {
        "currency": "NGN", "treasury_reconciled": has_opening,
        "treasury_available_kobo": str(current.get("treasury", 0)) if has_opening else None,
        "treasury_reserved_kobo": str(current.get("treasury_reserved", 0)),
        "utility_reservations_kobo": str(-current.get("utility_payable", 0)),
        "journal_customer_liability_kobo": str(-current.get("customer_liability", 0)),
        "provider_prepaid_kobo": str(current.get("provider_prepaid", 0)),
        "pending_settlement_kobo": str(current.get("pending_settlement", 0)),
        "company_pending_settlement_kobo": str(current.get("company_pending_settlement", 0)),
        "restricted_funds_kobo": str(current.get("restricted_funds", 0)),
        "refund_liability_kobo": str(-current.get("refund_liability", 0)),
        "revenue_kobo": str(revenue), "provider_cost_kobo": str(costs),
        "gross_profit_kobo": str(revenue - costs),
        "expenses_kobo": str(period.get("company_expense", 0)),
        "external_payouts_enabled": False,
    }


@router.get("/activity")
def activity(
    days: int = Query(30, ge=1, le=366), admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db),
):
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    day = func.date(func.timezone("UTC", FinanceJournal.posted_at))
    rows = db.execute(
        select(day, FinanceEntry.account, func.sum(FinanceEntry.signed_kobo))
        .join(FinanceJournal, FinanceJournal.reference == FinanceEntry.journal)
        .where(FinanceJournal.posted_at >= start, FinanceJournal.posted_at <= now,
               FinanceEntry.account.in_(("service_revenue", "provider_cost", "company_expense")))
        .group_by(day, FinanceEntry.account).order_by(day)
    )
    points: dict[str, dict] = {}
    for date, account, amount in rows:
        point = points.setdefault(date.isoformat(), {})
        point[account] = str(int(-amount if account == "service_revenue" else amount))
    expenses = db.execute(
        select(FinanceJournal.category, func.sum(FinanceEntry.signed_kobo))
        .join(FinanceJournal, FinanceJournal.reference == FinanceEntry.journal)
        .where(FinanceEntry.account == "company_expense",
               FinanceJournal.posted_at >= start, FinanceJournal.posted_at <= now)
        .group_by(FinanceJournal.category).order_by(FinanceJournal.category)
    )
    return {"currency": "NGN", "days": days,
            "series": [{"date": date, **point} for date, point in points.items()],
            "expenses": [{"category": category, "amount_kobo": str(int(amount))}
                         for category, amount in expenses]}



def journal_summary(row: FinanceJournal) -> dict:
    return {
        "reference": row.reference, "kind": row.kind, "description": row.description,
        "category": row.category, "reverses": row.reverses, "posted_at": row.posted_at,
    }


def dated_journals(start: date | None, end: date | None):
    if start and end and start >= end:
        raise HTTPException(422, "Report end must follow the start.")
    query = journal_headers()
    if start:
        query = query.where(FinanceJournal.posted_at >= datetime.combine(start, datetime.min.time(), timezone.utc))
    if end:
        query = query.where(FinanceJournal.posted_at < datetime.combine(end, datetime.min.time(), timezone.utc))
    return query


@router.get("/reports/journals.csv")
def export_journals(
    start: date, end: date, offset: int = Query(0, ge=0),
    admin: Admin = Depends(finance_operator), db: Session = Depends(get_db),
):
    rows = db.scalars(dated_journals(start, end).offset(offset).limit(1000))
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("reference", "kind", "posted_at", "reverses"))
    for row in rows:
        values = (row.reference, row.kind, row.posted_at.isoformat(), row.reverses or "")
        writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value for value in values)
    return Response(output.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="journals.csv"', "Cache-Control": "no-store"})


@router.get("/journals")
def journals(
    kind: str | None = Query(None, max_length=40), category: Category | None = None,
    start: date | None = None, end: date | None = None,
    offset: int = Query(0, ge=0), admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db),
):
    query = dated_journals(start, end)
    if kind:
        query = query.where(FinanceJournal.kind == kind)
    if category:
        query = query.where(FinanceJournal.category == category)
    return [journal_summary(row) for row in db.scalars(query.offset(offset).limit(50))]


@router.get("/journals/{reference}")
def receipt(reference: str, admin: Admin = Depends(finance_operator), db: Session = Depends(get_db)):
    row = db.get(FinanceJournal, reference)
    if row is None:
        raise HTTPException(404, "Receipt not found.")
    lines = db.scalars(select(FinanceEntry).where(
        FinanceEntry.journal == reference,
    ).order_by(FinanceEntry.account))
    return {
        **journal_summary(row), "currency": "NGN", "record_type": "internal_journal",
        "entries": [
            {"account": line.account, "direction": "debit" if line.signed_kobo > 0 else "credit",
             "amount_kobo": str(abs(line.signed_kobo))}
            for line in lines
        ],
    }


@router.get("/requests")
def requests(
    offset: int = Query(0, ge=0), admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db),
):
    rows = db.scalars(select(FinanceRequest).order_by(
        FinanceRequest.created_at.desc(), FinanceRequest.id.desc(),
    ).offset(offset).limit(50))
    return [
        describe(
            row,
            decision_allowed=admin.role == "super_admin" and row.requester != admin.id and row.state == "pending",
            release_allowed=admin.role == "super_admin" and row.requester != admin.id and row.state == "approved_held",
        )
        for row in rows
    ]


def audit(db, admin, request, row, action):
    create_admin_audit_log(
        db, admin, action, "finance_request", str(row.id), request=request,
        extra_data={"kind": row.kind, "state": row.state},
    )


@router.post("/requests", status_code=201)
def request_funds(
    body: RequestBody, request: Request, admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db),
):
    values = body.model_dump()
    inserted = db.scalar(insert(FinanceRequest).values(
        **values, requester=admin.id, state="pending",
    ).on_conflict_do_nothing().returning(FinanceRequest.id))
    row = db.get(FinanceRequest, body.id)
    if inserted is None:
        if row is None:
            raise HTTPException(409, "An expense already uses this evidence reference.")
        if row.requester != admin.id or any(getattr(row, field) != value for field, value in values.items()):
            raise HTTPException(409, "Request identifier is already in use.")
    else:
        audit(db, admin, request, row, "finance_request_created")
    result = describe(row)
    db.commit()
    return result


def post_for_approval(db: Session, row: FinanceRequest) -> str:
    reference = f"finance-{row.id}"
    if row.kind == "opening":
        url = make_url(settings.DATABASE_URL)
        if not (
            settings.DEBUG and settings.LEGACY_OPENING_FIXTURE_ENABLED and not settings.ALPA_DEPLOYMENT_PREVIEW
            and url.host == "127.0.0.1" and (url.database or "").startswith("phase2_test_")
        ):
            raise HTTPException(409, "Use the verified opening balance workflow.")
        lock_accounts(db, {"opening_equity", "treasury"})
        if opening_recorded(db):
            raise HTTPException(409, "Treasury opening has already been reconciled.")
        if row.amount_kobo:
            post_journal(db, reference=reference, kind="treasury_opening", description=row.description,
                         entries={"treasury": row.amount_kobo, "opening_equity": -row.amount_kobo})
        return "posted"
    if row.kind == "expense_reversal":
        original = db.get(FinanceJournal, row.evidence, with_for_update=True)
        if original is None or original.kind != "expense":
            raise HTTPException(409, "A posted expense receipt is required.")
        if db.scalar(select(FinanceJournal.reference).where(FinanceJournal.reverses == original.reference)):
            raise HTTPException(409, "This expense has already been reversed.")
        lines = db.scalars(select(FinanceEntry).where(FinanceEntry.journal == original.reference))
        post_journal(db, reference=reference, kind="expense_reversal", description=row.description,
                     category=original.category, reverses=original.reference,
                     entries={line.account: -line.signed_kobo for line in lines})
        return "posted"

    if not opening_recorded(db):
        raise HTTPException(409, "Reconcile company treasury before allocating funds.")
    debit = "company_expense" if row.kind == "expense" else "treasury_reserved"
    kind = "expense" if row.kind == "expense" else "withdrawal_reservation"
    post_journal(db, reference=reference, kind=kind, category=row.category,
                 description=row.description, entries={debit: row.amount_kobo, "treasury": -row.amount_kobo})
    return "approved_held" if row.kind == "withdrawal" else "posted"


@router.post("/requests/{identifier}/decision")
def decide(
    identifier: UUID, body: Decision, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = db.get(FinanceRequest, identifier, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Finance request not found.")
    if row.requester == admin.id:
        raise HTTPException(403, "A second administrator must review the request.")
    if row.state != "pending":
        approved = row.state in {"posted", "approved_held", "released"}
        if row.reviewer == admin.id and approved == body.approve and row.decision_reason == body.reason:
            return describe(row)
        raise HTTPException(409, "Finance request has already been reviewed.")
    row.state = post_for_approval(db, row) if body.approve else "rejected"
    row.reviewer = admin.id
    row.decision_reason = body.reason
    row.reviewed_at = datetime.now(timezone.utc)
    audit(db, admin, request, row, "finance_request_reviewed")
    result = describe(row)
    db.commit()
    return result


@router.post("/requests/{identifier}/release")
def release_reservation(
    identifier: UUID, body: Release, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = db.get(FinanceRequest, identifier, with_for_update=True)
    if row is None:
        raise HTTPException(404, "Finance request not found.")
    if row.requester == admin.id:
        raise HTTPException(403, "A second administrator must review the request.")
    reference = f"finance-release-{row.id}"
    description = f"Internal reservation release. Evidence {body.evidence}"
    if row.state == "released":
        previous = db.get(FinanceJournal, reference)
        if previous is not None and previous.description == description:
            return describe(row)
    if row.kind != "withdrawal" or row.state != "approved_held":
        raise HTTPException(409, "An approved withdrawal reservation is required.")
    post_journal(
        db, reference=reference, kind="withdrawal_release",
        description=description,
        reverses=f"finance-{row.id}", entries={"treasury": row.amount_kobo, "treasury_reserved": -row.amount_kobo},
    )
    row.state = "released"
    audit(db, admin, request, row, "finance_reservation_released")
    result = describe(row)
    db.commit()
    return result
