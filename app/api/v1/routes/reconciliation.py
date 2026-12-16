import csv
import io
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response

from app.api.v1.routes.admin_finance import finance_operator
from app.models.admin import Admin
from app.services.financial_reconciliation import collect_report


router = APIRouter(prefix="/admin/finance", tags=["Financial reconciliation"])


def report_for(day: date | None, limit: int) -> dict:
    today = datetime.now(timezone.utc).date()
    if day is not None and day > today:
        raise HTTPException(422, "Choose a closing date on or before today.")
    return collect_report(day or today, limit)


@router.get("/reconciliation")
def reconciliation(day: date | None = None, limit: int = Query(50, ge=1, le=200),
                   _: Admin = Depends(finance_operator)):
    return report_for(day, limit)


@router.get("/closing.csv")
def closing_export(day: date | None = None, _: Admin = Depends(finance_operator)):
    report = report_for(day, 1)
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=[
        "day_utc", "final_day", "account", "opening_signed_kobo", "movement_signed_kobo", "closing_signed_kobo",
    ])
    writer.writeheader()
    writer.writerows({"day_utc": report["day_utc"], "final_day": report["final_day"], **item}
                     for item in report["closed_day_accounts"])
    return Response(output.getvalue(), media_type="text/csv", headers={
        "Cache-Control": "no-store",
        "Content-Disposition": f'attachment; filename="alpa-closing-{report["day_utc"]}.csv"',
    })
