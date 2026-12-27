from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import logging
import re
from uuid import UUID, uuid4

import jwt
from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.auth.transaction_pin import check_transaction_pin
from app.bytid import lock_user
from app.auth.ngn import has_ngn_eligibility, ngn_approval
from app.core.config import settings
from app.models.paystack_withdrawal import PaystackWithdrawal, TransactionPinAttempts
from app.models.transaction import Transaction
from app.models.user import User
from app.paystack.banks import resolve
from app.paystack.beneficiaries import (
    beneficiary_ineligibility_reason,
    bind_recipient,
    eligible_recipient,
    get_beneficiary,
    withdrawals_enabled,
)
from app.paystack.client import PaystackDefinitiveRejection, api, enabled
from app.paystack.customers import provider_id
from app.paystack.deposits import ngn_wallet
from app.wallet.service import WalletService, ensure_spendable


logger = logging.getLogger(__name__)


TRANSFER_REFERENCE = re.compile(r"wd-[a-f0-9]{32}")
TRANSFER_CODE = re.compile(r"TRF_[A-Za-z0-9]{1,90}")
TRANSFER_EVENTS = {"transfer.success", "transfer.failed", "transfer.reversed"}
MAX_AUTOMATIC_RECONCILIATION_ATTEMPTS = 8
STATES = {
    "pending": "pending", "otp": "approval_required", "received": "approval_required",
    "abandoned": "provider_review", "blocked": "provider_review", "rejected": "provider_review",
    "success": "completed", "failed": "failed", "reversed": "reversed",
}


def summary(row: PaystackWithdrawal, beneficiary=None) -> dict:
    result = {
        "reference": row.reference, "beneficiary_id": row.beneficiary_id,
        "amount_kobo": row.amount_kobo, "fee_kobo": row.fee_kobo,
        "total_debit_kobo": row.amount_kobo + row.fee_kobo, "currency": "NGN",
        "status": row.status, "transaction_id": row.transaction_id,
        "refund_transaction_id": row.refund_id, "created_at": row.created_at,
    }
    if beneficiary is not None:
        result.update({
            "recipient_name": beneficiary.account_name,
            "bank_name": beneficiary.bank_name,
            "account_last4": beneficiary.account_number[-4:],
        })
    return result


def lock_merchant_liquidity(db: Session) -> None:
    """Serialize payout reservations across backend workers on PostgreSQL."""
    if db.get_bind().dialect.name != "postgresql":
        raise HTTPException(503, "Withdrawal liquidity checks require PostgreSQL locking.")
    db.execute(select(func.pg_advisory_xact_lock(1095510081, 1)))


def paystack_ngn_balance_kobo() -> int:
    data = api("GET", "/balance", retry_safe=True)
    if not isinstance(data, list):
        raise HTTPException(503, "Paystack merchant liquidity could not be verified.")
    balances = [item for item in data if isinstance(item, dict) and item.get("currency") == "NGN"]
    if len(balances) != 1 or type(balances[0].get("balance")) is not int or balances[0]["balance"] < 0:
        raise HTTPException(503, "Paystack merchant liquidity could not be verified.")
    return balances[0]["balance"]


def assert_merchant_liquidity(
    db: Session, *, amount_kobo: int, include_reference: str | None = None,
) -> int:
    """Require available Paystack funds plus a configured all-in charge reserve.

    Queued and unknown transfers stay reserved because their provider outcome can
    be ambiguous. The configured reserve must cover every applicable fee/tax.
    """
    reserve_fee = settings.PAYSTACK_WITHDRAWAL_PROVIDER_RESERVE_KOBO
    if reserve_fee is None:
        raise HTTPException(503, "Paystack transfer charge reserve is not configured.")
    balance = paystack_ngn_balance_kobo()
    pending = db.scalars(select(PaystackWithdrawal.amount_kobo).where(
        PaystackWithdrawal.status.in_(("queued", "unknown", "provider_review")),
        PaystackWithdrawal.reference != (include_reference or ""),
    )).all()
    required = sum(int(value) + reserve_fee for value in pending) + amount_kobo + reserve_fee
    if balance < required:
        logger.warning("Paystack withdrawal liquidity preflight denied balance_kobo=%s required_kobo=%s",
                       balance, required)
        raise HTTPException(503, "Paystack merchant liquidity is insufficient for this withdrawal.")
    return balance


QUOTE_AUDIENCE = "alpa-paystack-withdrawal-quote"


def withdrawal_terms() -> dict:
    minimum = settings.PAYSTACK_WITHDRAWAL_MIN_KOBO
    maximum = settings.PAYSTACK_WITHDRAWAL_MAX_KOBO
    daily = settings.PAYSTACK_WITHDRAWAL_DAILY_KOBO
    fee = settings.PAYSTACK_WITHDRAWAL_FEE_KOBO
    if None in (minimum, maximum, daily, fee) or not 100 <= minimum <= maximum <= daily:
        raise HTTPException(503, "Paystack withdrawal limits or fee are not configured.")
    return {"minimum_kobo": minimum, "maximum_kobo": maximum, "daily_limit_kobo": daily, "fee_kobo": fee}


def daily_usage(db: Session, user_id: UUID, start: datetime) -> int:
    return db.scalar(select(func.coalesce(func.sum(PaystackWithdrawal.amount_kobo), 0)).where(
        PaystackWithdrawal.user_id == user_id, PaystackWithdrawal.created_at >= start,
    ))


def quote_key() -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), QUOTE_AUDIENCE.encode(), hashlib.sha256).digest()


def quote_terms(user: User, beneficiary, amount: int, terms: dict) -> dict:
    return {
        "user": str(user.id), "beneficiary": str(beneficiary.id), "amount": amount, "terms": terms,
        "approval": str(beneficiary.ngn_approval_id), "recipient": beneficiary.recipient_id,
        "pin_version": hmac.new(quote_key(), (user.transaction_pin_hash or "").encode(), hashlib.sha256).hexdigest(),
    }


def withdrawal_quote(db: Session, user: User, beneficiary_id: UUID, amount: int) -> dict:
    beneficiary = get_beneficiary(db, beneficiary_id, user.id)
    now = datetime.now(timezone.utc)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    reasons = []
    terms = dict.fromkeys(("minimum_kobo", "maximum_kobo", "daily_limit_kobo", "fee_kobo"))
    try:
        terms = withdrawal_terms()
    except HTTPException:
        reasons.append("configuration_unavailable")
    try:
        withdrawals_enabled()
    except HTTPException:
        reasons.append("withdrawals_disabled")
    approved = has_ngn_eligibility(db, user.id)
    if not approved:
        reasons.append("ngn_eligibility_required")
    beneficiary_reason = beneficiary_ineligibility_reason(beneficiary, ngn_approval(db, user.id))
    beneficiary_eligible = beneficiary_reason is None
    if approved:
        try:
            eligible_recipient(db, beneficiary)
        except HTTPException:
            beneficiary_eligible = False
    if not beneficiary_eligible:
        reasons.append(beneficiary_reason or "beneficiary_ineligible")
    if not user.transaction_pin_hash:
        reasons.append("pin_required")
    pin_attempts = db.get(TransactionPinAttempts, user.id)
    if pin_attempts and pin_attempts.blocked_until and pin_attempts.blocked_until > now:
        reasons.append("pin_locked")
    spendable = 0
    try:
        wallet = ngn_wallet(db, user.id)
        if wallet.status.lower() != "active":
            raise HTTPException(409)
        ensure_spendable(db, wallet.id)
        spendable = int(wallet.balance.scaleb(2))
    except HTTPException:
        reasons.append("wallet_unavailable")
    remaining = total = None
    if terms["fee_kobo"] is not None:
        total = amount + terms["fee_kobo"]
        remaining = max(0, terms["daily_limit_kobo"] - daily_usage(db, user.id, start))
        if not terms["minimum_kobo"] <= amount <= terms["maximum_kobo"]:
            reasons.append("amount_outside_limits")
        if amount > remaining:
            reasons.append("daily_limit_exceeded")
        if total > spendable and "wallet_unavailable" not in reasons:
            reasons.append("insufficient_balance")
    expiration = token = None
    if not reasons:
        expiration = min(now.replace(microsecond=0) + timedelta(minutes=5), start + timedelta(days=1))
        token = jwt.encode({
            "aud": QUOTE_AUDIENCE, "exp": expiration, "withdrawal": quote_terms(user, beneficiary, amount, terms),
        }, quote_key(), algorithm="HS256")
    return {
        "beneficiary_id": beneficiary.id, "currency": "NGN", "amount_kobo": amount, **terms,
        "total_debit_kobo": total, "daily_remaining_kobo": remaining,
        "available_spendable_balance_kobo": spendable, "beneficiary_eligible": beneficiary_eligible,
        "available": not reasons, "unavailable_reasons": reasons, "expires_at": expiration, "quote_token": token,
    }


def reserve(
    db: Session, user: User, key: str, beneficiary_id: UUID, amount: int, pin: str, quote_token: str | None,
) -> PaystackWithdrawal:
    withdrawals_enabled()
    check_transaction_pin(db, user, pin)
    existing = db.scalar(select(PaystackWithdrawal).where(
        PaystackWithdrawal.user_id == user.id, PaystackWithdrawal.idempotency_key == key,
    ))
    if existing is not None:
        if (existing.beneficiary_id, existing.amount_kobo) != (beneficiary_id, amount):
            raise HTTPException(409, "Idempotency key already used for a different withdrawal.")
        return existing

    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    terms = withdrawal_terms()
    fee = terms["fee_kobo"]
    if not terms["minimum_kobo"] <= amount <= terms["maximum_kobo"]:
        raise HTTPException(422, "Withdrawal amount is outside the configured limits.")
    beneficiary = get_beneficiary(db, beneficiary_id, user.id)
    eligible_recipient(db, beneficiary)
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if daily_usage(db, user.id, start) + amount > terms["daily_limit_kobo"]:
        raise HTTPException(422, "Daily Paystack withdrawal limit exceeded.")

    # This transaction-level advisory lock is held until the reservation is
    # committed, so separate workers cannot pass the same balance check.
    lock_merchant_liquidity(db)
    assert_merchant_liquidity(db, amount_kobo=amount)

    wallet = ngn_wallet(db, user.id, lock=True)
    if wallet.status.lower() != "active":
        raise HTTPException(400, "Wallet is not active.")
    ensure_spendable(db, wallet.id)
    if wallet.balance < Decimal(amount + fee).scaleb(-2):
        raise HTTPException(400, "Insufficient wallet balance.")
    try:
        claims = jwt.decode(quote_token or "", quote_key(), algorithms=["HS256"], audience=QUOTE_AUDIENCE,
                            options={"require": ["exp", "aud"]})
    except jwt.InvalidTokenError:
        raise HTTPException(409, "A current withdrawal quote is required.") from None
    if claims.get("withdrawal") != quote_terms(user, beneficiary, amount, terms):
        raise HTTPException(409, "Withdrawal quote terms have changed. Request a new quote.")
    validate_destination(beneficiary)
    reference = "wd-" + uuid4().hex
    debit = WalletService.reserve_for_withdrawal(
        db, wallet_id=wallet.id, amount=Decimal(amount + fee).scaleb(-2),
        reference=reference, provider="paystack", provider_reference=reference,
        description="Paystack withdrawal reservation",
    )
    db.flush()
    row = PaystackWithdrawal(
        reference=reference, user_id=user.id, beneficiary_id=beneficiary.id,
        recipient_code=beneficiary.recipient_code, recipient_id=beneficiary.recipient_id,
        idempotency_key=key, amount_kobo=amount, fee_kobo=fee, status="queued",
        transaction_id=debit.id,
    )
    db.add(row)
    return row


def lock_withdrawal(db: Session, reference: str) -> PaystackWithdrawal | None:
    owner = db.scalar(select(PaystackWithdrawal.user_id).where(PaystackWithdrawal.reference == reference))
    if owner is None:
        return None
    lock_user(db, owner)
    return db.get(PaystackWithdrawal, reference, populate_existing=True, with_for_update=True)


def preflight(db: Session, row: PaystackWithdrawal, *, verify_destination: bool = False) -> None:
    if not lock_user(db, row.user_id) or not has_ngn_eligibility(db, row.user_id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    beneficiary = get_beneficiary(db, row.beneficiary_id, row.user_id)
    eligible_recipient(db, beneficiary)
    if (beneficiary.recipient_code, beneficiary.recipient_id) != (row.recipient_code, row.recipient_id):
        raise HTTPException(409, "Withdrawal recipient mapping has changed.")
    wallet = ngn_wallet(db, row.user_id, lock=True)
    if wallet.status.lower() != "active":
        raise HTTPException(409, "Wallet is inactive.")
    ensure_spendable(db, wallet.id)
    if verify_destination:
        validate_destination(beneficiary)


def validate_destination(beneficiary) -> None:
    _, name = resolve(beneficiary.bank_code, beneficiary.account_number)
    if name != beneficiary.account_name:
        raise HTTPException(409, "Beneficiary name has changed. Ownership requires review.")
    recipient = api("GET", f"/transferrecipient/{beneficiary.recipient_code}")
    bind_recipient(beneficiary, recipient, expected_code=beneficiary.recipient_code)


def provider_fields(row: PaystackWithdrawal, data: dict, *, initiated: bool = False):
    if not isinstance(data, dict):
        raise HTTPException(502, "Invalid Paystack transfer response.")
    code = data.get("transfer_code")
    identifier = provider_id(data.get("id"))
    status = data.get("status")
    recipient = data.get("recipient")
    recipient_matches = (
        recipient.get("recipient_code") == row.recipient_code and provider_id(recipient.get("id")) == row.recipient_id
        if isinstance(recipient, dict) else initiated and provider_id(recipient) == row.recipient_id
    )
    if (
        data.get("domain") != "live" or data.get("reference") != row.reference or data.get("currency") != "NGN"
        or data.get("source") != "balance" or type(data.get("amount")) is not int or data["amount"] != row.amount_kobo
        or not recipient_matches or identifier is None or row.provider_id not in (None, identifier)
        or not isinstance(code, str) or not TRANSFER_CODE.fullmatch(code) or row.transfer_code not in (None, code)
        or not isinstance(status, str) or status not in STATES
    ):
        raise HTTPException(502, "Paystack did not confirm the transfer details.")
    return identifier, code, status


def dispatch(db: Session, reference: str, *, retry: bool = False) -> PaystackWithdrawal:
    withdrawals_enabled()
    row = lock_withdrawal(db, reference)
    if row is None:
        raise HTTPException(404, "Withdrawal not found.")
    if row.status != "queued" and not (
        retry and row.status in ("unknown", "provider_review") and row.provider_id is None
    ):
        return row
    preflight(db, row)
    lock_merchant_liquidity(db)
    assert_merchant_liquidity(db, amount_kobo=row.amount_kobo, include_reference=row.reference)
    # Commit the dispatch marker before the external POST. A restart verifies this
    # reference first; only an operator may retry an uncertain send with the same reference.
    row.status = "unknown"
    row.checked_at = datetime.now(timezone.utc)
    db.commit()
    logger.info("Paystack withdrawal dispatch started reference=%s", reference)
    row = lock_withdrawal(db, reference)
    if row.status != "unknown" or row.provider_id is not None:
        return row
    try:
        preflight(db, row, verify_destination=True)
        data = api("POST", "/transfer", json={
            "source": "balance", "amount": row.amount_kobo, "recipient": row.recipient_code,
            "reference": row.reference, "currency": "NGN",
        }, definitive_rejection=True)
        row.provider_id, row.transfer_code, row.provider_status = provider_fields(row, data, initiated=True)
        row.status = "approval_required" if row.provider_status in ("otp", "received") else "pending"
        logger.info("Paystack withdrawal dispatch accepted reference=%s status=%s", reference, row.provider_status)
    except PaystackDefinitiveRejection:
        row = lock_withdrawal(db, reference)
        row.status = "failed"
        row.provider_status = "failed"
        row.checked_at = datetime.now(timezone.utc)
        transaction = db.get(Transaction, row.transaction_id, populate_existing=True, with_for_update=True)
        transaction.status = "failed"
        refund = WalletService.refund_withdrawal(
            db, transaction=transaction, description="Paystack definitively rejected the withdrawal request",
        )
        db.flush()
        row.refund_id = refund.id
        logger.warning("Paystack withdrawal definitively rejected and refunded reference=%s", reference)
    except HTTPException:
        # An uncertain submission never credits the wallet back.
        logger.warning("Paystack withdrawal submission outcome ambiguous reference=%s", reference)
    db.commit()
    return row


def reconcile(db: Session, reference: str) -> tuple[PaystackWithdrawal | None, bool]:
    if enabled() != "live" or not TRANSFER_REFERENCE.fullmatch(reference):
        return None, False
    row = lock_withdrawal(db, reference)
    if row is None:
        return None, False
    now = datetime.now(timezone.utc)
    try:
        data = api("GET", f"/transfer/verify/{reference}", missing_ok=True, retry_safe=True)
    except HTTPException:
        row.checked_at = now
        if row.status in ("queued", "unknown", "pending", "approval_required"):
            row.reconciliation_attempts += 1
            if row.reconciliation_attempts >= MAX_AUTOMATIC_RECONCILIATION_ATTEMPTS:
                row.status = "provider_review"
        return row, False
    row.checked_at = now
    if row.status in ("queued", "unknown", "pending", "approval_required"):
        row.reconciliation_attempts += 1
    if data is None:
        if row.status in ("queued", "unknown", "pending", "approval_required") and (
            row.reconciliation_attempts >= MAX_AUTOMATIC_RECONCILIATION_ATTEMPTS
        ):
            # A series of 404s is still not proof of non-acceptance. Stop automatic
            # polling and move to audited operator investigation without refund.
            row.status = "provider_review"
        logger.info("Paystack withdrawal verification unresolved reference=%s attempts=%s status=%s",
                    reference, row.reconciliation_attempts, row.status)
        return row, False

    row.provider_id, row.transfer_code, verified = provider_fields(row, data)
    beneficiary = get_beneficiary(db, row.beneficiary_id, row.user_id)
    details = data["recipient"].get("details")
    if (
        not isinstance(details, dict) or details.get("account_number") != beneficiary.account_number
        or details.get("bank_code") != beneficiary.bank_code
    ):
        raise HTTPException(502, "Paystack did not confirm the withdrawal destination.")
    ngn_wallet(db, row.user_id, lock=True)
    previous = row.status
    row.provider_status = verified
    logger.info("Paystack withdrawal provider status confirmed reference=%s status=%s", reference, verified)
    if previous in ("failed", "reversed"):
        if verified == "success":
            row.status = "conflict"
        elif previous == "failed" and verified == "reversed":
            row.status = "reversed"
            transaction = db.get(Transaction, row.transaction_id, with_for_update=True)
            transaction.status = "reversed"
        return row, True
    if previous == "conflict":
        return row, True
    if previous == "completed" and verified != "reversed":
        if verified == "failed":
            row.status = "conflict"
        return row, True

    row.status = STATES[verified]
    transaction = db.get(Transaction, row.transaction_id, populate_existing=True, with_for_update=True)
    if verified in ("failed", "reversed"):
        transaction.status = row.status
        refund = WalletService.refund_withdrawal(
            db, transaction=transaction, description=f"Paystack withdrawal {verified}",
        )
        db.flush()
        row.refund_id = refund.id
    elif verified == "success":
        transaction.status = "completed"
    return row, True


def reconcile_withdrawals(db: Session, now: datetime, limit: int) -> int:
    candidates = db.scalars(select(PaystackWithdrawal).where(
        or_(
            PaystackWithdrawal.status.in_(("queued", "unknown", "pending", "approval_required"))
            & (PaystackWithdrawal.reconciliation_attempts < MAX_AUTOMATIC_RECONCILIATION_ATTEMPTS),
            (PaystackWithdrawal.status == "completed")
            & (PaystackWithdrawal.checked_at <= now - timedelta(days=1)),
        ),
    ).order_by(PaystackWithdrawal.checked_at.asc().nulls_first(), PaystackWithdrawal.created_at)
      .limit(min(1000, max(limit * 10, limit)))).all()
    refs = []
    for candidate in candidates:
        checked_at = candidate.checked_at
        if checked_at is not None and checked_at.tzinfo is None:
            checked_at = checked_at.replace(tzinfo=timezone.utc)
        if candidate.status == "completed":
            due = checked_at is not None and checked_at <= now - timedelta(days=1)
        elif candidate.status == "queued" and not settings.PAYSTACK_WITHDRAWALS_ENABLED:
            due = False
        else:
            backoff = timedelta(seconds=min(3600, 30 * (2 ** candidate.reconciliation_attempts)))
            due = checked_at is None or checked_at <= now - backoff
        if due:
            refs.append(candidate.reference)
        if len(refs) >= limit:
            break
    db.rollback()
    for reference in refs:
        try:
            row = db.get(PaystackWithdrawal, reference)
            if row.status == "queued" and settings.PAYSTACK_WITHDRAWALS_ENABLED:
                dispatch(db, reference)
            reconcile(db, reference)
            db.commit()
        except HTTPException:
            db.rollback()
            row = lock_withdrawal(db, reference)
            if row is not None:
                row.checked_at = now
            db.commit()
    return len(refs)
