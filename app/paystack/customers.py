import re
from datetime import datetime, timezone
from urllib.parse import quote

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.bytid import lock_user
from app.auth.ngn import has_ngn_eligibility
from app.core.config import settings
from app.models.paystack import PaystackCustomer, PaystackVirtualAccount
from app.models.user import User
from app.paystack.client import CUSTOMER_CODE, api, enabled


DVA_CONSENT_VERSION = "paystack-dva-v1"


def provider_id(value) -> int | None:
    return value if type(value) is int and 0 < value < 2**64 else None


def customer_record(db: Session, user: User, *, reconcile: bool = False) -> PaystackCustomer:
    current = enabled()
    lock_user(db, user.id)
    customer = db.get(PaystackCustomer, (user.id, current))
    if customer is not None and customer.code and not reconcile:
        return customer

    email = user.email.lower()
    lookup = customer.code if customer and customer.code else email
    data = api("GET", "/customer/" + quote(lookup, safe=""), missing_ok=customer is None or customer.code is None)
    if data is None:
        if customer is not None or reconcile:
            raise HTTPException(409, "Paystack customer creation is awaiting reconciliation.")
        customer = PaystackCustomer(user_id=user.id, mode=current, email=email)
        db.add(customer)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Paystack customer mapping conflicts with another request.") from None
        if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
            raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
        profile = {
            field: getattr(user, field) for field in ("first_name", "last_name", "phone")
            if getattr(user, field)
        }
        data = api("POST", "/customer", json={
            "email": email, "metadata": {"alpa_user_id": str(user.id)}, **profile,
        })
        created_code = data.get("customer_code") if isinstance(data, dict) else None
        if not isinstance(created_code, str) or not CUSTOMER_CODE.fullmatch(created_code):
            raise HTTPException(502, "Invalid Paystack customer response.")
        fetched = api("GET", f"/customer/{created_code}")
        if (not isinstance(fetched, dict) or fetched.get("customer_code") != created_code
            or fetched.get("id") != data.get("id")):
            raise HTTPException(502, "Paystack could not confirm the customer mapping.")
        data = fetched
    if not isinstance(data, dict):
        raise HTTPException(502, "Invalid Paystack customer response.")
    code = data.get("customer_code")
    identifier = provider_id(data.get("id"))
    metadata = data.get("metadata")
    if (
        data.get("domain") != current or not isinstance(data.get("email"), str) or data["email"].lower() != email
        or not isinstance(code, str) or not CUSTOMER_CODE.fullmatch(code) or identifier is None
    ):
        raise HTTPException(409, "Paystack customer does not match this user.")
    if customer is not None and customer.code:
        if (customer.code, customer.provider_id) != (code, identifier):
            raise HTTPException(409, "Paystack customer mapping has changed.")
    else:
        if not isinstance(metadata, dict) or metadata.get("alpa_user_id") != str(user.id):
            raise HTTPException(409, "Paystack customer ownership needs operator review.")
        if customer is None:
            customer = PaystackCustomer(user_id=user.id, mode=current, email=email)
            db.add(customer)
        customer.code = code
        customer.provider_id = identifier
        db.flush()
    return customer


def fetch_customer(customer: PaystackCustomer) -> dict:
    data = api("GET", f"/customer/{customer.code}")
    if (
        not isinstance(data, dict) or data.get("domain") != customer.mode
        or data.get("customer_code") != customer.code or data.get("id") != customer.provider_id
    ):
        raise HTTPException(502, "Paystack returned a different customer.")
    return data


def save_account(row: PaystackVirtualAccount, data: dict, customer: PaystackCustomer) -> None:
    bank = data.get("bank")
    owner = data.get("customer")
    identifier = provider_id(data.get("id"))
    number = data.get("account_number")
    if (
        identifier is None or not isinstance(number, str) or not re.fullmatch(r"[0-9]{10}", number)
        or data.get("currency") != "NGN" or not isinstance(owner, dict)
        or owner.get("id") != customer.provider_id or owner.get("customer_code") != customer.code
        or not isinstance(bank, dict) or not isinstance(bank.get("name"), str)
        or not 0 < len(bank["name"]) <= 150 or not isinstance(bank.get("slug"), str)
        or not re.fullmatch(r"[a-z0-9-]{1,80}", bank["slug"])
        or type(data.get("active")) is not bool or type(data.get("assigned")) is not bool
    ):
        raise HTTPException(502, "Paystack did not confirm the virtual account mapping.")
    if row.provider_id is not None and (row.provider_id, row.number, row.bank_slug) != (
        identifier, number, bank["slug"],
    ):
        raise HTTPException(409, "Virtual account reassignment requires operator review.")
    row.provider_id = identifier
    row.number = number
    row.bank_name = bank["name"]
    name = data.get("account_name")
    if isinstance(name, str) and 0 < len(name) <= 255 and name.isprintable() and name.strip():
        row.account_name = name
    row.bank_slug = bank["slug"]
    row.status = "active" if data["active"] and data["assigned"] else "inactive"


def reconcile_account(
    db: Session, customer: PaystackCustomer, *, assignment_failed: bool = False,
) -> PaystackVirtualAccount | None:
    lock_user(db, customer.user_id)
    row = db.get(PaystackVirtualAccount, (customer.user_id, customer.mode))
    profile = fetch_customer(customer)
    linked = profile.get("dedicated_account")
    identifier = provider_id(linked.get("id")) if isinstance(linked, dict) else None
    if identifier is None and row is not None:
        identifier = row.provider_id
    if identifier is not None:
        data = api("GET", f"/dedicated_account/{identifier}")
        if not isinstance(data, dict) or data.get("id") != identifier:
            raise HTTPException(502, "Invalid Paystack virtual account response.")
        if row is None:
            row = PaystackVirtualAccount(
                user_id=customer.user_id, mode=customer.mode, customer_code=customer.code, status="pending",
            )
            db.add(row)
        save_account(row, data, customer)
    elif row is not None and row.status == "pending" and assignment_failed:
        row.status = "failed"
    if row is not None:
        row.last_reconciled_at = datetime.now(timezone.utc)
    return row


def assign_account(
    db: Session, user: User, *, consent_version: str | None = None,
) -> PaystackVirtualAccount:
    if not settings.PAYSTACK_DVA_ENABLED or not re.fullmatch(r"[a-z0-9-]{1,80}", settings.PAYSTACK_DVA_BANK_SLUG):
        raise HTTPException(503, "Virtual accounts are unavailable. Use hosted checkout.")
    if consent_version is not None and consent_version != DVA_CONSENT_VERSION:
        raise HTTPException(422, "Paystack dedicated-account consent version is invalid.")
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    current = enabled()
    row = db.get(PaystackVirtualAccount, (user.id, current))
    if row is not None and row.status == "active":
        return row
    if row is not None and row.status == "pending" and row.dispatch_started_at is not None:
        if row.consent_version is None:
            if consent_version != DVA_CONSENT_VERSION:
                return row
            row.consent_version = consent_version
            row.consented_at = datetime.now(timezone.utc)
            db.commit()
        # The external create request may already have reached Paystack. Never
        # repeat a non-idempotent DVA create just because its response was lost.
        customer = customer_record(db, user)
        row.customer_code = customer.code
        db.commit()
        reconcile_account(db, customer)
        return row
    if row is None and consent_version != DVA_CONSENT_VERSION:
        raise HTTPException(428, "Express consent is required before requesting a Paystack deposit account.")
    if row is not None and row.consent_version is None and consent_version != DVA_CONSENT_VERSION:
        raise HTTPException(428, "Express consent is required before requesting a Paystack deposit account.")
    now = datetime.now(timezone.utc)
    if row is None:
        row = PaystackVirtualAccount(
            user_id=user.id, mode=current, customer_code=None,
            status="pending", consent_version=DVA_CONSENT_VERSION,
            consented_at=now, dispatch_attempts=0,
        )
        db.add(row)
        # Save express consent before sending this customer's personal details
        # to Paystack. Provider eligibility may still require additional review.
        db.commit()
        if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
            raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
        db.refresh(row)
    elif row.consent_version is None:
        row.consent_version = DVA_CONSENT_VERSION
        row.consented_at = now
        db.commit()
        if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
            raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
        db.refresh(row)

    # Persist explicit customer consent before sending profile information to
    # Paystack. This includes customer creation, not only the DVA request.
    customer = customer_record(db, user)
    row.customer_code = customer.code
    db.commit()
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    db.refresh(row)
    row = reconcile_account(db, customer) or row
    if row.status == "active":
        return row

    profile = fetch_customer(customer)
    if customer.mode == "live" and profile.get("identified") is not True:
        raise HTTPException(409, "Paystack identity validation is required for virtual accounts.")
    if not user.first_name or not user.last_name or not user.phone:
        raise HTTPException(409, "A name and phone number are required for virtual accounts.")

    row.status = "pending"
    row.dispatch_started_at = now
    row.dispatch_attempts += 1
    # Persist consent and dispatch intent before the non-idempotent provider
    # request. A timeout is reconciled by customer lookup, never blindly resent.
    db.commit()
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    db.refresh(row)
    if row.status != "pending":
        return row
    try:
        data = api("POST", "/dedicated_account", json={
            "customer": customer.code, "preferred_bank": settings.PAYSTACK_DVA_BANK_SLUG,
            "first_name": user.first_name, "last_name": user.last_name, "phone": user.phone,
        })
        if isinstance(data, dict) and provider_id(data.get("id")):
            save_account(row, data, customer)
    except HTTPException:
        # Keep an unknown dispatch pending. Reconciliation or Paystack support can confirm it.
        pass
    return row
