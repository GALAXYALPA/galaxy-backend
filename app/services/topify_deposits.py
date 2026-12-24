"""Topify sandbox account ownership and authoritative deposit reconciliation."""
import hashlib
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.auth.ngn import has_ngn_eligibility
from app.bytid import lock_user
from app.core.config import settings
from app.models.topify import TopifyDeposit, TopifyVirtualAccount
from app.models.user import User
from app.models.wallet import Wallet
from app.services.topify import IDENTIFIER, TopifyClient
from app.wallet.service import WalletService


BANK_PROVIDERS = {"20946": "palmpay", "30901": "moniepoint", "20897": "9psb"}


def sandbox_ready() -> bool:
    key = settings.TOPIFY_SECRET_KEY.get_secret_value()
    configured = [value.strip() for value in settings.TOPIFY_BANK_CODES.split(",") if value.strip()]
    return bool(settings.TOPIFY_SANDBOX_ENABLED and key.startswith("sk_test_")
                and settings.TOPIFY_BUSINESS_ID.strip()
                and configured and all(value in BANK_PROVIDERS for value in configured))


def _isolated_test_credit_database(db: Session) -> bool:
    if not settings.TOPIFY_TEST_WALLET_CREDIT_ENABLED or settings.ALPA_HOSTED_SECURITY:
        return False
    try:
        url = make_url(db.get_bind().url)
    except (AttributeError, TypeError, ValueError):
        return False
    return url.get_backend_name() == "postgresql" and url.host in {"127.0.0.1", "localhost"} \
        and bool(url.database and url.database.startswith("phase2_test_"))


def provision_accounts(db: Session, user: User) -> list[TopifyVirtualAccount]:
    if not sandbox_ready():
        raise HTTPException(503, "Topify sandbox account provisioning is not configured.")
    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    if not lock_user(db, user.id):
        raise HTTPException(403, "Customer account is inactive.")
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user.id, Wallet.currency == "NGN"))
    if not wallet or wallet.status.lower() != "active":
        raise HTTPException(409, "NGN wallet unavailable.")
    existing = db.scalars(select(TopifyVirtualAccount).where(
        TopifyVirtualAccount.user_id == user.id, TopifyVirtualAccount.mode == "test",
    ).order_by(TopifyVirtualAccount.bank_code)).all()
    configured_codes = [value.strip() for value in settings.TOPIFY_BANK_CODES.split(",") if value.strip()]
    existing_codes = {row.bank_code for row in existing if row.status == "active"}
    missing = [code for code in configured_codes if code not in existing_codes]
    if not missing:
        return existing
    if not user.first_name or not user.last_name or not user.phone:
        raise HTTPException(409, "A verified customer name and phone are required by the provider.")
    data = TopifyClient().reserve(
        email=user.email, name=f"{user.first_name} {user.last_name}".strip(), phone=user.phone,
        business_id=settings.TOPIFY_BUSINESS_ID.strip(), bank_codes=missing,
    )
    customer = data.get("customer") if isinstance(data, dict) else None
    accounts = data.get("accounts") if isinstance(data, dict) else None
    customer_code = customer.get("customer_code") if isinstance(customer, dict) else None
    customer_email = customer.get("email") if isinstance(customer, dict) else None
    if (not isinstance(customer_code, str) or not IDENTIFIER.fullmatch(customer_code)
            or not isinstance(customer_email, str) or customer_email.casefold() != user.email.casefold()
            or not isinstance(accounts, list)):
        raise HTTPException(502, "Topify returned an account response that requires review.")
    saved = list(existing)
    for item in accounts:
        if not isinstance(item, dict):
            continue
        provider = item.get("provider")
        code = next((candidate for candidate, name in BANK_PROVIDERS.items() if name == provider), None)
        number = item.get("account_number")
        bank = item.get("bank_name")
        account_name = item.get("account_name")
        active = item.get("is_active")
        if code not in missing or type(active) is not bool or not active:
            continue
        if (not isinstance(number, str) or not number.isdigit() or not 8 <= len(number) <= 12
                or not isinstance(bank, str) or not bank.strip()
                or not isinstance(account_name, str) or not account_name.strip()):
            raise HTTPException(502, "Topify returned an invalid account record requiring review.")
        row = TopifyVirtualAccount(
            user_id=user.id, wallet_id=wallet.id, mode="test", customer_code=customer_code,
            bank_code=code, provider=provider, account_number=number,
            bank_name=bank[:150], account_name=account_name[:255], status="active",
        )
        db.add(row)
        saved.append(row)
    if not any(row.bank_code in missing for row in saved):
        raise HTTPException(409, "Topify did not assign a configured account. No account was recorded.")
    db.flush()
    return saved


def account_view(row: TopifyVirtualAccount) -> dict:
    return {"provider": "topify", "mode": row.mode, "bank_code": row.bank_code,
            "bank_name": row.bank_name, "account_name": row.account_name,
            "account_number": row.account_number, "status": row.status}


def capture_verified_webhook(db: Session, *, fingerprint: str, data: dict) -> TopifyDeposit:
    reference = data.get("reference")
    amount, fee = data.get("amount"), data.get("fee")
    customer = data.get("customer")
    account = data.get("virtual_account")
    customer_code = customer.get("customer_code") if isinstance(customer, dict) else None
    account_number = account.get("account_number") if isinstance(account, dict) else None
    provider_reference = data.get("provider_reference")
    if (not isinstance(reference, str) or not IDENTIFIER.fullmatch(reference)
            or type(amount) is not int or type(fee) is not int or not 0 < fee <= amount <= 10**15
            or data.get("currency") != "NGN" or data.get("status") != "success"
            or not isinstance(customer_code, str) or not IDENTIFIER.fullmatch(customer_code)
            or not isinstance(account_number, str) or not account_number.isdigit()
            or not isinstance(provider_reference, str) or not IDENTIFIER.fullmatch(provider_reference)):
        raise HTTPException(422, "Topify charge fields require review.")
    account_row = db.scalar(select(TopifyVirtualAccount).where(
        TopifyVirtualAccount.mode == "test", TopifyVirtualAccount.customer_code == customer_code,
        TopifyVirtualAccount.account_number == account_number, TopifyVirtualAccount.status == "active",
    ))
    row = db.scalar(select(TopifyDeposit).where(TopifyDeposit.reference == reference)
                    .with_for_update().execution_options(populate_existing=True))
    desired = (amount, fee, customer_code, account_number, provider_reference)
    if row is None:
        row = TopifyDeposit(
            reference=reference, mode="test", user_id=account_row.user_id if account_row else None,
            wallet_id=account_row.wallet_id if account_row else None,
            customer_code=customer_code, account_number=account_number,
            provider_reference=provider_reference, amount_kobo=amount, fee_kobo=fee,
            fingerprint=fingerprint, status="pending_verification" if account_row else "unknown_account",
        )
        db.add(row)
        db.flush()
        return row
    current = (row.amount_kobo, row.fee_kobo, row.customer_code, row.account_number, row.provider_reference)
    if current != desired or (account_row and (row.user_id, row.wallet_id) != (account_row.user_id, account_row.wallet_id)):
        row.status = "review_required"
        return row
    if row.status == "unknown_account" and account_row:
        row.user_id, row.wallet_id = account_row.user_id, account_row.wallet_id
        row.status = "pending_verification"
    return row


def reconcile_one(db: Session, reference: str) -> TopifyDeposit | None:
    row = db.scalar(select(TopifyDeposit).where(TopifyDeposit.reference == reference)
                    .with_for_update().execution_options(populate_existing=True))
    if row is None:
        return None
    if row.status in {"credited", "failed", "review_required"}:
        return row
    if row.status == "unknown_account" and row.customer_code and row.account_number:
        account = db.scalar(select(TopifyVirtualAccount).where(
            TopifyVirtualAccount.mode == "test", TopifyVirtualAccount.customer_code == row.customer_code,
            TopifyVirtualAccount.account_number == row.account_number, TopifyVirtualAccount.status == "active",
        ))
        if account is None:
            return row
        row.user_id, row.wallet_id, row.status = account.user_id, account.wallet_id, "pending_verification"
    row.attempts += 1
    row.checked_at = datetime.now(timezone.utc)
    try:
        data = TopifyClient().verify(row.reference)
    except HTTPException:
        row.next_attempt = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 30 * (2 ** min(row.attempts, 7))))
        return row
    if not isinstance(data, dict) or data.get("reference") != row.reference:
        row.status = "review_required"
        return row
    if (data.get("provider_reference") is not None
            and data.get("provider_reference") != row.provider_reference):
        row.status = "review_required"
        return row
    amount, fee, state = data.get("amount"), data.get("fee"), data.get("status")
    if type(amount) is not int or type(fee) is not int or (amount, fee) != (row.amount_kobo, row.fee_kobo):
        row.status = "review_required"
        return row
    if state in {"failed", "reversed"}:
        row.status = "failed"
        return row
    if state != "success":
        row.next_attempt = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 30 * (2 ** min(row.attempts, 7))))
        return row
    if row.user_id is None or row.wallet_id is None:
        row.status = "unknown_account"
        return row
    account = db.scalar(select(TopifyVirtualAccount).where(
        TopifyVirtualAccount.user_id == row.user_id,
        TopifyVirtualAccount.account_number == row.account_number,
        TopifyVirtualAccount.customer_code == row.customer_code,
        TopifyVirtualAccount.status == "active",
    ).with_for_update())
    if account is None or account.wallet_id != row.wallet_id:
        row.status = "review_required"
        return row
    if not _isolated_test_credit_database(db) or not has_ngn_eligibility(db, row.user_id):
        row.status = "verified_hold"
        return row
    wallet = db.scalar(select(Wallet).where(Wallet.id == row.wallet_id).with_for_update())
    if wallet is None or wallet.status.lower() != "active":
        row.status = "verified_hold"
        return row
    token = hashlib.sha256(row.reference.encode()).hexdigest()[:48]
    transaction = WalletService.credit(
        db, wallet_id=wallet.id, amount=Decimal(row.amount_kobo - row.fee_kobo).scaleb(-2),
        reference=f"TP-TEST-{token}", transaction_type="deposit", provider="topify_test",
        provider_reference=row.reference, description="Isolated Topify sandbox deposit",
    )
    db.flush()
    row.transaction_id = transaction.id
    row.status = "credited"
    return row
