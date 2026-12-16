"""Prepare an evidence comparison from a PostgreSQL read-only snapshot."""
import argparse
import json
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from typing import Annotated

from app.services.financial_reconciliation import EVIDENCE_ACCOUNTS, collect_report
from app.services.provider_statement import StatementEntry, StatementWindow


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    account: str
    reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=150)]
    amount_kobo: int = Field(ge=0, le=10**18)


def prepare(report: dict, records: list[Evidence]) -> dict:
    supplied = {}
    for row in records:
        if row.account not in EVIDENCE_ACCOUNTS or row.account in supplied:
            raise ValueError("Evidence accounts must be recognized and unique.")
        supplied[row.account] = row
    local = dict(report["journal_snapshot_kobo"])
    local["customer_liability"] = report["snapshot_kobo"]["wallet_available"]
    return {
        "snapshot_at": report["snapshot_at"], "currency": "NGN", "stage": "unapproved_evidence_comparison",
        "checks": [
            {"account": account, "recorded_kobo": local[account],
             "evidence_reference": supplied[account].reference if account in supplied else None,
             "evidence_kobo": str(supplied[account].amount_kobo) if account in supplied else None,
             "difference_kobo": str(supplied[account].amount_kobo - int(local[account])) if account in supplied else None}
            for account in EVIDENCE_ACCOUNTS
        ],
        "discrepancies": report["counts"],
        **({"provider_statement": report["provider_statement"]} if "provider_statement" in report else {}),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path, help="JSON array of evidence references and exact amounts")
    parser.add_argument("--statement", type=Path, help="Optional normalized provider statement JSON")
    parser.add_argument("--statement-window", type=Path, help="Declared local creation coverage JSON")
    options = parser.parse_args()
    if options.statement_window is not None and options.statement is None:
        parser.error("--statement-window requires --statement.")
    raw = json.loads(options.evidence.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        parser.error("Evidence must be an array.")
    records = [Evidence.model_validate(row) for row in raw]
    statement = None
    if options.statement is not None:
        raw_statement = json.loads(options.statement.read_text(encoding="utf-8-sig"))
        if not isinstance(raw_statement, list):
            parser.error("Statement must be an array.")
        statement = [StatementEntry.model_validate(row) for row in raw_statement]
    window = (StatementWindow.model_validate_json(options.statement_window.read_text(encoding="utf-8-sig"))
              if options.statement_window is not None else None)
    report = collect_report(datetime.now(timezone.utc).date(), 1, statement=statement, statement_window=window)
    result = prepare(report, records)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
