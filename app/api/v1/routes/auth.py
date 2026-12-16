import uuid
from app.services.referrals import register_profile

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services.email_service import send_password_reset_email
from app.auth.dependencies import get_current_user
from app.auth.password_reset import (
    create_password_reset_token,
    reset_password,
)
from app.auth.security import hash_password, hash_transaction_pin
from app.auth.transaction_pin import check_transaction_pin
from app.bytid import lock_user
from app.database.database import get_db
from app.models.user import User
from app.models.wallet import Wallet
from app.schemas.auth import RegisterRequest, RegisterResponse
from app.schemas.password_reset import (
    ForgotPasswordRequest,
    ForgotPasswordResponse,
    ResetPasswordRequest,
    ResetPasswordResponse,
)
from app.schemas.transaction_pin import (
    SetTransactionPinRequest,
    TransactionPinResponse,
)


router = APIRouter(
    prefix="/auth",
    tags=["Authentication"],
)


# ============================================================
# REGISTER
# ============================================================


@router.post(
    "/register",
    response_model=RegisterResponse,
    status_code=status.HTTP_201_CREATED,
)
def register(
    payload: RegisterRequest,
    db: Session = Depends(get_db),
):
    # -------------------------------
    # Check email
    # -------------------------------

    existing_user = db.scalar(
        select(User).where(User.email == payload.email)
    )

    if existing_user:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    # -------------------------------
    # Check phone
    # -------------------------------

    if payload.phone:
        existing_phone = db.scalar(
            select(User).where(User.phone == payload.phone)
        )

        if existing_phone:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this phone number already exists.",
            )

    # -------------------------------
    # Create user
    # -------------------------------

    user = User(
        id=uuid.uuid4(),
        email=payload.email,
        phone=payload.phone,
        password_hash=hash_password(payload.password),
        first_name=payload.first_name,
        last_name=payload.last_name,
    )

    wallet = Wallet(user_id=user.id, currency="NGN", balance=0, status="active")
    try:
        db.add(user)
        db.flush()
        register_profile(db, user.id, payload.referral_code)
        db.add(wallet)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email or phone number already exists.",
        ) from exc

    return RegisterResponse(
        id=str(user.id),
        email=user.email,
        wallet_currency=wallet.currency,
        message="Account and NGN wallet created successfully.",
    )


# ============================================================
# GET CURRENT USER
# ============================================================


@router.get("/me")
def get_me(
    current_user: User = Depends(get_current_user),
):
    return {
        "id": str(current_user.id),
        "email": current_user.email,
        "phone": current_user.phone,
        "first_name": current_user.first_name,
        "last_name": current_user.last_name,
        "is_verified": current_user.is_verified,
        "is_active": current_user.is_active,
        "created_at": current_user.created_at,
        "has_transaction_pin": (
            current_user.transaction_pin_hash is not None
        ),
    }


# ============================================================
# SET TRANSACTION PIN
# ============================================================


@router.post(
    "/transaction-pin",
    response_model=TransactionPinResponse,
)
@router.post("/transaction-pin/create", response_model=TransactionPinResponse)
@router.post("/transaction-pin/change", response_model=TransactionPinResponse)
def set_transaction_pin(
    payload: SetTransactionPinRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not lock_user(db, current_user.id):
        raise HTTPException(403, "Account is inactive.")
    db.refresh(current_user, attribute_names=["transaction_pin_hash"])
    if request.url.path.endswith("/create") and current_user.transaction_pin_hash:
        raise HTTPException(409, "A transaction PIN is already set.")
    if request.url.path.endswith("/change") and not current_user.transaction_pin_hash:
        raise HTTPException(409, "Create a transaction PIN before changing it.")
    if current_user.transaction_pin_hash:
        if payload.current_pin is None:
            raise HTTPException(422, "Current transaction PIN is required to change the PIN.")
        check_transaction_pin(db, current_user, payload.current_pin)
    current_user.transaction_pin_hash = hash_transaction_pin(
        payload.pin
    )

    db.add(current_user)
    db.commit()

    return TransactionPinResponse(
        message="Transaction PIN set successfully.",
        pin_set=True,
    )


# ============================================================
# FORGOT PASSWORD
# ============================================================


@router.post(
    "/forgot-password",
    response_model=ForgotPasswordResponse,
)
def forgot_password(
    payload: ForgotPasswordRequest,
    db: Session = Depends(get_db),
):
    user = db.scalar(
        select(User).where(User.email == payload.email)
    )

    # Do not reveal whether the email exists.
    if not user or not user.is_active:
        return ForgotPasswordResponse(
            message=(
                "If an account exists with this email, "
                "a password reset link has been sent."
            )
        )

    reset_token, token = create_password_reset_token(
        db=db,
        user=user,
    )

    try:
        send_password_reset_email(
            recipient_email=str(user.email),
            reset_token=token,
        )

        db.commit()

    except Exception:
        db.rollback()

    return ForgotPasswordResponse(
        message=(
            "If an account exists with this email, "
            "a password reset link has been sent."
        )
    )


# ============================================================
# RESET PASSWORD
# ============================================================


@router.post(
    "/reset-password",
    response_model=ResetPasswordResponse,
)
def reset_user_password(
    payload: ResetPasswordRequest,
    db: Session = Depends(get_db),
):
    try:
        reset_password(
            db=db,
            token=payload.token,
            new_password=payload.new_password,
        )

    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return ResetPasswordResponse(
        message="Password has been reset successfully."
    )
