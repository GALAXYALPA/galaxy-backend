"""Run against a dedicated disposable loopback database: python tests/accounting_milestone.py."""
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4


def main():
    from sqlalchemy.engine import make_url

    url = make_url(os.environ["M1_TEST_DATABASE_URL"])
    if url.host != "127.0.0.1" or url.port != 55501 or url.database not in {"phase2_test_m1_workflows", "phase2_test_m1_final"}:
        raise RuntimeError("A dedicated disposable milestone database is required.")
    os.environ["DATABASE_URL"] = os.environ["M1_TEST_DATABASE_URL"]
    os.environ["ACCOUNTING_POSTING_ENABLED"] = "false"
    os.environ["SECRET_KEY"] = "local-milestone-synthetic-token-secret"
    os.environ["ALPA_DEPLOYMENT_PREVIEW"] = "false"
    from alembic import command
    from alembic.config import Config
    from fastapi.testclient import TestClient
    from sqlalchemy import inspect, select
    from app.auth.security import create_access_token
    from app.core.config import settings
    from app.database.database import SessionLocal, engine
    from app.main import app
    from app.models import Admin, User, Wallet
    from app.models.finance import FinanceJournal
    from app.services.finance import balances

    assert not inspect(engine).get_table_names()
    command.upgrade(Config("alembic.ini"), "head")
    with SessionLocal.begin() as db:
        issuer, approver, reader = [uuid4() for _ in range(3)]
        for id_, role in [(issuer, "finance_operator"), (approver, "super_admin"), (reader, "admin")]:
            db.add(Admin(id=id_, email=f"{id_}@example.invalid", password_hash="unused", role=role))
        customer, wallet = uuid4(), uuid4()
        db.add(User(id=customer, email="wallet@example.invalid", password_hash="unused"))
        db.flush()
        db.add(Wallet(id=wallet, user_id=customer, balance=Decimal("10.00"), currency="NGN"))

    base = "/api/v1/admin/accounting"
    when = datetime.now(timezone.utc) - timedelta(hours=1)
    headers = lambda who: {"Authorization": "Bearer " + create_access_token(str(who))}
    with TestClient(app) as client:
        def request(path, data, who, status):
            response = client.post(base + path, json=data, headers=headers(who))
            assert response.status_code == status, (path, status, response.status_code, response.text)
            return response.json()

        def proposal(data):
            return request("/cases", data, issuer, 201)

        def attach(case):
            item = request("/evidence", {
                "source": "Synthetic fixture", "provenance": "Locally generated fixture for the test suite",
                "start": (when - timedelta(hours=1)).isoformat(), "end": (when + timedelta(minutes=30)).isoformat(),
                "file_sha256": "a" * 64, "scope_sha256": case["scope_sha256"], "statement_reference": "mock-reference",
            }, issuer, 201)
            return item["id"]

        def attest(id_, coverage, status):
            request(f"/evidence/{id_}/review", {"verified": True, "authentic": True,
                                               "coverage_complete": coverage, "reason": "Synthetic verification"},
                    approver, status)

        def decide(case, evidence, status, who=approver, approved=True):
            return request(f"/cases/{case['id']}/decision", {
                "approved": approved, "evidence_id": evidence, "reason": "Synthetic independent review",
            }, who, status)

        opening = {
            "kind": "opening", "as_of": when.isoformat(), "wallet_kobo": {str(wallet): 1000},
            "entries": {"customer_liability": -1000, "treasury": 300, "provider_prepaid": 500,
                        "restricted_funds": 1000, "pending_settlement": 100, "company_pending_settlement": 100,
                        "refund_liability": 0, "opening_equity": -1000},
        }
        assert client.get(base + "/cases", headers=headers(reader)).status_code == 403
        request("/cases", {**opening, "entries": {**opening["entries"], "opening_equity": -999}}, issuer, 422)
        request("/cases", {**opening, "wallet_kobo": {str(uuid4()): 1000}}, issuer, 409)
        case = proposal(opening)
        proof = attach(case)
        decide(case, proof, 503)
        settings.ACCOUNTING_POSTING_ENABLED = True
        decide(case, proof, 409)
        attest(proof, False, 422)
        attest(proof, True, 200)
        decide(case, proof, 403, who=issuer)
        assert decide(case, proof, 200)["journal"] == "accounting-opening"
        duplicate = proposal(opening)
        proof = attach(duplicate)
        attest(proof, True, 200)
        decide(duplicate, proof, 409)
        decide(duplicate, None, 200, approved=False)

        draft = {"kind": "settlement", "rail": "paystack", "provider_reference": "fixture-1",
                 "occurred_at": when.isoformat(), "destination": "restricted", "expected_kobo": 100,
                 "received_kobo": 90, "fee_kobo": 10}
        mismatch = proposal({**draft, "received_kobo": 89})
        proof = attach(mismatch)
        attest(proof, True, 200)
        decide(mismatch, proof, 409)
        first, second = proposal(draft), proposal(draft)
        first_proof, second_proof = attach(first), attach(second)
        attest(first_proof, True, 200)
        attest(second_proof, True, 200)
        def submit(pair):
            prepared, attestation = pair
            return client.post(base + f"/cases/{prepared['id']}/decision", headers=headers(approver),
                               json={"approved": True, "evidence_id": attestation, "reason": "Concurrent review"})
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, [(first, first_proof), (second, second_proof)]))
        assert sorted(response.status_code for response in results) == [200, 409], [r.text for r in results]
        original = first if results[0].status_code == 200 else second
        with SessionLocal() as db:
            totals = balances(db)
            assert totals["treasury"] == 290 and totals["restricted_funds"] == 1100
            assert totals["customer_liability"] == -1000 and "service_revenue" not in totals

        reversal = proposal({"kind": "reversal", "original_case": original["id"], "occurred_at": when.isoformat()})
        proof = attach(reversal)
        attest(proof, True, 200)
        assert decide(reversal, proof, 200)["journal"]
        with SessionLocal() as db:
            totals = balances(db)
            assert totals["treasury"] == 300 and totals["restricted_funds"] == 1000
            assert totals["pending_settlement"] == 100 and totals["provider_cost"] == 0
            assert len(db.scalars(select(FinanceJournal)).all()) == 3
        # Restricted cash cannot be moved below customer obligations.
        accrual = proposal({**draft, "kind": "accrual", "provider_reference": "restricted-accrual",
                            "received_kobo": 0, "fee_kobo": 0})
        proof = attach(accrual)
        attest(proof, True, 200)
        decide(accrual, proof, 409)

        accrual = proposal({**draft, "kind": "accrual", "provider_reference": "company-accrual",
                            "destination": "company", "received_kobo": 0, "fee_kobo": 0})
        proof = attach(accrual)
        attest(proof, True, 200)
        decide(accrual, proof, 200)
        company = proposal({**draft, "provider_reference": "company-accrual", "destination": "company"})
        proof = attach(company)
        attest(proof, True, 200)
        decide(company, proof, 200)
        with SessionLocal() as db:
            totals = balances(db)
            assert totals["treasury"] == 390 and totals["restricted_funds"] == 1000
            assert totals["company_pending_settlement"] == 100 and totals["provider_prepaid"] == 400

        settings.ACCOUNTING_POSTING_ENABLED = False

    print("Milestone PostgreSQL workflow passed: evidence, opening, concurrent settlement, and reversal.")


if __name__ == "__main__":
    main()
