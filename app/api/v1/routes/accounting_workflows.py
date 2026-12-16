"""Accounting approval workflows. Amounts are integer NGN kobo."""
import hashlib
import json
from datetime import datetime, timezone
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import insert, select, text
from sqlalchemy.orm import Session

from app.api.v1.routes.admin_finance import finance_operator, opening_recorded
from app.auth.admin import require_super_admin
from app.core.config import settings
from app.database.database import get_db
from app.models.accounting import cases, decisions, evidence, evidence_reviews
from app.models.admin import Admin
from app.models.finance import FinanceEntry, FinanceJournal
from app.models.wallet import Wallet
from app.models.transaction import Transaction
from app.models.utility_intent import UtilityIntent
from app.wallet.service import WalletService
from app.services.admin_audit import create_admin_audit_log
from app.services.finance import balances, lock_accounts, post_journal


router = APIRouter(prefix="/admin/accounting", tags=["Accounting approvals"])
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=300)]
Reference = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,100}$")]
Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Money = Annotated[int, Field(strict=True, ge=0, le=10**15)]
Signed = Annotated[int, Field(strict=True, ge=-(10**15), le=10**15)]
Rail = Literal["paystack", "monnify", "bigisub", "bank"]
OPENING_ACCOUNTS = {
    "customer_liability": -1, "treasury": 1, "provider_prepaid": 1,
    "restricted_funds": 1, "pending_settlement": 1, "company_pending_settlement": 1, "refund_liability": -1,
}
SETTLEMENT_ACCOUNTS = {"pending_settlement", "company_pending_settlement", "restricted_funds", "treasury", "provider_cost"}


class StrictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceInput(StrictInput):
    source: Note
    provenance: Note
    statement_reference: Reference
    start: AwareDatetime
    end: AwareDatetime
    file_sha256: Digest
    scope_sha256: Digest

    @model_validator(mode="after")
    def period(self):
        if not self.start < self.end <= datetime.now(timezone.utc):
            raise ValueError("Use an ordered statement period ending in the past.")
        return self


class EvidenceReview(StrictInput):
    verified: bool = Field(strict=True)
    authentic: bool = Field(strict=True)
    coverage_complete: bool = Field(strict=True)
    reason: Note


class Opening(StrictInput):
    kind: Literal["opening"]
    as_of: AwareDatetime
    entries: dict[str, Signed]
    wallet_kobo: dict[UUID, Money] = Field(max_length=20000)

    @model_validator(mode="after")
    def validate_opening(self):
        if self.as_of > datetime.now(timezone.utc):
            raise ValueError("Opening cutoff must be in the past.")
        if set(self.entries) != OPENING_ACCOUNTS.keys() | {"opening_equity"} or sum(self.entries.values()):
            raise ValueError("Supply every opening account and a balanced journal.")
        if any(self.entries[code] * sign < 0 for code, sign in OPENING_ACCOUNTS.items()):
            raise ValueError("An opening account has the wrong balance direction.")
        if sum(self.wallet_kobo.values()) != -self.entries["customer_liability"]:
            raise ValueError("Wallet details do not total the opening liability.")
        if self.entries["restricted_funds"] < -self.entries["customer_liability"] - self.entries["refund_liability"]:
            raise ValueError("Restricted funds must cover customer and refund liabilities.")
        if not any(self.entries.values()):
            raise ValueError("At least one opening amount is required.")
        return self


class Settlement(StrictInput):
    kind: Literal["settlement", "accrual"]
    rail: Rail
    provider_reference: Reference
    occurred_at: AwareDatetime
    destination: Literal["company", "restricted"]
    expected_kobo: Money
    received_kobo: Money
    fee_kobo: Money

    @model_validator(mode="after")
    def validate_settlement(self):
        if self.occurred_at > datetime.now(timezone.utc) or not self.expected_kobo or (self.kind == "settlement" and not self.received_kobo):
            raise ValueError("Use a past occurrence and positive gross and received amounts.")
        if self.kind == "accrual" and (self.received_kobo or self.fee_kobo):
            raise ValueError("Pending reclassification uses expected amount only.")
        return self


class Reversal(StrictInput):
    kind: Literal["reversal"]
    original_case: UUID
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def period(self):
        if self.occurred_at > datetime.now(timezone.utc):
            raise ValueError("Use a past occurrence.")
        return self


class UtilityReversal(StrictInput):
    kind: Literal["utility_reversal"]
    purchase_id: UUID
    provider_reference: Reference
    restoration_reference: Reference
    restored_kobo: Annotated[int, Field(strict=True, gt=0, le=10**15)]
    occurred_at: AwareDatetime

    @model_validator(mode="after")
    def restored(self):
        if self.occurred_at > datetime.now(timezone.utc) or self.provider_reference == self.restoration_reference:
            raise ValueError("Provide a past occurrence and a distinct provider cost restoration reference.")
        return self


class Incident(StrictInput):
    kind: Literal["incident"]
    rail: Literal["paystack", "monnify", "bigisub", "changenow"]
    issue: Literal["refund", "reversal", "chargeback", "dispute"]
    provider_reference: Reference
    occurred_at: AwareDatetime
    reason: Note


Proposal = Annotated[Opening | Settlement | Reversal | UtilityReversal | Incident, Field(discriminator="kind")]


class DecisionInput(StrictInput):
    approved: bool = Field(strict=True)
    evidence_id: UUID | None = None
    reason: Note


def lookup(db, table, identifier, *, lock=False):
    query = select(table).where(table.c.id == identifier)
    return db.execute(query.with_for_update() if lock else query).mappings().one_or_none()


def record(db, table, identifier, admin, data, request, action):
    db.execute(insert(table).values(id=identifier, actor=admin.id, data=data))
    create_admin_audit_log(db, admin, action, "accounting_workflow", str(identifier), request=request)


def scope_hash(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@router.get("/{resource}")
def history(resource: Literal["evidence", "cases"], offset: int = 0,
            admin: Admin = Depends(finance_operator), db: Session = Depends(get_db)):
    source, review = (evidence, evidence_reviews) if resource == "evidence" else (cases, decisions)
    query = select(source, review.c.data.label("review"), review.c.actor.label("reviewer")).outerjoin(
        review, source.c.id == review.c.id).order_by(source.c.created_at.desc(), source.c.id).offset(max(0, offset)).limit(50)
    rows = []
    for row in db.execute(query).mappings():
        data = dict(row["data"])
        if resource == "cases":
            if data["kind"] == "settlement":
                data["discrepancy_kobo"] = str(data["expected_kobo"] - data["received_kobo"] - data["fee_kobo"])
            data.pop("wallet_kobo", None)
        rows.append({**dict(row), "data": data,
                     "scope_sha256": scope_hash(row["data"]) if resource == "cases" else None})
    return rows


@router.get("/cases/{identifier}")
def case_details(identifier: UUID, admin: Admin = Depends(finance_operator), db: Session = Depends(get_db)):
    item = lookup(db, cases, identifier)
    if item is None:
        raise HTTPException(404, "Accounting case not found.")
    return {**dict(item), "scope_sha256": scope_hash(item["data"])}


@router.post("/evidence", status_code=201)
def create_evidence(body: EvidenceInput, request: Request, admin: Admin = Depends(finance_operator),
                    db: Session = Depends(get_db)):
    identifier = uuid4()
    record(db, evidence, identifier, admin, body.model_dump(mode="json"), request, "accounting_evidence_submitted")
    db.commit()
    return {"id": identifier}


@router.post("/evidence/{identifier}/review")
def review_evidence(identifier: UUID, body: EvidenceReview, request: Request,
                    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    item = lookup(db, evidence, identifier, lock=True)
    independent(item, admin)
    if lookup(db, evidence_reviews, identifier):
        raise HTTPException(409, "Evidence was already reviewed.")
    if body.verified and not (body.authentic and body.coverage_complete):
        raise HTTPException(422, "Approval requires independently confirmed authenticity and complete coverage.")
    record(db, evidence_reviews, identifier, admin, body.model_dump(), request, "accounting_evidence_reviewed")
    db.commit()
    return {"verified": body.verified}


def independent(item, admin):
    if item is None:
        raise HTTPException(404, "Accounting record not found.")
    if item["actor"] == admin.id:
        raise HTTPException(403, "A different administrator must review this record.")


def check_wallets(db, body, *, lock=False):
    if lock:
        db.execute(text("LOCK TABLE wallets IN SHARE MODE"))
    actual = {identifier: int(balance * 100) for identifier, balance in db.execute(
        select(Wallet.id, Wallet.balance).where(Wallet.currency == "NGN", Wallet.balance != 0)
    )}
    if actual != {identifier: amount for identifier, amount in body.wallet_kobo.items() if amount}:
        raise HTTPException(409, "Opening customer details do not match current NGN wallet balances.")


@router.post("/cases", status_code=201)
def prepare(body: Proposal, request: Request, admin: Admin = Depends(finance_operator),
            db: Session = Depends(get_db)):
    if isinstance(body, Opening):
        check_wallets(db, body)
    identifier = uuid4()
    data = body.model_dump(mode="json")
    record(db, cases, identifier, admin, data, request, "accounting_case_prepared")
    db.commit()
    return {"id": identifier, "scope_sha256": scope_hash(data)}


def verified_evidence(db, identifier, data, period, admin):
    item = lookup(db, evidence, identifier)
    review = lookup(db, evidence_reviews, identifier)
    if not item or not review or not all(review["data"][key] for key in ("verified", "authentic", "coverage_complete")):
        raise HTTPException(409, "Independently verified evidence is required.")
    if item["actor"] == admin.id:
        raise HTTPException(403, "The evidence submitter cannot approve posting.")
    support = EvidenceInput.model_validate(item["data"])
    if support.scope_sha256 != scope_hash(data) or not support.start <= period < support.end:
        raise HTTPException(409, "Evidence scope or reporting period does not match the proposal.")


def preserve_safeguarding(db, entries):
    if entries.get("restricted_funds", 0) >= 0:
        return
    accounts = {"restricted_funds", "customer_liability", "refund_liability"}
    lock_accounts(db, accounts | entries.keys())
    current = balances(db, accounts=accounts)
    remaining = current.get("restricted_funds", 0) + entries["restricted_funds"]
    liabilities = -current.get("customer_liability", 0) - current.get("refund_liability", 0)
    if remaining < liabilities:
        raise HTTPException(409, "The posting would leave restricted funds below customer and refund liabilities.")


def journal_for(db, data, identifier):
    if data["kind"] == "opening":
        body = Opening.model_validate(data)
        check_wallets(db, body, lock=True)
        lock_accounts(db, set(body.entries))
        if opening_recorded(db):
            raise HTTPException(409, "An opening was already posted.")
        if db.scalar(select(FinanceEntry.journal).where(FinanceEntry.account.in_(body.entries)).limit(1)):
            raise HTTPException(409, "Opening accounts already contain postings.")
        return "accounting-opening", body.entries, None
    if data["kind"] in ("settlement", "accrual"):
        body = Settlement.model_validate(data)
        pending = "company_pending_settlement" if body.destination == "company" else "pending_settlement"
        if body.kind == "accrual":
            source = "provider_prepaid" if body.destination == "company" else "restricted_funds"
            locks = {source, pending}
            if body.destination == "restricted":
                locks.update(("customer_liability", "refund_liability"))
            lock_accounts(db, locks)
            reference = "accrual-" + scope_hash([body.rail, body.provider_reference])
            if db.get(FinanceJournal, reference) or db.get(FinanceJournal, "settlement-" + scope_hash([body.rail, body.provider_reference])):
                raise HTTPException(409, "The provider reference is already accounted for.")
            return reference, {pending: body.expected_kobo, source: -body.expected_kobo}, None
        if body.expected_kobo != body.received_kobo + body.fee_kobo:
            raise HTTPException(409, "Resolve the settlement amount discrepancy before posting.")
        reference = "settlement-" + scope_hash([body.rail, body.provider_reference])
        lock_accounts(db, SETTLEMENT_ACCOUNTS)
        if db.get(FinanceJournal, reference):
            raise HTTPException(409, "The provider reference has already settled.")
        pending_reference = "accrual-" + scope_hash([body.rail, body.provider_reference])
        if db.get(FinanceJournal, pending_reference):
            posted = db.get(FinanceEntry, (pending_reference, pending))
            if posted is None or posted.signed_kobo != body.expected_kobo:
                raise HTTPException(409, "Settlement does not match the recorded pending reclassification.")
        entries = {pending: -body.expected_kobo}
        if body.destination == "company":
            entries.update(treasury=body.received_kobo, provider_cost=body.fee_kobo)
        else:
            # Treasury absorbs provider fees so safeguarded funds remain gross.
            entries.update(restricted_funds=body.expected_kobo, treasury=-body.fee_kobo, provider_cost=body.fee_kobo)
        return reference, entries, None

    body = Reversal.model_validate(data)
    original = lookup(db, decisions, body.original_case, lock=True)
    if original is None or original["data"].get("kind") != "settlement" or not original["data"].get("journal"):
        raise HTTPException(409, "An approved settlement is required.")
    target = original["data"]["journal"]
    if db.scalar(select(FinanceJournal.reference).where(FinanceJournal.reverses == target)):
        raise HTTPException(409, "The settlement was already reversed.")
    lines = db.execute(select(FinanceEntry.account, FinanceEntry.signed_kobo).where(FinanceEntry.journal == target))
    return f"accounting-reversal-{identifier}", {account: -amount for account, amount in lines}, target


def reverse_utility(db, data, reason):
    body = UtilityReversal.model_validate(data)
    intent = db.get(UtilityIntent, body.purchase_id, with_for_update=True)
    if intent is None or intent.state != "fulfilled" or intent.provider_id != body.provider_reference:
        raise HTTPException(409, "A fulfilled purchase with the matching BigiSub reference is required.")
    if body.restored_kobo != intent.cost_kobo:
        raise HTTPException(409, "The verified restoration must equal the booked provider cost.")
    original = f"utility-{intent.id}-settle"
    reference = f"utility-{intent.id}-reversal"
    journal = db.get(FinanceJournal, original)
    if journal is None or journal.kind != "utility_sale" or db.get(FinanceJournal, reference):
        raise HTTPException(409, "The original utility sale is missing or already reversed.")
    purchase = db.get(Transaction, intent.wallet_transaction)
    if purchase is None or purchase.status != "completed":
        raise HTTPException(409, "The original completed wallet debit is required.")
    # Preserve the fulfilled intent. Record an immutable, separately referenced credit.
    refund = WalletService.credit(
        db, wallet_id=purchase.wallet_id, amount=Decimal(intent.total).scaleb(-2),
        reference=reference, transaction_type="utility_refund", provider="bigisub",
        description="Utility reversal backed by independently verified evidence",
    )
    reservation = f"utility-{intent.id}-reserve"
    reservation_journal = db.get(FinanceJournal, reservation)
    if reservation_journal is None or reservation_journal.kind != "utility_reservation":
        raise HTTPException(409, "The original utility reservation is missing.")
    sale_entries = {"utility_payable": -intent.total, "service_revenue": intent.total,
                    "provider_cost": -intent.cost_kobo, "provider_reserved": intent.cost_kobo}
    reservation_entries = {"utility_payable": intent.total, "customer_liability": -intent.total,
                           "provider_prepaid": intent.cost_kobo, "provider_reserved": -intent.cost_kobo}
    from app.services.referrals import lock_referrals

    lock_referrals(db)
    lock_accounts(db, sale_entries.keys() | reservation_entries.keys() | {"restricted_funds", "refund_liability"})
    # Serialize use of a provider restoration reference across different original purchases.
    restoration = "bigisub-restoration-" + scope_hash(body.restoration_reference)
    if db.scalar(select(decisions.c.id).where(decisions.c.data["restoration_key"].as_string() == restoration)):
        raise HTTPException(409, "This provider restoration was already applied.")
    current = balances(db, accounts={"restricted_funds", "customer_liability", "refund_liability"})
    if current.get("restricted_funds", 0) < intent.total - current.get("customer_liability", 0) - current.get("refund_liability", 0):
        raise HTTPException(409, "Safeguarded funds do not cover the additional refund liability.")
    post_journal(db, reference=reference, kind="utility_reversal", description=reason,
                 entries=sale_entries, reverses=original)
    release = f"{reference}-release"
    post_journal(db, reference=release, kind="utility_reversal_release", description=reason,
                 entries=reservation_entries, reverses=reservation)
    return reference, {"restoration_key": restoration, "wallet_credit_id": str(refund.id), "release_journal": release}


@router.post("/cases/{identifier}/decision")
def decide(identifier: UUID, body: DecisionInput, request: Request,
           admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db)):
    item = lookup(db, cases, identifier, lock=True)
    independent(item, admin)
    if lookup(db, decisions, identifier):
        raise HTTPException(409, "Case was already reviewed.")
    data = item["data"]
    journal = None
    details = {}
    if body.approved and data["kind"] == "incident":
        verified_evidence(db, body.evidence_id, data, datetime.fromisoformat(data["occurred_at"]), admin)
        details["disposition"] = "evidence_reviewed"
    elif body.approved:
        if not settings.ACCOUNTING_POSTING_ENABLED:
            raise HTTPException(503, "Accounting posting is disabled.")
        period = datetime.fromisoformat(data.get("as_of") or data["occurred_at"])
        verified_evidence(db, body.evidence_id, data, period, admin)
        if data["kind"] == "utility_reversal":
            journal, details = reverse_utility(db, data, body.reason)
        else:
            journal, entries, reverses = journal_for(db, data, identifier)
            preserve_safeguarding(db, entries)
            post_journal(db, reference=journal, kind="accounting_" + data["kind"],
                         description=body.reason, entries=entries, reverses=reverses)
    decision = {**body.model_dump(mode="json"), "kind": data["kind"], "journal": journal, **details}
    record(db, decisions, identifier, admin, decision, request, "accounting_case_decided")
    db.commit()
    return decision
