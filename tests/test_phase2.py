import hashlib
import hmac
import json
import os
import time
import unittest
from decimal import Decimal
from unittest.mock import DEFAULT, patch
from uuid import UUID, uuid4

import httpx
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select, text
from sqlalchemy.engine import make_url


class Phase2Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        url = os.environ.get("PHASE2_TEST_DATABASE_URL")
        if not url:
            raise unittest.SkipTest("Provide an empty, disposable PHASE2_TEST_DATABASE_URL.")
        parsed_url = make_url(url)
        if parsed_url.host != "127.0.0.1" or not (parsed_url.database or "").startswith("phase2_test_"):
            raise RuntimeError("Phase 2 tests require a loopback database named phase2_test_*.")

        test_settings = patch.dict(os.environ, {
            "DATABASE_URL": url,
            "SECRET_KEY": "isolated-test-signing-key-never-used-outside-tests",
            "BYTID_ENVIRONMENT": "live",
            "BYTID_API_KEY": "uvk_live_fixture",
            "BYTID_WEBHOOK_SECRET": "test-bytid-signing-secret",
            "LEGACY_OPENING_FIXTURE_ENABLED": "true",
            "MONNIFY_WITHDRAWALS_ENABLED": "true",
            "MONNIFY_SECRET_KEY": "test-monnify-signing-secret",
            "CHANGENOW_BASE_URL": "https://api.changenow.io",
            "CHANGENOW_API_KEY": "test-changenow-key",
            "CHANGENOW_LIVE_ENABLED": "false",
            "CHANGENOW_WEBHOOK_ALLOW_UNSIGNED": "true",
            "CHANGENOW_WEBHOOK_SECRET": "",
        })
        test_settings.start()
        cls.addClassCleanup(test_settings.stop)

        from pwdlib import PasswordHash
        from pwdlib.hashers.argon2 import Argon2Hasher

        # Use real Argon2 verification with bounded memory for isolated parallel API tests.
        pin_hasher = patch("app.auth.security.password_hash",
                           PasswordHash((Argon2Hasher(time_cost=1, memory_cost=8192, parallelism=1),)))
        pin_hasher.start()
        cls.addClassCleanup(pin_hasher.stop)

        from app.auth.security import hash_password
        from app.database.database import SessionLocal, engine
        from app.main import app
        from app.models import Admin, MonnifyAccount, Transaction, User, Wallet

        cls.session = SessionLocal
        cls.addClassCleanup(engine.dispose)
        actual_url = make_url(engine.url)
        if actual_url.host != "127.0.0.1" or not (actual_url.database or "").startswith("phase2_test_"):
            raise RuntimeError("Refusing to run Phase 2 tests because the active SQLAlchemy engine is not connected to phase2_test_* on loopback.")
        if inspect(engine).get_table_names():
            raise RuntimeError("Phase 2 tests require an empty database.")

        config = Config("alembic.ini")
        previous = "24a8373fa340"
        command.upgrade(config, previous)
        with SessionLocal.begin() as db:
            user_id = uuid4()
            db.execute(text("""
                INSERT INTO users (id, email, password_hash, is_active, is_verified)
                VALUES (:id, 'legacy@example.com', :password, TRUE, FALSE)
            """), {"id": user_id, "password": hash_password("legacy-test-password")})
            wallet = Wallet(user_id=user_id, balance=Decimal("25.00"))
            db.add(wallet)
            db.flush()
            cls.legacy_id = user_id
            db.add(MonnifyAccount(
                user_id=user_id, wallet_id=wallet.id, account_reference="legacy-account",
                account_name="Legacy Test", account_number="0123456789", status="ACTIVE",
            ))
            db.add(Transaction(
                wallet_id=wallet.id, reference="legacy-payment", transaction_type="deposit",
                direction="credit", amount=25, balance_before=0, balance_after=25, status="completed", provider="monnify",
            ))
        command.upgrade(config, "head")
        command.downgrade(config, previous)
        command.upgrade(config, "head")

        cls.client = TestClient(app, base_url="http://testserver/api/v1/")
        cls.addClassCleanup(cls.client.close)
        with SessionLocal.begin() as db:
            db.add(Admin(email="compliance@example.com", password_hash=hash_password("admin-test-password"), role="super_admin"))
        response = cls.client.post("admin/login", json={"email": "compliance@example.com", "password": "admin-test-password"})
        if response.status_code != 200:
            raise RuntimeError(f"Test admin login failed with HTTP {response.status_code}.")
        cls.admin_headers = {"Authorization": "Bearer " + response.json()["access_token"]}

    def setUp(self):
        # Integration suites can outlast the short admin access-token lifetime.
        # Issue a fresh persisted test session per test so long runs exercise
        # application behavior rather than failing later with expired auth.
        from app.auth.sessions import issue_session
        from app.models import Admin, NgnVerificationPolicy

        with self.session() as db:
            admin = db.scalar(select(Admin).where(Admin.email == "compliance@example.com"))
            if admin is None:
                self.fail("The isolated support test administrator is missing.")
            token = issue_session(db, admin.id, "admin")
        self.admin_headers = {"Authorization": "Bearer " + token}
        # Keep this optional persisted policy from leaking between test cases,
        # including when an assertion fails before a test can restore it.
        with self.session.begin() as db:
            policy = db.get(NgnVerificationPolicy, 1)
            if policy is not None:
                policy.require_bytid = False

    def test_zz_price_versions_are_authorized_immutable_and_used_by_quotes(self):
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError

        product = "airtime.fixture"
        route = f"admin/pricing/{product}"
        quote_route = f"pricing/{product}/quote?face_value_kobo=10001"
        from app.auth.security import create_access_token

        customer = {"Authorization": "Bearer " + create_access_token(str(self.legacy_id))}
        terms = {
            "previous_version": 0, "active": True, "fixed_markup_kobo": 200,
            "markup_bps": 250, "fee_kobo": 100,
            "minimum_kobo": 10000, "maximum_kobo": 50000,
        }
        self.assertIn(self.client.post(route, headers=customer, json=terms).status_code, (401, 403))
        created = self.client.post(route, headers=self.admin_headers, json=terms)
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(self.client.post(route, headers=self.admin_headers, json=terms).status_code, 409)
        quote = self.client.get(quote_route, headers=customer)
        self.assertEqual(quote.status_code, 200, quote.text)
        self.assertEqual(quote.json()["total_kobo"], 10551)
        self.assertEqual(quote.json()["version"], 1)
        self.assertNotIn("provider_cost_kobo", quote.json())
        deactivated = self.client.post(
            route, headers=self.admin_headers,
            json={**terms, "previous_version": 1, "active": False},
        )
        self.assertEqual(deactivated.status_code, 201, deactivated.text)
        self.assertEqual(self.client.get(quote_route, headers=customer).status_code, 404)
        history = self.client.get(route, headers=self.admin_headers).json()
        self.assertEqual([row["active"] for row in history], [False, True])
        with self.session() as db, self.assertRaises(DBAPIError):
            db.execute(text("DELETE FROM product_price_versions WHERE product = :product"), {"product": product})
        plan_route = "admin/pricing/bigisub.data.93"
        catalogue_response = {"success": True, "data": [
            {"id": 93, "network": 1, "network_name": "MTN", "plantype": "SME",
             "size": "1 GB", "validity": "30 days", "amount": 100, "plan_disabled": False},
        ]}
        with patch("app.bigisub.service.BigisubService.get_data_plans", return_value=catalogue_response):
            synced = self.client.get("admin/pricing/catalogue?refresh=true&category=data", headers=self.admin_headers)
        self.assertEqual(synced.status_code, 200, synced.text)
        self.assertEqual(synced.json()["sync_result"]["products_created"], 1)
        plan_price = self.client.post(
            plan_route, headers=self.admin_headers,
            json={**terms, "provider_cost_kobo": 10000,
                  "minimum_kobo": 10000, "maximum_kobo": 10000,
                  "utility": {"service": "data", "network": 1, "plan": 93,
                              "label": "MTN 1 GB SME · 30 days"}},
        )
        self.assertEqual(plan_price.status_code, 201, plan_price.text)
        with patch("app.bigisub.service.BigisubService.get_data_plans", return_value={
            "success": True, "data": [
                {"id": 93, "plan_disabled": False, "amount": 100, "size": "1 GB"},
                {"id": 99, "plan_disabled": False, "amount": 90, "size": "2 GB"},
            ],
        }):
            catalog = self.client.get("bigisub/data/plans", headers=customer)
        self.assertEqual(catalog.status_code, 200, catalog.text)
        row, = catalog.json()["data"]
        self.assertEqual(row["id"], 93)
        self.assertEqual(row["amount"], "105.50")
        self.assertEqual(catalog.json()["catalogue_status"]["supplier_products"], 2)
        self.assertEqual(catalog.json()["catalogue_status"]["priced_products"], 1)
        self.assertEqual(catalog.json()["catalogue_status"]["eligible_products"], 1)
        self.assertEqual(catalog.json()["catalogue_status"]["awaiting_pricing_products"], 1)
        with self.assertRaisesRegex(DBAPIError, "Cannot downgrade with recorded product prices"):
            self.run_downgrade_step("6fdb2b7abf10_add_product_pricing")

    def run_downgrade_step(self, module):
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from pathlib import Path
        from importlib.util import module_from_spec, spec_from_file_location

        from app.database.database import engine

        path = Path("alembic/versions") / f"{module}.py"
        spec = spec_from_file_location(module, path)
        revision = module_from_spec(spec)
        spec.loader.exec_module(revision)
        with engine.connect() as connection, Operations.context(MigrationContext.configure(connection)):
            try:
                revision.downgrade()
            finally:
                connection.rollback()


    def login(self, email, password):
        response = self.client.post("auth/login", json={"email": email, "password": password})
        self.assertEqual(response.status_code, 200)
        return {"Authorization": "Bearer " + response.json()["access_token"]}

    def signed_bytid(self, event, *, age=0):
        body = json.dumps(event).encode()
        timestamp = str(int(time.time()) - age)
        digest = hmac.new(
            b"test-bytid-signing-secret", timestamp.encode() + b"." + body, hashlib.sha256
        ).hexdigest()
        return self.client.post(
            "kyc/webhook", content=body, headers={"Bytid-Signature": f"t={timestamp},v1={digest}"}
        )

    @staticmethod
    def monnify_payment(reference, account="legacy-account", amount="15.00"):
        return {
            "product": {"type": "RESERVED_ACCOUNT", "reference": account},
            "paymentStatus": "PAID", "transactionReference": reference,
            "amountPaid": amount, "currency": "NGN",
        }

    def notify_monnify(self, payment, *, signed=True):
        body = json.dumps({"eventType": "SUCCESSFUL_TRANSACTION", "eventData": payment}).encode()
        digest = hmac.new(b"test-monnify-signing-secret", body, hashlib.sha512).hexdigest()
        headers = {"monnify-signature": digest} if signed else {}
        return self.client.post("monnify/webhook", content=body, headers=headers)

    def customer(self, name, *, kyc=None, ngn=False):
        email = f"{name}@example.com"
        password = "customer-test-password"
        response = self.client.post("auth/register", json={"email": email, "password": password})
        self.assertEqual(response.status_code, 201)
        user_id = UUID(response.json()["id"])
        from app.models import MonnifyAccount, Wallet, WithdrawalBankAccount
        with self.session.begin() as db:
            wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
            db.add(MonnifyAccount(
                user_id=user_id, wallet_id=wallet.id, account_reference=name,
                account_name="Test", account_number="0000000001", status="ACTIVE",
            ))
            bank_id = uuid4()
            db.add(WithdrawalBankAccount(
                id=bank_id, user_id=user_id, bank_code="001", bank_name="Test Bank",
                account_number="0000000001", account_name="Test",
            ))
        if ngn:
            self.review_ngn(user_id)
        if kyc:
            self.set_kyc(user_id, *kyc)
        headers = self.login(email, password)
        self.assertEqual(self.client.post("auth/transaction-pin", headers=headers, json={"pin": "1234"}).status_code, 200)
        return user_id, headers, {"amount": 1, "bank_account_id": str(bank_id), "transaction_pin": "1234"}

    def review_ngn(self, user_id, approved=True):
        response = self.client.post(f"admin/users/{user_id}/ngn-eligibility",
                                    headers=self.admin_headers,
                                    json={"approved": approved, "evidence_reference": "synthetic-case-01"})
        self.assertEqual(response.status_code, 200, response.text)

    def set_kyc(self, user_id, status, environment="live"):
        from app.models import KycAttempt
        with self.session.begin() as db:
            db.add(KycAttempt(
                id=uuid4(), provider_id=uuid4(), user_id=user_id, environment=environment, status=status,
            ))

    def seed_bigisub_catalogue(self, product, utility, cost_kobo, minimum_kobo, maximum_kobo):
        from app.models import BigisubCatalogueProduct

        with self.session.begin() as db:
            if db.get(BigisubCatalogueProduct, product) is None:
                db.add(BigisubCatalogueProduct(
                    product=product, service=utility["service"],
                    provider_product_id=str(product.rsplit(".", 1)[-1] if utility["service"] == "airtime" else
                                            utility.get("variation_code") or utility.get("code") or
                                            utility.get("plan") or utility.get("network") or product.rsplit(".", 1)[-1]),
                    variant_key=str(utility.get("code") if utility["service"] == "cable" else
                                    utility.get("meter_type") if utility["service"] == "electricity" else "default"),
                    utility=utility, provider_metadata={}, provider_cost_kobo=cost_kobo,
                    face_value_kobo=maximum_kobo, minimum_kobo=minimum_kobo, maximum_kobo=maximum_kobo,
                    provider_available=True, provider_disabled=False,
                ))

    def test_existing_records_and_signed_legacy_deposit_gate(self):
        headers = self.login("legacy@example.com", "legacy-test-password")
        wallet = self.client.get("wallet", headers=headers).json()
        self.assertEqual(wallet["balance"], "25.00")
        self.assertEqual(wallet["account_number"], "0123456789")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual([item["reference"] for item in history], ["legacy-payment"])

        historical = self.monnify_payment("legacy-payment", amount="25.00")
        self.assertEqual(self.notify_monnify(historical).json()["status"], "released")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "25.00")

        payment = self.monnify_payment("legacy-hold")
        self.assertEqual(self.notify_monnify(payment, signed=False).status_code, 401)
        self.assertEqual(self.notify_monnify(payment).json()["status"], "held")
        self.assertEqual(self.notify_monnify(payment).json()["status"], "held")
        self.assertEqual(self.notify_monnify({**payment, "amountPaid": "16.00"}).status_code, 409)
        response = self.client.get("monnify/deposits", headers=headers)
        self.assertEqual(sum(item["status"] == "held" for item in response.json()), 1)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "25.00")
        with patch("app.monnify.deposits.MonnifyClient.get", return_value={
            "requestSuccessful": True, "responseBody": payment,
        }):
            released = self.client.post("monnify/deposits/legacy-hold/release", headers=headers)
        self.assertEqual(released.status_code, 200, released.text)
        self.assertEqual(released.json()["status"], "released")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "40.00")

        from sqlalchemy.exc import DBAPIError
        with self.assertRaisesRegex(DBAPIError, "Cannot downgrade while Monnify deposit records exist"):
            # Assert the Monnify guard directly. A full chain downgrade now
            # correctly stops earlier at the newer Paystack preservation guard.
            self.run_downgrade_step("f81a62de093c_add_monnify_deposits")

    def test_held_funds_are_unspendable_until_verified_concurrent_release(self):
        user_id, headers, withdrawal = self.customer("concurrent-hold")
        payment = self.monnify_payment("concurrent-payment", "concurrent-hold")
        release_path = "monnify/deposits/concurrent-payment/release"
        self.assertEqual(self.notify_monnify(payment).json()["status"], "held")
        self.review_ngn(user_id)

        with patch("app.monnify.service.MonnifyService.initiate_single_transfer") as transfer:
            withdrawal_response = self.client.post("monnify/withdraw", headers=headers, json=withdrawal)
            self.assertEqual(withdrawal_response.status_code, 400)
            self.assertIn("Insufficient", withdrawal_response.json()["detail"])
            transfer.assert_not_called()

        with patch("app.monnify.deposits.MonnifyClient.get", side_effect=RuntimeError("unavailable")):
            self.assertEqual(self.client.post(release_path, headers=headers).status_code, 502)
            self.assertEqual(self.notify_monnify(payment).json()["status"], "held")

        different_amount = {"requestSuccessful": True, "responseBody": {**payment, "amountPaid": "99.00"}}
        with patch("app.monnify.deposits.MonnifyClient.get", return_value=different_amount):
            self.assertEqual(self.client.post(release_path, headers=headers).status_code, 409)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")

        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier, Event
        entered = Event()
        finish = Event()
        start = Barrier(2)

        def verify(path):
            self.assertEqual(path, "/api/v2/transactions/concurrent-payment")
            entered.set()
            self.assertTrue(finish.wait(5))
            return {"requestSuccessful": True, "responseBody": payment}

        def release():
            start.wait(timeout=5)
            return self.client.post(release_path, headers=headers)

        with patch("app.monnify.deposits.MonnifyClient.get", side_effect=verify) as provider:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.submit(release), pool.submit(release)
                try:
                    self.assertTrue(entered.wait(5))
                finally:
                    finish.set()
                results = [first.result(timeout=10), second.result(timeout=10)]
            self.assertEqual(provider.call_count, 1)
        self.assertEqual([result.status_code for result in results], [200, 200])
        self.assertEqual([result.json()["status"] for result in results], ["released", "released"])
        self.assertEqual(results[0].json()["transaction_id"], results[1].json()["transaction_id"])
        self.assertEqual(self.notify_monnify(payment).json()["status"], "released")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual([item["reference"] for item in history], ["concurrent-payment"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "15.00")

    def test_admin_recovers_missed_deposit_and_audits_compliance_release(self):
        from app.models import AdminAuditLog

        _, customer, _ = self.customer("missed-notification")
        payment = self.monnify_payment("missed-payment", "missed-notification")
        prefix = "admin/monnify/deposits/missed-payment"
        self.assertIn(self.client.post(f"{prefix}/reconcile", headers=customer).status_code, (401, 403))
        with patch("app.monnify.deposits.MonnifyClient.get", return_value={
            "requestSuccessful": True, "responseBody": payment,
        }):
            self.assertEqual(self.client.post(f"{prefix}/reconcile", headers=self.admin_headers).json()["status"], "held")
            self.assertEqual(self.client.get("wallet", headers=customer).json()["balance"], "0.00")
            result = self.client.post(f"{prefix}/release", headers=self.admin_headers, json={"reason": "Approved compliance case 31"})
            self.assertEqual(result.json()["status"], "released")
        self.assertEqual(self.client.get("wallet", headers=customer).json()["balance"], "15.00")
        with self.session() as db:
            actions = db.scalars(select(AdminAuditLog.action).where(AdminAuditLog.resource_id == "missed-payment")).all()
            self.assertCountEqual(actions, ["reconcile", "resolve_released"])

    def test_reversed_hold_cannot_be_released_and_is_private(self):
        user_id, owner, _ = self.customer("reversed-hold")
        _, other, _ = self.customer("unrelated-customer", kyc=("approved", "live"))
        payment = self.monnify_payment("reversed-payment", "reversed-hold")
        self.assertEqual(self.notify_monnify(payment).json()["status"], "held")
        self.assertEqual(self.client.get("monnify/deposits", headers=other).json(), [])
        release = "monnify/deposits/reversed-payment/release"
        self.assertEqual(self.client.post(release, headers=other).status_code, 404)
        reversed_payment = {**payment, "paymentStatus": "REVERSED"}
        with patch("app.monnify.deposits.MonnifyClient.get", return_value={
            "requestSuccessful": True, "responseBody": reversed_payment,
        }):
            response = self.client.post(
                "admin/monnify/deposits/reversed-payment/reconcile", headers=self.admin_headers,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "reversed")
        self.set_kyc(user_id, "approved")
        self.assertEqual(self.client.post(release, headers=owner).json()["status"], "reversed")
        self.assertEqual(self.notify_monnify(payment).json()["status"], "reversed")
        self.assertEqual(self.client.get("wallet", headers=owner).json()["balance"], "0.00")

    def test_rejected_expired_revoked_and_sandbox_kyc_only_blocks_crypto_initiation(self):
        exchange = {"from_currency": "btc", "to_currency": "eth", "from_amount": "0.01", "address": "test-destination"}
        for status, environment in (("rejected", "live"), ("expired", "live"), ("approved", "sandbox"), ("approved", "live")):
            name = f"gate-{status}-{environment}"
            user_id, headers, withdrawal = self.customer(name, kyc=(status, environment))
            if status == "approved" and environment == "live":
                self.assertIn(self.client.post(
                    f"kyc/users/{user_id}/revoke", headers=headers, json={"reason": "Customer identity review"},
                ).status_code, (401, 403))
                self.assertEqual(self.client.post(
                    f"kyc/users/{user_id}/revoke", headers=self.admin_headers, json={"reason": "Customer identity review"},
                ).json()["status"], "revoked")
                self.assertEqual(self.client.post("kyc/resubmit", headers=headers).status_code, 409)
            for mode in (("live", "sandbox") if environment == "sandbox" else ("live",)):
                with self.subTest(kyc=status, environment=environment, mode=mode):
                    with patch("app.bytid.settings.BYTID_ENVIRONMENT", mode):
                        capabilities = self.client.get("auth/capabilities", headers=headers).json()
                        self.assertTrue(capabilities["ngn_wallet_eligible"])
                        self.assertFalse(capabilities["crypto_trading_eligible"])
                        self.assertEqual(self.client.post("changenow/exchanges", headers=headers, json=exchange).status_code, 403)
                        reference = f"{name}-deposit-{mode}"
                        payment = self.monnify_payment(reference, name)
                        self.assertEqual(self.notify_monnify(payment).json()["status"], "held")
                        with patch("app.monnify.deposits.MonnifyClient.get", return_value={
                            "requestSuccessful": True, "responseBody": payment,
                        }):
                            released = self.client.post(f"monnify/deposits/{reference}/release", headers=headers)
                        self.assertEqual(released.status_code, 200, released.text)
                        self.assertEqual(released.json()["status"], "released")
                        self.assertEqual(self.client.get("wallet/transactions", headers=headers).status_code, 200)
    def test_changenow_callbacks_use_only_authenticated_provider_data(self):
        from app.models import CryptoExchange

        user_id, headers, _ = self.customer("old-exchange")
        exchange_id = uuid4()
        with self.session.begin() as db:
            db.add(CryptoExchange(
                id=exchange_id, user_id=user_id, provider_transaction_id="known-exchange",
                from_currency="btc", to_currency="eth", from_amount=Decimal("0.01"),
                destination_address="original-destination", refund_address="original-refund",
                deposit_address="original-deposit", status="waiting",
            ))

        def fake_callback():
            return {
                "id": "known-exchange", "status": "finished", "toAmount": "9000",
                "payinAddress": "callback-deposit", "refundAddress": "callback-refund",
            }

        def stored_state():
            with self.session() as db:
                row = db.get(CryptoExchange, exchange_id)
                return row.status, row.to_amount, row.deposit_address, row.refund_address

        webhook = "changenow/webhook"
        detail = f"changenow/exchanges/{exchange_id}"
        with patch("app.changenow.client.httpx.get") as transport:
            self.assertEqual(self.client.post(webhook, json={"id": {"bad": "value"}}).status_code, 400)
            self.assertEqual(self.client.post(webhook, json={"id": "../bad"}).status_code, 400)
            self.assertFalse(self.client.post(webhook, json={"id": "unknown-exchange"}).json()["processed"])
            transport.assert_not_called()
        self.assertEqual(stored_state(), ("waiting", None, "original-deposit", "original-refund"))

        with patch("app.changenow.client.httpx.get", side_effect=httpx.ConnectError("provider unavailable")):
            self.assertEqual(self.client.post(webhook, json=fake_callback()).status_code, 502)
            self.assertEqual(self.client.get(detail, headers=headers).json()["status"], "waiting")
        self.assertEqual(stored_state(), ("waiting", None, "original-deposit", "original-refund"))

        url = "https://api.changenow.io/v2/exchange/by-id"

        def result(data):
            return httpx.Response(200, json=data, request=httpx.Request("GET", url))

        with patch("app.changenow.client.httpx.get", return_value=result({
            "id": "different-exchange", "status": "finished",
        })):
            self.assertEqual(self.client.post(webhook, json=fake_callback()).status_code, 502)
        self.assertEqual(stored_state(), ("waiting", None, "original-deposit", "original-refund"))

        with patch("app.changenow.client.httpx.get", return_value=result({
            "id": "known-exchange", "status": "confirming", "toAmount": "1.25",
        })) as transport:
            self.assertEqual(self.client.post(webhook, json=fake_callback()).json()["status"], "confirming")
            self.assertEqual(transport.call_args.args, (url,))
            self.assertEqual(transport.call_args.kwargs["params"], {"id": "known-exchange"})
            self.assertEqual(transport.call_args.kwargs["headers"]["x-changenow-api-key"], "test-changenow-key")
            admin_status = self.client.patch(
                f"admin/changenow/exchanges/{exchange_id}/status",
                headers=self.admin_headers, json={"status": "finished"},
            )
            self.assertEqual(admin_status.status_code, 409)
        self.assertEqual(stored_state(), ("confirming", Decimal("1.25"), "original-deposit", "original-refund"))

        with patch("app.changenow.client.httpx.get", return_value=result({
            "id": "known-exchange", "status": "finished", "toAmount": "1.50",
        })):
            self.assertEqual(self.client.get(detail, headers=headers).json()["status"], "finished")
        self.assertEqual(stored_state(), ("finished", Decimal("1.50"), "original-deposit", "original-refund"))

        with patch("app.changenow.client.httpx.get", return_value=result({
            "id": "known-exchange", "status": "sending", "toAmount": "1.50",
        })):
            self.assertEqual(self.client.post(webhook, json=fake_callback()).json()["status"], "finished")
            correction = self.client.patch(
                f"admin/changenow/exchanges/{exchange_id}/status",
                headers=self.admin_headers, json={"status": "sending"},
            )
            self.assertEqual(correction.status_code, 200)
            self.assertEqual(correction.json()["status"], "sending")

    def test_registration_kyc_and_money_movement(self):
        from app.models import KycAttempt, MonnifyAccount

        registration = {"email": "new@example.com", "password": "new-test-password"}
        response = self.client.post("auth/register", json=registration)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()["wallet_currency"], "NGN")
        user_id = UUID(response.json()["id"])
        with self.session() as db:
            self.assertIsNone(db.scalar(select(MonnifyAccount).where(MonnifyAccount.user_id == user_id)))
        self.assertEqual(self.client.post("auth/register", json=registration).status_code, 409)

        headers = self.login(**registration)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")
        self.assertEqual(self.client.get("auth/me", headers={"Authorization": "Bearer invalid"}).status_code, 401)
        self.assertTrue(self.client.post("auth/transaction-pin", headers=headers, json={"pin": "1234"}).json()["pin_set"])
        self.assertTrue(self.client.get("auth/me", headers=headers).json()["has_transaction_pin"])

        request = {"amount": 10, "reference": "direct-mutation"}
        for route in ("wallet/credit", "wallet/debit"):
            self.assertEqual(self.client.post(route, headers=headers, json=request).status_code, 404)
        withdrawal = {"amount": 10, "bank_account_id": str(uuid4()), "transaction_pin": "4321"}
        exchange = {"from_currency": "btc", "to_currency": "eth", "from_amount": "0.01", "address": "test-destination"}

        self.assertEqual(self.client.get("kyc", headers=headers).json()["status"], "not_started")
        self.assertIn(self.client.post("kyc/submit").status_code, (401, 403))
        self.assertEqual(self.client.post("monnify/withdraw", headers=headers, json=withdrawal).status_code, 401)
        self.assertEqual(self.client.post("changenow/exchanges", headers=headers, json=exchange).status_code, 403)

        results = {}

        def bytid(method, url, **kwargs):
            base = "https://api.bytid.com/v1/kyc/requests"
            self.assertTrue(url.startswith(base))
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer uvk_live_fixture")
            if method == "POST":
                self.assertEqual(kwargs["json"]["redirect_url"], "https://app.example.com/kyc/done")
                provider_id = str(uuid4())
                results[provider_id] = {
                    "id": provider_id, "reference": kwargs["json"]["reference"], "environment": "live",
                    "status": "pending", "url": f"https://verify.example.com/kyc/{provider_id}#test-token",
                }
                self.assertEqual(url, base)
            else:
                provider_id = url.removeprefix(base + "/")
            return httpx.Response(
                200, json={"success": True, "data": results[provider_id]},
                request=httpx.Request(method, url),
            )

        with (patch("app.bytid.httpx.request", side_effect=bytid) as provider,
              patch("app.bytid.settings.BYTID_REDIRECT_URL", "https://app.example.com/kyc/done")):
            submitted = self.client.post("kyc/submit", headers=headers)
            self.assertEqual(submitted.status_code, 200)
            self.assertEqual(submitted.headers["Cache-Control"], "no-store")
            self.assertEqual(self.client.post("kyc/submit", headers=headers).json(), submitted.json())
            self.assertEqual(provider.call_count, 1)
            first_id = next(iter(results))
            results[first_id].update(status="completed", outcome="face_mismatch")
            self.assertEqual(self.client.post("kyc/reconcile", headers=headers).json()["status"], "rejected")
            self.assertEqual(self.client.post("kyc/resubmit", headers=headers).json()["status"], "pending")
            second_id = next(reversed(results))
            self.assertNotEqual(first_id, second_id)
            event = {
                "id": "evt_test", "type": "kyc.completed", "environment": "live",
                "data": {"id": second_id, "outcome": "verified"},
            }
            self.assertEqual(self.client.post("kyc/webhook", json=event).status_code, 401)
            self.assertEqual(self.signed_bytid(event, age=301).status_code, 401)
            self.assertEqual(self.signed_bytid({**event, "environment": "sandbox"}).json()["status"], "ignored")
            self.assertEqual(self.signed_bytid(event).status_code, 502)
            results[second_id].update(status="completed", outcome="verified")
            self.assertEqual(self.signed_bytid(event).json()["status"], "processed")
            call_count = provider.call_count
            self.assertEqual(self.signed_bytid(event).json()["status"], "ignored")
            self.assertEqual(provider.call_count, call_count)
            self.assertEqual(self.client.get("kyc", headers=headers).json(), {
                "status": "approved", "verification_url": None,
            })
            self.assertEqual(self.client.post("kyc/resubmit", headers=headers).status_code, 409)

        with self.session() as db:
            attempts = db.scalars(select(KycAttempt).where(KycAttempt.user_id == user_id)).all()
            self.assertEqual({item.status for item in attempts}, {"approved", "rejected"})
            self.assertTrue(all(item.verification_url is None for item in attempts))

        self.assertEqual(self.client.post("monnify/withdraw", headers=headers, json=withdrawal).status_code, 401)
        self.review_ngn(user_id)
        self.assertEqual(self.client.post("monnify/withdraw", headers=headers, json=withdrawal).status_code, 401)
        withdrawal["transaction_pin"] = "1234"
        self.assertEqual(self.client.post("monnify/withdraw", headers=headers, json=withdrawal).status_code, 404)
        fixture = self.changenow_transport()
        with patch("app.core.config.settings.CHANGENOW_LIVE_ENABLED", True):
            created = self.changenow_submit(headers, {**exchange, "from_network": "btc", "to_network": "eth"})
            self.assertEqual(created.status_code, 201)
            self.assertEqual(created.json()["deposit_address"], "provider-deposit-address")
            self.assertEqual(len(fixture["created"]), 1)


        with self.session.begin() as db:
            db.add(KycAttempt(
                id=uuid4(), provider_id=uuid4(), user_id=user_id, environment="sandbox", status="approved",
            ))
        with patch("app.bytid.settings.BYTID_ENVIRONMENT", "sandbox"):
            self.assertEqual(self.client.get("kyc", headers=headers).json()["status"], "approved")
            self.assertEqual(self.client.post("changenow/exchanges", headers=headers, json=exchange).status_code, 403)
            history = self.client.get("changenow/exchanges", headers=headers).json()
            self.assertEqual(len(history), 1)
            self.assertIsNone(history[0]["deposit_address"])

    def paystack_transport(self):
        from pydantic import SecretStr
        from app.core.config import settings

        base_id = uuid4().int % (10**12)
        merchant = {"mode": "live", "customers": {}, "payments": {}, "accounts": {}, "refunds": {},
                    "initialize_timeout": False, "customer_timeout": False, "account_timeout": False,
                    "verify_timeout": False, "identified": True, "next_payment": 2**63 + base_id + 9000}

        def request(method, url, **kwargs):
            from urllib.parse import unquote
            self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer sk_{merchant['mode']}_fixture")
            path = unquote(url.removeprefix("https://api.paystack.co"))
            payload = kwargs.get("json", {})
            response = None
            if path == "/customer" and method == "POST":
                identifier = base_id + 100 + len(merchant["customers"])
                response = {**payload, "id": identifier, "customer_code": f"CUS_fixture{identifier}",
                            "domain": merchant["mode"], "identified": merchant["identified"],
                            "dedicated_account": None}
                merchant["customers"][payload["email"]] = response
                if merchant["customer_timeout"]:
                    raise httpx.ReadTimeout("mock timeout")
                response = {k: response[k] for k in ("customer_code", "id", "domain", "email")}
            elif path.startswith("/customer/") and method == "GET":
                value = path.removeprefix("/customer/")
                response = next((row for email, row in merchant["customers"].items()
                                 if value in (email, row["customer_code"])), None)
            elif path == "/dedicated_account" and method == "POST":
                customer = next(row for row in merchant["customers"].values()
                                if row["customer_code"] == payload["customer"])
                response = {"id": base_id + 10 + len(merchant["accounts"]), "account_number": "0000000022",
                            "currency": "NGN", "active": True, "assigned": True,
                            "bank": {"name": "Fixture Bank", "slug": payload["preferred_bank"]},
                            "customer": {"id": customer["id"], "customer_code": customer["customer_code"]}}
                merchant["accounts"][response["id"]] = response
                customer["dedicated_account"] = {"id": response["id"]}
                if merchant["account_timeout"]:
                    raise httpx.ReadTimeout("mock timeout")
            elif path.startswith("/dedicated_account/") and method == "GET":
                response = merchant["accounts"].get(int(path.rsplit("/", 1)[1]))
            elif path == "/transaction/initialize" and method == "POST":
                if merchant["initialize_timeout"]:
                    raise httpx.ReadTimeout("mock timeout")
                self.assertIsInstance(payload["amount"], str)
                customer = merchant["customers"][payload["email"]]
                reference = payload["reference"]
                if reference not in merchant["payments"]:
                    merchant["next_payment"] += 1
                    merchant["payments"][reference] = {
                        "id": merchant["next_payment"], "reference": reference, "status": "success",
                        "domain": merchant["mode"], "amount": int(payload["amount"]), "currency": "NGN",
                        "channel": "card", "customer": {"id": customer["id"], "customer_code": customer["customer_code"]},
                    }
                response = {"reference": reference, "authorization_url": "https://checkout.paystack.com/fixture"}
            elif path.startswith("/refund/") and method == "GET":
                response = merchant["refunds"].get(int(path.rsplit("/", 1)[1]))
            elif path.startswith("/transaction/verify/") and method == "GET":
                if merchant["verify_timeout"]:
                    raise httpx.ReadTimeout("mock timeout")
                response = merchant["payments"].get(path.split("/")[-1])
            else:
                self.fail(f"Unexpected Paystack request shape {method} {path}")
            return httpx.Response(
                200 if response is not None else 404,
                json={"status": response is not None, "data": response}, request=httpx.Request(method, url),
            )

        options = patch.multiple(
            settings, PAYSTACK_ENABLED=True, PAYSTACK_LIVE_ENABLED=True, PAYSTACK_DVA_ENABLED=True,
            PAYSTACK_DVA_BANK_SLUG="fixture-bank", PAYSTACK_SECRET_KEY=SecretStr("sk_live_fixture"),
            PAYSTACK_WEBHOOK_SECRET=SecretStr(""), PAYSTACK_BASE_URL="https://api.paystack.co",
        )
        options.start()
        self.addCleanup(options.stop)
        transport = patch("app.paystack.client.httpx.request", side_effect=request)
        mocked = transport.start()
        self.addCleanup(transport.stop)
        return merchant, mocked

    def initialize_paystack(self, headers, *, key="same-request", amount=20000):
        return self.client.post("paystack/deposit/initialize", headers={**headers, "Idempotency-Key": key},
                                json={"amount_kobo": amount, "channels": ["card"]})

    def paystack_notify(self, data, *, event="charge.success", version="legacy", age=0):
        body = json.dumps({"event": event, "data": data}).encode()
        if version == "timestamped":
            timestamp = str(int(time.time()) - age)
            digest = hmac.new(b"whsec_fixture", timestamp.encode() + b"." + body, hashlib.sha512).hexdigest()
            headers = {"Paystack-Signature": f"t={timestamp},v1=whk_fixture:{digest}"}
        elif version == "legacy":
            digest = hmac.new(b"sk_live_fixture", body, hashlib.sha512).hexdigest()
            headers = {"X-Paystack-Signature": digest}
        else:
            headers = {"X-Paystack-Signature": "0" * 128}
        return self.client.post("paystack/webhook", headers=headers, content=body)

    def topify_notify(self, data, *, valid=True):
        body = json.dumps({"event": "charge.success", "data": data}, separators=(",", ":")).encode()
        secret = "topify-test-webhook-secret"
        signature = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
        if not valid:
            signature = "0" * 128
        headers = {"X-Topify-Signature": signature, "X-Topify-Event": "charge.success",
                   "X-Topify-Delivery": "delivery-fixture-01"}
        return self.client.post("webhooks/topify", headers=headers, content=body)

    def topify_user_and_account(self, name):
        from app.models import User, Wallet
        user_id, headers, _ = self.customer(name, ngn=True)
        stale_headers = headers
        account_number = f"{int(hashlib.sha256(name.encode()).hexdigest()[:16], 16) % 10_000_000_000:010d}"
        customer_code = "CUS-TOPIFY-" + hashlib.sha256(name.encode()).hexdigest()[:16]
        with self.session.begin() as db:
            user = db.get(User, user_id)
            phone_suffix = int(hashlib.sha256(name.encode()).hexdigest()[:8], 16) % 100_000_000
            user.first_name, user.last_name, user.phone = "Test", "Topify", f"080{phone_suffix:08d}"
        # The database security trigger revokes all sessions after contact data changes.
        self.assertEqual(self.client.get("auth/me", headers=stale_headers).status_code, 401)
        headers = self.login(f"{name}@example.com", "customer-test-password")
        # The replacement login must resolve to a live customer-realm session before provisioning.
        session_check = self.client.get("auth/me", headers=headers)
        self.assertEqual(session_check.status_code, 200, session_check.text)
        from pydantic import SecretStr
        with patch.multiple(
            "app.core.config.settings", TOPIFY_SANDBOX_ENABLED=True,
            TOPIFY_SECRET_KEY=SecretStr("sk_test_fixture"),
            TOPIFY_WEBHOOK_SECRET=SecretStr("topify-test-webhook-secret"),
            TOPIFY_BUSINESS_ID="synthetic-business", TOPIFY_BANK_CODES="20946",
        ), patch("app.services.topify_deposits.TopifyClient.reserve", return_value={
            "customer": {"customer_code": customer_code, "email": f"{name}@example.com"},
            "accounts": [{"provider": "palmpay", "account_number": account_number,
                          "bank_name": "PalmPay Test", "account_name": "TEST TOPIFY",
                          "is_active": True, "is_sandbox": True}],
        }):
            response = self.client.post("payments/topify/virtual-account/provision", headers=headers)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()[0]["account_number"], account_number)
        with self.session() as db:
            wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
        return user_id, headers, customer_code, account_number, wallet.id

    def topify_charge(self, customer_code, account_number, reference=None):
        token = uuid4().hex
        return {"reference": reference or "TPY-" + token, "provider_reference": "BANK-" + token,
                "provider": "palmpay",
                "amount": 25000, "fee": 500, "currency": "NGN", "status": "success",
                "customer": {"customer_code": customer_code, "email": "test@example.com"},
                "virtual_account": {"provider": "palmpay", "account_number": account_number,
                                    "bank_name": "PalmPay Test"}}

    def test_topify_authoritative_deposit_credit_is_idempotent_and_net_of_fee(self):
        from pydantic import SecretStr
        from app.models import TopifyDeposit
        from app.services.topify import TopifyClient

        user_id, headers, customer_code, account_number, _ = self.topify_user_and_account("topify-credit")
        charge = self.topify_charge(customer_code, account_number)
        with patch("app.core.config.settings.TOPIFY_SANDBOX_ENABLED", True), \
             patch("app.core.config.settings.TOPIFY_WEBHOOK_SECRET", SecretStr("topify-test-webhook-secret")), \
             patch("app.core.config.settings.TOPIFY_TEST_WALLET_CREDIT_ENABLED", True), \
             patch("app.core.config.settings.ALPA_HOSTED_SECURITY", False), \
             patch.object(TopifyClient, "verify", return_value={
                 "reference": charge["reference"], "amount": 25000, "fee": 500, "status": "success",
             }):
            first = self.topify_notify(charge)
            duplicate = self.topify_notify(charge)
            reconciled = self.client.post(
                f"admin/payments/topify/events/{charge['reference']}/verify", headers=self.admin_headers,
            )
            repeated = self.client.post(
                f"admin/payments/topify/events/{charge['reference']}/verify", headers=self.admin_headers,
            )
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertEqual(reconciled.json()["status"], "credited", reconciled.text)
        self.assertEqual(repeated.json()["status"], "credited")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "245.00")
        self.assertEqual(len(self.client.get("wallet/transactions", headers=headers).json()), 1)
        with self.session() as db:
            deposit = db.get(TopifyDeposit, charge["reference"])
            self.assertEqual(deposit.status, "credited")
            self.assertIsNotNone(deposit.transaction_id)

    def test_topify_invalid_signature_unknown_account_and_amount_mismatch_are_never_credited(self):
        from pydantic import SecretStr
        from app.services.topify import TopifyClient

        _, headers, customer_code, account_number, _ = self.topify_user_and_account("topify-review")
        unknown = self.topify_charge(customer_code, "0000000000")
        mismatched = self.topify_charge(customer_code, account_number)
        with patch("app.core.config.settings.TOPIFY_SANDBOX_ENABLED", True), \
             patch("app.core.config.settings.TOPIFY_WEBHOOK_SECRET", SecretStr("topify-test-webhook-secret")), \
             patch("app.core.config.settings.TOPIFY_TEST_WALLET_CREDIT_ENABLED", True), \
             patch("app.core.config.settings.ALPA_HOSTED_SECURITY", False):
            self.assertEqual(self.topify_notify(unknown, valid=False).status_code, 401)
            self.assertEqual(self.topify_notify(unknown).status_code, 200)
            with patch.object(TopifyClient, "verify", return_value={
                "reference": unknown["reference"], "amount": unknown["amount"],
                "fee": unknown["fee"], "status": "success",
            }):
                self.assertEqual(self.client.post(
                    f"admin/payments/topify/events/{unknown['reference']}/verify", headers=self.admin_headers,
                ).json()["status"], "unknown_account")
            self.assertEqual(self.topify_notify(mismatched).status_code, 200)
            with patch.object(TopifyClient, "verify", return_value={
                "reference": mismatched["reference"], "amount": mismatched["amount"] + 1,
                "fee": mismatched["fee"], "status": "success",
            }):
                self.assertEqual(self.client.post(
                    f"admin/payments/topify/events/{mismatched['reference']}/verify", headers=self.admin_headers,
                ).json()["status"], "review_required")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")

    def test_topify_concurrent_reconciliation_posts_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from pydantic import SecretStr
        from app.services.topify import TopifyClient

        _, headers, customer_code, account_number, _ = self.topify_user_and_account("topify-concurrent")
        charge = self.topify_charge(customer_code, account_number)
        with patch("app.core.config.settings.TOPIFY_SANDBOX_ENABLED", True), \
             patch("app.core.config.settings.TOPIFY_WEBHOOK_SECRET", SecretStr("topify-test-webhook-secret")), \
             patch("app.core.config.settings.TOPIFY_TEST_WALLET_CREDIT_ENABLED", True), \
             patch("app.core.config.settings.ALPA_HOSTED_SECURITY", False), \
             patch.object(TopifyClient, "verify", return_value={
                 "reference": charge["reference"], "amount": charge["amount"],
                 "fee": charge["fee"], "status": "success",
             }):
            self.assertEqual(self.topify_notify(charge).status_code, 200)
            with ThreadPoolExecutor(max_workers=2) as pool:
                responses = list(pool.map(lambda _: self.client.post(
                    f"admin/payments/topify/events/{charge['reference']}/verify", headers=self.admin_headers,
                ), range(2)))
        self.assertEqual([response.status_code for response in responses], [200, 200])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "245.00")
        self.assertEqual(len(self.client.get("wallet/transactions", headers=headers).json()), 1)

    def test_independent_verification_and_bank_management(self):
        self.paystack_transport()
        self.withdrawal_transport()
        user_id, customer, _ = self.customer("independent-verification")
        status = self.client.get("auth/capabilities", headers=customer).json()
        self.assertEqual(status["crypto_verification_status"], "not_started")
        self.assertEqual(status["ngn_wallet_status"], "eligible")
        self.assertTrue(status["ngn_wallet_eligible"])
        self.assertTrue(status["bank_account_management_eligible"])
        self.assertFalse(status["email_verified"])
        self.assertEqual(self.client.get("wallet", headers=customer).status_code, 200)
        self.assertEqual(self.client.get("kyc", headers=customer).json()["status"], "not_started")
        decision_path = f"admin/users/{user_id}/ngn-eligibility"
        self.assertIn(self.client.post(decision_path, headers=customer, json={
            "approved": True, "evidence_reference": "synthetic-review",
        }).status_code, (401, 403))
        beneficiary = self.add_fixture_beneficiary(customer)
        self.assertTrue(beneficiary["id"])
        self.assertEqual(self.initialize_paystack(customer).status_code, 200)
        self.review_ngn(user_id)
        status = self.client.get("auth/capabilities", headers=customer).json()
        self.assertEqual(status, self.client.get(
            f"admin/users/{user_id}/capabilities", headers=self.admin_headers).json())
        self.assertEqual(status["ngn_wallet_status"], "approved")
        self.assertEqual(status["crypto_verification_status"], "not_started")
        self.assertFalse(status["crypto_trading_eligible"])
        self.assertEqual(self.initialize_paystack(customer).status_code, 200)
        approved = self.client.get(
            "admin/users?search=independent-verification&ngn_approved=true",
            headers=self.admin_headers,
        ).json()
        self.assertEqual(approved["total"], 1)
        self.review_ngn(user_id, False)
        self.assertEqual(self.initialize_paystack(customer).status_code, 403)
        with self.session.begin() as db:
            from app.models import User

            db.get(User, user_id).is_active = False
        self.assertEqual(self.client.get("wallet", headers=customer).status_code, 401)

    def test_paystack_registration_kyc_and_checkout_idempotency(self):
        from app.models import PaystackCustomer
        merchant, transport = self.paystack_transport()
        user_id, headers, _ = self.customer("paystack-checkout")
        transport.assert_not_called()
        with self.session() as db:
            self.assertIsNone(db.get(PaystackCustomer, (user_id, "live")))
        self.assertEqual(self.initialize_paystack(headers).status_code, 200)
        self.set_kyc(user_id, "approved", "sandbox")
        self.assertEqual(self.initialize_paystack(headers).status_code, 200)
        self.set_kyc(user_id, "approved")
        self.assertEqual(self.initialize_paystack(headers).status_code, 200)
        self.review_ngn(user_id)
        with patch("app.core.config.settings.PAYSTACK_LIVE_ENABLED", False):
            self.assertEqual(self.initialize_paystack(headers).status_code, 503)
        self.assertEqual(self.initialize_paystack(headers, amount=1).status_code, 409)
        self.assertTrue(transport.called)

        first = self.initialize_paystack(headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(self.initialize_paystack(headers).json(), first.json())
        self.assertEqual(self.initialize_paystack(headers, amount=30000).status_code, 409)
        self.assertEqual(self.client.post("paystack/customer", headers=headers).status_code, 200)
        self.assertEqual(self.client.post("paystack/customer", headers=headers).status_code, 200)
        self.assertEqual(len(merchant["customers"]), 1)
        self.assertEqual(sum(call.args[0] == "POST" and call.args[1].endswith("/customer") for call in transport.call_args_list), 1)
        reference = first.json()["reference"]
        self.assertEqual(self.client.get(f"paystack/deposit/verify/{reference}", headers=headers).json()["status"], "credited")
        self.assertEqual(self.client.get(f"paystack/deposit/verify/{reference}", headers=headers).json()["status"], "credited")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual(len(history), 1)
        self.assertEqual(Decimal(history[0]["balance_before"]), Decimal(0))
        self.assertEqual(Decimal(history[0]["balance_after"]), Decimal(200))
        self.assertEqual(history[0]["provider_reference"], reference)

    def test_paystack_customer_and_initialization_timeout_recovery(self):
        from app.models import PaystackDeposit
        merchant, transport = self.paystack_transport()
        _, headers, _ = self.customer("paystack-timeouts", ngn=True)
        merchant["customer_timeout"] = True
        self.assertEqual(self.client.post("paystack/customer", headers=headers).status_code, 502)
        self.assertEqual(self.client.post("paystack/customer", headers=headers).status_code, 200)
        self.assertEqual(len(merchant["customers"]), 1)
        merchant["initialize_timeout"] = True
        self.assertEqual(self.initialize_paystack(headers).status_code, 502)
        with self.session() as db:
            row = db.scalar(select(PaystackDeposit).where(
                PaystackDeposit.customer_code == next(iter(merchant["customers"].values()))["customer_code"],
            ))
            reference = row.reference
        merchant["initialize_timeout"] = False
        retry = self.initialize_paystack(headers)
        self.assertEqual(retry.json()["reference"], reference)
        calls = [call.kwargs["json"]["reference"] for call in transport.call_args_list
                 if call.args[1].endswith("/transaction/initialize")]
        self.assertEqual(calls, [reference, reference])

    def test_new_paystack_attempt_reconciles_old_success_and_uses_fresh_reference(self):
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-new-attempt", ngn=True)
        first = self.initialize_paystack(headers, key="attempt-one", amount=20000)
        self.assertEqual(first.status_code, 200, first.text)
        old_reference = first.json()["reference"]
        # The customer abandoned the first hosted page, then Paystack confirmed
        # that payment later. The next deliberate attempt must reconcile it.
        merchant["payments"][old_reference]["status"] = "success"
        second = self.initialize_paystack(headers, key="attempt-two", amount=30000)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertNotEqual(second.json()["reference"], old_reference)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "200.00")
        self.assertEqual(
            self.client.get(f"paystack/deposit/verify/{old_reference}", headers=headers).json()["status"],
            "credited",
        )
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "200.00")

    def test_conclusively_failed_old_paystack_attempt_does_not_block_fresh_attempt(self):
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-failed-new-attempt", ngn=True)
        first = self.initialize_paystack(headers, key="attempt-failed", amount=20000)
        self.assertEqual(first.status_code, 200, first.text)
        old_reference = first.json()["reference"]
        merchant["payments"][old_reference]["status"] = "failed"
        second = self.initialize_paystack(headers, key="attempt-after-failed", amount=30000)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertNotEqual(second.json()["reference"], old_reference)
        self.assertEqual(
            self.client.get(f"paystack/deposit/verify/{old_reference}", headers=headers).json()["status"],
            "failed",
        )

    def test_paystack_authoritative_verification_rejects_mismatches(self):
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-mismatch", ngn=True)
        _, other, _ = self.customer("paystack-other", ngn=True)
        self.client.post("paystack/customer", headers=other)
        reference = self.initialize_paystack(headers).json()["reference"]
        payment = merchant["payments"][reference].copy()
        route = f"paystack/deposit/verify/{reference}"
        self.assertEqual(self.client.get(route, headers=other).status_code, 404)
        other_customer = merchant["customers"]["paystack-other@example.com"]
        for changes, status_code in (
            ({"amount": 20001}, 409), ({"currency": "USD"}, 409),
            ({"customer": {"id": other_customer["id"], "customer_code": other_customer["customer_code"]}}, 409),
            ({"domain": "test"}, 502), ({"reference": "wrong-reference"}, 502),
        ):
            with self.subTest(changes=changes):
                merchant["payments"][reference] = {**payment, **changes}
                self.assertEqual(self.client.get(route, headers=headers).status_code, status_code)
                self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")
        merchant["payments"][reference] = payment
        self.assertEqual(self.client.get(route, headers=headers).json()["status"], "credited")

    def test_paystack_dva_pending_duplicate_assignment_and_verified_transfer(self):
        merchant, transport = self.paystack_transport()
        from app.models import User
        from app.models.paystack import PaystackVirtualAccount
        user_id, headers, _ = self.customer("paystack-dva", ngn=True)
        with self.session.begin() as db:
            user = db.get(User, user_id)
            user.first_name = "Test"
            user.last_name = "Customer"
            user.phone = "+2348001234567"
        self.assertEqual(self.client.get("auth/me", headers=headers).status_code, 401)
        headers = self.login("paystack-dva@example.com", "customer-test-password")
        before_consent = self.client.get("paystack/virtual-account", headers=headers)
        self.assertEqual(before_consent.status_code, 200)
        self.assertEqual(before_consent.json()["status"], "consent_required")
        self.assertTrue(before_consent.json()["consent_required"])
        self.assertEqual(self.client.post("paystack/virtual-account", headers=headers).status_code, 422)
        transport.assert_not_called()
        with self.session() as db:
            self.assertIsNone(db.get(PaystackVirtualAccount, (user_id, "live")))
        consent = {"consent_version": "paystack-dva-v1"}
        merchant["identified"] = False
        self.assertEqual(self.client.post("paystack/virtual-account", headers=headers, json=consent).status_code, 409)
        with self.session.begin() as db:
            saved_consent = db.get(PaystackVirtualAccount, (user_id, "live"))
            self.assertEqual(saved_consent.consent_version, "paystack-dva-v1")
            self.assertIsNotNone(saved_consent.consented_at)
            self.assertIsNone(saved_consent.dispatch_started_at)
        customer = next(iter(merchant["customers"].values()))
        customer["identified"] = True
        merchant["account_timeout"] = True
        pending = self.client.get("paystack/virtual-account", headers=headers)
        self.assertEqual(pending.json(), {
            "status": "pending", "consent_required": False, "consented_at": pending.json()["consented_at"],
            "last_reconciled_at": pending.json()["last_reconciled_at"],
            "account_number": None, "bank_name": None, "account_name": None,
        })
        self.assertIsNotNone(pending.json()["consented_at"])
        # The provider accepted the request before the synthetic client timeout.
        # Opening Deposit again reconciles the assigned account instead of issuing
        # another non-idempotent create request.
        repeated = self.client.get("paystack/virtual-account", headers=headers)
        self.assertEqual(repeated.json()["status"], "active")
        self.assertEqual(sum(call.args[:2] == ("POST", "https://api.paystack.co/dedicated_account")
                             for call in transport.call_args_list), 1)
        self.assertEqual(self.paystack_notify(
            {"customer": {"id": customer["id"], "customer_code": customer["customer_code"]}},
            event="dedicatedaccount.assign.success",
        ).status_code, 200)
        self.assertGreaterEqual(self.client.post("admin/paystack/reconcile", headers=self.admin_headers).json()["events_processed"], 1)
        self.assertEqual(self.client.post("paystack/virtual-account", headers=headers, json=consent).json()["status"], "active")
        self.assertEqual(self.client.get("paystack/virtual-account", headers=headers).json()["account_number"], "0000000022")
        self.assertIsNone(self.client.get("paystack/virtual-account", headers=headers).json()["account_name"])
        account = next(iter(merchant["accounts"].values()))
        account["account_name"] = "PAYSTACK / VERIFIED NAME"
        self.assertEqual(self.client.get("paystack/virtual-account", headers=headers).json()["account_name"],
                         "PAYSTACK / VERIFIED NAME")
        self.assertEqual(sum(call.args[:2] == ("POST", "https://api.paystack.co/dedicated_account")
                             for call in transport.call_args_list), 1)
        payment = {
            "id": 7777, "reference": "DVA-provider-reference", "domain": "live", "amount": 45000,
            "currency": "NGN", "status": "success", "channel": "dedicated_nuban",
            "customer": {"id": customer["id"], "customer_code": customer["customer_code"]},
            "authorization": {"receiver_bank_account_number": "0000000000"},
        }
        merchant["payments"][payment["reference"]] = payment
        route = f"admin/paystack/deposits/{payment['reference']}/reconcile"
        self.assertEqual(self.client.post(route, headers=self.admin_headers).status_code, 409)
        payment["authorization"]["receiver_bank_account_number"] = "0000000022"
        self.assertEqual(self.client.post(route, headers=self.admin_headers).json()["status"], "credited")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "450.00")

    def test_paystack_webhook_replay_concurrent_with_manual_verification(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from app.models import PaystackEvent
        from pydantic import SecretStr
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-concurrent", ngn=True)
        reference = self.initialize_paystack(headers).json()["reference"]
        payment = merchant["payments"][reference]
        with patch("app.core.config.settings.PAYSTACK_WEBHOOK_SECRET", SecretStr("whsec_fixture")):
            self.assertEqual(self.paystack_notify(payment).status_code, 401)
            self.assertEqual(self.paystack_notify(payment, version="timestamped", age=301).status_code, 401)
            self.assertEqual(self.paystack_notify(payment, version="timestamped").status_code, 200)
            self.assertEqual(self.paystack_notify(payment, version="timestamped").status_code, 200)

        barrier = Barrier(3)
        def request(method, path, auth):
            barrier.wait(timeout=5)
            return self.client.request(method, path, headers=auth)

        with ThreadPoolExecutor(max_workers=3) as pool:
            webhook = pool.submit(request, "POST", "admin/paystack/reconcile", self.admin_headers)
            manual = pool.submit(request, "GET", f"paystack/deposit/verify/{reference}", headers)
            duplicate = pool.submit(request, "GET", f"paystack/deposit/verify/{reference}", headers)
            self.assertEqual([item.result(timeout=15).status_code for item in (webhook, manual, duplicate)], [200] * 3)
        with self.session() as db:
            events = db.scalars(select(PaystackEvent).where(PaystackEvent.reference == reference)).all()
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].processed)
        self.assertEqual(len(self.client.get("wallet/transactions", headers=headers).json()), 1)

    def test_paystack_hold_and_recovery_after_restart_without_webhook(self):
        import subprocess
        import sys
        merchant, _ = self.paystack_transport()
        user_id, headers, _ = self.customer("paystack-held", ngn=True)
        reference = self.initialize_paystack(headers).json()["reference"]
        self.review_ngn(user_id, False)
        merchant["verify_timeout"] = True
        self.assertEqual(self.client.get(f"paystack/deposit/verify/{reference}", headers=headers).status_code, 502)
        merchant["verify_timeout"] = False
        # Start the real reconciliation command in a fresh interpreter with only a
        # provider transport fixture. No job state can be inherited from this API process.
        program = """
import json
import runpy
import sys
from unittest.mock import patch

import httpx

payment = json.load(sys.stdin)

def verify(method, url, **kwargs):
    if method != "GET" or not url.startswith("https://api.paystack.co/transaction/verify/"):
        raise AssertionError("Unexpected outbound request during restart test.")
    matches = url.endswith("/" + payment["reference"])
    return httpx.Response(
        200 if matches else 404,
        json={"status": matches, "data": payment if matches else None},
        request=httpx.Request(method, url),
    )

with patch("app.paystack.client.httpx.request", side_effect=verify):
    runpy.run_module("scripts.reconcile_paystack", run_name="__main__")
"""
        process = subprocess.run(
            [sys.executable, "-c", program],
            input=json.dumps(merchant["payments"][reference]), text=True, capture_output=True, timeout=55,
            env={**os.environ, "PAYSTACK_ENABLED": "true", "PAYSTACK_LIVE_ENABLED": "true",
                 "PAYSTACK_BASE_URL": "https://api.paystack.co", "PAYSTACK_SECRET_KEY": "sk_live_fixture"},
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertGreaterEqual(json.loads(process.stdout)["deposits_checked"], 1)
        self.assertEqual(self.client.get("paystack/deposits", headers=headers).json()[0]["status"], "held")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")
        release = f"paystack/deposit/{reference}/release"
        self.assertEqual(self.client.post(release, headers=headers).json()["status"], "held")
        self.review_ngn(user_id)
        self.assertEqual(self.client.post(release, headers=headers).json()["status"], "credited")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "200.00")

    def test_paystack_test_mode_never_credits_live_wallet(self):
        from pydantic import SecretStr
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-test-only", ngn=True)
        merchant["mode"] = "test"
        with patch("app.core.config.settings.PAYSTACK_SECRET_KEY", SecretStr("sk_test_fixture")):
            reference = self.initialize_paystack(headers).json()["reference"]
            self.assertEqual(self.client.get(f"paystack/deposit/verify/{reference}", headers=headers).json()["status"],
                             "test_verified")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")

    def test_paystack_sandbox_wallet_credit_is_isolated_idempotent_and_opt_in(self):
        from pydantic import SecretStr
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-test-isolated-credit", ngn=True)
        merchant["mode"] = "test"
        with patch("app.core.config.settings.PAYSTACK_SECRET_KEY", SecretStr("sk_test_fixture")), \
             patch("app.core.config.settings.PAYSTACK_TEST_WALLET_CREDIT_ENABLED", True), \
             patch("app.core.config.settings.ALPA_HOSTED_SECURITY", False):
            reference = self.initialize_paystack(headers, key="test-credit", amount=25000).json()["reference"]
            first = self.client.get(f"paystack/deposit/verify/{reference}", headers=headers)
            second = self.client.get(f"paystack/deposit/verify/{reference}", headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "test_credited")
        self.assertEqual(second.json()["status"], "test_credited")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "250.00")
        self.assertEqual(len(self.client.get("wallet/transactions", headers=headers).json()), 1)

    def test_paystack_dispute_freezes_spending_without_rewriting_ledger(self):
        merchant, _ = self.paystack_transport()
        _, headers, withdrawal = self.customer("paystack-disputed", ngn=True)
        reference = self.initialize_paystack(headers).json()["reference"]
        verify = f"paystack/deposit/verify/{reference}"
        original = self.client.get(verify, headers=headers).json()["transaction_id"]
        payment = merchant["payments"][reference]
        self.assertEqual(self.paystack_notify({"transaction": payment}, event="charge.dispute.create").status_code, 200)
        self.assertTrue(self.client.get(verify, headers=headers).json()["under_review"])
        self.assertEqual(self.client.post("monnify/withdraw", headers=headers, json=withdrawal).status_code, 409)
        ledger = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual([row["id"] for row in ledger], [original])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "200.00")

    def test_paystack_full_refund_requires_provider_evidence_and_compensates_once(self):
        from sqlalchemy.exc import DBAPIError
        merchant, _ = self.paystack_transport()
        _, headers, _ = self.customer("paystack-refund", ngn=True)
        reference = self.initialize_paystack(headers).json()["reference"]
        verify = f"paystack/deposit/verify/{reference}"
        original_id = self.client.get(verify, headers=headers).json()["transaction_id"]
        payment = merchant["payments"][reference]
        payment["status"] = "reversed"
        self.assertTrue(self.client.get(verify, headers=headers).json()["under_review"])
        refund = {
            "transaction": payment["id"], "domain": "live", "currency": "NGN",
            "status": "processed", "amount": 10000,
        }
        merchant["refunds"][31] = refund
        reverse = f"admin/paystack/deposits/{reference}/reverse"
        payload = {"reason": "Confirmed merchant refund case", "refund_id": 31}
        self.assertEqual(self.client.post(reverse, headers=self.admin_headers, json=payload).status_code, 409)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "200.00")
        refund["amount"] = 20000
        self.assertEqual(self.client.post(reverse, headers=self.admin_headers, json=payload).json()["status"], "reversed")
        self.assertEqual(self.client.post(reverse, headers=self.admin_headers, json=payload).json()["status"], "reversed")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertCountEqual([row["direction"] for row in history], ["credit", "debit"])
        self.assertIn(original_id, [row["id"] for row in history])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "0.00")
        with self.assertRaisesRegex(DBAPIError, "Cannot downgrade while Paystack records exist"):
            self.run_downgrade_step("ac31c4f65d20_add_paystack_deposits")

    def withdrawal_transport(self):
        from app.core.config import settings
        from app.paystack import banks

        merchant, transport = self.paystack_transport()
        upstream = transport.side_effect
        merchant.update(transfers={}, recipients={}, transfer_status="success", transfer_timeout=False,
                        transfer_verify_timeout=False, bank_timeout=False, balance_kobo=100_000_000,
                        definitive_rejection=False)
        counter = uuid4().int % 10**10
        bank = {"code": "001", "id": 10, "name": "Fixture Bank", "active": True, "is_deleted": False,
                "currency": "NGN", "country": "Nigeria", "type": "nuban"}

        def request(method, url, **kwargs):
            prefix = "https://api.paystack.co"
            path = url.removeprefix(prefix)
            params = kwargs.get("params", {})
            payload = kwargs.get("json", {})
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer sk_live_fixture")
            status = 200
            envelope = None
            if path == "/bank":
                if merchant["bank_timeout"]:
                    raise httpx.ReadTimeout("fixture bank timeout")
                self.assertEqual(params["country"], "nigeria")
                self.assertEqual(params["use_cursor"], "true")
                if params.get("next") == "fixture-next":
                    data, cursor = [{**bank, "id": 11, "code": "999992", "name": "OPay"}], None
                else:
                    data, cursor = [bank], "fixture-next"
                envelope = {"status": True, "data": data, "meta": {"next": cursor}}
            elif method == "GET" and path == "/balance":
                data = [{"currency": "NGN", "balance": merchant["balance_kobo"]}]
            elif path == "/bank/resolve":
                number = params["account_number"]
                if number == "0000000000":
                    status, data = 422, None
                else:
                    self.assertIsInstance(number, str)
                    data = {"account_number": number, "account_name": "VERIFIED FIXTURE OWNER", "bank_id": 10}
            elif method == "POST" and path == "/transferrecipient":
                key = (payload["bank_code"], payload["account_number"])
                data = merchant["recipients"].get(key)
                if data is None:
                    identifier = counter + len(merchant["recipients"]) + 1
                    data = {"id": identifier, "recipient_code": f"RCP_fixture{identifier}", "domain": "live",
                            "currency": "NGN", "type": "nuban", "active": True, "is_deleted": False,
                            "details": {"account_number": key[1], "bank_code": key[0]}}
                    merchant["recipients"][key] = data
                if merchant.get("recipient_timeout"):
                    raise httpx.ReadTimeout("fixture recipient timeout")
            elif method == "GET" and path.startswith("/transferrecipient/"):
                data = next(row for row in merchant["recipients"].values()
                            if row["recipient_code"] == path.rsplit("/", 1)[1])
            elif method == "POST" and path == "/transfer":
                if merchant.get("definitive_rejection"):
                    return httpx.Response(400, json={"status": False, "message": "Insufficient transfer balance"},
                                          request=httpx.Request(method, url))
                if merchant.get("missing_timeout"):
                    raise httpx.ReadTimeout("fixture timeout before provider receipt")
                ref = payload["reference"]
                self.assertRegex(ref, r"^wd-[0-9a-f]{32}$")
                self.assertIs(type(payload["amount"]), int)
                self.assertEqual(payload["currency"], "NGN")
                self.assertEqual(payload["source"], "balance")
                recipient = next(row for row in merchant["recipients"].values()
                                 if row["recipient_code"] == payload["recipient"])
                if ref not in merchant["transfers"]:
                    identifier = 2**63 + counter + len(merchant["transfers"])
                    merchant["transfers"][ref] = {
                        "id": identifier, "reference": ref, "recipient": recipient,
                        "transfer_code": f"TRF_fixture{identifier}", "currency": "NGN",
                        "source": "balance", "domain": "live", "amount": payload["amount"],
                        "status": merchant["transfer_status"],
                    }
                data = {**merchant["transfers"][ref], "recipient": recipient["id"],
                        "status": "otp" if merchant["transfer_status"] == "otp" else "pending"}
                if merchant["transfer_timeout"]:
                    raise httpx.ReadTimeout("fixture transfer timeout")
            elif method == "GET" and path.startswith("/transfer/verify/"):
                if merchant["transfer_verify_timeout"]:
                    raise httpx.ReadTimeout("fixture verify timeout")
                data = merchant["transfers"].get(path.rsplit("/", 1)[1])
                status = 404 if data is None else 200
            else:
                return upstream(method, url, **kwargs)
            return httpx.Response(status, json=envelope or {"status": status == 200, "data": data},
                                  request=httpx.Request(method, url))

        transport.side_effect = request
        options = patch.multiple(settings, PAYSTACK_WITHDRAWALS_ENABLED=True,
                                 PAYSTACK_WITHDRAWAL_MIN_KOBO=10000, PAYSTACK_WITHDRAWAL_MAX_KOBO=100000,
                                 PAYSTACK_WITHDRAWAL_DAILY_KOBO=150000, PAYSTACK_WITHDRAWAL_FEE_KOBO=100,
                                 PAYSTACK_WITHDRAWAL_PROVIDER_RESERVE_KOBO=1000)
        options.start()
        self.addCleanup(options.stop)
        cache = patch.object(banks, "_cache", {})
        cache.start()
        self.addCleanup(cache.stop)
        return merchant, transport

    def add_fixture_beneficiary(self, headers, *, number="0000000001"):
        result = self.client.post("paystack/beneficiaries", headers=headers,
                                  json={"bank_code": "001", "account_number": number})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def approve_fixture_beneficiary(self, beneficiary, *, name=None, headers=None):
        return self.client.post(f"admin/paystack/beneficiaries/{beneficiary['id']}/approve",
                                headers=headers or self.admin_headers, json={
            "confirmed_account_name": name or beneficiary["account_name"], "evidence_reference": "CASE-001",
        })

    def quote_fixture(self, headers, beneficiary, amount=20000):
        return self.client.post("paystack/withdraw/quote", headers=headers, json={
            "beneficiary_id": beneficiary["id"], "amount_kobo": amount,
        })

    def withdraw_fixture(self, headers, beneficiary, amount=20000, *, key="fixture-withdrawal", pin="1234",
                         quote_token=None, auto_quote=True):
        if auto_quote:
            quote_token = self.quote_fixture(headers, beneficiary, amount).json().get("quote_token")
        return self.client.post("paystack/withdraw", headers={**headers, "Idempotency-Key": key}, json={
            "beneficiary_id": beneficiary["id"], "amount_kobo": amount, "transaction_pin": pin,
            "quote_token": quote_token,
        })

    def fund_fixture_wallet(self, user_id, amount="1000.00"):
        from app.models import Wallet
        from app.wallet.service import WalletService
        with self.session.begin() as db:
            wallet_id = db.scalar(select(Wallet.id).where(Wallet.user_id == user_id))
            WalletService.credit(db, wallet_id=wallet_id, amount=Decimal(amount), reference="fixture-" + uuid4().hex)

    def test_admin_withdrawal_report_filters_and_export_omit_full_bank_account(self):
        self.withdrawal_transport()
        user_id, headers, _ = self.customer("admin-withdrawal-report", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers, number="0000000042")
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        created = self.withdraw_fixture(headers, beneficiary, key="report-withdrawal-01")
        self.assertEqual(created.status_code, 202, created.text)
        reference = created.json()["reference"]

        filtered = self.client.get(
            "admin/paystack/withdrawals", headers=self.admin_headers,
            params={"user_id": str(user_id), "reference": reference[:8], "minimum_amount_kobo": 20000},
        )
        self.assertEqual(filtered.status_code, 200, filtered.text)
        self.assertEqual([row["reference"] for row in filtered.json()], [reference])
        self.assertEqual(filtered.json()[0]["user_id"], str(user_id))
        self.assertNotIn("account_number", filtered.json()[0])

        exported = self.client.get(
            "admin/paystack/withdrawals/export.csv", headers=self.admin_headers,
            params={"user_id": str(user_id), "reference": reference},
        )
        self.assertEqual(exported.status_code, 200, exported.text)
        self.assertIn(reference, exported.text)
        self.assertNotIn("0000000042", exported.text)
        self.assertEqual(self.client.get("admin/paystack/withdrawals").status_code, 401)

    def test_beneficiary_rejection_is_audited_persisted_and_notified(self):
        self.withdrawal_transport()
        _, customer, _ = self.customer("beneficiary-rejected", ngn=True)
        beneficiary = self.add_fixture_beneficiary(customer, number="0000000098")
        self.assertEqual(beneficiary["status"], "pending_review")
        self.assertEqual(self.client.get("admin/paystack/beneficiaries", headers=self.admin_headers,
                                         params={"status": "pending_review"}).status_code, 200)
        rejected = self.client.post(
            f"admin/paystack/beneficiaries/{beneficiary['id']}/reject", headers=self.admin_headers,
            json={"reason": "Ownership evidence did not match"},
        )
        self.assertEqual(rejected.status_code, 200, rejected.text)
        self.assertEqual(rejected.json()["status"], "rejected")
        rows = self.client.get("paystack/beneficiaries", headers=customer).json()
        self.assertEqual(rows[0]["status"], "rejected")
        notifications = self.client.get("notifications", headers=customer).json()["items"]
        self.assertTrue(any("Ownership evidence did not match" in item["message"] for item in notifications))
        self.assertEqual(self.client.post(
            f"paystack/withdraw/quote", headers=customer,
            json={"beneficiary_id": beneficiary["id"], "amount_kobo": 20000},
        ).json()["beneficiary_eligible"], False)
        self.assertIn(self.client.post(
            f"admin/paystack/beneficiaries/{beneficiary['id']}/reject", headers=customer,
            json={"reason": "Customer cannot reject"},
        ).status_code, (401, 403))
        self.assertEqual(self.client.post(
            f"admin/paystack/beneficiaries/{beneficiary['id']}/reject", headers=self.admin_headers,
            json={"reason": "no"},
        ).status_code, 422)

    def test_withdrawal_bank_directory_recipient_ownership_and_recovery(self):
        from app.paystack import banks
        merchant, transport = self.withdrawal_transport()
        _, headers, _ = self.customer("withdraw-bank", ngn=True)
        _, other, _ = self.customer("withdraw-bank-other", ngn=True)
        directory = self.client.get("paystack/banks?q=opay", headers=headers)
        self.assertEqual(directory.json(), {"banks": [{"name": "OPay", "code": "999992"}], "stale": False})
        self.assertEqual(sum(call.args[1].endswith("/bank") for call in transport.call_args_list), 2)
        self.assertEqual(self.client.get("paystack/banks", headers=headers).status_code, 200)
        self.assertEqual(sum(call.args[1].endswith("/bank") for call in transport.call_args_list), 2)
        cached_at, cached = banks._cache["live"]
        banks._cache["live"] = cached_at - 600, cached
        merchant["bank_timeout"] = True
        self.assertTrue(self.client.get("paystack/banks", headers=headers).json()["stale"])
        banks._cache["live"] = cached_at - 4000, cached
        self.assertEqual(self.client.get("paystack/banks", headers=headers).status_code, 502)
        merchant["bank_timeout"] = False
        self.assertEqual(self.client.post("paystack/validate-bank-account", headers=headers, json={
            "bank_code": "001", "account_number": "0000000000",
        }).status_code, 422)
        self.assertEqual(self.client.post("paystack/beneficiaries", headers=headers, json={
            "bank_code": "001", "account_number": "0000000001", "account_name": "FABRICATED NAME",
        }).status_code, 422)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.add_fixture_beneficiary(headers), beneficiary)
        self.assertEqual(beneficiary["status"], "pending_review")
        self.assertEqual(self.withdraw_fixture(headers, beneficiary).status_code, 403)
        self.assertEqual(self.withdraw_fixture(other, beneficiary).status_code, 404)
        self.assertIn(self.approve_fixture_beneficiary(beneficiary, headers=other).status_code, (401, 403))
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary, name="Different owner").status_code, 409)
        merchant["recipient_timeout"] = True
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 502)
        merchant["recipient_timeout"] = False
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).json()["status"], "verified")
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).json()["status"], "verified")
        self.assertEqual(len(merchant["recipients"]), 1)
        self.assertEqual(self.client.get("paystack/beneficiaries", headers=other).json(), [])

    def test_withdrawal_kyc_and_persistent_pin_limits(self):
        from app.models import TransactionPinAttempts
        merchant, _ = self.withdrawal_transport()
        user_id, headers, legacy = self.customer("withdraw-pin")
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        self.fund_fixture_wallet(user_id)
        self.set_kyc(user_id, "rejected")
        self.assertTrue(self.client.get("auth/capabilities", headers=headers).json()["ngn_wallet_eligible"])
        for _ in range(4):
            self.assertEqual(self.withdraw_fixture(headers, beneficiary, pin="1111").status_code, 401)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, pin="1111").status_code, 429)
        with self.session() as db:
            attempts = db.get(TransactionPinAttempts, user_id)
            self.assertEqual(attempts.failures, 5)
            self.assertIsNotNone(attempts.blocked_until)
        locked = self.withdraw_fixture(headers, beneficiary)
        self.assertEqual(locked.status_code, 429)
        self.assertIn("Retry-After", locked.headers)
        self.assertEqual(self.client.post("auth/transaction-pin", headers=headers, json={
            "pin": "9999", "current_pin": "1234",
        }).status_code, 429)
        invalid = self.client.post("paystack/withdraw", headers={**headers, "Idempotency-Key": "valid"}, json={
            "amount_kobo": 10000, "transaction_pin": "4321",
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("4321", invalid.text)
        self.assertFalse(merchant["transfers"])

    def test_withdrawal_limits_held_and_disputed_funds(self):
        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-held", ngn=True)
        deposit = self.initialize_paystack(headers).json()["reference"]
        self.review_ngn(user_id, False)
        self.assertEqual(self.client.get(f"paystack/deposit/verify/{deposit}", headers=headers).json()["status"], "held")
        self.review_ngn(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        quote = self.quote_fixture(headers, beneficiary).json()
        self.assertEqual(quote["available_spendable_balance_kobo"], 0)
        self.assertIn("insufficient_balance", quote["unavailable_reasons"])
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, amount=9000).status_code, 422)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary).status_code, 400)
        self.assertEqual(self.client.post(f"paystack/deposit/{deposit}/release", headers=headers).json()["status"], "credited")
        self.assertEqual(self.paystack_notify({"transaction": merchant["payments"][deposit]},
                                             event="charge.dispute.create").status_code, 200)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, amount=10000).status_code, 409)
        with patch("app.core.config.settings.PAYSTACK_WITHDRAWALS_ENABLED", False):
            self.assertEqual(self.withdraw_fixture(headers, beneficiary, amount=10000).status_code, 503)
        self.assertFalse(merchant["transfers"])

    def test_withdrawal_quote_configuration_authorization_and_accuracy(self):
        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-quote", ngn=True)
        _, other, _ = self.customer("withdraw-quote-other", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertFalse(self.quote_fixture(headers, beneficiary).json()["beneficiary_eligible"])
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        self.assertEqual(self.quote_fixture(other, beneficiary).status_code, 404)
        self.assertEqual(self.quote_fixture({}, beneficiary).status_code, 401)
        result = self.quote_fixture(headers, beneficiary)
        self.assertEqual(result.headers["Cache-Control"], "no-store")
        quote = result.json()
        self.assertTrue(quote["available"])
        self.assertEqual([quote[field] for field in (
            "amount_kobo", "fee_kobo", "total_debit_kobo", "minimum_kobo", "maximum_kobo",
            "available_spendable_balance_kobo",
        )], [20000, 100, 20100, 10000, 100000, 100000])
        self.assertEqual(self.client.get("paystack/withdrawals", headers=headers).json(), [])
        with patch("app.core.config.settings.PAYSTACK_WITHDRAWAL_FEE_KOBO", None):
            unavailable = self.quote_fixture(headers, beneficiary).json()
            self.assertFalse(unavailable["available"])
            self.assertIn("configuration_unavailable", unavailable["unavailable_reasons"])
            self.assertIsNone(unavailable["fee_kobo"])
            self.assertIsNone(unavailable["quote_token"])
            self.assertEqual(self.withdraw_fixture(headers, beneficiary, auto_quote=False,
                                                   quote_token=quote["quote_token"]).status_code, 503)
        self.assertFalse(merchant["transfers"])

    def test_withdrawal_quote_expired_changed_and_mismatched_terms(self):
        import jwt
        from app.paystack.withdrawals import QUOTE_AUDIENCE, quote_key

        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-quote-stale", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        token = self.quote_fixture(headers, beneficiary).json()["quote_token"]
        claims = jwt.decode(token, quote_key(), algorithms=["HS256"], audience=QUOTE_AUDIENCE)
        expired = jwt.encode({**claims, "exp": 1}, quote_key(), algorithm="HS256")
        for invalid in (None, expired, token + "broken"):
            self.assertEqual(self.withdraw_fixture(headers, beneficiary, auto_quote=False,
                                                   quote_token=invalid).status_code, 409)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, 21000, auto_quote=False,
                                               quote_token=token).status_code, 409)
        with patch("app.core.config.settings.PAYSTACK_WITHDRAWAL_FEE_KOBO", 101):
            self.assertEqual(self.withdraw_fixture(headers, beneficiary, auto_quote=False,
                                                   quote_token=token).status_code, 409)
        self.assertFalse(merchant["transfers"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, auto_quote=False,
                                               quote_token=token).status_code, 202)

    def test_mobile_auth_validation_does_not_echo_secrets(self):
        from pydantic import ValidationError
        from app.core.config import Settings

        invalid = self.client.post("auth/reset-password", json={
            "token": "private-reset-input", "new_password": "secret",
        })
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("private-reset-input", invalid.text)
        self.assertNotIn('"input"', invalid.text)
        with self.assertRaises(ValidationError):
            Settings(BYTID_REDIRECT_URL="http://app.example.com/kyc/done")
        with self.assertRaises(ValidationError):
            Settings(BYTID_REDIRECT_URL="https://app.example.com/kyc/done#bad")

    def test_withdrawal_success_and_idempotent_fee_accounting(self):
        from sqlalchemy.exc import DBAPIError
        merchant, transport = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-success", ngn=True)
        _, other, _ = self.customer("withdraw-success-other", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        first = self.withdraw_fixture(headers, beneficiary)
        self.assertEqual(first.status_code, 202, first.text)
        result = first.json()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["total_debit_kobo"], 20100)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary).json(), result)
        self.assertEqual(self.withdraw_fixture(headers, beneficiary, amount=30000).status_code, 409)
        self.assertEqual(sum(call.args[:2] == ("POST", "https://api.paystack.co/transfer")
                             for call in transport.call_args_list), 1)
        reference = result["reference"]
        self.assertEqual(self.client.get(f"paystack/withdrawals/{reference}", headers=other).status_code, 404)
        self.assertEqual(self.client.get("paystack/withdrawals", headers=headers).json(), [result])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "799.00")
        self.assertEqual(merchant["transfers"][reference]["amount"], 20000)
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from alembic.script import ScriptDirectory
        from app.database.database import engine
        migration = ScriptDirectory.from_config(Config("alembic.ini")).get_revision("d94b08a346cf").module
        with self.assertRaisesRegex(DBAPIError, "Cannot downgrade while withdrawal or PIN attempt records exist"):
            with engine.begin() as connection, Operations.context(MigrationContext.configure(connection)):
                migration.downgrade()

    def test_withdrawal_concurrent_reservations_cannot_double_spend(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier

        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-concurrency", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        barrier = Barrier(2)
        def take(key):
            barrier.wait(timeout=5)
            return self.withdraw_fixture(headers, beneficiary, amount=60000, key=key)
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(take, "one"), pool.submit(take, "two")
            self.assertCountEqual([first.result(timeout=20).status_code, second.result(timeout=20).status_code],
                                  [202, 400])
        self.assertEqual(len(merchant["transfers"]), 1)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "399.00")

    def test_withdrawal_authoritative_failure_reversal_and_webhook_order(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from app.models import PaystackEvent

        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-reversal", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        merchant["transfer_status"] = "failed"
        failed = self.withdraw_fixture(headers, beneficiary).json()
        self.assertEqual(failed["status"], "failed")
        self.assertIsNotNone(failed["refund_transaction_id"])
        merchant["transfer_status"] = "success"
        completed = self.withdraw_fixture(headers, beneficiary, key="retry-after-failure").json()
        self.assertEqual(completed["status"], "completed")
        reference = completed["reference"]
        provider = merchant["transfers"][reference]
        self.assertEqual(self.paystack_notify(provider, event="transfer.failed", version="invalid").status_code, 401)
        self.assertEqual(self.paystack_notify({**provider, "status": "failed"}, event="transfer.failed").status_code, 200)
        self.client.post("admin/paystack/reconcile", headers=self.admin_headers)
        self.assertEqual(self.client.get(f"paystack/withdrawals/{reference}", headers=headers).json()["status"], "completed")
        provider["status"] = "reversed"
        self.assertEqual(self.paystack_notify(provider, event="transfer.reversed").status_code, 200)
        self.assertEqual(self.paystack_notify(provider, event="transfer.reversed").status_code, 200)
        gate = Barrier(2)
        def reconcile(path):
            gate.wait(timeout=5)
            return self.client.post(path, headers=self.admin_headers)
        endpoint = f"admin/paystack/withdrawals/{reference}/reconcile"
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(reconcile, endpoint), pool.submit(reconcile, "admin/paystack/reconcile")
            self.assertEqual([first.result(timeout=20).status_code, second.result(timeout=20).status_code], [200, 200])
        reversed_row = self.client.get(f"paystack/withdrawals/{reference}", headers=headers).json()
        self.assertEqual(reversed_row["status"], "reversed")
        self.assertEqual(self.client.post(endpoint, headers=self.admin_headers).json()["refund_transaction_id"],
                         reversed_row["refund_transaction_id"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual(sum(item["transaction_type"] == "withdrawal_refund" for item in history), 2)
        with self.session() as db:
            events = db.scalars(select(PaystackEvent).where(
                PaystackEvent.reference == reference, PaystackEvent.kind == "transfer.reversed",
            )).all()
            self.assertEqual(len(events), 1)
            self.assertTrue(events[0].processed)

    def test_withdrawal_liquidity_preflight_and_admin_low_balance_status(self):
        merchant, _ = self.withdrawal_transport()
        # NGN 200 principal plus the configured NGN 10 provider reserve is 21,000 kobo.
        merchant["balance_kobo"] = 10_999
        user_id, headers, _ = self.customer("withdraw-no-merchant-liquidity", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)

        result = self.withdraw_fixture(headers, beneficiary)
        self.assertEqual(result.status_code, 503)
        self.assertIn("liquidity", result.json()["detail"].lower())
        self.assertFalse(merchant["transfers"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        self.assertEqual(self.client.get("paystack/withdrawals", headers=headers).json(), [])

        report = self.client.get("admin/paystack/withdrawals/liquidity", headers=self.admin_headers)
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json()["status"], "low")
        self.assertEqual(report.json()["available_balance_kobo"], 10_999)

    def test_definitive_provider_rejection_refunds_once(self):
        merchant, _ = self.withdrawal_transport()
        merchant["definitive_rejection"] = True
        user_id, headers, _ = self.customer("withdraw-provider-rejection", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        result = self.withdraw_fixture(headers, beneficiary)
        self.assertEqual(result.status_code, 202)
        self.assertEqual(result.json()["status"], "failed")
        self.assertIsNotNone(result.json()["refund_transaction_id"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        repeated = self.withdraw_fixture(headers, beneficiary)
        self.assertEqual(repeated.status_code, 202)
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual(sum(row["transaction_type"] == "withdrawal_refund" for row in history), 1)

    def test_repeated_provider_404s_never_refund_and_stop_automatic_retry(self):
        merchant, _ = self.withdrawal_transport()
        merchant["missing_timeout"] = True
        user_id, headers, _ = self.customer("withdraw-404-keeps-reserved", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        created = self.withdraw_fixture(headers, beneficiary).json()
        reference = created["reference"]
        merchant["missing_timeout"] = False
        endpoint = f"admin/paystack/withdrawals/{reference}/reconcile"
        for _ in range(8):
            response = self.client.post(endpoint, headers=self.admin_headers)
            self.assertEqual(response.status_code, 200)
        row = response.json()
        self.assertEqual(row["status"], "provider_review")
        self.assertIsNone(row["refund_transaction_id"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "799.00")

    def test_evidence_based_unknown_recovery_is_audited_and_idempotent(self):
        from app.models import AdminAuditLog
        merchant, _ = self.withdrawal_transport()
        merchant["missing_timeout"] = True
        user_id, headers, _ = self.customer("withdraw-evidence-recovery", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        unknown = self.withdraw_fixture(headers, beneficiary).json()
        self.assertEqual(unknown["status"], "unknown")
        merchant["missing_timeout"] = False
        path = f"admin/paystack/withdrawals/{unknown['reference']}/recover-failed"
        payload = {"reason": "Provider support confirmed no transfer was accepted",
                   "provider_evidence_reference": "PSK-SUPPORT-CASE-9021"}
        recovered = self.client.post(path, headers=self.admin_headers, json=payload)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json()["status"], "failed")
        self.assertIsNotNone(recovered.json()["refund_transaction_id"])
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        repeated = self.client.post(path, headers=self.admin_headers, json=payload)
        self.assertEqual(repeated.status_code, 409)
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual(sum(item["transaction_type"] == "withdrawal_refund" for item in history), 1)
        with self.session() as db:
            audit = db.scalar(select(AdminAuditLog).where(
                AdminAuditLog.action == "confirm_nonacceptance_and_refund",
                AdminAuditLog.resource_id == unknown["reference"],
            ))
            self.assertIsNotNone(audit)
            self.assertEqual(audit.extra_data["provider_evidence_reference"], "PSK-SUPPORT-CASE-9021")

    def test_withdrawal_timeout_approval_and_restart_reconciliation(self):
        import subprocess
        import sys
        from datetime import datetime, timedelta, timezone
        from app.models import PaystackWithdrawal

        merchant, _ = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-restart", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        merchant["transfer_status"] = "otp"
        merchant["transfer_timeout"] = merchant["transfer_verify_timeout"] = True
        unknown = self.withdraw_fixture(headers, beneficiary).json()
        self.assertEqual(unknown["status"], "unknown")
        reference = unknown["reference"]
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "799.00")
        merchant["transfer_verify_timeout"] = False
        endpoint = f"admin/paystack/withdrawals/{reference}/reconcile"
        self.assertEqual(self.client.post(endpoint, headers=self.admin_headers).json()["status"], "approval_required")
        transfer = merchant["transfers"][reference]
        transfer["status"] = "pending"
        self.assertEqual(self.client.post(endpoint, headers=self.admin_headers).json()["status"], "pending")
        transfer["status"] = "success"
        with self.session.begin() as db:
            db.get(PaystackWithdrawal, reference).checked_at = datetime.now(timezone.utc) - timedelta(minutes=10)
        program = """
import json
import runpy
import sys
from unittest.mock import patch
import httpx

transfer = json.load(sys.stdin)
def verify(method, url, **kwargs):
    assert method == "GET" and url.startswith("https://api.paystack.co/")
    matches = url == "https://api.paystack.co/transfer/verify/" + transfer["reference"]
    return httpx.Response(200 if matches else 404, json={"status": matches, "data": transfer if matches else None},
                          request=httpx.Request(method, url))
with patch("app.paystack.client.httpx.request", side_effect=verify):
    runpy.run_module("scripts.reconcile_paystack", run_name="__main__")
"""
        process = subprocess.run(
            [sys.executable, "-c", program], input=json.dumps(transfer), text=True,
            capture_output=True, timeout=55, env={
                **os.environ, "PAYSTACK_ENABLED": "true", "PAYSTACK_LIVE_ENABLED": "true",
                "PAYSTACK_WITHDRAWALS_ENABLED": "false", "PAYSTACK_BASE_URL": "https://api.paystack.co",
                "PAYSTACK_SECRET_KEY": "sk_live_fixture",
            },
        )
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertGreaterEqual(json.loads(process.stdout)["withdrawals_checked"], 1)
        self.assertEqual(self.client.get(f"paystack/withdrawals/{reference}", headers=headers).json()["status"], "completed")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "799.00")

    def test_withdrawal_operator_retry_uses_the_same_reference(self):
        merchant, transport = self.withdrawal_transport()
        user_id, headers, _ = self.customer("withdraw-operator-retry", ngn=True)
        self.fund_fixture_wallet(user_id)
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(self.approve_fixture_beneficiary(beneficiary).status_code, 200)
        merchant["missing_timeout"] = True
        result = self.withdraw_fixture(headers, beneficiary).json()
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(merchant["transfers"])
        merchant["missing_timeout"] = False
        path = f"admin/paystack/withdrawals/{result['reference']}/retry"
        self.assertIn(self.client.post(path, headers=headers, json={
            "reason": "Provider check", "provider_evidence_reference": "PSK-CASE-12345",
        }).status_code, (401, 403))
        retry = self.client.post(path, headers=self.admin_headers, json={
            "reason": "Provider reference investigated", "provider_evidence_reference": "PSK-CASE-12345",
        })
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json()["reference"], result["reference"])
        self.assertEqual(self.client.post(path, headers=self.admin_headers, json={
            "reason": "Duplicate retry", "provider_evidence_reference": "PSK-CASE-12345",
        }).status_code, 409)
        sent_references = [call.kwargs["json"]["reference"] for call in transport.call_args_list
                           if call.args[:2] == ("POST", "https://api.paystack.co/transfer")]
        self.assertEqual(sent_references, [result["reference"]] * 2)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "799.00")

    def test_withdrawal_legacy_monnify_status_refund_is_idempotent(self):
        from app.models import Wallet
        from app.wallet.service import WalletService
        user_id, headers, _ = self.customer("withdraw-legacy-reconcile", ngn=True)
        self.fund_fixture_wallet(user_id)
        reference = "legacy-payout-reference"
        with self.session.begin() as db:
            wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
            WalletService.reserve_for_withdrawal(
                db, wallet_id=wallet.id, amount=Decimal("200.00"), reference=reference,
                provider="monnify",
            )

        route = f"admin/monnify/withdrawals/{reference}/reconcile"
        evidence = {"reference": reference, "currency": "NGN", "amount": "201.00", "status": "REVERSED"}
        with patch("app.monnify.service.MonnifyService.get_single_transfer_status", return_value=evidence):
            self.assertEqual(self.client.post(route, headers=self.admin_headers).status_code, 502)
            self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "800.00")
            evidence["amount"] = "200.00"
            self.assertEqual(self.client.post(route, headers=self.admin_headers).json()["status"], "reversed")
            self.assertEqual(self.client.post(route, headers=self.admin_headers).json()["status"], "reversed")
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "1000.00")
        history = self.client.get("wallet/transactions", headers=headers).json()
        self.assertEqual(sum(row["transaction_type"] == "withdrawal_refund" for row in history), 1)

    def changenow_transport(self):
        fixture = {"created": {}, "requests": [], "timeout": False, "read_timeout": False,
                   "bad_deposit": False, "quote_status": 200, "address_valid": True}
        assets = [
            {"ticker": ticker, "network": network, "name": name, "isFiat": fiat, "buy": True, "sell": True,
             "supportsFixedRate": True, "hasExternalId": memo, "isExtraIdSupported": memo, "tokenContract": None}
            for ticker, network, name, fiat, memo in (
                ("btc", "btc", "Bitcoin", False, False),
                ("eth", "eth", "Ethereum", False, False),
                ("eth", "arbitrum", "Ethereum Arbitrum", False, False),
                ("xrp", "xrp", "Ripple", False, True),
                ("ngn", "ngn", "Nigerian Naira", True, False),
            )
        ]
        prefix = "https://api.changenow.io"

        def response(method, url, **kwargs):
            from datetime import datetime, timedelta, timezone
            self.assertTrue(url.startswith(prefix + "/"))
            self.assertEqual(kwargs["headers"]["x-changenow-api-key"], "test-changenow-key")
            path = url.removeprefix(prefix)
            params = kwargs.get("params", {})
            fixture["requests"].append((method, path, params))
            pair_keys = ("fromCurrency", "toCurrency", "fromNetwork", "toNetwork", "flow")
            if path == "/v2/exchange/currencies":
                result = assets
            elif path == "/v2/exchange/range":
                result = {**params, "minAmount": "0.001", "maxAmount": "2"}
            elif path == "/v2/exchange/estimated-amount":
                if fixture["quote_status"] != 200:
                    return httpx.Response(fixture["quote_status"], json={"message": "provider text"}, request=httpx.Request(method, url))
                fixed = params["flow"] == "fixed-rate"
                if fixed:
                    self.assertEqual(params["useRateId"], "true")
                result = {
                    **{key: params[key] for key in pair_keys}, "type": "direct",
                    "fromAmount": params["fromAmount"], "toAmount": "1.25",
                    "rateId": "fixed-provider-rate" if fixed else None,
                    "validUntil": (datetime.now(timezone.utc) + timedelta(minutes=3)).isoformat() if fixed else None,
                    "depositFee": "0.0001", "withdrawalFee": "0.0002",
                }
            elif path == "/v2/markets/estimate":
                result = {**params, "toAmount": "72000.123456"}
            elif path == "/v2/validate/address":
                self.assertIn("network", params)
                self.assertNotIn("extraId", params)
                result = {"result": fixture["address_valid"], "isActivated": None}
            elif path == "/v2/exchange":
                data = kwargs["json"]
                self.assertEqual(method, "POST")
                identifier = uuid4().hex[:14]
                fixture["created"][identifier] = {
                    **{key: data[key] for key in pair_keys}, "type": "direct", "id": identifier,
                    "fromAmount": data["fromAmount"], "toAmount": "1.25",
                    "payinAddress": None if fixture["bad_deposit"] else "provider-deposit-address",
                    "payinExtraId": "001" if data["fromCurrency"] == "xrp" else None,
                    "payoutAddress": data["address"], "refundAddress": data.get("refundAddress"),
                    "payoutExtraId": data.get("extraId"), "refundExtraId": data.get("refundExtraId"),
                    "payload": data.get("payload"), "status": "waiting",
                    "validUntil": (datetime.now(timezone.utc) + timedelta(minutes=8)).isoformat()
                    if data["flow"] == "fixed-rate" else None,
                }
                if fixture["timeout"]:
                    raise httpx.ReadTimeout("test timeout")
                result = fixture["created"][identifier]
            elif path == "/v2/exchange/by-id":
                if fixture["read_timeout"]:
                    raise httpx.ReadTimeout("test timeout")
                result = fixture["created"].get(params["id"], {"id": params["id"], "status": "waiting"})
                if "fromAmount" in result:
                    result = {**result, "expectedAmountFrom": result["fromAmount"],
                              "expectedAmountTo": result["toAmount"]}
            else:
                raise AssertionError("Unexpected ChangeNOW endpoint")
            return httpx.Response(200, json=result, request=httpx.Request(method, url))

        get = patch("app.changenow.client.httpx.get", side_effect=lambda url, **kwargs: response("GET", url, **kwargs))
        post = patch("app.changenow.client.httpx.post", side_effect=lambda url, **kwargs: response("POST", url, **kwargs))
        get.start()
        post.start()
        self.addCleanup(get.stop)
        self.addCleanup(post.stop)
        return fixture

    def changenow_payload(self, **kwargs):
        return {"from_currency": "btc", "to_currency": "eth", "from_network": "btc", "to_network": "eth",
                "from_amount": "0.01", "address": "customer-payout-address", **kwargs}

    def changenow_submit(self, headers, payload=None, key="test-exchange", *, sign=True):
        from app.auth.security import decode_access_token
        from app.changenow.quotes import issue_quote
        body = dict(payload or self.changenow_payload())
        if sign and "quote_token" not in body and body.get("flow", "standard") == "standard":
            owner = decode_access_token(headers["Authorization"].split()[-1])
            pair = {wire: body[field] for wire, field in (
                ("fromCurrency", "from_currency"), ("toCurrency", "to_currency"),
                ("fromNetwork", "from_network"), ("toNetwork", "to_network"))}
            pair["flow"] = "standard"
            amount = Decimal(body["from_amount"])
            data = {"rate_id": None, "valid_until": None, "to_amount": Decimal("1.25")}
            # Reuse the original confirmed context on idempotent retries.
            tokens = self.__dict__.setdefault("_standard_test_quotes", {})
            scope = (owner, tuple(sorted(pair.items())), amount)
            if scope not in tokens:
                tokens[scope] = issue_quote(owner, pair, amount, data)
            body["quote_token"] = tokens[scope]
        return self.client.post("changenow/exchanges", headers={**headers, "Idempotency-Key": key}, json=body)


    def test_z_changenow_funding_requires_a_current_provider_check(self):
        fixture = self.changenow_transport()
        _, customer, _ = self.customer("crypto-current-funding", kyc=("approved",))
        _, other, _ = self.customer("crypto-other-owner", kyc=("approved",))
        with patch("app.core.config.settings.CHANGENOW_LIVE_ENABLED", True):
            self.assertEqual(self.changenow_submit(customer, sign=False).status_code, 422)
            self.assertEqual(fixture["created"], {})
            receipt = self.changenow_submit(customer).json()
            identifier = receipt["id"]
            self.assertIsNotNone(receipt["deposit_address"])
            self.assertIsNone(self.client.get("changenow/exchanges", headers=customer).json()[0]["deposit_address"])
            path = f"changenow/exchanges/{identifier}"
            self.assertEqual(self.client.get(path, headers=other).status_code, 404)
            self.assertIsNotNone(self.client.get(path, headers=customer).json()["deposit_address"])
            fixture["read_timeout"] = True
            stale = self.client.get(path, headers=customer).json()
            self.assertEqual(stale["status"], "waiting")
            self.assertIsNone(stale["deposit_address"])
            self.assertIsNone(stale["deposit_extra_id"])
            fixture["read_timeout"] = False
            fixture["created"][receipt["provider_transaction_id"]].update(status="sending", payoutHash="mock-payout-hash")
            status = self.client.get(path, headers=customer).json()
            self.assertEqual(status["payout_hash"], "mock-payout-hash")
            self.assertIsNone(status["deposit_address"])
            admin = self.client.get(f"admin/{path}", headers=self.admin_headers)
            self.assertEqual(admin.json()["payout_hash"], "mock-payout-hash")

    def test_z_changenow_discovery_prices_limits_and_quotes(self):
        fixture = self.changenow_transport()
        _, headers, _ = self.customer("changenow-discovery")
        self.assertEqual(self.client.get("changenow/networks", headers=headers).json(), ["arbitrum", "btc", "eth", "xrp"])
        self.assertEqual([item["ticker"] for item in self.client.get(
            "changenow/currencies?q=ether&network=arbitrum", headers=headers).json()], ["eth"])
        self.assertEqual(self.client.get("changenow/validate?from_currency=btc&to_currency=eth", headers=headers).status_code, 422)
        path = "changenow/validate?from_currency=btc&to_currency=eth&to_network=eth"
        self.assertTrue(self.client.get(path, headers=headers).json()["valid"])
        self.assertEqual(self.client.get(path.replace("/validate", "/limits"), headers=headers).json()["max_amount"], "2")
        self.assertEqual(self.client.get("changenow/market-price?currency=btc", headers=headers).json()["price"], "72000.123456")
        quote = self.changenow_payload()
        del quote["address"]
        self.assertEqual(self.client.post("changenow/quote", headers=headers, json={**quote, "from_amount": "0.0001"}).status_code, 422)
        result = self.client.post("changenow/quote", headers=headers, json=quote).json()
        self.assertEqual(result["to_amount"], "1.25")
        self.assertIsInstance(result["quote_token"], str)
        self.assertIsNotNone(result["valid_until"])
        capabilities = self.client.get("changenow/capabilities", headers=headers).json()
        self.assertTrue(capabilities["provider_configured"])
        self.assertFalse(capabilities["exchange_creation_enabled"])
        fixture["quote_status"] = 403
        unavailable = self.client.post("changenow/quote", headers=headers, json=quote)
        self.assertEqual(unavailable.status_code, 503)
        self.assertNotIn("provider text", unavailable.text)

    def test_z_changenow_standard_quote_rejects_expiry_and_mismatched_binding(self):
        from datetime import datetime, timedelta, timezone
        import jwt
        from fastapi import HTTPException
        from app.changenow.quotes import AUDIENCE, issue_quote, quote_key, read_quote

        owner = uuid4()
        pair = {"fromCurrency": "btc", "fromNetwork": "btc", "toCurrency": "eth",
                "toNetwork": "eth", "flow": "standard"}
        amount = Decimal("0.000000000000000123")
        payout = Decimal("0.000000000000000456")
        token = issue_quote(owner, pair, amount, {"rate_id": None, "valid_until": None, "to_amount": payout})
        self.assertEqual(read_quote(token, owner, pair, amount), (None, payout))
        for user, values, requested in [
            (uuid4(), pair, amount),
            (owner, {**pair, "toNetwork": "arbitrum"}, amount),
            (owner, pair, amount + Decimal("0.000000000000000001")),
        ]:
            with self.assertRaises(HTTPException):
                read_quote(token, user, values, requested)
        claims = jwt.decode(token, quote_key(), algorithms=["HS256"], audience=AUDIENCE)
        expired = jwt.encode({**claims, "exp": datetime.now(timezone.utc) - timedelta(seconds=1)}, quote_key(), algorithm="HS256")
        with self.assertRaises(HTTPException):
            read_quote(expired, owner, pair, amount)

    def test_z_changenow_address_memo_and_funding_gate(self):
        fixture = self.changenow_transport()
        user_id, headers, _ = self.customer("changenow-address")
        card = {"currency": "xrp", "network": "xrp", "address": "customer-payout-address", "extra_id": "00001"}
        self.assertEqual(self.client.post("changenow/validate-address", headers=headers, json=card).status_code, 403)
        self.set_kyc(user_id, "approved")
        self.assertFalse(fixture["requests"])
        self.assertTrue(self.client.post("changenow/validate-address", headers=headers, json=card).json()["memo_checked"])
        self.assertEqual(self.client.post("changenow/validate-address", headers=headers,
                                          json={**card, "extra_id": "4294967296"}).status_code, 422)
        self.assertEqual(self.client.post("changenow/validate-address", headers=headers,
                                          json={**card, "currency": "eth", "network": "eth"}).status_code, 422)
        fixture["address_valid"] = False
        self.assertFalse(self.client.post("changenow/validate-address", headers=headers, json=card).json()["valid"])
        with patch("app.core.config.settings.CHANGENOW_LIVE_ENABLED", False):
            self.assertEqual(self.changenow_submit(headers).status_code, 503)
        self.assertFalse(fixture["created"])

    def test_z_changenow_fixed_quote_binding_and_concurrent_idempotency(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        fixture = self.changenow_transport()
        _, headers, _ = self.customer("changenow-fixed", kyc=("approved", "live"))
        _, other, _ = self.customer("changenow-other", kyc=("approved", "live"))
        payload = self.changenow_payload(flow="fixed-rate")
        quote = {key: value for key, value in payload.items() if key != "address"}
        response = self.client.post("changenow/quote", headers=headers, json=quote).json()
        payload = {**payload, "quote_token": response["quote_token"], "rate_id": response["rate_id"]}
        with patch("app.core.config.settings.CHANGENOW_LIVE_ENABLED", True):
            self.assertEqual(self.changenow_submit(other, payload).status_code, 422)
            self.assertEqual(self.changenow_submit(headers, {**payload, "from_amount": "0.02"}).status_code, 422)
            barrier = Barrier(2)
            def submit():
                barrier.wait(timeout=5)
                return self.changenow_submit(headers, payload)
            with ThreadPoolExecutor(max_workers=2) as pool:
                left, right = pool.submit(submit), pool.submit(submit)
                results = [left.result(timeout=15), right.result(timeout=15)]
            created = [result for result in results if result.status_code == 201]
            self.assertEqual(len(created), 1)
            self.assertIn(next(result.status_code for result in results if result is not created[0]), (200, 202))
            self.assertEqual(results[0].json()["id"], results[1].json()["id"])
            self.assertEqual(created[0].json()["deposit_address"], "provider-deposit-address")
            self.assertEqual(self.changenow_submit(headers, payload).status_code, 200)
            self.assertEqual(self.changenow_submit(headers, payload, key="different-key").status_code, 409)
            self.assertEqual(self.changenow_submit(headers, {**payload, "address": "new-payout-address"}).status_code, 409)
        self.assertEqual(len(fixture["created"]), 1)

    def test_z_changenow_ambiguous_creation_recovery_and_kyc_revocation(self):
        fixture = self.changenow_transport()
        user_id, headers, _ = self.customer("changenow-recover", kyc=("approved", "live"))
        with patch.multiple("app.core.config.settings", CHANGENOW_LIVE_ENABLED=True,
                            CHANGENOW_PARTNER_PAYLOAD_ENABLED=True):
            fixture["timeout"] = True
            initial = self.changenow_submit(headers)
            self.assertEqual(initial.status_code, 202)
            exchange = initial.json()
            self.assertEqual(exchange["status"], "creation_unknown")
            self.assertIsNone(exchange["deposit_address"])
            self.assertEqual(self.changenow_submit(headers).json()["id"], exchange["id"])
            self.assertEqual(len(fixture["created"]), 1)
            identifier = next(iter(fixture["created"]))
            route = f"admin/changenow/exchanges/{exchange['id']}/recover"
            self.assertEqual(self.client.post(route, headers=self.admin_headers, json={
                "provider_transaction_id": "unrelated-id",
            }).status_code, 409)
            self.assertEqual(self.client.post(route, headers=self.admin_headers, json={
                "provider_transaction_id": identifier,
            }).status_code, 200)
            self.set_kyc(user_id, "revoked")
            detail = self.client.get(f"changenow/exchanges/{exchange['id']}", headers=headers).json()
            self.assertEqual(detail["provider_transaction_id"], identifier)
            self.assertIsNone(detail["deposit_address"])
            self.assertEqual(self.changenow_submit(headers).status_code, 403)

    def test_z_changenow_signed_callback_dedup_restart_and_aml(self):
        from datetime import datetime, timedelta, timezone
        from app.models import CryptoExchange
        fixture = self.changenow_transport()
        _, headers, _ = self.customer("changenow-aml", kyc=("approved", "live"))
        with patch.multiple("app.core.config.settings", CHANGENOW_LIVE_ENABLED=True,
                            CHANGENOW_WEBHOOK_ALLOW_UNSIGNED=False, CHANGENOW_WEBHOOK_SECRET="relay-fixture-key"):
            created = self.changenow_submit(headers).json()
            provider = fixture["created"][created["provider_transaction_id"]]
            provider["status"] = "verifying"
            provider["updatedAt"] = datetime.now(timezone.utc).isoformat()
            body = json.dumps({"id": created["provider_transaction_id"], "status": "finished"}).encode()
            def signed(age=0):
                timestamp = str(int(time.time()) - age)
                digest = hmac.new(b"relay-fixture-key", timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
                return self.client.post("changenow/webhook", content=body, headers={
                    "X-Alpa-Timestamp": timestamp, "X-Alpa-Signature": digest,
                })
            self.assertEqual(self.client.post("changenow/webhook", content=body).status_code, 401)
            self.assertEqual(signed(301).status_code, 401)
            fixture["read_timeout"] = True
            self.assertEqual(signed().status_code, 502)
            with self.session.begin() as db:
                row = db.get(CryptoExchange, UUID(created["id"]))
                self.assertIsNotNone(row.reconcile_requested_at)
                row.checked_at = datetime.now(timezone.utc) - timedelta(minutes=5)
            fixture["read_timeout"] = False
            self.assertGreaterEqual(self.client.post("admin/changenow/reconcile", headers=self.admin_headers).json()["checked"], 1)
            self.assertFalse(signed().json()["processed"])
            detail = self.client.get(f"changenow/exchanges/{created['id']}", headers=headers).json()
            self.assertEqual(detail["status"], "verifying")
            self.assertTrue(detail["compliance_required"])
            self.assertIsNone(detail["deposit_address"])
            self.assertTrue(detail["provider_tracking_url"].startswith("https://changenow.io/"))
            provider["status"] = "waiting"
            provider["updatedAt"] = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
            self.assertEqual(self.client.get(f"changenow/exchanges/{created['id']}", headers=headers).json()["status"], "verifying")

    def test_z_changenow_payin_memo_and_safe_migration_guard(self):
        from sqlalchemy.exc import DBAPIError
        fixture = self.changenow_transport()
        _, headers, _ = self.customer("changenow-payin-memo", kyc=("approved", "live"))
        payload = self.changenow_payload(from_currency="xrp", from_network="xrp")
        with patch("app.core.config.settings.CHANGENOW_LIVE_ENABLED", True):
            result = self.changenow_submit(headers, payload)
            self.assertEqual(result.status_code, 201)
            self.assertTrue(result.json()["deposit_memo_required"])
            self.assertEqual(result.json()["deposit_extra_id"], "001")
            fixture["bad_deposit"] = True
            ambiguous = self.changenow_submit(headers, {**payload, "from_amount": "0.02"}, key="missing-deposit")
            self.assertEqual(ambiguous.status_code, 202)
            self.assertIsNone(ambiguous.json()["deposit_address"])
        with self.assertRaisesRegex(DBAPIError, "Cannot downgrade while ChangeNOW intent records exist"):
            self.run_downgrade_step("e4176c2b051a_add_changenow_exchange_tracking")


    def test_zzz_company_finance_approvals_and_immutable_journals(self):
        from concurrent.futures import ThreadPoolExecutor
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError
        from app.auth.security import create_access_token, hash_password
        from app.models import Admin
        from app.services.finance import post_journal

        with self.session.begin() as db:
            admin_id = uuid4()
            db.add(Admin(id=admin_id, email="finance@example.com",
                         password_hash=hash_password("temporary-test"), role="finance_operator"))
        operator = {"Authorization": "Bearer " + create_access_token(str(admin_id))}
        prefix = "admin/finance"
        initial = self.client.get(f"{prefix}/statement", headers=operator).json()
        self.assertIsNone(initial["treasury_available_kobo"])
        self.assertEqual(initial["journal_customer_liability_kobo"], "0")
        _, customer, _ = self.customer("finance-unprivileged")
        self.assertEqual(self.client.get(f"{prefix}/statement", headers=customer).status_code, 401)

        def request(kind, amount, evidence=None, category=None):
            payload = {"id": str(uuid4()), "kind": kind, "amount_kobo": amount,
                       "description": "Verified finance fixture", "evidence": evidence, "category": category}
            response = self.client.post(f"{prefix}/requests", headers=operator, json=payload)
            self.assertEqual(response.status_code, 201, response.text)
            self.assertEqual(self.client.post(f"{prefix}/requests", headers=operator, json=payload).status_code, 201)
            return payload["id"]

        def approve(identifier, headers=None, approve=True):
            return self.client.post(f"{prefix}/requests/{identifier}/decision",
                                    headers=headers or self.admin_headers,
                                    json={"approve": approve, "reason": "Verified fixture evidence"})

        with self.session.begin() as db:
            post_journal(db, reference="fixture-pending-company-settlement", kind="settlement_pending",
                         description="Isolated settlement fixture",
                         entries={"pending_settlement": 50000, "opening_equity": -50000})
        statement = self.client.get(f"{prefix}/statement", headers=operator).json()
        self.assertEqual(statement["pending_settlement_kobo"], "50000")
        self.assertIsNone(statement["treasury_available_kobo"])
        expensive = request("expense", 20000, "invoice-01", "operations")
        self.assertEqual(approve(expensive).status_code, 409)
        opening = request("opening", 10000, "mock-company-bank-statement")
        self.assertEqual(approve(opening, operator).status_code, 403)
        response = approve(opening)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(approve(opening).status_code, 200)
        self.assertEqual(approve(expensive).status_code, 409)
        self.assertEqual(approve(expensive, approve=False).json()["state"], "rejected")
        self_request = str(uuid4())
        self.assertEqual(self.client.post(f"{prefix}/requests", headers=self.admin_headers, json={
            "id": self_request, "kind": "withdrawal", "amount_kobo": 1, "description": "Self approval test",
        }).status_code, 201)
        self.assertEqual(approve(self_request).status_code, 403)

        simultaneous = [request("withdrawal", 6000), request("withdrawal", 6000)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(approve, simultaneous))
        self.assertEqual(sorted(result.status_code for result in results), [200, 409])
        approved = next(result.json()["id"] for result in results if result.status_code == 200)
        held = self.client.get(f"{prefix}/statement", headers=operator).json()
        self.assertEqual((held["treasury_available_kobo"], held["treasury_reserved_kobo"]), ("4000", "6000"))
        self.assertFalse(held["external_payouts_enabled"])
        result = self.client.post(f"{prefix}/requests/{approved}/release", headers=self.admin_headers,
                                  json={"evidence": "verified cancellation"})
        self.assertEqual(result.status_code, 200, result.text)

        expense = request("expense", 1000, "invoice-02", "technology")
        self.assertEqual(approve(expense).status_code, 200)
        receipt = self.client.get(f"{prefix}/journals/finance-{expense}", headers=operator).json()
        self.assertEqual(receipt["record_type"], "internal_journal")
        self.assertEqual({row["amount_kobo"] for row in receipt["entries"]}, {"1000"})
        reversal = request("expense_reversal", 0, f"finance-{expense}")
        self.assertEqual(approve(reversal).status_code, 200)
        self.assertEqual(self.client.get(f"{prefix}/statement", headers=operator).json()["expenses_kobo"], "0")
        self.assertEqual(self.client.get(f"{prefix}/activity", headers=operator).status_code, 200)

        with self.assertRaises(ValueError), self.session.begin() as db:
            post_journal(db, reference="unbalanced", kind="fixture", description="Fixture",
                         entries={"treasury": 300, "opening_equity": -200})
        with self.assertRaisesRegex(DBAPIError, "Financial journal must balance"), self.session.begin() as db:
            db.execute(text("INSERT INTO finance_journals(reference, kind, description) "
                            "VALUES ('raw-unbalanced', 'fixture', 'Fixture')"))
        with self.assertRaisesRegex(DBAPIError, "immutable"), self.session.begin() as db:
            db.execute(text("UPDATE finance_entries SET signed_kobo = 1"))
        with self.assertRaisesRegex(DBAPIError, "immutable"), self.session.begin() as db:
            db.execute(text("INSERT INTO finance_entries(journal, account, signed_kobo) "
                            "VALUES (:ref, 'pending_settlement', 1)"), {"ref": f"finance-{expense}"})


    def test_zzz_utility_reserves_reconciles_and_refunds_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime, timezone
        from app.bigisub.purchases import PurchaseObservation, ProviderUncertain, purchase_provider
        from app.services.finance import balances, post_journal

        class MockBigisub:
            count = 0
            outcome = "pending"
            balance_kobo = 100000

            def available_balance_kobo(self):
                return self.balance_kobo

            def supports(self, product, recipient, face_kobo):
                return product == "bigisub.airtime.fixture"

            def submit(self, intent):
                self.count += 1
                if intent.recipient.endswith("9"):
                    raise ProviderUncertain()
                return f"fixture-{intent.recipient}"

            def recover_candidates(self, intent, since):
                return [f"fixture-{intent.recipient}"]

            def verify(self, provider_id):
                return PurchaseObservation(provider_id, "bigisub.airtime.fixture",
                                           provider_id.removeprefix("fixture-"), 700, self.outcome,
                                           provider_cost_restored=self.outcome == "failed",
                                           placement_time=datetime.now(timezone.utc))

        adapter = MockBigisub()
        user_id, headers, _ = self.customer("utility-verified", ngn=True)
        self.fund_fixture_wallet(user_id, "100.00")
        with self.session.begin() as db:
            post_journal(db, reference="fixture-safeguarded", kind="fixture", description="Isolated fixture",
                         entries={"restricted_funds": 10000, "customer_liability": -10000})
            post_journal(db, reference="fixture-provider", kind="fixture", description="Isolated fixture",
                         entries={"provider_prepaid": 10000, "opening_equity": -10000})

        product = "bigisub.airtime.fixture"
        pricing = "admin/pricing/" + product
        # The current pricing contract treats airtime as a variable-amount
        # service unless the fixture explicitly fixes its face-value range.
        # Keep this synthetic product fixed at the amount used by the test so
        # its explicit supplier and selling prices remain valid.
        from app.bigisub.catalogue import UtilityProduct
        terms = {"previous_version": 0, "active": True, "utility": UtilityProduct(
            service="airtime", network=1, label="Fixture airtime",
        ).model_dump(), "provider_cost_kobo": 700, "selling_price_kobo": 1000,
                 "fee_kobo": 100, "minimum_kobo": 1000, "maximum_kobo": 1000}
        self.seed_bigisub_catalogue(product, terms["utility"], 700, 1000, 1000)
        self.assertEqual(self.client.post(pricing, headers=self.admin_headers, json=terms).status_code, 201)

        def quote(recipient):
            result = self.client.post("utilities/quote", headers=headers,
                                      json={"product": product, "recipient": recipient, "face_kobo": 1000})
            self.assertEqual(result.status_code, 201, result.text)
            return result.json()

        def confirm(order):
            return self.client.post(f"utilities/purchases/{order['reference']}/confirm",
                                    headers=headers, json={"transaction_pin": "1234"})

        blocked = quote("08000000000")
        self.assertFalse(blocked["purchase_available"])
        self.assertEqual(confirm(blocked).status_code, 503)
        from app.main import app
        app.dependency_overrides[purchase_provider] = lambda: adapter
        self.addCleanup(app.dependency_overrides.pop, purchase_provider)
        purchase_mode = patch("app.core.config.settings.BIGISUB_PURCHASES_ENABLED", True)
        dispatch_mode = patch("app.core.config.settings.BIGISUB_LIVE_DISPATCH_ENABLED", True)
        purchase_mode.start()
        dispatch_mode.start()
        self.addCleanup(dispatch_mode.stop)
        self.addCleanup(purchase_mode.stop)

        adapter.balance_kobo = 0
        low_liquidity = quote("08000000008")
        denied = confirm(low_liquidity)
        self.assertEqual(denied.status_code, 503, denied.text)
        self.assertIn("liquidity", denied.json()["detail"].lower())
        self.assertEqual(adapter.count, 0)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "100.00")
        adapter.balance_kobo = 100000

        stale = quote("08000000000")
        self.assertEqual(self.client.post(pricing, headers=self.admin_headers,
                                          json={**terms, "previous_version": 1}).status_code, 201)
        self.assertEqual(confirm(stale).status_code, 409)

        sale = quote("08000000001")
        with ThreadPoolExecutor(max_workers=2) as pool:
            repeated = list(pool.map(confirm, [sale, sale]))
        self.assertEqual([response.status_code for response in repeated], [202, 202],
                         [response.text for response in repeated])
        self.assertEqual(adapter.count, 1)
        adapter.outcome = "successful"
        path = f"admin/utilities/purchases/{sale['reference']}/reconcile"
        self.assertEqual(self.client.post(path, headers=self.admin_headers).json()["status"], "fulfilled")
        self.assertEqual(self.client.post(path, headers=self.admin_headers).json()["status"], "fulfilled")

        adapter.outcome = "failed"
        failed = quote("08000000002")
        first = confirm(failed)
        self.assertEqual(first.status_code, 202, first.text)
        self.assertEqual(first.json()["status"], "refunded")
        self.assertEqual(first.json()["refund_transaction"], confirm(failed).json()["refund_transaction"])

        uncertain = quote("08000000009")
        self.assertEqual(confirm(uncertain).json()["status"], "uncertain")
        self.assertEqual(confirm(uncertain).json()["status"], "uncertain")
        self.assertEqual(confirm(quote("08000000009")).status_code, 409)
        self.assertEqual(adapter.count, 3)
        self.assertEqual(self.client.post(f"admin/utilities/purchases/{uncertain['reference']}/reconcile",
                                          headers=self.admin_headers).status_code, 409)
        from app.auth.security import create_access_token
        from app.models import Admin

        with self.session() as db:
            operator_id = db.scalar(select(Admin.id).where(Admin.email == "finance@example.com"))
        operator = {"Authorization": "Bearer " + create_access_token(str(operator_id))}
        recovery = f"admin/utilities/purchases/{uncertain['reference']}/recovery"
        wrong = self.client.post(recovery, headers=operator, json={
            "provider_reference": "wrong-reference", "evidence_reference": "mock-history-evidence",
        })
        self.assertEqual(wrong.status_code, 409)
        proposed = self.client.post(recovery, headers=operator, json={
            "provider_reference": "fixture-08000000009", "evidence_reference": "mock-history-evidence",
        })
        self.assertEqual(proposed.status_code, 201, proposed.text)
        approval = f"{recovery}/{proposed.json()['proposal']}/approve"
        self.assertEqual(self.client.post(approval, headers=operator).status_code, 403)
        attached = self.client.post(approval, headers=self.admin_headers)
        self.assertEqual(attached.status_code, 200, attached.text)
        self.assertEqual(attached.json()["status"], "pending")
        self.assertEqual(self.client.post(approval, headers=self.admin_headers).status_code, 409)
        self.assertEqual(adapter.count, 3)
        self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "78.00")
        with self.session() as db:
            actual = balances(db)
            self.assertEqual(actual["service_revenue"], -1100)
            self.assertEqual(actual["provider_cost"], 700)
            self.assertEqual(actual["utility_payable"], -1100)
            self.assertEqual(actual["provider_reserved"], 700)
            self.assertEqual(actual["treasury"], 10000)


    def test_zzzzzz_utility_supplier_liquidity_serializes_concurrent_reservations(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.bigisub.errors import ProviderUncertain
        from app.bigisub.catalogue import UtilityProduct
        from app.bigisub.purchases import purchase_provider
        from app.core.config import settings
        from app.main import app
        from app.models.utility_intent import UtilityIntent
        from app.services.finance import post_journal
        from sqlalchemy import func

        class UncertainProvider:
            submissions = 0

            def supports(self, product, recipient, face_kobo):
                return product == "bigisub.airtime.liquidity-lock"

            def available_balance_kobo(self):
                return self.balance_kobo

            def submit(self, intent):
                self.submissions += 1
                raise ProviderUncertain()

        provider = UncertainProvider()
        with self.session() as db:
            existing_reservations = db.scalar(
                select(func.coalesce(func.sum(UtilityIntent.cost_kobo), 0)).where(
                    UtilityIntent.state.in_(("dispatching", "pending", "uncertain")),
                )
            ) or 0
        # Other isolated integration cases may deliberately leave synthetic
        # pending purchases. Cover those first, then leave room for exactly one
        # of these two concurrent reservations.
        provider.balance_kobo = int(existing_reservations) + 1000
        user_id, customer, _ = self.customer("utility-liquidity-race", ngn=True)
        self.fund_fixture_wallet(user_id, "100.00")
        with self.session.begin() as db:
            post_journal(db, reference="fixture-utility-liquidity-customer", kind="fixture",
                         description="Synthetic customer wallet backing",
                         entries={"restricted_funds": 10000, "customer_liability": -10000})
            post_journal(db, reference="fixture-utility-liquidity-provider", kind="fixture",
                         description="Synthetic supplier funds for concurrency test",
                         entries={"provider_prepaid": 10000, "opening_equity": -10000})
        product = "bigisub.airtime.liquidity-lock"
        spec = UtilityProduct(service="airtime", network=1, label="Synthetic airtime")
        self.seed_bigisub_catalogue(product, spec.model_dump(), 700, 1000, 1000)
        terms = {"previous_version": 0, "active": True, "utility": spec.model_dump(),
                 "provider_cost_kobo": 700, "selling_price_kobo": 1000, "fee_kobo": 100,
                 "minimum_kobo": 1000, "maximum_kobo": 1000}
        self.assertEqual(self.client.post(f"admin/pricing/{product}", headers=self.admin_headers,
                                          json=terms).status_code, 201)
        app.dependency_overrides[purchase_provider] = lambda: provider
        self.addCleanup(app.dependency_overrides.pop, purchase_provider)
        purchase_mode = patch.object(settings, "BIGISUB_PURCHASES_ENABLED", True)
        dispatch_mode = patch.object(settings, "BIGISUB_LIVE_DISPATCH_ENABLED", True)
        purchase_mode.start()
        dispatch_mode.start()
        self.addCleanup(dispatch_mode.stop)
        self.addCleanup(purchase_mode.stop)

        def quote_and_confirm(recipient):
            quote_response = self.client.post("utilities/quote", headers=customer,
                                               json={"product": product, "recipient": recipient,
                                                     "face_kobo": 1000})
            self.assertEqual(quote_response.status_code, 201, quote_response.text)
            return self.client.post(
                f"utilities/purchases/{quote_response.json()['reference']}/confirm",
                headers=customer, json={"transaction_pin": "1234"},
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(quote_and_confirm, ("08000000801", "08000000802")))
        self.assertEqual(sorted(response.status_code for response in responses), [202, 503],
                         [(response.status_code, response.text) for response in responses])
        self.assertEqual(provider.submissions, 1)
        self.assertIn("liquidity", next(response.json()["detail"] for response in responses
                                          if response.status_code == 503).lower())

    def test_zzzzz_wire_adapter_quotes_and_posts_one_verified_sale(self):
        from datetime import datetime, timedelta, timezone
        import httpx
        from app.bigisub.adapter import BigisubAdapter
        from app.bigisub.catalogue import UtilityProduct
        from app.bigisub.purchases import purchase_provider
        from app.bigisub.transport import BigisubTransport
        from app.main import app
        from app.models.finance import FinanceEntry, FinanceJournal
        from app.models.utility_intent import UtilityIntent
        from app.services.finance import balances, post_journal
        purchase_mode = patch("app.core.config.settings.BIGISUB_PURCHASES_ENABLED", True)
        dispatch_mode = patch("app.core.config.settings.BIGISUB_LIVE_DISPATCH_ENABLED", True)
        purchase_mode.start()
        dispatch_mode.start()
        self.addCleanup(dispatch_mode.stop)

        user_id, customer, _ = self.customer("utility-wire-customer", ngn=True)
        self.fund_fixture_wallet(user_id, "100.00")
        with self.session.begin() as db:
            before = {"service_revenue": 0, "provider_cost": 0, "treasury": 0, **balances(db)}
            post_journal(db, reference="fixture-wire-wallet", kind="fixture", description="Synthetic wallet backing",
                         entries={"restricted_funds": 10000, "customer_liability": -10000})
            post_journal(db, reference="fixture-wire-provider-funding", kind="fixture",
                         description="Synthetic provider balance for isolated adapter test",
                         entries={"provider_prepaid": 10000, "opening_equity": -10000})
        recipient = "08000000123"
        product = "bigisub.airtime.wire-mtn"
        spec = UtilityProduct(service="airtime", label="MTN airtime", network=1)
        terms = {"previous_version": 0, "active": True, "utility": spec.model_dump(),
                 "airtime_supplier_cost_bps": 9600,
                 "airtime_supplier_rate_evidence": "synthetic-provider-rate-reference",
                 "fixed_markup_kobo": 200, "fee_kobo": 100, "minimum_kobo": 2500, "maximum_kobo": 5000}
        self.seed_bigisub_catalogue(product, spec.model_dump(), None, 2500, 5000)
        self.assertEqual(self.client.post(f"admin/pricing/{product}", headers=self.admin_headers, json=terms).status_code, 201)
        self.assertEqual(self.client.get("admin/utilities/catalogue", headers=customer).status_code, 401)
        calls = []

        def provider(request):
            calls.append((request.method, request.url.path))
            if request.url.path.endswith("/financial/wallet/balance/"):
                return httpx.Response(200, json={"success": True, "data": {
                    "balance": "1000.00", "pending_amount": "0.00",
                }})
            data = {"status": "successful", "amount": "50", "phone_number": recipient}
            if request.method == "POST":
                data["transaction_id"] = "wire-fixture-sale"
            else:
                data.update(tranx_id="wire-fixture-sale", service_type="airtime",
                            timestamp=datetime.now(timezone.utc).isoformat())
            return httpx.Response(200, json={"success": True, "data": data})

        adapter = BigisubAdapter(BigisubTransport("fixture", transport=httpx.MockTransport(provider)),
                                 "9876", lambda key, version=None: spec if key == product else None,
                                 lambda _: {}, approved_services={"airtime"})
        app.dependency_overrides[purchase_provider] = lambda: adapter
        self.addCleanup(app.dependency_overrides.pop, purchase_provider)
        catalogue = self.client.get("utilities/products", headers=customer).json()
        self.assertTrue(next(row for row in catalogue if row["product"] == product)["purchase_available"])
        body = {"product": product, "recipient": recipient, "face_kobo": 5000}
        self.assertEqual(self.client.post("utilities/quote", headers=customer,
                                         json={**body, "recipient": "invalid"}).status_code, 422)
        quote = self.client.post("utilities/quote", headers=customer, json=body)
        self.assertEqual(quote.status_code, 201, quote.text)
        reference = quote.json()["reference"]
        self.assertEqual(quote.json()["total_kobo"], 5300)
        path = f"utilities/purchases/{reference}/confirm"
        rejected = self.client.post(path, headers=customer, json={"transaction_pin": "9999"})
        self.assertEqual(rejected.status_code, 401)
        _, unverified, _ = self.customer("utility-wire-unverified")
        _, empty_wallet, _ = self.customer("utility-wire-empty", ngn=True)
        unverified_quote = self.client.post("utilities/quote", headers=unverified, json=body)
        self.assertEqual(unverified_quote.status_code, 201, unverified_quote.text)
        empty_quote = self.client.post("utilities/quote", headers=empty_wallet, json=body)
        self.assertEqual(empty_quote.status_code, 201, empty_quote.text)
        empty_path = f"utilities/purchases/{empty_quote.json()['reference']}/confirm"
        rejected = self.client.post(empty_path, headers=empty_wallet, json={"transaction_pin": "1234"})
        self.assertEqual(rejected.json()["detail"], "Insufficient wallet balance.")
        with patch("app.bigisub.purchases.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime.now(timezone.utc) + timedelta(minutes=6)
            rejected = self.client.post(path, headers=customer, json={"transaction_pin": "1234"})
        self.assertEqual(rejected.status_code, 409, rejected.text)
        self.assertEqual(calls, [])
        for _ in range(2):
            result = self.client.post(path, headers=customer, json={"transaction_pin": "1234"})
            self.assertEqual(result.status_code, 202, result.text)
            self.assertEqual(result.json()["status"], "fulfilled")
        self.assertEqual([method for method, _ in calls], ["GET", "POST", "GET"])
        with self.session() as db:
            actual = balances(db)
            self.assertEqual(actual["service_revenue"] - before["service_revenue"], -5300)
            # The customer receives NGN 50 airtime (5,000 kobo face value),
            # while the approved 96% supplier rate books NGN 48 (4,800 kobo).
            # BigiSub's airtime response confirms face value, not its merchant
            # discount, so the quote remains the supplier-cost authority.
            self.assertEqual(actual["provider_cost"] - before["provider_cost"], 4800)
            self.assertEqual(actual["treasury"], before["treasury"])
            self.assertEqual(len(db.scalars(select(FinanceJournal).where(FinanceJournal.kind == "utility_sale")).all()), 2)
            intent = db.scalar(select(UtilityIntent).where(UtilityIntent.provider_id == "wire-fixture-sale"))
            sale_reference = f"utility-{intent.id}-settle"
            sale_lines = dict(db.execute(select(FinanceEntry.account, FinanceEntry.signed_kobo).where(
                FinanceEntry.journal == sale_reference)).all())
            self.assertEqual(sum(sale_lines.values()), 0)
            self.assertEqual(sale_lines, {"utility_payable": 5300, "service_revenue": -5300,
                                          "provider_cost": 4800, "provider_reserved": -4800})

    def test_zzzz_utility_readback_is_bounded_and_never_resubmits(self):
        from datetime import datetime, timedelta, timezone
        from app.bigisub.purchases import PurchaseObservation
        from app.bigisub.reconciliation import reconcile_batch
        from app.bigisub.catalogue import UtilityProduct
        from app.core.config import settings
        from app.models.utility_intent import UtilityIntent

        user_id, _, _ = self.customer("utility-readback-bounded", ngn=True)
        product = "bigisub.airtime.readback-fixture"
        utility = UtilityProduct(service="airtime", network=1, label="Readback test").model_dump()
        terms = {"previous_version": 0, "active": True, "utility": utility,
                 "provider_cost_kobo": 700, "selling_price_kobo": 1000,
                 "fee_kobo": 0, "minimum_kobo": 1000, "maximum_kobo": 1000}
        self.seed_bigisub_catalogue(product, utility, 700, 1000, 1000)
        saved = self.client.post(f"admin/pricing/{product}", headers=self.admin_headers, json=terms)
        self.assertEqual(saved.status_code, 201, saved.text)
        intent_id = uuid4()
        with self.session.begin() as db:
            # Earlier scenarios intentionally leave pending synthetic orders.
            # Exhaust them so this assertion exercises only its own fixture.
            db.execute(text("UPDATE utility_intents SET reconciliation_attempts = 2 "
                            "WHERE state IN ('pending', 'uncertain') AND provider_id IS NOT NULL"))
            db.add(UtilityIntent(
                id=intent_id, user_id=user_id, product=product, price_version=1,
                recipient="08000000031", face_kobo=1000, cost_kobo=700,
                selling_kobo=1000, fee_kobo=0, state="pending",
                provider_id="readback-processing-fixture", wallet_transaction=None,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            ))

        class ReadbackProvider:
            checks = 0
            submits = 0

            def verify(self, reference):
                self.checks += 1
                return PurchaseObservation(reference, product, "08000000031", 700, "processing")

            def submit(self, intent):
                self.submits += 1
                raise AssertionError("Reconciliation must never dispatch a new supplier purchase.")

        provider = ReadbackProvider()
        with (patch.object(settings, "BIGISUB_PURCHASES_ENABLED", True),
              patch.object(settings, "BIGISUB_LIVE_DISPATCH_ENABLED", False),
              patch.object(settings, "BIGISUB_RECONCILIATION_MAX_ATTEMPTS", 2),
              patch.object(settings, "BIGISUB_RECONCILIATION_BASE_SECONDS", 5)):
            with self.session() as db:
                first = reconcile_batch(db, provider, limit=1)
            self.assertEqual((first["checked"], first["pending"]), (1, 1))
            with self.session() as db:
                early = reconcile_batch(db, provider, limit=1)
            self.assertEqual(early["checked"], 0)
            with self.session.begin() as db:
                row = db.get(UtilityIntent, intent_id)
                row.reconciliation_checked_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            with self.session() as db:
                second = reconcile_batch(db, provider, limit=1)
            self.assertEqual((second["checked"], second["pending"]), (1, 1))
            with self.session.begin() as db:
                row = db.get(UtilityIntent, intent_id)
                row.reconciliation_checked_at = datetime.now(timezone.utc) - timedelta(minutes=1)
            with self.session() as db:
                exhausted = reconcile_batch(db, provider, limit=1)
            self.assertEqual(exhausted["checked"], 0)
        self.assertEqual(provider.checks, 2)
        self.assertEqual(provider.submits, 0)
        with self.session() as db:
            row = db.get(UtilityIntent, intent_id)
            self.assertEqual(row.reconciliation_attempts, 2)
            self.assertEqual(row.state, "pending")

    def test_zzzzzz_utility_reversal_requires_evidence_and_independent_approval(self):
        from datetime import datetime, timedelta, timezone
        from decimal import Decimal
        from sqlalchemy import text
        from sqlalchemy.exc import DBAPIError
        from app.auth.security import create_access_token
        from app.models import Admin, Transaction
        from app.models.finance import FinanceEntry
        from app.models.utility_intent import UtilityIntent
        from app.services.finance import balances

        with self.session() as db:
            operator_id = db.scalar(select(Admin.id).where(Admin.email == "finance@example.com"))
            purchase = db.scalar(select(UtilityIntent).where(UtilityIntent.provider_id == "wire-fixture-sale"))
            purchase_id = purchase.id
            self.assertEqual((purchase.face_kobo, purchase.cost_kobo, purchase.total), (5000, 4800, 5300))
            customer = {"Authorization": "Bearer " + create_access_token(str(purchase.user_id))}
            before = balances(db)
        operator = {"Authorization": "Bearer " + create_access_token(str(operator_id))}
        now = datetime.now(timezone.utc)
        path = "admin/accounting"
        payload = {"kind": "utility_reversal", "purchase_id": str(purchase_id),
                   "provider_reference": "wire-fixture-sale", "restoration_reference": "synthetic-credit-row",
                   "restored_kobo": 4800, "occurred_at": (now - timedelta(minutes=2)).isoformat()}
        wrong_restoration = {**payload, "restoration_reference": "incorrect-face-value-restoration",
                             "restored_kobo": 5000}
        self.assertEqual(self.client.post(path + "/cases", headers=customer, json=wrong_restoration).status_code, 401)
        self.assertEqual(self.client.patch(f"admin/users/{purchase.user_id}/status", headers=operator,
                                           json={"is_active": False}).status_code, 403)

        def submit_reversal_case(case_payload):
            prepared_case = self.client.post(path + "/cases", headers=operator, json=case_payload)
            self.assertEqual(prepared_case.status_code, 201, prepared_case.text)
            case_data = prepared_case.json()
            decision_path = path + "/cases/" + case_data["id"] + "/decision"
            proof_data = {"source": "Synthetic BigiSub statement", "provenance": "Isolated test statement",
                          "statement_reference": case_payload["restoration_reference"],
                          "start": (now - timedelta(minutes=5)).isoformat(),
                          "end": (now - timedelta(minutes=1)).isoformat(), "file_sha256": "a" * 64,
                          "scope_sha256": case_data["scope_sha256"]}
            evidence_response = self.client.post(path + "/evidence", headers=operator, json=proof_data)
            self.assertEqual(evidence_response.status_code, 201, evidence_response.text)
            return case_data, decision_path, evidence_response.json()["id"]

        # A statement claiming restoration of the face value cannot reverse
        # the booked supplier cost. It must leave the customer and ledger intact.
        _, bad_decision, bad_evidence = submit_reversal_case(wrong_restoration)
        bad_approval = {"approved": True, "evidence_id": bad_evidence,
                        "reason": "Incorrect supplier restoration amount"}
        review = {"verified": True, "authentic": True, "coverage_complete": True,
                  "reason": "Verified synthetic statement"}
        with patch("app.core.config.settings.ACCOUNTING_POSTING_ENABLED", True):
            self.assertEqual(self.client.post(path + "/evidence/" + str(bad_evidence) + "/review",
                                              headers=self.admin_headers, json=review).status_code, 200)
            rejected_restoration = self.client.post(bad_decision, headers=self.admin_headers, json=bad_approval)
            self.assertEqual(rejected_restoration.status_code, 409, rejected_restoration.text)
            self.assertIn("restoration must equal the booked provider cost", rejected_restoration.json()["detail"])
        self.assertEqual(self.client.get(f"utilities/purchases/{purchase_id}", headers=customer).json()["status"],
                         "fulfilled")

        with self.session() as db:
            self.assertIsNone(db.scalar(select(Transaction).where(
                Transaction.reference == f"utility-{purchase_id}-reversal")))
        wallet_before_refund = self.client.get("wallet", headers=customer)
        self.assertEqual(wallet_before_refund.status_code, 200, wallet_before_refund.text)

        case, decision, evidence_id = submit_reversal_case(payload)
        approval = {"approved": True, "evidence_id": evidence_id, "reason": "Verified full provider restoration"}
        with patch("app.core.config.settings.ACCOUNTING_POSTING_ENABLED", True):
            self.assertEqual(self.client.post(decision, headers=operator, json=approval).status_code, 403)
            self.assertEqual(self.client.post(decision, headers=self.admin_headers, json=approval).status_code, 409)
            self.assertEqual(self.client.post(path + "/evidence/" + evidence_id + "/review",
                                              headers=self.admin_headers, json=review).status_code, 200)
            result = self.client.post(decision, headers=self.admin_headers, json=approval)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(self.client.post(decision, headers=self.admin_headers, json=approval).status_code, 409)
        self.assertEqual(self.client.get(f"utilities/purchases/{purchase_id}", headers=customer).json()["status"], "refunded")
        with self.session() as db:
            after = balances(db)
            lines = dict(db.execute(select(FinanceEntry.account, FinanceEntry.signed_kobo).where(
                FinanceEntry.journal == result.json()["journal"])).all())
            self.assertEqual(sum(lines.values()), 0)
            self.assertEqual(lines, {"utility_payable": -5300, "service_revenue": 5300,
                                     "provider_cost": -4800, "provider_reserved": 4800})
            self.assertEqual(after["treasury"], before["treasury"])
            self.assertEqual(after["customer_liability"], before["customer_liability"] - 5300)
            self.assertEqual(after["service_revenue"], before["service_revenue"] + 5300)
            self.assertEqual(after.get("provider_cost", 0), before["provider_cost"] - 4800)
            self.assertEqual(after.get("provider_prepaid", 0), before.get("provider_prepaid", 0) + 4800)
            self.assertEqual(db.get(UtilityIntent, purchase_id).state, "fulfilled")
            refund = db.scalar(select(Transaction).where(Transaction.reference == f"utility-{purchase_id}-reversal"))
            self.assertIsNotNone(refund)
            self.assertEqual((refund.amount, refund.direction, refund.status), (Decimal("53.00"), "credit", "completed"))
            self.assertEqual(len(list(db.scalars(select(Transaction.id).where(
                Transaction.reference == f"utility-{purchase_id}-reversal")))), 1)
            release_lines = dict(db.execute(select(FinanceEntry.account, FinanceEntry.signed_kobo).where(
                FinanceEntry.journal == result.json()["release_journal"])).all())
            self.assertEqual(sum(release_lines.values()), 0)
            self.assertEqual(release_lines["customer_liability"], -5300)
            self.assertEqual(release_lines["provider_prepaid"], 4800)
        self.assertEqual(self.client.get("wallet", headers=customer).json()["balance"],
                         str(Decimal(wallet_before_refund.json()["balance"]) + Decimal("53.00")))
        with self.assertRaises(DBAPIError):
            with self.session.begin() as db:
                db.execute(text("UPDATE admin_audit_logs SET description = 'tampered'"))
        report = "admin/finance/reports/journals.csv?start=2000-01-01&end=2100-01-01"
        self.assertEqual(self.client.get(report, headers=customer).status_code, 401)
        self.assertIn(result.json()["journal"], self.client.get(report, headers=operator).text)
        self.set_kyc(purchase.user_id, "rejected")
        history = self.client.get(f"kyc/users/{purchase.user_id}/attempts", headers=self.admin_headers)
        self.assertEqual(history.status_code, 200)
        self.assertNotIn("verification_url", history.json()[0])

    def test_zzzzzzz_admin_dispute_intake_and_audit_projection(self):
        from datetime import datetime, timedelta, timezone
        from app.models import Admin
        from app.models.admin_audit_log import AdminAuditLog
        from app.services.finance import balances

        with self.session.begin() as db:
            supervisor = db.scalar(select(Admin).where(Admin.email == "compliance@example.com"))
            audit = AdminAuditLog(id=uuid4(), admin_id=supervisor.id, action="fixture_sensitive",
                                  resource_type="fixture", description="sensitive fixture note",
                                  ip_address="192.0.2.1", user_agent="sensitive fixture agent",
                                  extra_data={"password": "sensitive fixture secret", "status": "held"})
            db.add(audit)
            audit_reference = audit.id
            before = balances(db)
        result = self.client.get(f"admin/audit/logs/{audit_reference}", headers=self.admin_headers)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["extra_data"], {"status": "held"})
        self.assertNotIn("sensitive fixture", result.text)
        case = {"kind": "incident", "rail": "paystack", "issue": "chargeback",
                "provider_reference": "dispute-fixture", "reason": "Synthetic chargeback evidence review",
                "occurred_at": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()}
        prepared = self.client.post("admin/accounting/cases", headers=self.admin_headers, json=case)
        self.assertEqual(prepared.status_code, 201, prepared.text)
        decision = "admin/accounting/cases/" + prepared.json()["id"] + "/decision"
        self.assertEqual(self.client.post(decision, headers=self.admin_headers,
                                         json={"approved": True, "reason": "I prepared this case"}).status_code, 403)
        self.assertEqual(self.client.get("admin/accounting/cases", headers=self.admin_headers).json()[0]["data"]["issue"], "chargeback")
        with self.session() as db:
            self.assertEqual(balances(db), before)

    def test_zzzz_read_only_cutover_evidence_and_daily_closing(self):
        from app.models import Wallet
        from app.models.finance import FinanceJournal
        from scripts.prepare_financial_opening import Evidence, prepare

        user_id, customer, _ = self.customer("cutover-fixture")
        with self.session.begin() as db:
            fixture = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
            fixture.balance = Decimal("37.55")
            wallet_id = str(fixture.id)
            journal_count = len(db.scalars(select(FinanceJournal)).all())
        target = "admin/finance/reconciliation"
        self.assertEqual(self.client.get(target, headers=customer).status_code, 401)
        result = self.client.get(target, headers=self.admin_headers)
        self.assertEqual(result.status_code, 200, result.text)
        report = result.json()
        mismatch = next(row for row in report["discrepancies"] if row["reference"] == wallet_id)
        self.assertEqual(mismatch["recorded_kobo"], "3755")
        self.assertEqual(mismatch["observed_kobo"], "0")
        self.assertEqual(report["counts"]["utility_missing_provider_reference"], 0)
        self.assertEqual(sum(int(row["closing_signed_kobo"]) for row in report["closed_day_accounts"]), 0)
        evidence = Evidence(account="treasury", amount_kobo=10000, reference="synthetic-bank-evidence")
        plan = prepare(report, [evidence])
        self.assertEqual(plan["stage"], "unapproved_evidence_comparison")
        self.assertEqual(next(row for row in plan["checks"] if row["account"] == "treasury")["difference_kobo"], "0")
        with self.assertRaises(ValueError):
            prepare(report, [evidence, evidence])
        csv = self.client.get("admin/finance/closing.csv", headers=self.admin_headers)
        self.assertEqual(csv.status_code, 200, csv.text)
        self.assertIn("closing_signed_kobo", csv.text)
        self.assertIn("attachment", csv.headers["content-disposition"])
        balance = self.client.get("wallet/funding-balances", headers=customer)
        self.assertEqual(balance.json()["available_kobo"], "3755")
        self.assertEqual(balance.json()["held_deposits_kobo"], "0")
        with self.session() as db:
            self.assertEqual(len(db.scalars(select(FinanceJournal)).all()), journal_count)

    def test_zzzzz_provider_statement_comparison_preserves_journals(self):
        from datetime import datetime, timezone

        from app.models.finance import FinanceJournal
        from app.services.financial_reconciliation import collect_report
        from app.services.provider_statement import StatementEntry
        from scripts.prepare_financial_opening import prepare

        def entry(rail, reference, amount, outcome):
            return StatementEntry(
                rail=rail, provider_reference=reference, evidence_reference="synthetic-statement",
                amount_kobo=amount, currency="NGN", outcome=outcome,
            )

        with self.session() as db:
            count = len(db.scalars(select(FinanceJournal)).all())
        day = datetime.now(timezone.utc).date()
        records = [
            entry("monnify_deposit", "legacy-payment", 2500, "succeeded"),
            entry("bigisub_purchase", "fixture-08000000001", 701, "succeeded"),
            entry("bigisub_purchase", "fixture-08000000002", 700, "succeeded"),
            entry("paystack_deposit", "absent-deposit", 100, "succeeded"),
            entry("paystack_withdrawal", "absent-transfer", 100, "reversed"),
        ]
        report = collect_report(day, 1, statement=records)
        prepared = prepare(report, [])
        statement = prepared["provider_statement"]
        self.assertEqual(statement["scope"], "supplied_rows_only")
        self.assertEqual(statement["counts"], {
            "matched": 1, "missing_local": 2, "amount_mismatch": 1,
            "outcome_mismatch": 1, "unresolved": 0,
        })
        self.assertEqual(prepared["stage"], "unapproved_evidence_comparison")
        with self.assertRaisesRegex(ValueError, "Duplicate provider reference"):
            collect_report(day, 1, statement=[records[0], records[0]])
        with self.session() as db:
            self.assertEqual(len(db.scalars(select(FinanceJournal)).all()), count)

    def test_zzzzzz_provider_statement_declared_window_reports_missing_rows(self):
        from datetime import datetime, timedelta, timezone

        from app.models.monnify_deposit import MonnifyDeposit
        from app.services.financial_reconciliation import collect_report
        from app.services.provider_statement import StatementEntry, StatementWindow

        with self.session() as db:
            created = db.get(MonnifyDeposit, "legacy-payment").created_at
        day = datetime.now(timezone.utc).date()
        window = StatementWindow(
            rail="monnify_deposit", evidence_reference="synthetic-window",
            start=created - timedelta(microseconds=1), end=created + timedelta(microseconds=1),
        )
        report = collect_report(day, 1, statement=[], statement_window=window)["provider_statement"]
        self.assertEqual(report["scope"], "declared_local_creation_window")
        self.assertEqual(report["counts"]["missing_statement"], 1)
        self.assertEqual(report["rows"][0]["provider_reference"], "legacy-payment")
        row = StatementEntry(
            rail="monnify_deposit", provider_reference="legacy-payment", evidence_reference="synthetic-window",
            amount_kobo=2500, currency="NGN", outcome="succeeded",
        )
        report = collect_report(day, 1, statement=[row], statement_window=window)["provider_statement"]
        self.assertEqual(report["counts"]["matched"], 1)
        self.assertEqual(report["counts"]["missing_statement"], 0)
        outside = window.model_copy(update={"start": created - timedelta(seconds=2),
                                            "end": created - timedelta(seconds=1)})
        report = collect_report(day, 1, statement=[row], statement_window=outside)["provider_statement"]
        self.assertEqual(report["counts"]["outside_local_window"], 1)

    def test_preview_policy_rejects_live_startup(self):
        from app.core.config import Settings
        from app.core.deployment import cors_origins, validate_preview

        settings = Settings(_env_file=None, ALPA_DEPLOYMENT_PREVIEW=True, DEBUG=False,
                            SECRET_KEY="synthetic-preview-secret-over-thirty-two-bytes",
                            ALPA_CORS_ORIGINS="https://portal.example.invalid",
                            MONNIFY_SECRET_KEY="", MONNIFY_API_KEY="", MONNIFY_WITHDRAWALS_ENABLED=False,
                            CHANGENOW_WEBHOOK_ALLOW_UNSIGNED=False, LEGACY_OPENING_FIXTURE_ENABLED=False)
        validate_preview(settings)
        self.assertEqual(cors_origins(settings), ["https://portal.example.invalid"])
        with self.assertRaisesRegex(RuntimeError, "financial initiation"):
            validate_preview(settings.model_copy(update={"PAYSTACK_LIVE_ENABLED": True}))
        with self.assertRaisesRegex(RuntimeError, "HTTPS origins"):
            validate_preview(settings.model_copy(update={"ALPA_CORS_ORIGINS": "*"}))


    def test_zzzzzzzz_notification_ownership_durability_and_announcement_permissions(self):
        from app.models import User

        owner, customer, _ = self.customer("inbox-owner", kyc=("approved",))
        _, other, _ = self.customer("inbox-other")
        inbox = self.client.get("notifications?limit=1", headers=customer).json()
        self.assertGreaterEqual(inbox["unread_count"], 3)
        self.assertIsNotNone(inbox["next_before"])
        row = inbox["items"][0]
        self.assertEqual(self.client.post(f"notifications/{row['id']}/read", headers=other).status_code, 404)
        self.assertEqual(self.client.post(f"notifications/{row['id']}/read", headers=customer).status_code, 200)
        self.assertEqual(self.client.post(f"notifications/{row['id']}/read", headers=customer).status_code, 200)
        self.assertEqual(self.client.get("notifications", headers=customer).json()["unread_count"], inbox["unread_count"] - 1)

        with self.session.begin() as db:
            user = db.get(User, owner)
            user.transaction_pin_hash = "synthetic-private-hash"
            db.flush()
            user.transaction_pin_hash = "synthetic-replacement-hash"
        # The same security transition within one commit deduplicates at the durable inbox boundary.
        security = self.client.get("notifications?category=security", headers=customer).json()
        self.assertEqual(len(security["items"]), 2)
        self.assertNotIn("synthetic-private-hash", str(security))
        with self.session() as db:
            user = db.get(User, owner)
            user.transaction_pin_hash = "synthetic-rolled-back-hash"
            db.flush()
            db.rollback()
        self.assertEqual(len(self.client.get("notifications?category=security", headers=customer).json()["items"]), 2)
        self.assertEqual(self.client.get("customer/history", headers=customer).json()["items"], [])
        self.fund_fixture_wallet(owner, "12.30")
        history = self.client.get("customer/history?search=fixture-", headers=customer).json()["items"]
        self.assertEqual(history[0]["amount"], "12.30")
        self.assertEqual(self.client.get("customer/history?search=fixture-", headers=other).json()["items"], [])
        receipt = "customer/wallet-receipts/" + history[0]["id"]
        self.assertEqual(self.client.get(receipt, headers=other).status_code, 404)
        self.assertEqual(self.client.get(receipt, headers=customer).json()["amount"], "12.30")
        self.assertEqual(self.client.get("notifications?category=wallet", headers=customer).json()["items"][0]["target_id"], history[0]["id"])

        announcement = {"title": "Maintenance fixture", "message": "Synthetic service announcement", "audience": "verified"}
        response = self.client.post("admin/announcements", headers=self.admin_headers, json=announcement)
        self.assertEqual(response.status_code, 201, response.text)
        path = "admin/announcements/" + response.json()["id"] + "/publish"
        self.assertEqual(self.client.post(path, headers=customer).status_code, 401)
        self.assertEqual(self.client.post(path, headers=self.admin_headers).status_code, 200)
        self.assertEqual(self.client.post(path, headers=self.admin_headers).status_code, 409)
        self.assertEqual(len(self.client.get("notifications?category=announcement", headers=customer).json()["items"]), 1)
        self.assertEqual(self.client.get("notifications?category=announcement", headers=other).json()["items"], [])
        self.assertEqual(self.client.put("notification-preferences", headers=customer,
                                         json={"announcements": False}).status_code, 200)
        self.assertEqual(self.client.get("notifications?category=announcement", headers=customer).json()["items"], [])
        self.client.post("notifications/read-all", headers=customer)
        self.assertEqual(self.client.get("notifications", headers=customer).json()["unread_count"], 0)


    def test_session_revocation_is_owner_and_realm_scoped(self):
        _, customer, _ = self.customer("session-owner")
        _, other, _ = self.customer("session-other")
        response = self.client.get("auth/sessions", headers=customer)
        self.assertEqual(response.status_code, 200, response.text)
        current = next(row for row in response.json() if row["current"])
        path = "auth/sessions/" + current["id"]
        self.assertEqual(self.client.delete(path, headers=other).status_code, 204)
        self.assertEqual(self.client.get("auth/me", headers=customer).status_code, 200)
        self.assertEqual(self.client.get("admin/me", headers=customer).status_code, 401)
        self.assertEqual(self.client.post("auth/logout", headers=customer).status_code, 204)
        self.assertEqual(self.client.get("auth/me", headers=customer).status_code, 401)


    def test_verified_email_change_requires_delivery_and_revokes_session(self):
        _, customer, _ = self.customer("email-change-owner")
        _, other, _ = self.customer("email-change-other")
        body = {"email": "new-contact@example.com", "password": "customer-test-password"}
        with patch.multiple("app.core.config.settings", SMTP_HOST="fixture", SMTP_USERNAME="fixture",
                            SMTP_PASSWORD="fixture", SMTP_FROM_EMAIL="fixture@example.com"), patch(
            "app.api.v1.routes.contact.send_email_change_challenge"
        ) as delivery:
            self.assertEqual(self.client.post("auth/email-change/request", headers=customer,
                                             json={**body, "password": "wrong"}).status_code, 403)
            self.assertEqual(self.client.post("auth/email-change/request", headers=customer, json=body).status_code, 202)
            code = delivery.call_args.args[1]
            self.assertEqual(self.client.get("auth/me", headers=customer).json()["email"], "email-change-owner@example.com")
            self.assertEqual(self.client.post("auth/email-change/confirm", headers=other,
                                             json={"code": code}).status_code, 422)
            self.assertEqual(self.client.post("auth/email-change/confirm", headers=customer,
                                             json={"code": code}).status_code, 200)
            self.assertEqual(self.client.get("auth/me", headers=customer).status_code, 401)
            headers = self.login(body["email"], body["password"])
            self.assertTrue(self.client.get("auth/capabilities", headers=headers).json()["email_verified"])
            self.assertEqual(self.client.post("auth/email-change/confirm", headers=headers,
                                             json={"code": code}).status_code, 422)

    def test_distributed_rate_limit_ignores_untrusted_forwarded_headers(self):
        from fastapi.testclient import TestClient
        from app.main import app
        with TestClient(app, base_url="http://testserver/api/v1/", client=("198.51.100.6", 1234)) as peer:
            with patch("app.core.config.settings.ALPA_HOSTED_SECURITY", True):
                for index in range(13):
                    response = peer.post("auth/forgot-password", json={"email": "absent@example.com"},
                                         headers={"X-Forwarded-For": f"203.0.113.{index+1}"})
                self.assertEqual(response.status_code, 429, response.text)
                self.assertGreater(int(response.headers["Retry-After"]), 0)


    def test_zzzzzzzzzz_referral_attribution_limits_and_accounting(self):
        from concurrent.futures import ThreadPoolExecutor
        from datetime import datetime, timedelta, timezone
        from sqlalchemy.exc import DBAPIError
        from app.models.utility_intent import UtilityIntent
        from app.services.finance import balances, post_journal
        from app.services.referrals import process_rewards, queue_reward, summary

        owner, headers, _ = self.customer("referral-owner", ngn=True)
        profile = self.client.get("referrals/me", headers=headers).json()
        self.assertFalse(profile["transfers_enabled"])
        self.assertEqual(profile["available_kobo"], 0)
        with self.session() as db:
            self.assertRegex(db.scalar(text("SELECT code FROM referral_profiles WHERE user_id=:id"),
                                       {"id": self.legacy_id}), r"^ALPA[A-F0-9]{12}$")
        credentials = {"email": "referral-invitee@example.com", "password": "fixture-password"}
        self.assertEqual(self.client.post("auth/register", json={**credentials, "referral_code": "invalid"}).status_code, 422)
        signed_up = self.client.post("auth/register", json={**credentials, "referral_code": profile["code"]})
        self.assertEqual(signed_up.status_code, 201, signed_up.text)
        invited = UUID(signed_up.json()["id"])
        invitee = self.login(credentials["email"], credentials["password"])
        self.assertNotEqual(self.client.get("referrals/me", headers=invitee).json()["code"], profile["code"])
        self.assertNotIn(credentials["email"], self.client.get("referrals/invited-users", headers=headers).text)
        for parent, child in [(invited, owner), (owner, owner)]:
            with self.assertRaises(DBAPIError), self.session.begin() as db:
                db.execute(text("UPDATE referral_profiles SET parent_id=:parent WHERE user_id=:child"),
                           {"parent": parent, "child": child})

        now = datetime.now(timezone.utc)
        terms = {
            "enabled": True, "start": (now - timedelta(days=1)).isoformat(), "end": (now + timedelta(days=1)).isoformat(),
            "first_kobo": 10000, "minimum_kobo": 1000, "budget_kobo": 10000, "hold_hours": 1,
            "budget_evidence": "synthetic-approved-campaign",
            "maximum_kobo": 12000, "daily_kobo": 11500, "monthly_kobo": 11500,
            "minimum_transfer_kobo": 10000, "services": {"airtime": {"bps": 10000}},
        }
        self.assertIn(self.client.post("admin/referrals/rules", headers=headers, json=terms).status_code, (401, 403))
        published = self.client.post("admin/referrals/rules", headers=self.admin_headers, json=terms)
        self.assertEqual(published.status_code, 200, published.text)

        with patch("app.core.config.settings.REFERRALS_MONETARY_ENABLED", True):
            orders = []
            with self.session.begin() as db:
                from app.models import Wallet, Transaction
                wallet = db.scalar(select(Wallet).where(Wallet.user_id == invited))
                post_journal(db, reference="referral-test-treasury", kind="fixture", description="Synthetic treasury",
                             entries={"treasury": 20000, "opening_equity": -20000})
                version = db.scalar(text("SELECT max(version) FROM product_price_versions WHERE product='bigisub.airtime.fixture'"))
                for state in ("fulfilled", "fulfilled", "fulfilled", "pending", "refunded"):
                    identifier = uuid4()
                    tx = Transaction(id=uuid4(), wallet_id=wallet.id, reference=str(identifier), transaction_type="utility_purchase",
                                     direction="debit", amount=Decimal("20.00"), balance_before=20, balance_after=0,
                                     status="completed", provider="bigisub")
                    db.add(tx)
                    db.flush()
                    intent = UtilityIntent(id=identifier, user_id=invited, product="bigisub.airtime.fixture",
                                           price_version=version, recipient="08000000001", face_kobo=2000, cost_kobo=1000,
                                           selling_kobo=2000, fee_kobo=0, state=state,
                                           expires_at=now + timedelta(hours=1), wallet_transaction=tx.id)
                    db.add(intent)
                    db.flush()
                    if state == "fulfilled":
                        post_journal(db, reference=f"utility-{identifier}-settle", kind="utility_sale", description="Synthetic sale",
                                     entries={"service_revenue": -2000, "provider_cost": 1000, "opening_equity": 1000})
                    queue_reward(db, intent)
                    queue_reward(db, intent)
                    orders.append(identifier)
            def work(_):
                with self.session.begin() as db:
                    return process_rewards(db)
            with ThreadPoolExecutor(2) as pool:
                list(pool.map(work, range(2)))
            with self.session.begin() as db:
                self.assertEqual(summary(db, owner)["pending_kobo"], 10600)
                self.assertEqual(summary(db, owner)["available_kobo"], 0)
                db.execute(text("UPDATE referral_rewards SET available_at=now() - interval '1 minute'"))
            work(None)
            payload = {"amount_kobo": 10000, "pin": "1234"}
            self.assertEqual(self.client.post("referrals/transfer-to-wallet", headers={**headers, "Idempotency-Key": "bad-pin"},
                                              json={**payload, "pin": "9999"}).status_code, 401)
            def submit(_):
                return self.client.post("referrals/transfer-to-wallet", headers={**headers, "Idempotency-Key": "same"},
                                        json=payload)
            with ThreadPoolExecutor(2) as pool:
                first, replay = pool.map(submit, range(2))
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(first.json(), replay.json())
            self.assertEqual(self.client.get("wallet", headers=headers).json()["balance"], "100.00")
            with self.session.begin() as db:
                reward = db.scalar(text("SELECT purchase_id FROM referral_rewards WHERE first_kobo > 0"))
                post_journal(db, reference=f"utility-{reward}-reversal", kind="utility_reversal", description="Synthetic reversal",
                             entries={"service_revenue": 2000, "provider_cost": -1000, "opening_equity": -1000},
                             reverses=f"utility-{reward}-settle")
            work(None)
            with self.session() as db:
                self.assertEqual(summary(db, owner)["available_kobo"], 0)
                self.assertEqual(summary(db, owner)["recovery_kobo"], 9400)
                self.assertEqual(balances(db, accounts={"referral_reserve", "referral_payable"}).get("referral_payable"), 0)
                self.assertEqual(db.scalar(text("SELECT count(*) FROM referral_transfers")), 1)
                self.assertEqual(db.scalar(text("SELECT count(*) FROM admin_audit_logs WHERE resource_type='referral_rules'")), 1)


    def test_zzzzzzzzzzz_payment_capabilities_pin_recovery_and_device_rotation(self):
        from datetime import datetime, timezone
        from pydantic import SecretStr
        from app.models.user import User
        from app.services.topify import TopifyClient

        user_id, headers, _ = self.customer("payment-security", ngn=True)
        with patch("app.core.config.settings.PAYSTACK_ENABLED", False):
            methods = self.client.get("payments/capabilities", headers=headers).json()
            self.assertFalse(methods["paystack"]["checkout"])
            self.assertFalse(methods["topify"]["dedicated"])
        status = self.client.get("auth/transaction-pin/status", headers=headers)
        self.assertTrue(status.json()["pin_set"])
        password = {"password": "customer-test-password"}
        enrollment = self.client.post("auth/device-session/enroll", headers=headers, json=password)
        self.assertEqual(enrollment.status_code, 200, enrollment.text)
        refresh = {"refresh_token": enrollment.json()["refresh_token"]}
        rotated = self.client.post("auth/device-session/refresh", json=refresh)
        self.assertEqual(rotated.status_code, 200, rotated.text)
        self.assertNotEqual(refresh["refresh_token"], rotated.json()["refresh_token"])
        self.assertEqual(self.client.post("auth/device-session/refresh", json=refresh).status_code, 401)
        self.assertEqual(self.client.get("auth/me", headers={
            "Authorization": "Bearer " + rotated.json()["access_token"],
        }).status_code, 401)

        headers = self.login("payment-security@example.com", password["password"])
        with self.session.begin() as db:
            db.get(User, user_id).email_verified_at = datetime.now(timezone.utc)
        request = "auth/transaction-pin/reset/request"
        confirm = "auth/transaction-pin/reset/confirm"
        with patch.multiple("app.core.config.settings", SMTP_HOST="fixture", SMTP_USERNAME="fixture",
                            SMTP_PASSWORD="fixture", SMTP_FROM_EMAIL="fixture@example.com"), patch(
            "app.api.v1.routes.pin_recovery.send_message"
        ) as delivery:
            self.assertEqual(self.client.post(request, headers=headers, json=password).status_code, 202)
            code = delivery.call_args.args[0].get_content().splitlines()[0].split()[-1]
            self.assertEqual(self.client.post(request, headers=headers, json=password).status_code, 429)
            other = self.login("payment-security@example.com", password["password"])
            self.assertEqual(self.client.post(confirm, headers=other, json={"pin": "9876", "code": code}).status_code, 422)
            self.assertEqual(self.client.post(confirm, headers=headers, json={"pin": "9876", "code": "A" * 43}).status_code, 422)
            self.assertEqual(self.client.post(confirm, headers=headers, json={"pin": "9876", "code": code}).status_code, 200)
            self.assertEqual(self.client.get("auth/me", headers=other).status_code, 401)
            new_headers = self.login("payment-security@example.com", password["password"])
            self.assertEqual(self.client.post(confirm, headers=new_headers, json={"pin": "9876", "code": code}).status_code, 422)
            self.assertEqual(self.client.post("auth/transaction-pin", headers=new_headers,
                                              json={"current_pin": "9876", "pin": "4321"}).status_code, 200)

        signed_event = {"event": "charge.success", "data": {
            "reference": "TXN-fixture", "provider_reference": "BANK-fixture", "currency": "NGN",
            "status": "success", "amount": 100000, "fee": 1000,
            "customer": {"customer_code": "CUS-fixture"},
            "virtual_account": {"account_number": "0000001234"},
        }}
        with patch.multiple("app.core.config.settings", TOPIFY_SANDBOX_ENABLED=True,
                            TOPIFY_SECRET_KEY=SecretStr("sk_test_fixture"),
                            TOPIFY_WEBHOOK_SECRET=SecretStr("fixture-webhook-secret")):
            body = json.dumps(signed_event).encode()
            signature = hmac.new(b"fixture-webhook-secret", body, hashlib.sha512).hexdigest()
            endpoint = "webhooks/topify"
            self.assertEqual(self.client.post(endpoint, content=body).status_code, 401)
            for _ in range(2):
                self.assertEqual(self.client.post(endpoint, content=body, headers={"X-Topify-Signature": signature}).status_code, 200)
            events = self.client.get("admin/payments/topify/events", headers=self.admin_headers).json()
            fixture_events = [row for row in events if row["reference"] == "TXN-fixture"]
            self.assertEqual(len(fixture_events), 1)
            self.assertEqual(fixture_events[0]["fee_kobo"], 1000)
            self.assertEqual(self.client.get("wallet", headers=new_headers).json()["balance"], "0.00")

            def fake_topify(request):
                self.assertEqual(request.url.host, "apipay.topify.ng")
                self.assertEqual(request.headers["Authorization"], "Bearer sk_test_fixture")
                self.assertIn(request.url.path, ("/api/v1/virtual-accounts/reserve", "/api/v1/transactions/verify/TXN-fixture"))
                return httpx.Response(200, json={"status": True, "data": {"reference": "TXN-fixture"}})

            client = TopifyClient(httpx.MockTransport(fake_topify))
            self.assertEqual(client.verify("TXN-fixture")["reference"], "TXN-fixture")
            self.assertEqual(client.reserve(email="fixture@example.com", name="Fixture", phone="08000000000",
                                            business_id="fixture-business", bank_code="30901")["reference"], "TXN-fixture")
            with self.assertRaises(ValueError):
                client.reserve(email="fixture@example.com", name="Fixture", phone="08000000000",
                               business_id="fixture-business", bank_code="20946", identity_type="bvn")


    def test_support_chat_persistence_ownership_assignment_and_idempotency(self):
        from app.models.admin import Admin
        from app.auth.security import hash_password
        from starlette.websockets import WebSocketDisconnect

        _, customer_headers, _ = self.customer("support-customer")
        other_id, other_headers, _ = self.customer("support-other")
        started = self.client.post("support/conversations", headers=customer_headers, json={
            "category": "general", "subject": "Deposit question", "message": "Please help with my deposit.",
            "idempotency_key": "support-start-000000000001",
        })
        self.assertEqual(started.status_code, 201, started.text)
        conversation = started.json()
        self.assertEqual(conversation["status"], "waiting")
        repeated = self.client.post("support/conversations", headers=customer_headers, json={
            "category": "general", "subject": "Deposit question", "message": "Please help with my deposit.",
            "idempotency_key": "support-start-000000000001",
        })
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["id"], conversation["id"])
        history = self.client.get(f"support/conversations/{conversation['id']}/messages", headers=customer_headers)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()), 2)
        self.assertIn("never share your password", history.json()[1]["content"])
        self.assertEqual(self.client.get(f"support/conversations/{conversation['id']}", headers=other_headers).status_code, 404)
        ticket = self.client.post("support/websocket-ticket", headers=customer_headers, params={"conversation_id": conversation["id"]})
        self.assertEqual(ticket.status_code, 200, ticket.text)
        websocket_path = f"/api/v1/support/ws/{conversation['id']}?ticket={ticket.json()['ticket']}"
        try:
            with self.client.websocket_connect(websocket_path) as customer_socket:
                customer_socket.send_json({"type": "ping"})
                self.assertEqual(customer_socket.receive_json(), {"type": "pong"})
        except WebSocketDisconnect as exc:
            self.fail(f"Customer WebSocket handshake failed with code {exc.code} and reason {exc.reason!r}.")
        with self.assertRaises(WebSocketDisconnect):
            with self.client.websocket_connect(websocket_path):
                pass
        with self.session.begin() as db:
            agent = Admin(email="support-agent@example.com", password_hash=hash_password("support-agent-password"), role="support_agent")
            db.add(agent)
        agent_login = self.client.post("admin/login", json={
            "email": "support-agent@example.com", "password": "support-agent-password",
        })
        self.assertEqual(agent_login.status_code, 200, agent_login.text)
        agent_headers = {"Authorization": "Bearer " + agent_login.json()["access_token"]}
        self.assertEqual(self.client.get("admin/support/dashboard", headers=agent_headers).status_code, 200)
        accepted = self.client.post(f"admin/support/conversations/{conversation['id']}/accept", headers=agent_headers)
        self.assertEqual(accepted.status_code, 200, accepted.text)
        live_ticket = self.client.post("support/websocket-ticket", headers=customer_headers,
                                       params={"conversation_id": conversation["id"]})
        self.assertEqual(live_ticket.status_code, 200, live_ticket.text)
        live_path = f"/api/v1/support/ws/{conversation['id']}?ticket={live_ticket.json()['ticket']}"
        with self.client.websocket_connect(live_path) as customer_socket:
            customer_socket.send_json({"type": "ping"})
            self.assertEqual(customer_socket.receive_json(), {"type": "pong"})
            sent = self.client.post(f"admin/support/conversations/{conversation['id']}/messages", headers=agent_headers, json={
                "content": "We are checking this for you.", "client_message_id": "agent-message-0000000001",
            })
            self.assertEqual(sent.status_code, 200, sent.text)
            event = customer_socket.receive_json()
            self.assertEqual(event["type"], "message")
            self.assertEqual(event["message"]["content"], "We are checking this for you.")
        self.assertEqual(sent.status_code, 200, sent.text)
        self.assertEqual(self.client.get(f"support/conversations/{conversation['id']}/messages", headers=customer_headers).json()[-1]["content"], "We are checking this for you.")
        self.assertEqual(self.client.post(f"admin/support/conversations/{conversation['id']}/accept", headers=self.admin_headers).status_code, 409)

    def test_zzzzzzzzzzzz_bigisub_catalogue_persists_products_preserves_prices_and_pauses_cost_increases(self):
        from app.models import BigisubCatalogueAlert, BigisubCatalogueProduct, ProductPriceVersion

        product = "bigisub.data.970135"
        initial = {"success": True, "data": [{
            "id": 970135, "network": 1, "network_name": "MTN", "plantype": "SME",
            "size": "1 GB", "validity": "30 days", "amount": 100, "plan_disabled": False,
        }]}

        provider_methods = {
            "get_data_plans": initial, "get_cable_plans": {"success": True, "data": []},
            "get_electricity_providers": {"success": True, "data": {"providers": []}},
            "get_result_checker_prices": {"success": True, "data": {"prices": []}},
            "get_recharge_pin_plans": {"success": True, "data": []},
            "get_smile_plans": {"success": True, "data": []},
            "get_betting_billers": {"success": True, "data": []},
        }
        with patch.multiple("app.bigisub.service.BigisubService", **{
            name: DEFAULT for name in provider_methods
        }) as mocks:
            for name in provider_methods:
                mocks[name].return_value = provider_methods[name]
            first = self.client.get("admin/pricing/catalogue?refresh=true", headers=self.admin_headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["sync_result"]["products_created"], 1)
        first_row = next(item for item in first.json()["products"] if item["product"] == product)
        self.assertFalse(first_row["priced"])

        with patch.multiple("app.bigisub.service.BigisubService", **{
            name: DEFAULT for name in provider_methods
        }) as mocks:
            for name in provider_methods:
                mocks[name].return_value = provider_methods[name]
            repeated = self.client.get("admin/pricing/catalogue?refresh=true", headers=self.admin_headers)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(repeated.json()["sync_result"]["products_created"], 0)
        self.assertEqual(repeated.json()["sync_result"]["products_unchanged"], 1)

        approved_terms = {
            "previous_version": 0, "active": True, "provider_cost_kobo": 10000,
            "fixed_markup_kobo": 1000, "markup_bps": 0, "fee_kobo": 0,
            "minimum_profit_kobo": 1000, "minimum_kobo": 10000, "maximum_kobo": 10000,
            "utility": {"service": "data", "network": 1, "plan": 970135, "label": "MTN 1 GB SME · 30 days"},
        }
        published = self.client.post(f"admin/pricing/{product}", headers=self.admin_headers, json=approved_terms)
        self.assertEqual(published.status_code, 201, published.text)

        increased = {"success": True, "data": [{**initial["data"][0], "amount": 120}]}
        increased_responses = {**provider_methods, "get_data_plans": increased}
        with patch.multiple("app.bigisub.service.BigisubService", **{
            name: DEFAULT for name in increased_responses
        }) as mocks:
            for name in increased_responses:
                mocks[name].return_value = increased_responses[name]
            second = self.client.get("admin/pricing/catalogue?refresh=true", headers=self.admin_headers)
        self.assertEqual(second.status_code, 200, second.text)
        row = next(item for item in second.json()["products"] if item["product"] == product)
        self.assertTrue(row["supplier_cost_changed"])
        self.assertFalse(row["purchase_available"])
        self.assertEqual(row["provider_cost_kobo"], 12000)
        self.assertEqual(second.json()["sync_result"]["supplier_cost_changes"][0]["current_cost_kobo"], 12000)
        self.assertTrue(second.json()["sync_result"]["supplier_cost_changes"][0]["requires_review"])
        with self.session() as db:
            price_rows = list(db.scalars(select(ProductPriceVersion).where(ProductPriceVersion.product == product)))
            catalogue_row = db.get(BigisubCatalogueProduct, product)
            alerts = list(db.scalars(select(BigisubCatalogueAlert).where(BigisubCatalogueAlert.product == product)))
        self.assertEqual(len(price_rows), 1)
        self.assertEqual(price_rows[0].terms["provider_cost_kobo"], 10000)
        self.assertEqual(catalogue_row.provider_cost_kobo, 12000)
        self.assertEqual(len(alerts), 1)

        failure_methods = {**increased_responses}
        with patch.multiple("app.bigisub.service.BigisubService", **{
            name: DEFAULT for name in failure_methods
        }) as mocks:
            for name in failure_methods:
                if name == "get_data_plans":
                    mocks[name].side_effect = RuntimeError("fixture provider timeout")
                else:
                    mocks[name].return_value = failure_methods[name]
            failed = self.client.get("admin/pricing/catalogue?refresh=true", headers=self.admin_headers)
        self.assertEqual(failed.status_code, 200, failed.text)
        self.assertEqual(failed.json()["sync_result"]["status"], "partial")
        self.assertIn("data", failed.json()["sync_result"]["provider_errors"])
        with self.session() as db:
            preserved = db.get(BigisubCatalogueProduct, product)
        self.assertIsNotNone(preserved)
        self.assertTrue(preserved.provider_available)
        self.assertEqual(preserved.provider_cost_kobo, 12000)


    def _new_unverified_ngn_customer(self):
        from app.auth.security import create_access_token
        from app.models import User, Wallet

        user_id = uuid4()
        with self.session.begin() as db:
            user = User(id=user_id, email=f"ngn-policy-{user_id}@example.test",
                        password_hash="test-only-hash", is_active=True, is_verified=False)
            db.add(user)
            db.flush()
            db.add(Wallet(user_id=user_id, balance=Decimal("0.00")))
        return user_id, {"Authorization": "Bearer " + create_access_token(str(user_id))}

    def test_zz_ngn_wallet_eligibility_is_independent_from_crypto_kyc_by_default(self):
        from app.auth.ngn import has_ngn_eligibility

        user_id, customer = self._new_unverified_ngn_customer()
        with patch("app.core.config.settings.NGN_BYTID_REQUIRED", False):
            with self.session() as db:
                self.assertTrue(has_ngn_eligibility(db, user_id))
            wallet = self.client.get("wallet", headers=customer)
            self.assertEqual(wallet.status_code, 200, wallet.text)
            capability = self.client.get("auth/capabilities", headers=customer)
            self.assertEqual(capability.status_code, 200, capability.text)
            self.assertTrue(capability.json()["ngn_wallet_eligible"])
            self.assertEqual(capability.json()["ngn_wallet_status"], "eligible")
            self.assertFalse(capability.json()["crypto_trading_eligible"])

    def test_zz_optional_ngn_bytid_policy_is_audited_and_crypto_stays_protected(self):
        from app.models.admin_audit_log import AdminAuditLog
        from app.models.ngn_policy import NgnVerificationPolicy

        user_id, customer = self._new_unverified_ngn_customer()
        route = "admin/settings/ngn-verification-policy"
        enabled = self.client.patch(route, headers=self.admin_headers, json={"require_bytid": True})
        self.assertEqual(enabled.status_code, 200, enabled.text)
        self.assertTrue(enabled.json()["ngn_bytid_required"])
        with self.session() as db:
            policy = db.get(NgnVerificationPolicy, 1)
            audit = db.scalar(select(AdminAuditLog).where(
                AdminAuditLog.action == "ngn_bytid_requirement_updated",
                AdminAuditLog.resource_id == "ngn_bytid_required",
            ).order_by(AdminAuditLog.created_at.desc()))
        self.assertTrue(policy.require_bytid)
        self.assertIsNotNone(audit)
        self.assertTrue(audit.extra_data["current"])
        capability = self.client.get("auth/capabilities", headers=customer)
        self.assertFalse(capability.json()["ngn_wallet_eligible"])
        self.assertEqual(capability.json()["ngn_wallet_status"], "verification_required")
        crypto = self.client.post("changenow/validate-address", headers=customer, json={
            "currency": "BTC", "network": "BTC", "address": "bc1qexample",
        })
        self.assertEqual(crypto.status_code, 403, crypto.text)
        disabled = self.client.patch(route, headers=self.admin_headers, json={"require_bytid": False})
        self.assertEqual(disabled.status_code, 200, disabled.text)
        self.assertFalse(disabled.json()["ngn_bytid_required"])

    def test_zz_explicit_ngn_revocation_still_blocks_when_bytid_is_optional(self):
        user_id, customer = self._new_unverified_ngn_customer()
        decision = self.client.post(
            f"admin/users/{user_id}/ngn-eligibility", headers=self.admin_headers,
            json={"approved": False, "evidence_reference": "compliance.review.2026"},
        )
        self.assertEqual(decision.status_code, 200, decision.text)
        response = self.client.get("auth/capabilities", headers=customer)
        self.assertFalse(response.json()["ngn_wallet_eligible"])
        self.assertEqual(response.json()["ngn_wallet_status"], "restricted")

    def test_zz_unverified_ngn_customer_can_complete_independent_beneficiary_review(self):
        _, headers = self._new_unverified_ngn_customer()
        self.withdrawal_transport()
        beneficiary = self.add_fixture_beneficiary(headers)
        self.assertEqual(beneficiary["status"], "pending_review")
        result = self.approve_fixture_beneficiary(beneficiary)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["status"], "verified")
        quote = self.quote_fixture(headers, result.json()).json()
        self.assertTrue(quote["beneficiary_eligible"])
        self.assertNotIn("beneficiary_ineligible", quote["unavailable_reasons"])
        self.assertIn("pin_required", quote["unavailable_reasons"])


if __name__ == "__main__":
    unittest.main()
