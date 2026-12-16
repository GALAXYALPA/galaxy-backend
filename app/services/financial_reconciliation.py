from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

from sqlalchemy import text

from app.database.database import SessionLocal
from app.services.finance import balances
from app.services.provider_statement import StatementEntry, StatementWindow, compare_statement


WALLET_GAPS = """
WITH movements AS (
    SELECT wallet_id, sum(balance_after - balance_before) AS net
    FROM transactions WHERE currency = 'NGN' GROUP BY wallet_id
)
SELECT w.id::text AS reference, w.balance * 100 AS recorded,
       coalesce(m.net, 0) * 100 AS observed
FROM wallets w LEFT JOIN movements m ON m.wallet_id = w.id
WHERE w.currency = 'NGN' AND w.balance <> coalesce(m.net, 0)
"""

CHECKS = {
    "wallet_movement_error": """
        SELECT t.reference
        FROM transactions t
        JOIN wallets w ON w.id = t.wallet_id
        WHERE t.currency <> w.currency OR t.amount <= 0 OR
              CASE t.direction
               WHEN 'credit' THEN t.balance_after - t.balance_before <> t.amount
               WHEN 'debit' THEN t.balance_before - t.balance_after <> t.amount
               ELSE true END
    """,
    "paystack_deposit_mismatch": """
        SELECT d.reference
        FROM paystack_deposits d LEFT JOIN transactions t ON t.id = d.transaction_id
        WHERE (d.mode = 'test' AND d.transaction_id IS NOT NULL)
           OR (d.mode = 'live' AND (
                (d.status = 'credited' AND t.id IS NULL)
                OR (t.id IS NOT NULL AND (t.wallet_id <> d.wallet_id OR t.amount * 100 <> d.amount_kobo
                     OR t.currency <> 'NGN' OR t.direction <> 'credit' OR t.provider IS DISTINCT FROM 'paystack'))
           ))
    """,
    "paystack_withdrawal_mismatch": """
        SELECT p.reference FROM paystack_withdrawals p
        JOIN transactions t ON t.id = p.transaction_id JOIN wallets w ON w.id = t.wallet_id
        LEFT JOIN transactions refund ON refund.id = p.refund_id
        WHERE w.user_id <> p.user_id OR t.direction <> 'debit' OR t.currency <> 'NGN'
           OR t.amount * 100 <> p.amount_kobo + p.fee_kobo
           OR (p.status IN ('reversed', 'failed') AND refund.id IS NULL)
           OR (refund.id IS NOT NULL AND (refund.wallet_id <> w.id OR refund.direction <> 'credit'
                OR refund.currency <> 'NGN' OR refund.amount <> t.amount))
    """,
    "monnify_deposit_mismatch": """
        SELECT m.reference
        FROM monnify_deposits m JOIN monnify_accounts a ON a.id = m.account_id
        LEFT JOIN transactions t ON t.id = m.transaction_id
        WHERE (m.status = 'released' AND t.id IS NULL)
           OR (t.id IS NOT NULL AND (t.wallet_id <> a.wallet_id OR t.amount <> m.amount
                OR t.currency <> m.currency OR t.direction <> 'credit' OR t.provider IS DISTINCT FROM 'monnify'))
    """,
    "utility_journal_mismatch": """
        SELECT u.id::text AS reference FROM utility_intents u
        LEFT JOIN transactions sale ON sale.id = u.wallet_transaction
        LEFT JOIN wallets w ON w.id = sale.wallet_id
        LEFT JOIN transactions refund ON refund.id = u.refund_transaction
        LEFT JOIN finance_journals hold ON hold.reference = concat('utility-', u.id, '-reserve')
        LEFT JOIN finance_journals settled ON settled.reference = concat('utility-', u.id, '-settle')
        LEFT JOIN finance_journals reversed ON reversed.reference = concat('utility-', u.id, '-refund')
        WHERE u.state <> 'quoted' AND (
           sale.id IS NULL OR w.user_id <> u.user_id OR sale.direction <> 'debit' OR sale.currency <> 'NGN'
           OR sale.amount * 100 <> u.selling_kobo + u.fee_kobo OR hold.reference IS NULL
           OR (u.state = 'fulfilled' AND (settled.reference IS NULL OR u.provider_id IS NULL))
           OR (u.state = 'refunded' AND (reversed.reference IS NULL OR refund.id IS NULL
               OR refund.wallet_id <> sale.wallet_id OR refund.direction <> 'credit' OR refund.amount <> sale.amount))
        )
    """,
    "utility_missing_provider_reference": """
        SELECT id::text AS reference FROM utility_intents
        WHERE state IN ('dispatching', 'uncertain', 'pending') AND provider_id IS NULL
    """,
    "paystack_deposit_review": """
        SELECT reference FROM paystack_deposits WHERE mode = 'live' AND review
    """,
    "paystack_withdrawal_review": """
        SELECT reference FROM paystack_withdrawals WHERE status IN ('unknown', 'provider_review', 'conflict')
    """,
    "historical_monnify_withdrawal_review": """
        SELECT reference FROM transactions
        WHERE provider = 'monnify' AND transaction_type = 'withdrawal' AND status = 'pending'
    """,
}

TOTALS = """
SELECT
    (SELECT coalesce(sum(balance), 0) * 100 FROM wallets WHERE currency = 'NGN') AS wallet_available,
    (SELECT coalesce(sum(amount_kobo), 0) FROM paystack_deposits
       WHERE mode = 'live' AND status = 'held') AS paystack_held,
    (SELECT coalesce(sum(amount), 0) * 100 FROM monnify_deposits
       WHERE currency = 'NGN' AND status = 'held') AS monnify_held,
    (SELECT coalesce(sum(amount_kobo + fee_kobo), 0) FROM paystack_withdrawals
       WHERE status IN ('queued', 'pending', 'unknown', 'approval_required', 'provider_review', 'conflict')) AS paystack_reserved,
    (SELECT coalesce(sum(amount), 0) * 100 FROM transactions
       WHERE currency = 'NGN' AND provider = 'monnify' AND transaction_type = 'withdrawal'
       AND status = 'pending') AS monnify_reserved,
    (SELECT coalesce(sum(selling_kobo + fee_kobo), 0) FROM utility_intents
       WHERE state IN ('dispatching', 'uncertain', 'pending')) AS utility_reserved
"""

EVIDENCE_ACCOUNTS = {
    "customer_liability": -1, "treasury": 1, "provider_prepaid": 1,
    "pending_settlement": 1, "restricted_funds": 1, "refund_liability": -1,
}


def collect_report(
    day: date, limit: int, *, statement: list[StatementEntry] | None = None,
    statement_window: StatementWindow | None = None,
) -> dict:
    start = datetime.combine(day, time.min, tzinfo=timezone.utc)
    end = start + timedelta(days=1)
    with SessionLocal.begin() as db:
        db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
        snapshot = db.scalar(text("SELECT transaction_timestamp()"))
        totals = {key: str(int(amount)) for key, amount in db.execute(text(TOTALS)).mappings().one().items()}
        wallet_gaps = db.execute(text(
            f"SELECT *, count(*) OVER () AS total FROM ({WALLET_GAPS}) gaps ORDER BY reference LIMIT :limit"
        ), {"limit": limit}).mappings().all()
        counts = {"wallet_balance_difference": wallet_gaps[0]["total"] if wallet_gaps else 0}
        discrepancies = [
            {"kind": "wallet_balance_difference", "reference": row["reference"],
             "recorded_kobo": str(int(row["recorded"])), "observed_kobo": str(int(row["observed"]))}
            for row in wallet_gaps
        ]
        for kind, sql in CHECKS.items():
            rows = db.execute(text(
                f"SELECT reference, count(*) OVER () AS total FROM ({sql}) results ORDER BY reference LIMIT :limit"
            ), {"limit": limit}).mappings().all()
            counts[kind] = rows[0]["total"] if rows else 0
            discrepancies.extend({"kind": kind, "reference": row["reference"]} for row in rows)

        current = balances(db)
        opening = balances(db, end=start)
        activity = balances(db, start=start, end=end)
        accounts = db.scalars(text("SELECT code FROM finance_accounts ORDER BY code")).all()
        daily = [
            {"account": code, "opening_signed_kobo": str(opening.get(code, 0)),
             "movement_signed_kobo": str(activity.get(code, 0)),
             "closing_signed_kobo": str(opening.get(code, 0) + activity.get(code, 0))}
            for code in accounts
        ]
        compared = {
            code: str(current.get(code, 0) * sign) for code, sign in EVIDENCE_ACCOUNTS.items()
        }
        return {
            "currency": "NGN", "snapshot_at": snapshot.isoformat(), "day_utc": day.isoformat(),
            "final_day": end <= snapshot, "snapshot_kobo": totals, "journal_snapshot_kobo": compared,
            "customer_wallet_gap_kobo": str(Decimal(totals["wallet_available"]) - Decimal(compared["customer_liability"])),
            "closed_day_accounts": daily, "counts": counts, "discrepancies": discrepancies,
            "evidence_required": list(EVIDENCE_ACCOUNTS),
            **({"provider_statement": compare_statement(db, statement, window=statement_window)} if statement is not None else {}),
        }
