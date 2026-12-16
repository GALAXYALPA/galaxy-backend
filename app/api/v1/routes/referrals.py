"""Customer-owned referral views and audited campaign configuration."""
import csv
import io
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.auth.ngn import require_ngn_wallet_eligible
from app.core.config import settings
from app.database.database import get_db
from app.schemas.referrals import ReferralTerms
from app.services.admin_audit import create_admin_audit_log
from app.services.finance import balances
from app.services.referrals import lock_referrals, monetary_enabled, referrer, rule, summary, transfer

router = APIRouter(tags=["Referrals"])


class CodeInput(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class TransferInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    amount_kobo: int = Field(gt=0, le=10**12, strict=True)
    pin: SecretStr = Field(min_length=4, max_length=4)


@router.post("/referrals/validate-code")
def validate_code(body: CodeInput, db: Session = Depends(get_db)):
    return {"valid": referrer(db, body.code) is not None}


def share_link(code):
    origin = settings.REFERRALS_WEBSITE_ORIGIN.rstrip("/")
    url = urlsplit(origin)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
        return None
    return f"{origin}/account/register?{urlencode({'ref': code})}"


@router.get("/referrals/me")
@router.get("/referrals/code")
def dashboard(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    profile = db.execute(text("SELECT code,enabled FROM referral_profiles WHERE user_id=:owner"),
                         {"owner": user.id}).one_or_none()
    if profile is None:
        raise HTTPException(404, "Referral profile is unavailable.")
    version, terms = rule(db)
    return {**summary(db, user.id), "code": profile.code, "code_enabled": profile.enabled,
            "link": share_link(profile.code) if profile.enabled else None,
            "rule_version": version, "minimum_transfer_kobo": terms.minimum_transfer_kobo,
            "transfers_enabled": monetary_enabled()}


@router.get("/referrals/statistics")
@router.get("/referrals/wallet")
def statistics(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    return summary(db, user.id)


@router.get("/referrals/rules")
def rules(user=Depends(get_current_user), db: Session = Depends(get_db)):
    version, terms = rule(db)
    public = terms.model_dump(exclude={"budget_kobo", "budget_evidence"})
    return {"version": version, **public, "monetary_enabled": monetary_enabled(),
            "conditions": "Only verified settled utility sales qualify. Rewards are held and must be funded before transfer. Refunded purchases can reverse rewards or place earnings under review."}


HISTORY = {
    "commissions": """SELECT purchase_id,service,gross_kobo,cost_kobo,profit_kobo,first_kobo,recurring_kobo,
        rule_version,created_at,available_at,reversed_at,reversal_journal,
        CASE WHEN reversed_at IS NOT NULL THEN 'reversed' WHEN payable_journal IS NULL THEN 'pending'
        ELSE 'payable' END AS status FROM referral_rewards WHERE referrer=:owner
        ORDER BY created_at DESC,purchase_id""",
    "invited-users": """SELECT p.created_at,
        EXISTS (SELECT 1 FROM referral_rewards WHERE referred=p.user_id AND reversed_at IS NULL) AS qualified
        FROM referral_profiles p WHERE p.parent_id=:owner ORDER BY p.created_at DESC,p.user_id""",
    "transactions": """SELECT reference,amount_kobo,wallet_transaction,created_at FROM referral_transfers
        WHERE user_id=:owner ORDER BY created_at DESC,reference""",
}


@router.get("/referrals/{collection}")
def history(collection: str, response: Response, offset: int = Query(0, ge=0, le=1000000),
            limit: int = Query(25, ge=1, le=100), user=Depends(get_current_user), db: Session = Depends(get_db)):
    if collection not in HISTORY:
        raise HTTPException(404, "Unknown referral history.")
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(text(HISTORY[collection] + " LIMIT :limit OFFSET :offset"),
                      {"owner": user.id, "limit": limit + 1, "offset": offset}).mappings().all()
    return {"items": [dict(row) for row in rows[:limit]], "next_offset": offset + limit if len(rows) > limit else None}


@router.post("/referrals/transfer-to-wallet")
def transfer_earnings(body: TransferInput,
                      key: str = Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9._:-]{1,100}$"),
                      user=Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db)):
    pin = body.pin.get_secret_value()
    if not pin.isascii() or not pin.isdecimal():
        raise HTTPException(422, "Enter a four-digit transaction PIN.")
    receipt = transfer(db, user, body.amount_kobo, pin, key)
    db.commit()
    return receipt


@router.get("/admin/referrals/rules")
def admin_rules(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    version, terms = rule(db)
    return {"version": version, **terms.model_dump(), "monetary_enabled": monetary_enabled()}


@router.post("/admin/referrals/rules")
def create_rule(body: ReferralTerms, request: Request, admin=Depends(require_super_admin),
                db: Session = Depends(get_db)):
    lock_referrals(db)
    version = db.scalar(text("INSERT INTO referral_rules(terms) VALUES (CAST(:terms AS jsonb)) RETURNING version"),
                        {"terms": body.model_dump_json()})
    create_admin_audit_log(db, admin, "configure", "referral_rules", str(version), request=request,
                           extra_data={"enabled": body.enabled, "budget_kobo": body.budget_kobo,
                                       "budget_evidence": body.budget_evidence})
    db.commit()
    return {"version": version}


@router.put("/admin/referrals/codes/{identifier}")
def code_status(identifier: UUID, enabled: bool, request: Request, admin=Depends(require_super_admin),
                db: Session = Depends(get_db)):
    result = db.execute(text("UPDATE referral_profiles SET enabled=:enabled WHERE user_id=:id"),
                        {"enabled": enabled, "id": identifier})
    if not result.rowcount:
        raise HTTPException(404, "Referral profile is unavailable.")
    create_admin_audit_log(db, admin, "code_status", "referral_profile", str(identifier), request=request,
                           extra_data={"enabled": enabled})
    db.commit()
    return {"enabled": enabled}


@router.get("/admin/referrals")
def report(start: AwareDatetime | None = None, end: AwareDatetime | None = None,
           offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100),
           export: bool = False, admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    if start and end and start >= end:
        raise HTTPException(422, "Invalid reporting dates.")
    params = {"start": start, "end": end, "offset": offset, "limit": limit}
    period = """WHERE (CAST(:start AS timestamptz) IS NULL OR created_at >= :start)
              AND (CAST(:end AS timestamptz) IS NULL OR created_at < :end)"""
    rows = db.execute(text(f"""
        SELECT purchase_id,referrer,service,first_kobo,recurring_kobo,rule_version,created_at,
               available_at,payable_journal,reversed_at
        FROM referral_rewards {period} ORDER BY created_at DESC,purchase_id LIMIT :limit OFFSET :offset
    """), params).mappings().all()
    if export:
        buffer = io.StringIO()
        columns = ["purchase_id", "referrer", "service", "first_kobo", "recurring_kobo", "rule_version",
                   "created_at", "available_at", "payable_journal", "reversed_at"]
        writer = csv.DictWriter(buffer, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
        return Response(buffer.getvalue(), media_type="text/csv", headers={
            "Content-Disposition": 'attachment; filename="referral-commissions.csv"', "Cache-Control": "no-store",
        })
    groups = db.execute(text(f"""
        SELECT service,rule_version,count(*) AS rewards,
            coalesce(sum(first_kobo+recurring_kobo-reclaimed_kobo)
                FILTER (WHERE payable_journal IS NOT NULL),0) AS expense_kobo
        FROM referral_rewards {period} GROUP BY service,rule_version ORDER BY service,rule_version
    """), params).mappings().all()
    counts = db.execute(text("""
        SELECT (SELECT count(*) FROM referral_profiles WHERE parent_id IS NOT NULL) AS invited,
         (SELECT count(DISTINCT referred) FROM referral_rewards WHERE reversed_at IS NULL) AS qualified,
         (SELECT coalesce(sum(amount_kobo),0) FROM referral_transfers) AS transferred_kobo,
         (SELECT count(*) FROM referral_rewards WHERE reversed_at IS NOT NULL) AS reversed,
         (SELECT coalesce(sum(amount_kobo),0) FROM referral_recovery) AS recovery_kobo
    """)).mappings().one()
    ledger = balances(db, start=start, end=end)
    gross_revenue = -ledger.get("service_revenue", 0)
    provider_cost = ledger.get("provider_cost", 0)
    top = db.execute(text(f"""
        SELECT referrer,count(*) AS rewards FROM referral_rewards {period}
        GROUP BY referrer ORDER BY rewards DESC,referrer LIMIT 10
    """), params).mappings().all()
    recovery = db.execute(text("""
        SELECT purchase_id,user_id,amount_kobo,created_at FROM referral_recovery
        ORDER BY created_at DESC,purchase_id LIMIT :limit OFFSET :offset
    """), params).mappings().all()
    signals = db.execute(text("""
        SELECT parent_id AS referrer,count(*) AS invitations
        FROM referral_profiles WHERE parent_id IS NOT NULL
            AND created_at >= now() - interval '24 hours'
        GROUP BY parent_id HAVING count(*) >= 10
        ORDER BY invitations DESC,referrer LIMIT 25
    """)).mappings().all()
    return {**counts, "pending": counts["invited"] - counts["qualified"],
            "outstanding_kobo": -balances(db, accounts={"referral_payable"}).get("referral_payable", 0),
            "gross_revenue_kobo": gross_revenue, "provider_cost_kobo": provider_cost,
            "commission_expense_kobo": sum(row["expense_kobo"] for row in groups),
            "net_profit_kobo": gross_revenue - provider_cost - ledger.get("company_expense", 0)
                               - ledger.get("payment_processing_cost", 0),
            "groups": groups, "recovery": recovery, "review_signals": signals, "top_referrers": top, "items": rows}
