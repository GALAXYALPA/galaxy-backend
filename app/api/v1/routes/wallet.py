from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.ngn import has_ngn_eligibility
from app.database.database import get_db
from app.models.monnify_account import MonnifyAccount
from app.models.monnify_deposit import MonnifyDeposit
from app.models.paystack import PaystackDeposit
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.wallet import TransactionResponse, WalletResponse
from app.wallet.service import WalletService


router = APIRouter(
    prefix="/wallet",
    tags=["Wallet"],
)


@router.get(
    "",
    response_model=WalletResponse,
)
def get_wallet(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.user_id == current_user.id
        )
    )

    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Wallet not found.",
        )

    monnify_account = None
    if has_ngn_eligibility(db, current_user.id):
        monnify_account = db.scalar(
            select(MonnifyAccount).where(
                MonnifyAccount.user_id == current_user.id,
                MonnifyAccount.wallet_id == wallet.id,
            )
        )

    held_deposits = None
    if wallet.currency == "NGN":
        paystack_held, monnify_held = held_expressions()
        paystack, monnify = db.execute(select(
            paystack_held, monnify_held,
        ).select_from(Wallet).where(Wallet.id == wallet.id)).one()
        held_deposits = (Decimal(paystack) / 100 + monnify).quantize(Decimal("0.01"))
    return WalletResponse(
        held_deposits=held_deposits,
        id=wallet.id,
        user_id=wallet.user_id,
        currency=wallet.currency,
        balance=wallet.balance,
        status=wallet.status,
        created_at=wallet.created_at,
        updated_at=wallet.updated_at,
        account_number=(
            monnify_account.account_number
            if monnify_account
            else None
        ),
        bank_name=(
            monnify_account.bank_name
            if monnify_account
            else None
        ),
        account_name=(
            monnify_account.account_name
            if monnify_account
            else None
        ),
    )


def held_expressions():
    paystack_held = select(func.coalesce(func.sum(PaystackDeposit.amount_kobo), 0)).where(
        PaystackDeposit.wallet_id == Wallet.id,
        PaystackDeposit.mode == "live",
        PaystackDeposit.status == "held",
    ).correlate(Wallet).scalar_subquery()
    monnify_held = select(func.coalesce(func.sum(MonnifyDeposit.amount), 0)).join(
        MonnifyAccount, MonnifyAccount.id == MonnifyDeposit.account_id,
    ).where(
        MonnifyAccount.wallet_id == Wallet.id,
        MonnifyDeposit.currency == "NGN",
        MonnifyDeposit.status == "held",
    ).correlate(Wallet).scalar_subquery()
    return paystack_held, monnify_held


@router.get("/funding-balances")
def funding_balances(
    response: Response,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    paystack_held, monnify_held = held_expressions()
    row = db.execute(select(Wallet.balance, Wallet.status, paystack_held, monnify_held).where(
        Wallet.user_id == current_user.id, Wallet.currency == "NGN",
    )).one_or_none()
    if row is None:
        raise HTTPException(404, "NGN wallet not found.")
    available, wallet_status, paystack, monnify = row
    return {"currency": "NGN", "wallet_status": wallet_status,
            "available_kobo": str(int(available * 100)),
            "held_deposits_kobo": str(int(paystack + monnify * 100))}


@router.get(
    "/transactions",
    response_model=list[TransactionResponse],
)
def get_wallet_transactions(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    wallet = db.scalar(
        select(Wallet).where(
            Wallet.user_id == current_user.id
        )
    )

    if not wallet:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Wallet not found.",
        )

    return WalletService.get_transactions(
        db,
        wallet_id=wallet.id,
    )
