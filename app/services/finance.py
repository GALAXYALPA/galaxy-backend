from sqlalchemy import func, select
from sqlalchemy.orm import Session
from fastapi import HTTPException

from app.models.finance import FinanceAccount, FinanceEntry, FinanceJournal


def lock_accounts(db: Session, accounts: set[str]) -> None:
    locked = set(db.scalars(
        select(FinanceAccount.code).where(FinanceAccount.code.in_(accounts))
        .order_by(FinanceAccount.code).with_for_update()
    ))
    if locked != accounts:
        raise ValueError("Unknown financial account.")


def balances(db: Session, *, accounts=None, start=None, end=None) -> dict[str, int]:
    query = select(FinanceEntry.account, func.sum(FinanceEntry.signed_kobo)).group_by(FinanceEntry.account)
    if accounts is not None:
        query = query.where(FinanceEntry.account.in_(accounts))
    if start is not None or end is not None:
        query = query.join(FinanceJournal, FinanceJournal.reference == FinanceEntry.journal)
    if start is not None:
        query = query.where(FinanceJournal.posted_at >= start)
    if end is not None:
        query = query.where(FinanceJournal.posted_at < end)
    return {code: int(amount) for code, amount in db.execute(query)}


def post_journal(
    db: Session, *, reference: str, kind: str, description: str,
    entries: dict[str, int], category: str | None = None, reverses: str | None = None,
) -> FinanceJournal:
    """Positive amounts debit an account. Negative amounts credit it."""
    entries = {account: amount for account, amount in entries.items() if amount != 0}
    if len(entries) < 2 or any(type(amount) is not int for amount in entries.values()) or sum(entries.values()):
        raise ValueError("Financial journal must balance in integer kobo.")

    lock_accounts(db, set(entries))
    existing = db.get(FinanceJournal, reference)
    if existing is not None:
        posted = dict(db.execute(
            select(FinanceEntry.account, FinanceEntry.signed_kobo)
            .where(FinanceEntry.journal == reference)
        ).tuples().all())
        if posted != entries or (existing.kind, existing.category, existing.reverses) != (kind, category, reverses):
            raise HTTPException(409, "Financial reference is already in use.")
        return existing

    protected = {"pending_settlement": 1, "company_pending_settlement": 1, "restricted_funds": 1, "treasury": 1, "treasury_reserved": 1, "provider_prepaid": 1, "customer_liability": -1, "refund_liability": -1, "utility_payable": -1, "provider_reserved": 1, "referral_reserve": 1, "referral_payable": -1}
    current = balances(db, accounts=set(entries) & protected.keys())
    for account in set(entries) & protected.keys():
        if (current.get(account, 0) + entries[account]) * protected[account] < 0:
            raise HTTPException(409, f"Insufficient reconciled balance for {account.replace('_', ' ')}.")

    db.add_all(FinanceEntry(journal=reference, account=code, signed_kobo=amount)
               for code, amount in entries.items())
    db.flush()
    journal = FinanceJournal(
        reference=reference, kind=kind, description=description, category=category, reverses=reverses,
    )
    db.add(journal)
    db.flush()
    return journal
