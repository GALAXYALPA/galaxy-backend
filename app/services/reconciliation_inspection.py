"""Privacy-preserving, read-only counts for reconciliation operations.

This module deliberately returns counts and workflow states only. It never
returns customer identifiers, provider references, recipients, balances, or
ledger amounts.
"""

from sqlalchemy import text
from sqlalchemy.engine import Connection


_STATUS_QUERIES = {
    "paystack_deposits": """
        SELECT mode, status, source, count(*) AS count
        FROM paystack_deposits
        GROUP BY mode, status, source
        ORDER BY mode, status, source
    """,
    "paystack_withdrawals": """
        SELECT status, provider_status, (refund_id IS NOT NULL) AS refund_recorded,
               count(*) AS count
        FROM paystack_withdrawals
        GROUP BY status, provider_status, (refund_id IS NOT NULL)
        ORDER BY status, provider_status, refund_recorded
    """,
    "paystack_virtual_accounts": """
        SELECT mode, status, (consent_version IS NOT NULL) AS consent_recorded,
               count(*) AS count
        FROM paystack_virtual_accounts
        GROUP BY mode, status, (consent_version IS NOT NULL)
        ORDER BY mode, status, consent_recorded
    """,
    "paystack_webhook_events": """
        SELECT mode, kind, processed, count(*) AS count
        FROM paystack_events
        GROUP BY mode, kind, processed
        ORDER BY mode, kind, processed
    """,
    "bigisub_purchase_intents": """
        SELECT state, (refund_transaction IS NOT NULL) AS refund_recorded,
               count(*) AS count
        FROM utility_intents
        GROUP BY state, (refund_transaction IS NOT NULL)
        ORDER BY state, refund_recorded
    """,
    "bytid_verifications": """
        SELECT environment, status, count(*) AS count
        FROM kyc_attempts
        GROUP BY environment, status
        ORDER BY environment, status
    """,
    "crypto_exchanges": """
        SELECT provider, status, count(*) AS count
        FROM crypto_exchanges
        GROUP BY provider, status
        ORDER BY provider, status
    """,
}


def inspect_reconciliation(connection: Connection) -> dict[str, list[dict[str, object]]]:
    """Return aggregate workflow state without changing the database."""
    if connection.dialect.name != "postgresql":
        raise RuntimeError("Reconciliation inspection requires PostgreSQL.")

    result: dict[str, list[dict[str, object]]] = {}
    for name, statement in _STATUS_QUERIES.items():
        rows = connection.execute(text(statement)).mappings().all()
        result[name] = [dict(row) for row in rows]
    return result
