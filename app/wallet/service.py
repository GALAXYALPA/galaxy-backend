import uuid
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.paystack import PaystackDeposit
from app.models.paystack_withdrawal import PaystackWithdrawal
from app.models.transaction import Transaction
from app.models.wallet import Wallet


def ensure_spendable(db: Session, wallet_id: uuid.UUID) -> None:
    review = db.scalar(select(PaystackDeposit.reference).where(
        PaystackDeposit.wallet_id == wallet_id,
        PaystackDeposit.mode == "live", PaystackDeposit.review.is_(True),
    ).limit(1))
    conflict = db.scalar(select(PaystackWithdrawal.reference).join(
        Transaction, Transaction.id == PaystackWithdrawal.transaction_id,
    ).where(Transaction.wallet_id == wallet_id, PaystackWithdrawal.status == "conflict").limit(1))
    if review is not None or conflict is not None:
        raise HTTPException(409, "Wallet spending is restricted pending payment review.")


class WalletService:

    @staticmethod
    def credit(
        db: Session,
        *,
        wallet_id: uuid.UUID,
        amount: Decimal,
        reference: str,
        transaction_type: str = "deposit",
        provider: str | None = None,
        provider_reference: str | None = None,
        description: str | None = None,
    ) -> Transaction:

        if amount <= Decimal("0.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Amount must be greater than zero.",
            )

        wallet = db.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if not wallet:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Wallet not found.",
            )

        balance_before = wallet.balance
        balance_after = balance_before + amount

        wallet.balance = balance_after

        transaction = Transaction(
            id=uuid.uuid4(),
            wallet_id=wallet.id,
            reference=reference,
            transaction_type=transaction_type,
            direction="credit",
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            currency=wallet.currency,
            status="completed",
            provider=provider,
            provider_reference=provider_reference,
            description=description,
        )

        db.add(transaction)

        return transaction

    @staticmethod
    def debit(
        db: Session,
        *,
        wallet_id: uuid.UUID,
        amount: Decimal,
        reference: str,
        transaction_type: str = "withdrawal",
        provider: str | None = None,
        provider_reference: str | None = None,
        description: str | None = None,
        compliance_adjustment: bool = False,
    ) -> Transaction:

        if amount <= Decimal("0.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Amount must be greater than zero.",
            )

        wallet = db.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if not wallet:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Wallet not found.",
            )

        if not compliance_adjustment:
            ensure_spendable(db, wallet_id)
        balance_before = wallet.balance

        if balance_before < amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient wallet balance.",
            )

        balance_after = balance_before - amount

        wallet.balance = balance_after

        transaction = Transaction(
            id=uuid.uuid4(),
            wallet_id=wallet.id,
            reference=reference,
            transaction_type=transaction_type,
            direction="debit",
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            currency=wallet.currency,
            status="completed",
            provider=provider,
            provider_reference=provider_reference,
            description=description,
        )

        db.add(transaction)

        return transaction

    @staticmethod
    def reserve_for_withdrawal(
        db: Session,
        *,
        wallet_id: uuid.UUID,
        amount: Decimal,
        reference: str,
        provider: str = "monnify",
        provider_reference: str | None = None,
        description: str | None = None,
    ) -> Transaction:

        if amount <= Decimal("0.00"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Amount must be greater than zero.",
            )

        wallet = db.scalar(
            select(Wallet)
            .where(Wallet.id == wallet_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if not wallet:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Wallet not found.",
            )

        if wallet.status.lower() != "active":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Wallet is not active.",
            )

        ensure_spendable(db, wallet_id)
        balance_before = wallet.balance

        if balance_before < amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient wallet balance.",
            )

        balance_after = balance_before - amount

        wallet.balance = balance_after

        transaction = Transaction(
            id=uuid.uuid4(),
            wallet_id=wallet.id,
            reference=reference,
            transaction_type="withdrawal",
            direction="debit",
            amount=amount,
            balance_before=balance_before,
            balance_after=balance_after,
            currency=wallet.currency,
            status="pending",
            provider=provider,
            provider_reference=provider_reference,
            description=description
            or "Withdrawal initiated.",
        )

        db.add(transaction)

        return transaction

    @staticmethod
    def refund_withdrawal(db: Session, *, transaction: Transaction, description: str) -> Transaction:
        original = db.get(Transaction, transaction.id, with_for_update=True)
        if (
            original is None or original.transaction_type != "withdrawal" or original.direction != "debit"
            or original.status not in ("failed", "reversed")
        ):
            raise HTTPException(409, "Withdrawal has no confirmed refundable outcome.")
        reference = f"withdrawal-refund-{original.id}"
        existing = db.scalar(select(Transaction).where(Transaction.reference == reference))
        if existing is None and original.provider == "monnify":
            matches = db.scalars(select(Transaction).where(
                Transaction.wallet_id == original.wallet_id, Transaction.provider == "monnify",
                Transaction.direction == "credit", Transaction.transaction_type == "withdrawal_refund",
                Transaction.provider_reference == original.reference,
            )).all()
            if len(matches) > 1 or (matches and matches[0].amount != original.amount):
                raise HTTPException(409, "Historical withdrawal refund requires ledger review.")
            if matches:
                existing = matches[0]
        if existing is not None:
            return existing
        return WalletService.credit(
            db, wallet_id=original.wallet_id, amount=original.amount, reference=reference,
            transaction_type="withdrawal_refund", provider=original.provider,
            provider_reference=original.reference, description=description,
        )

    @staticmethod
    def get_transactions(
        db: Session,
        *,
        wallet_id: uuid.UUID,
    ) -> list[Transaction]:

        wallet = db.scalar(
            select(Wallet).where(Wallet.id == wallet_id)
        )

        if not wallet:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Wallet not found.",
            )

        return list(
            db.scalars(
                select(Transaction)
                .where(Transaction.wallet_id == wallet_id)
                .order_by(Transaction.created_at.desc())
            ).all()
        )