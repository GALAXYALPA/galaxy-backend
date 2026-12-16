import json
import unittest
import httpx

from app.bigisub.mock_contracts import MockBigisubContracts
from app.bigisub.errors import ProviderUncertain


class BigisubWireTests(unittest.TestCase):
    def test_eight_documented_purchase_payloads_in_process(self):
        fixtures = {
            "airtime": ("/vtu/airtime/purchase/", "pin", {"network": 1, "phone_number": "08000000001",
                        "amount": "100", "airtime_type": "vtu"}),
            "data": ("/vtu/data/purchase/", "pin", {"network": 1, "plan": 135, "phone_number": "08000000001"}),
            "electricity": ("/bills/electricity/pay/", "pin", {"company": "ikeja-electric", "meter_no": "1234567890",
                            "meter_type": "prepaid", "phone_number": "08000000001", "amount": 5000, "Customer_name": "Fixture"}),
            "cable": ("/vtu/cable/purchase/", "pin", {"cable_type": "dstv", "card_no": "1234567890",
                      "phone_number": "08000000001", "amount": 5000, "Customer": "Fixture"}),
            "exam": ("/bills/result-checker/purchase/", "pin_code", {"exam": "WAEC", "quantity": 1}),
            "recharge": ("/vtu/recharge-pin/purchase/", "pin", {"plan": 1, "quantity": 1, "name_on_card": "Fixture"}),
            "smile": ("/isp/smile/topup/", "pin", {"plan": 1, "phone_number": "08000000001", "email": "fixture@example.invalid",
                      "account_id": "12345678"}),
            "betting": ("/betting/fund/", "pin_code", {"biller_code": "BET9JA", "customer_id": "12345678",
                        "customer_name": "Fixture", "amount": 500, "validation_reference": "fixture-validation"}),
        }
        for service, (path, pin_key, payload) in fixtures.items():
            with self.subTest(service=service):
                def handler(request):
                    self.assertEqual(request.url.path, "/api/v2" + path)
                    self.assertEqual(json.loads(request.content), {**payload, pin_key: "0123"})
                    return httpx.Response(201, json={"success": True, "data": {"transaction_id": "fixture-transfer"}})
                client = MockBigisubContracts(httpx.MockTransport(handler))
                self.assertEqual(client.submit(service, payload, merchant_pin="0123"), "fixture-transfer")

    def test_lookup_never_accepts_mismatched_provider_reference(self):
        adapter = MockBigisubContracts(httpx.MockTransport(lambda _: httpx.Response(
            200, json={"success": True, "data": {"tranx_id": "other", "status": "successful"}},
        )))
        with self.assertRaises(ProviderUncertain):
            adapter.lookup("expected")
        with self.assertRaises(TypeError):
            MockBigisubContracts(httpx.HTTPTransport())
