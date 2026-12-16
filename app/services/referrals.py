"""Referral subledger backed by the existing balanced accounting journals."""
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select, text

from app.auth.transaction_pin import check_transaction_pin
from app.core.config import settings
from app.models.finance import FinanceJournal
from app.models.transaction import Transaction
from app.models.utility_intent import UtilityIntent
from app.models.wallet import Wallet
from app.schemas.referrals import ReferralTerms
from app.services.finance import balances, lock_accounts, post_journal
from app.wallet.service import WalletService, ensure_spendable


def lock_referrals(db):
    db.execute(text("SELECT pg_advisory_xact_lock(731095243)"))


def rule(db, version=None):
    record = db.execute(text("""
        SELECT version, terms FROM referral_rules
        WHERE (CAST(:version AS bigint) IS NULL OR version = :version)
        ORDER BY version DESC LIMIT 1
    """), {"version": version}).one()
    return record.version, ReferralTerms.model_validate(record.terms)


def notify(db, user_id, event, title):
    db.execute(text("""
        INSERT INTO customer_notifications(user_id,event_key,category,title,message)
        VALUES (:owner,:event,'wallet',:title,'Open Refer and Earn to view the details.')
        ON CONFLICT (user_id,event_key) DO NOTHING
    """), {"owner": user_id, "event": f"referral:{event}", "title": title})


def referrer(db, code):
    canonical = code.strip().upper()
    if not re.fullmatch(r"ALPA[A-F0-9]{12}", canonical):
        return None
    return db.scalar(text("""
        SELECT p.user_id FROM referral_profiles p JOIN users u ON u.id=p.user_id
        WHERE p.code=:code AND p.enabled AND u.is_active
    """), {"code": canonical})


def register_profile(db, user_id, code):
    parent = referrer(db, code) if code else None
    if code and parent is None:
        raise HTTPException(422, "Referral code is invalid or disabled.")
    for _ in range(8):
        candidate = "ALPA" + secrets.token_hex(6).upper()
        new_code = db.scalar(text("""
            INSERT INTO referral_profiles(user_id,code,parent_id)
            VALUES (:owner,:code,:parent) ON CONFLICT (code) DO NOTHING RETURNING code
        """), {"owner": user_id, "code": candidate, "parent": parent})
        if new_code:
            if parent is not None:
                notify(db, parent, f"invite:{user_id}", "A referral joined ALPA GALAXY")
            return
    raise RuntimeError("Could not allocate a unique referral code.")


def monetary_enabled():
    return settings.REFERRALS_MONETARY_ENABLED and not settings.ALPA_DEPLOYMENT_PREVIEW


def queue_reward(db, purchase):
    if not monetary_enabled():
        return
    version, terms = rule(db)
    if not terms.active(datetime.now(timezone.utc)):
        return
    db.execute(text("""
        INSERT INTO referral_events(purchase_id,rule_version)
        SELECT :id,:version FROM referral_profiles WHERE user_id=:owner AND parent_id IS NOT NULL
        ON CONFLICT DO NOTHING
    """), {"id": purchase.id, "owner": purchase.user_id, "version": version})


def reversed_sale(db, purchase_id):
    return db.get(FinanceJournal, f"utility-{purchase_id}-reversal") is not None


def calculate_reward(db, event):
    purchase = db.get(UtilityIntent, event.purchase_id)
    sale = db.get(FinanceJournal, f"utility-{purchase.id}-settle")
    if purchase.state != "fulfilled" or not purchase.wallet_transaction or not sale or sale.kind != "utility_sale":
        return
    debit = db.get(Transaction, purchase.wallet_transaction)
    if (debit is None or debit.status != "completed" or debit.direction != "debit"
            or debit.provider != "bigisub" or debit.amount != Decimal(purchase.total).scaleb(-2)):
        return
    if reversed_sale(db, purchase.id):
        return
    parent = db.scalar(text("""
        SELECT p.parent_id FROM referral_profiles p JOIN users u ON u.id=p.parent_id
        JOIN referral_profiles owner ON owner.user_id=u.id
        JOIN users customer ON customer.id=p.user_id
        WHERE p.user_id=:id AND u.is_active AND customer.is_active AND owner.enabled
    """), {"id": purchase.user_id})
    if parent is None:
        return
    _, terms = rule(db, event.rule_version)
    service = purchase.product.split(".")[1]
    rate = terms.services.get(service)
    if not rate or not terms.active(event.created_at) or purchase.face_kobo < terms.minimum_kobo:
        return
    totals = db.execute(text("""
        SELECT coalesce(sum(first_kobo) FILTER (WHERE versions.terms->>'budget_evidence' = :budget),0) AS budget,
          coalesce(sum(first_kobo + recurring_kobo) FILTER (WHERE referrer=:parent
            AND referral_rewards.created_at >= :day AND referral_rewards.created_at < :day + interval '1 day'),0) AS daily,
          coalesce(sum(first_kobo + recurring_kobo) FILTER (WHERE referrer=:parent
            AND referral_rewards.created_at >= :month AND referral_rewards.created_at < :month + interval '1 month'),0) AS monthly,
          count(*) FILTER (WHERE referred=:customer AND first_kobo > 0) AS awarded
        FROM referral_rewards JOIN referral_rules versions ON versions.version=referral_rewards.rule_version
    """), {"parent": parent, "customer": purchase.user_id, "budget": terms.budget_evidence,
           "day": event.created_at.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0),
           "month": event.created_at.astimezone(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)}).one()
    room = max(0, min(terms.maximum_kobo, terms.daily_kobo - totals.daily, terms.monthly_kobo - totals.monthly))
    first = terms.first_kobo if not totals.awarded and min(room, terms.budget_kobo - totals.budget) >= terms.first_kobo else 0
    profit = purchase.total - purchase.cost_kobo
    recurring = 0
    if profit > 0 and (not first or terms.stack):
        calculated = rate.fixed_kobo + int(Decimal(purchase.face_kobo) * rate.bps / 10000)
        recurring = min(calculated, int(Decimal(profit) * terms.profit_bps / 10000), room - first)
    if first + recurring == 0:
        return
    db.execute(text("""
        INSERT INTO referral_rewards(purchase_id,referrer,referred,service,gross_kobo,cost_kobo,profit_kobo,
          first_kobo,recurring_kobo,rule_version,created_at,available_at)
        VALUES (:id,:parent,:customer,:service,:gross,:cost,:profit,:first,:recurring,:version,:created,:available)
        ON CONFLICT (purchase_id) DO NOTHING
    """), {"id": purchase.id, "parent": parent, "customer": purchase.user_id, "service": service,
           "gross": purchase.total, "cost": purchase.cost_kobo, "profit": profit, "first": first,
           "recurring": recurring, "version": event.rule_version, "created": event.created_at,
           "available": event.created_at + timedelta(hours=terms.hold_hours)})
    notify(db, parent, f"qualified:{purchase.id}", "A referral completed a qualifying purchase")


def summary(db, owner):
    row = db.execute(text("""
        SELECT coalesce(sum(first_kobo+recurring_kobo) FILTER (WHERE payable_journal IS NULL AND reversed_at IS NULL),0) AS pending,
          coalesce(sum(first_kobo+recurring_kobo) FILTER (WHERE payable_journal IS NOT NULL),0) AS lifetime,
          coalesce(sum(reclaimed_kobo),0) AS reclaimed,
          count(DISTINCT referred) FILTER (WHERE reversed_at IS NULL) AS qualified
        FROM referral_rewards WHERE referrer=:owner
    """), {"owner": owner}).one()
    transferred = db.scalar(text("SELECT coalesce(sum(amount_kobo),0) FROM referral_transfers WHERE user_id=:owner"), {"owner": owner})
    invited = db.scalar(text("SELECT count(*) FROM referral_profiles WHERE parent_id=:owner"), {"owner": owner})
    recovery = db.scalar(text("SELECT coalesce(sum(amount_kobo),0) FROM referral_recovery WHERE user_id=:owner"), {"owner": owner})
    return {"pending_kobo": int(row.pending), "available_kobo": int(row.lifetime - row.reclaimed - transferred),
            "lifetime_kobo": int(row.lifetime), "transferred_kobo": int(transferred),
            "recovery_kobo": int(recovery), "invited": invited, "qualified": row.qualified,
            "pending_referrals": invited - row.qualified}


def reverse_reward(db, row):
    amount = row.first_kobo + row.recurring_kobo
    reclaimed = min(amount, summary(db, row.referrer)["available_kobo"]) if row.payable_journal else 0
    reference = None
    if reclaimed:
        reference = f"referral-reverse-{row.purchase_id}"
        post_journal(db, reference=reference, kind="referral_reversal", description="Utility commission reversal",
                     entries={"referral_payable": reclaimed, "company_expense": -reclaimed,
                              "treasury": reclaimed, "referral_reserve": -reclaimed})
    if row.payable_journal and reclaimed < amount:
        db.execute(text("""
            INSERT INTO referral_recovery(purchase_id,user_id,amount_kobo) VALUES (:id,:owner,:amount)
        """), {"id": row.purchase_id, "owner": row.referrer, "amount": amount - reclaimed})
    db.execute(text("""
        UPDATE referral_rewards SET reversed_at=now(), reversal_journal=:ref, reclaimed_kobo=:amount
        WHERE purchase_id=:id
    """), {"id": row.purchase_id, "ref": reference, "amount": reclaimed})
    notify(db, row.referrer, f"reverse:{row.purchase_id}", "Referral commission reversed")


def process_rewards(db, limit=25):
    """Called in a dedicated transaction by the reconciliation worker."""
    if not monetary_enabled():
        return 0
    lock_referrals(db)
    events = db.execute(text("""
        SELECT purchase_id,rule_version,created_at FROM referral_events WHERE NOT processed
        ORDER BY created_at,purchase_id LIMIT :limit
    """), {"limit": limit}).all()
    for event in events:
        calculate_reward(db, event)
        db.execute(text("UPDATE referral_events SET processed=true WHERE purchase_id=:id"),
                   {"id": event.purchase_id})
    reversals = db.execute(text("""
        SELECT r.* FROM referral_rewards r JOIN finance_journals j
          ON j.reference='utility-' || r.purchase_id::text || '-reversal'
        WHERE r.reversed_at IS NULL ORDER BY r.created_at,r.purchase_id LIMIT :limit
    """), {"limit": limit}).all()
    candidates = db.execute(text("""
        SELECT r.* FROM referral_rewards r JOIN users u ON u.id=r.referrer
        WHERE r.payable_journal IS NULL AND r.reversed_at IS NULL AND r.available_at <= now() AND u.is_active
          AND NOT EXISTS (SELECT 1 FROM finance_journals WHERE reference='utility-' || r.purchase_id::text || '-reversal')
        ORDER BY r.available_at,r.purchase_id LIMIT :limit
    """), {"limit": limit}).all()
    if not candidates and not reversals:
        return len(events)
    lock_accounts(db, {"company_expense", "treasury", "referral_reserve", "referral_payable"})
    for row in reversals:
        reverse_reward(db, row)
    for row in candidates:
        amount = row.first_kobo + row.recurring_kobo
        if balances(db, accounts={"treasury"}).get("treasury", 0) < amount:
            break
        reference = f"referral-payable-{row.purchase_id}"
        post_journal(db, reference=reference, kind="referral_expense", category="referral",
                     description="Funded referral commission payable",
                     entries={"company_expense": amount, "referral_payable": -amount,
                              "treasury": -amount, "referral_reserve": amount})
        db.execute(text("UPDATE referral_rewards SET payable_journal=:ref WHERE purchase_id=:id"),
                   {"ref": reference, "id": row.purchase_id})
        notify(db, row.referrer, f"payable:{row.purchase_id}", "Referral commission available")
    return len(events)


def transfer(db, user, amount, pin, key):
    if not monetary_enabled():
        raise HTTPException(503, "Referral transfers are disabled.")
    check_transaction_pin(db, user, pin)
    wallet_id = db.scalar(select(Wallet.id).where(Wallet.user_id == user.id, Wallet.currency == "NGN").with_for_update())
    ensure_spendable(db, wallet_id)
    lock_referrals(db)
    params = {"owner": user.id, "key": key, "amount": amount}
    previous = db.execute(text("""
        SELECT reference, amount_kobo, wallet_transaction, created_at FROM referral_transfers
        WHERE user_id=:owner AND key=:key
    """), params).mappings().first()
    if previous:
        if previous["amount_kobo"] != amount:
            raise HTTPException(409, "Idempotency key is already in use.")
        return dict(previous)
    _, terms = rule(db)
    totals = summary(db, user.id)
    if totals["recovery_kobo"] or db.scalar(text("""
        SELECT EXISTS (SELECT 1 FROM referral_rewards r JOIN finance_journals j
          ON j.reference='utility-' || r.purchase_id::text || '-reversal'
          WHERE r.referrer=:owner AND r.reversed_at IS NULL)
    """), params):
        raise HTTPException(409, "Referral earnings are under recovery review.")
    if amount < terms.minimum_transfer_kobo or amount > totals["available_kobo"]:
        raise HTTPException(422, "Transfer is below the minimum or exceeds available referral earnings.")
    reference = f"referral-transfer-{uuid4()}"
    tx = WalletService.credit(db, wallet_id=wallet_id, amount=Decimal(amount).scaleb(-2),
                              reference=reference, provider="referrals", transaction_type="referral_transfer")
    db.flush()
    post_journal(db, reference=reference, kind="referral_transfer", description="Referral earnings to NGN wallet",
                 entries={"referral_payable": amount, "customer_liability": -amount,
                          "restricted_funds": amount, "referral_reserve": -amount})
    receipt = db.execute(text("""
        INSERT INTO referral_transfers(user_id,key,amount_kobo,reference,wallet_transaction)
        VALUES (:owner,:key,:amount,:reference,:tx)
        RETURNING reference, amount_kobo, wallet_transaction, created_at
    """), {**params, "reference": reference, "tx": tx.id}).mappings().one()
    notify(db, user.id, reference, "Referral earnings transferred")
    return dict(receipt)
