import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import TestCase
from uuid import uuid4

import httpx
from cryptography.fernet import Fernet

from app.bigisub.catalogue import UtilityProduct
from app.bigisub.errors import ProviderUncertain
from app.bigisub.transport import BigisubTransport
from app.bigisub.vouchers import VoucherCipher


class AdapterTests(TestCase):
    def test_product_identifiers_match_service_and_voucher_is_purchase_bound(self):
        from app.bigisub.adapter import BigisubAdapter, fields_for

        fields = {
            "airtime": {"network": 1}, "data": {"network": 2, "plan": 135},
            "electricity": {"code": "ikeja-electric", "meter_type": "prepaid"},
            "cable": {"code": "dstv", "variation_code": "dstv-padi"}, "exam": {"code": "WAEC"},
            "recharge": {"plan": 1}, "smile": {"plan": 1}, "betting": {"code": "BET9JA"},
        }
        keys = ["airtime_type", "plan", "meter_type", "card_no", "exam", "name_on_card", "account_id", "biller_code"]
        for (service, config), key in zip(fields.items(), keys):
            product = UtilityProduct(service=service, label=service, **config)
            recipient = "voucher" if service in {"exam", "recharge"} else "08000000001"
            payload = fields_for(product, recipient, 50000, phone="08000000001", email="fixture@example.invalid",
                                 name="Fixture", verified={"customer_name": "Fixture"})
            self.assertIn(key, payload)
        self.assertEqual(BigisubAdapter._voucher("exam", {"pins": ["fixture-pin"]}), {"PIN": "fixture-pin"})
        with self.assertRaises(ValueError):
            UtilityProduct(service="data", label="Data", network=5, plan=135)
        cipher = VoucherCipher(Fernet.generate_key().decode())
        binding = uuid4()
        sealed = cipher.seal(binding, {"PIN": "fixture-secret"})
        self.assertNotIn("fixture-secret", sealed)
        self.assertIsNone(cipher.open(uuid4(), sealed))
        self.assertEqual(cipher.open(binding, sealed), {"PIN": "fixture-secret"})

    def test_transport_never_follows_provider_redirect_or_misidentifies_history(self):
        requested = []

        def redirect(request):
            requested.append(request.url.host)
            return httpx.Response(302, headers={"Location": "https://other.invalid/"})

        wire = BigisubTransport("fixture-token", transport=httpx.MockTransport(redirect))
        with self.assertRaises(ProviderUncertain):
            wire.request("GET", "/vtu/data/plans/")
        self.assertEqual(requested, ["api.bigisub.ng"])

    def test_adapter_submits_and_verifies_airtime_on_documented_paths(self):
        # Delayed import avoids application settings at test collection.
        from app.bigisub.adapter import BigisubAdapter

        spec = UtilityProduct(service="airtime", label="MTN Airtime", network=1)
        seen = []

        def fixture(request):
            seen.append(request.url.path)
            if request.method == "POST":
                self.assertEqual(json.loads(request.content), {
                    "network": 1, "phone_number": "08000000001", "amount": "50.00",
                    "airtime_type": "vtu", "pin": "9876",
                })
                return httpx.Response(201, json={"success": True, "data": {
                    "transaction_id": "mock-airtime", "status": "successful", "amount": "50.00",
                    "phone_number": "08000000001",
                }})
            return httpx.Response(200, json={"success": True, "data": {
                "tranx_id": "mock-airtime", "service_type": "airtime", "status": "successful",
                "amount": "50.00", "phone_number": "08000000001", "timestamp": "2026-01-01T12:00:00",
            }})

        adapter = BigisubAdapter(BigisubTransport("fixture-token", transport=httpx.MockTransport(fixture)),
                                 "9876", lambda *args: spec, lambda _: {}, approved_services={"airtime"})
        # BigiSub's airtime amount field is face value. The 96% supplier rate is
        # the separately approved merchant price recorded with this quoted intent.
        intent = SimpleNamespace(product="bigisub.airtime.mtn", recipient="08000000001",
                                 id=uuid4(), user_id=uuid4(), price_version=1, face_kobo=5000,
                                 cost_kobo=4800, provider_id="mock-airtime", fulfillment={})
        submission = adapter.submit(intent)
        self.assertFalse(submission.verified_cost)
        self.assertTrue(submission.verified_amount)
        self.assertEqual(submission.reference, "mock-airtime")
        intent.fulfillment = {
            "submission_cost_verified": submission.verified_cost,
            "submission_amount_verified": submission.verified_amount,
            "submission_expected_amount_kobo": intent.face_kobo,
            "submission_supplier_cost_kobo": intent.cost_kobo,
        }
        self.assertEqual(adapter.verify_intent(intent).status, "successful")
        self.assertEqual(seen, ["/api/v2/vtu/airtime/purchase/", "/api/v2/anubis/transactions/mock-airtime/"])

        # A fully priced supplier charge equal to face value remains valid too.
        # It uses the same face-value provider contract without assuming a discount.
        undiscounted = SimpleNamespace(
            product="bigisub.airtime.mtn", recipient="08000000001", id=uuid4(), user_id=uuid4(),
            price_version=1, face_kobo=5000, cost_kobo=5000,
            provider_id="mock-airtime", fulfillment={},
        )
        no_discount = adapter.submit(undiscounted)
        self.assertTrue(no_discount.verified_amount)
        self.assertFalse(no_discount.verified_cost)
        undiscounted.fulfillment = {
            "submission_cost_verified": no_discount.verified_cost,
            "submission_amount_verified": no_discount.verified_amount,
            "submission_expected_amount_kobo": undiscounted.face_kobo,
            "submission_supplier_cost_kobo": undiscounted.cost_kobo,
        }
        self.assertEqual(adapter.verify_intent(undiscounted).cost_kobo, 5000)
        self.assertEqual(len(seen), 4)

    def test_airtime_status_amount_mismatch_remains_uncertain(self):
        from app.bigisub.adapter import BigisubAdapter
        from app.bigisub.errors import ProviderUncertain

        recipient = "08000000001"
        spec = UtilityProduct(service="airtime", label="MTN Airtime", network=1)

        def fixture(_request):
            return httpx.Response(200, json={"success": True, "data": {
                "tranx_id": "mock-airtime-mismatch", "service_type": "airtime",
                "status": "successful", "amount": "49.99", "phone_number": recipient,
                "timestamp": "2026-01-01T12:00:00",
            }})

        adapter = BigisubAdapter(
            BigisubTransport("fixture-token", transport=httpx.MockTransport(fixture)),
            "9876", lambda *args: spec, lambda _: {}, approved_services={"airtime"},
        )
        intent = SimpleNamespace(
            product="bigisub.airtime.mtn", recipient=recipient, face_kobo=5000, cost_kobo=4800,
            provider_id="mock-airtime-mismatch", price_version=1,
            fulfillment={
                "submission_cost_verified": False,
                "submission_amount_verified": True,
                "submission_expected_amount_kobo": 5000,
                "submission_supplier_cost_kobo": 4800,
            },
        )
        with self.assertRaises(ProviderUncertain):
            adapter.verify_intent(intent)

    def test_non_airtime_purchase_wire_contracts_and_voucher_receipts(self):
        from app.bigisub.adapter import BigisubAdapter, fields_for

        phone = "08000000001"
        profile = {"phone": phone, "email": "fixture@example.invalid", "name": "Fixture"}
        name = {"customer_name": "Fixture"}
        cable_plans = [{"cable_name": "dstv", "variation_code": "dstv-padi", "amount": 500}]
        cases = [
            ("data", {"network": 1, "plan": 135}, "/vtu/data/purchase/",
             {"network": 1, "plan": 135, "phone_number": phone},
             {"amount": 500, "phone_number": phone}, None, None, None),
            ("electricity", {"code": "ikeja-electric", "meter_type": "prepaid"}, "/bills/electricity/pay/",
             {"company": "ikeja-electric", "meter_no": phone, "meter_type": "prepaid", "phone_number": phone,
              "amount": 500, "Customer_name": "Fixture"},
             {"total_amount": 500, "meter_no": phone, "token": "fixture-token"},
             "/bills/electricity/verify/", {**name, "meter_number": phone, "meter_type": "prepaid"},
             {"Token": "fixture-token"}),
            ("cable", {"code": "dstv", "variation_code": "dstv-padi"}, "/vtu/cable/purchase/",
             {"cable_type": "dstv", "card_no": phone, "phone_number": phone, "amount": 500, "Customer": "Fixture"},
             {"total_amount": 500, "card_number": phone},
             "/vtu/cable/verify/", {**name, "card_number": phone, "valid": True, "cable_provider": "dstv"}, None),
            ("exam", {"code": "WAEC"}, "/bills/result-checker/purchase/", {"exam": "WAEC", "quantity": 1},
             {"exam_type": "WAEC", "total_amount": 500, "quantity": 1, "pins": ["fixture-exam"]},
             None, None, {"PIN": "fixture-exam"}),
            ("recharge", {"plan": 9}, "/vtu/recharge-pin/purchase/",
             {"plan": 9, "quantity": 1, "name_on_card": "Fixture"},
             {"total_amount": 500, "quantity": 1, "pins": [{"pin": "fixture-pin", "card_serial": "fixture-serial"}]},
             None, None, {"PIN": "fixture-pin", "Serial": "fixture-serial"}),
            ("smile", {"plan": 1}, "/isp/smile/topup/",
             {"plan": 1, "phone_number": phone, "email": profile["email"], "account_id": phone},
             {"amount": 500, "account_id": phone},
             "/isp/smile/verify/", {**name, "account_id": phone, "verified": True}, None),
            ("betting", {"code": "BET9JA", "product_code": "wallet"}, "/betting/fund/",
             {"biller_code": "BET9JA", "product_code": "wallet", "customer_id": phone,
              "customer_name": "Fixture", "amount": 500, "validation_reference": "fixture-validation"},
             {"pay_amount": 500, "customer_id": phone}, "/betting/validate/",
             {**name, "biller_code": "BET9JA", "customer_id": phone, "valid": True, "requires_validation_ref": True,
              "validation_reference": "fixture-validation", "min_amount": 100, "max_amount": 1000}, None),
        ]
        for service, config, path, body, result, validation, evidence, secret in cases:
            with self.subTest(service=service):
                spec = UtilityProduct(service=service, label=service, **config)
                cipher = VoucherCipher(Fernet.generate_key().decode())
                calls = []

                def fixture(request):
                    route = request.url.path.removeprefix("/api/v2")
                    calls.append(route)
                    if route == "/vtu/cable/plans/":
                        self.assertEqual(request.url.params.get("cable_name"), "dstv")
                        return httpx.Response(200, json={"success": True, "data": cable_plans})
                    if route == validation:
                        self.assertEqual(request.method, "POST")
                        return httpx.Response(200, json={"success": True, "data": evidence})
                    self.assertEqual(route, path)
                    self.assertEqual(request.method, "POST")
                    pin_field = "pin_code" if service in {"exam", "betting"} else "pin"
                    self.assertEqual(json.loads(request.content), {**body, pin_field: "9876"})
                    return httpx.Response(201, json={"success": True, "data": {
                        **result, "status": "successful", "transaction_id": "fixture-order",
                    }})

                adapter = BigisubAdapter(BigisubTransport("fixture", transport=httpx.MockTransport(fixture)),
                                         "9876", lambda *args: spec, lambda _: profile, cipher,
                                         approved_services={service})
                recipient = "voucher" if service in {"exam", "recharge"} else phone
                intent = SimpleNamespace(product=f"bigisub.{service}.fixture", recipient=recipient, face_kobo=50000,
                                         id=uuid4(), user_id=uuid4(), price_version=1, cost_kobo=50000)
                if service == "smile":
                    self.assertFalse(adapter.product_available(service))
                    with self.assertRaises(ValueError):
                        adapter.submit(intent)
                    self.assertEqual(calls, [])
                    info = adapter.validate_recipient(spec, recipient, intent.face_kobo)
                    prepared = spec, fields_for(spec, recipient, intent.face_kobo, verified=info, **profile), info
                else:
                    prepared = None
                submission = adapter.submit(intent, prepared)
                self.assertEqual(submission.reference, "fixture-order")
                self.assertTrue(submission.verified_cost)
                self.assertTrue(submission.verified_amount)
                self.assertEqual(calls[-1], path)
                if secret:
                    self.assertEqual(cipher.open(intent.id, submission.private_receipt["sealed_voucher"]), secret)
                else:
                    self.assertIsNone(submission.private_receipt)
                if service == "cable":
                    cable_plans.append({**cable_plans[0], "variation_code": "ambiguous"})
                    with self.assertRaisesRegex(ValueError, "unique amount"):
                        adapter.submit(intent)
                    self.assertEqual(calls.count(path), 1)

    def test_failed_status_requires_documented_processing_to_failed_requery(self):
        from app.bigisub.adapter import BigisubAdapter

        spec = UtilityProduct(service="airtime", label="MTN Airtime", network=1)
        current_status = "failed"
        methods = []
        recipient = "08000000001"
        reference = "fixture-airtime"

        def fixture(request):
            methods.append(request.method)
            if request.method == "POST":
                self.assertEqual(request.url.path, f"/api/v2/anubis/transactions/{reference}/requery/")
                data = {"tranx_id": reference, "service_type": "airtime",
                        "old_status": "processing", "new_status": "failed"}
            else:
                data = {"tranx_id": reference, "service_type": "airtime", "status": current_status,
                        "amount": "100.00", "phone_number": recipient, "can_requery": True,
                        "timestamp": "2026-01-01T12:00:00"}
            return httpx.Response(200, json={"success": True, "data": data})

        adapter = BigisubAdapter(BigisubTransport("fixture", transport=httpx.MockTransport(fixture)), "9876",
                                 lambda *args: spec, lambda _: {}, approved_services={"airtime"})
        intent = SimpleNamespace(product="bigisub.airtime.fixture", recipient=recipient, face_kobo=10000,
                                 provider_id=reference, price_version=1, cost_kobo=10000, fulfillment={})
        self.assertFalse(adapter.verify_intent(intent, restore=True).provider_cost_restored)
        current_status = "processing"
        self.assertFalse(adapter.verify_intent(intent).provider_cost_restored)
        outcome = adapter.verify_intent(intent, restore=True)
        self.assertTrue(outcome.provider_cost_restored)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(methods, ["GET", "GET", "GET", "POST"])
