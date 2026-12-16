"""Read-only comparison of independently collected provider statement rows."""

from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text
from sqlalchemy.orm import Session


Rail = Literal["paystack_deposit", "paystack_withdrawal", "monnify_deposit", "bigisub_purchase"]
Reference = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9._:-]{1,120}$")]
MAX_ROWS = 1000


class StatementEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    rail: Rail
    provider_reference: Reference
    evidence_reference: Reference
    amount_kobo: int = Field(gt=0, le=10**18)
    currency: Literal["NGN"]
    outcome: Literal["succeeded", "failed", "reversed", "pending"]


class StatementWindow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rail: Rail
    evidence_reference: Reference
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def validate_window(self):
        if not timedelta(0) < self.end - self.start <= timedelta(days=31):
            raise ValueError("Statement coverage must be greater than zero and at most 31 days.")
        return self


# The adapter-independent amount basis on withdrawals is principal, and on
# utilities it is provider cost. Customer fees belong to the local journals.
LOOKUPS = {
    "paystack_deposit": """
        SELECT reference, amount_kobo, status, created_at
        FROM paystack_deposits WHERE mode = 'live'
    """,
    "paystack_withdrawal": """
        SELECT reference, amount_kobo, status, created_at
        FROM paystack_withdrawals WHERE true
    """,
    "monnify_deposit": """
        SELECT reference, amount * 100 AS amount_kobo, status, created_at
        FROM monnify_deposits WHERE currency = 'NGN'
    """,
    "bigisub_purchase": """
        SELECT provider_id AS reference, cost_kobo AS amount_kobo, state AS status, created_at
        FROM utility_intents WHERE provider_id IS NOT NULL
    """,
}

OUTCOMES = {
    "paystack_deposit": {"credited": "succeeded", "held": "succeeded", "reversed": "reversed", "failed": "failed"},
    "paystack_withdrawal": {"completed": "succeeded", "failed": "failed", "reversed": "reversed"},
    "monnify_deposit": {"released": "succeeded", "held": "succeeded", "reversed": "reversed"},
    "bigisub_purchase": {"fulfilled": "succeeded", "refunded": "failed"},
}
PENDING = {
    "paystack_deposit": {"pending"},
    "paystack_withdrawal": {"queued", "pending", "approval_required"},
    "monnify_deposit": set(),
    "bigisub_purchase": {"pending", "dispatching"},
}


def compare_statement(
    db: Session, entries: list[StatementEntry], *, window: StatementWindow | None = None,
) -> dict:
    if len(entries) > MAX_ROWS:
        raise ValueError(f"At most {MAX_ROWS} statement rows can be compared in one report.")
    if window is not None and window.end > datetime.now(timezone.utc):
        raise ValueError("Statement coverage must end in the past.")
    grouped: dict[str, dict[str, StatementEntry]] = {}
    for entry in entries:
        if window is not None and entry.rail != window.rail:
            raise ValueError("All covered statement rows must belong to the declared rail.")
        group = grouped.setdefault(entry.rail, {})
        if entry.provider_reference in group:
            raise ValueError("Duplicate provider reference for the same statement rail.")
        group[entry.provider_reference] = entry

    counts = dict.fromkeys(("matched", "missing_local", "amount_mismatch", "outcome_mismatch", "unresolved"), 0)
    if window is not None:
        counts.update(missing_statement=0, outside_local_window=0)
    rows = []
    for rail, group in sorted(grouped.items()):
        recorded = {
            row.reference: row
            for row in db.execute(text(f"SELECT * FROM ({LOOKUPS[rail]}) local WHERE reference = ANY(:references)"),
                                  {"references": list(group)})
        }
        for reference, entry in sorted(group.items()):
            row = recorded.get(reference)
            outcome = None
            if row is None:
                result = "missing_local"
            elif window is not None and not window.start <= row.created_at < window.end:
                result = "outside_local_window"
            elif row.amount_kobo != entry.amount_kobo:
                result = "amount_mismatch"
            else:
                outcome = OUTCOMES[rail].get(row.status)
                if outcome is None and row.status in PENDING[rail]:
                    outcome = "pending"
                result = ("unresolved" if outcome is None else
                          "matched" if outcome == entry.outcome else "outcome_mismatch")
            counts[result] += 1
            rows.append({
                "rail": rail, "provider_reference": reference,
                "evidence_reference": entry.evidence_reference, "result": result,
                "statement_kobo": str(entry.amount_kobo), "statement_outcome": entry.outcome,
                "recorded_kobo": str(int(row.amount_kobo)) if row is not None else None,
                "recorded_status": row.status if row is not None else None,
            })
    result = {"scope": "supplied_rows_only", "counts": counts, "rows": rows}
    if window is None:
        return result

    references = list(grouped.get(window.rail, {}))
    missing = db.execute(text(f"""
        SELECT reference, amount_kobo, status, count(*) OVER () AS total
        FROM ({LOOKUPS[window.rail]}) local
        WHERE created_at >= :start AND created_at < :end
          AND status = ANY(:terminal_statuses)
          AND NOT (reference = ANY(:references))
        ORDER BY reference LIMIT :limit
    """), {"start": window.start, "end": window.end, "references": references,
           "terminal_statuses": list(OUTCOMES[window.rail]), "limit": MAX_ROWS}).all()
    counts["missing_statement"] = missing[0].total if missing else 0
    rows.extend({"rail": window.rail, "provider_reference": row.reference,
                 "evidence_reference": window.evidence_reference, "result": "missing_statement",
                 "statement_kobo": None, "statement_outcome": None,
                 "recorded_kobo": str(int(row.amount_kobo)), "recorded_status": row.status}
                for row in missing)
    return {
        **result, "scope": "declared_local_creation_window",
        "coverage": window.model_dump(mode="json"),
        "missing_statement_rows_truncated": counts["missing_statement"] > len(missing),
    }
