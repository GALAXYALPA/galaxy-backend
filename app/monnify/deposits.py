from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.bytid import lock_user
from app.auth.ngn import has_ngn_eligibility
from app.models.monnify_account import MonnifyAccount
from app.models.monnify_deposit import MonnifyDeposit
from app.models.transaction import Transaction
from app.models.wallet import Wallet
from app.monnify.client import MonnifyClient
from app.wallet.service import WalletService


@dataclass(frozen=True)
class Payment:
    reference: str
    account_reference: str
    amount: Decimal


def read_payment(data: dict, error_status: int) -> Payment:
    try:
        reference = data["transactionReference"]
        account_reference = data["product"]["reference"]
        amount = Decimal(str(data["amountPaid"]))
        if (
            not isinstance(reference, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_|.:-]{0,99}", reference)
            or not isinstance(account_reference, str) or not 0 < len(account_reference) <= 100
            or data.get("currency") != "NGN"
            or not amount.is_finite() or not 0 < amount < Decimal("1e18")
            or amount != amount.quantize(Decimal("0.01"))
        ):
            raise ValueError
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise HTTPException(error_status, "Invalid Monnify payment details.") from None
    return Payment(reference, account_reference, amount)


def verified_payment(reference: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_|.:-]{0,99}", reference):
        raise HTTPException(400, "Invalid Monnify transaction reference.")
    try:
        result = MonnifyClient().get(f"/api/v2/transactions/{quote(reference, safe='')}")
        data = result["responseBody"]
        if (
            result.get("requestSuccessful") is True
            and isinstance(data, dict)
            and data.get("transactionReference") == reference
            and isinstance(data.get("product"), dict)
            and data["product"].get("type") == "RESERVED_ACCOUNT"
        ):
            return data
    except (RuntimeError, KeyError, ValueError, TypeError):
        pass
    raise HTTPException(502, "Unable to verify this payment with Monnify.")


def lock_deposit(db: Session, reference: str) -> MonnifyDeposit | None:
    return db.scalar(
        select(MonnifyDeposit).where(MonnifyDeposit.reference == reference)
        .with_for_update().execution_options(populate_existing=True)
    )


def record_payment(db: Session, payment: Payment) -> MonnifyDeposit:
    account = db.scalar(
        select(MonnifyAccount).where(MonnifyAccount.account_reference == payment.account_reference)
    )
    if account is None or account.currency != "NGN":
        raise HTTPException(409, "No matching NGN reserved account.")
    db.execute(insert(MonnifyDeposit).values(
        reference=payment.reference, account_id=account.id, amount=payment.amount,
        currency="NGN", status="held",
    ).on_conflict_do_nothing(index_elements=[MonnifyDeposit.reference]))
    deposit = lock_deposit(db, payment.reference)
    if deposit.account_id != account.id or deposit.amount != payment.amount:
        raise HTTPException(409, "Payment conflicts with an existing deposit.")
    if deposit.status == "held":
        link_historical_credit(db, deposit, account)
    return deposit


def link_historical_credit(
    db: Session, deposit: MonnifyDeposit, account: MonnifyAccount,
) -> bool:
    historical = db.scalar(select(Transaction).where(Transaction.reference == deposit.reference))
    if historical is None:
        return False
    if (
        historical.wallet_id == account.wallet_id and historical.provider == "monnify"
        and historical.transaction_type == "deposit" and historical.direction == "credit"
        and historical.status == "completed" and historical.currency == deposit.currency
        and historical.amount == deposit.amount
    ):
        deposit.status = "released"
        deposit.transaction_id = historical.id
        deposit.released_at = historical.created_at
    return True


def check_deposit_mapping(data: dict, deposit: MonnifyDeposit, account: MonnifyAccount) -> None:
    if data["product"].get("reference") != account.account_reference or data.get("currency") != deposit.currency:
        raise HTTPException(409, "Provider payment does not match the hold.")



def release_deposit(
    db: Session, reference: str, *, customer_id: UUID | None = None, compliance: bool = False,
) -> MonnifyDeposit:
    deposit = lock_deposit(db, reference)
    account = db.get(MonnifyAccount, deposit.account_id) if deposit else None
    if account is None or (customer_id is not None and account.user_id != customer_id):
        raise HTTPException(404, "Deposit not found.")
    if deposit.status != "held":
        return deposit

    active = lock_user(db, account.user_id)
    if not compliance and (not active or not has_ngn_eligibility(db, account.user_id)):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    if not compliance and account.status.upper() != "ACTIVE":
        raise HTTPException(409, "The reserved account requires compliance review.")
    if link_historical_credit(db, deposit, account):
        if deposit.status != "released":
            raise HTTPException(409, "Payment conflicts with an existing ledger entry.")
        return deposit
    data = verified_payment(reference)
    check_deposit_mapping(data, deposit, account)
    if data.get("paymentStatus") == "REVERSED":
        deposit.status = "reversed"
        return deposit
    if data.get("paymentStatus") not in ("PAID", "OVERPAID"):
        raise HTTPException(409, "Provider payment is not confirmed.")
    if read_payment(data, 502).amount != deposit.amount:
        raise HTTPException(409, "Provider amount does not match the hold.")

    wallet = db.scalar(
        select(Wallet).where(Wallet.id == account.wallet_id).with_for_update()
    )
    if (
        wallet is None or wallet.user_id != account.user_id or wallet.currency != deposit.currency
        or wallet.status.lower() != "active"
    ):
        raise HTTPException(409, "The deposit wallet cannot receive funds.")

    transaction = WalletService.credit(
        db, wallet_id=wallet.id, amount=deposit.amount, reference=deposit.reference,
        transaction_type="deposit", provider="monnify",
        description="Monnify bank transfer deposit",
    )
    db.flush()
    deposit.transaction_id = transaction.id
    deposit.status = "released"
    deposit.released_at = datetime.now(timezone.utc)
    return deposit


def deposit_summary(deposit: MonnifyDeposit) -> dict:
    return {
        "reference": deposit.reference,
        "amount": str(deposit.amount),
        "currency": deposit.currency,
        "status": deposit.status,
        "transaction_id": deposit.transaction_id,
        "created_at": deposit.created_at,
        "released_at": deposit.released_at,
    }
