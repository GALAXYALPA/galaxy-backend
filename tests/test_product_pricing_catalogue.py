import unittest
import ipaddress
from datetime import datetime, timedelta, timezone

from pydantic import ValidationError

from app.api.v1.routes.pricing import BulkPriceEntry, BulkPublish, PriceTerms, _discovered_products, _naira_kobo, _provider_items, _stored_pricing
from app.models.product_price import ProductPriceVersion
from app.api.v1.routes.utilities import customer_catalogue_price
from scripts.verify_local_environment import identity_mismatches, normalize_address


class ProductPricingCatalogueTests(unittest.TestCase):
    def test_naira_conversion_uses_decimal_minor_units(self):
        self.assertEqual(_naira_kobo("12.34"), 1234)
        self.assertEqual(_naira_kobo(12), 1200)
        self.assertEqual(_naira_kobo(12.34), 1234)
        self.assertEqual(_naira_kobo(465.0), 46500)
        self.assertIsNone(_naira_kobo("12.345"))
        self.assertIsNone(_naira_kobo(True))

    def test_data_product_uses_documented_provider_plan_id_and_network(self):
        item = {"id": 135, "network": 1, "network_name": "MTN", "plantype": "SME",
                "size": "1.5GB", "validity": "30 days", "amount": 465, "plan_disabled": False}
        product = _discovered_products("data", item)[0]
        self.assertEqual(product["product"], "bigisub.data.135")
        self.assertEqual(product["provider_cost_kobo"], 46500)
        self.assertEqual(product["utility"]["network"], 1)
        self.assertEqual(product["utility"]["plan"], 135)

    def test_disabled_data_plan_is_visible_but_not_provider_available(self):
        product = _discovered_products("data", {"id": 136, "network": 2, "amount": 25, "plan_disabled": True})[0]
        self.assertTrue(product["provider_disabled"])
        self.assertFalse(product["provider_available"])

    def test_numeric_data_size_unit_and_provider_decimal_cost_are_preserved(self):
        product = _discovered_products("data", {
            "id": 265, "network": 1, "network_name": "MTN", "plantype": "GIFTING",
            "size": 5.0, "plan_volume": "GB", "validity": "30 days",
            "amount": 1215.0, "plan_disabled": False,
        })[0]
        self.assertEqual(product["provider_product_id"], 265)
        self.assertEqual(product["provider_cost_kobo"], 121500)
        self.assertIn("5 GB", product["utility"]["label"])
        self.assertIn("30 days", product["utility"]["label"])
        self.assertTrue(product["provider_available"])

    def test_data_plan_with_missing_supplier_price_remains_visible_but_ineligible(self):
        product = _discovered_products("data", {
            "id": 400, "network": 4, "network_name": "9Mobile", "plantype": "SME",
            "size": "1GB", "validity": "30 days", "plan_disabled": False,
        })[0]
        self.assertEqual(product["provider_product_id"], 400)
        self.assertIsNone(product["provider_cost_kobo"])
        self.assertFalse(product["provider_available"])
        self.assertIn("supplier amount", product["provider_unavailable_reason"])

    def test_electricity_discovery_yields_provider_codes_and_meter_types(self):
        products = _discovered_products("electricity", {"code": "ikeja-electric", "name": "Ikeja Electric",
                                                          "min_amount": 1000, "service_charge": 100})
        self.assertEqual([p["product"] for p in products], [
            "bigisub.electricity.ikeja-electric.prepaid", "bigisub.electricity.ikeja-electric.postpaid",
        ])
        self.assertEqual(products[0]["utility"]["provider_fee_kobo"], 10000)
        self.assertEqual(products[0]["minimum_kobo"], 100000)
        self.assertEqual(products[0]["provider_product_id"], "ikeja-electric")
        self.assertIsNone(products[0]["maximum_kobo"])

    def test_bulk_publish_payload_has_items_and_accepts_eligible_pricing_terms(self):
        terms = PriceTerms(active=True, provider_cost_kobo=46500, fixed_markup_kobo=100,
                           minimum_profit_kobo=100, minimum_kobo=46500, maximum_kobo=46500,
                           utility={"service": "data", "network": 1, "plan": 135, "label": "MTN 1.5GB · 30 days"})
        payload = BulkPublish(items=[BulkPriceEntry(product="bigisub.data.135", previous_version=0, terms=terms)],
                              reason="Approved data price")
        self.assertEqual(len(payload.items), 1)
        self.assertEqual(payload.items[0].product, "bigisub.data.135")

    def test_bulk_publish_rejects_duplicate_product_keys(self):
        terms = PriceTerms(active=True, provider_cost_kobo=46500, fixed_markup_kobo=100,
                           minimum_profit_kobo=100, minimum_kobo=46500, maximum_kobo=46500,
                           utility={"service": "data", "network": 1, "plan": 135, "label": "MTN data"})
        entry = BulkPriceEntry(product="bigisub.data.135", previous_version=0, terms=terms)
        with self.assertRaises(ValidationError):
            BulkPublish(items=[entry, entry], reason="Approved duplicate data price")

    def test_explicitly_active_supplier_cost_price_is_counted_as_priced(self):
        version = ProductPriceVersion(product="bigisub.data.135", version=1, terms={
            "active": True, "provider_cost_kobo": 46500, "selling_price_kobo": None,
            "fixed_markup_kobo": 0, "markup_bps": 0, "fee_kobo": 0,
            "minimum_profit_kobo": 0, "minimum_kobo": 46500, "maximum_kobo": 46500,
            "utility": {"service": "data", "network": 1, "plan": 135, "label": "MTN 1.5GB"},
        })
        self.assertTrue(_stored_pricing(version)["priced"])

    def test_cable_plan_uses_variation_code_and_provider_amount(self):
        product = _discovered_products("cable", {"id": 2, "cable_name": "dstv", "product_name": "DStv Yanga",
                                                  "variation_code": "dstv-yanga", "amount": 5100})[0]
        self.assertEqual(product["product"], "bigisub.cable.dstv.dstv-yanga")
        self.assertEqual(product["provider_cost_kobo"], 510000)
        self.assertEqual(product["utility"]["variation_code"], "dstv-yanga")

    def test_exam_catalogue_accepts_only_documented_codes(self):
        product = _discovered_products("exam", {"code": "waec", "name": "WAEC Result Checker", "amount": 2500})[0]
        self.assertEqual(product["utility"]["code"], "WAEC")
        self.assertEqual(_discovered_products("exam", {"code": "unknown", "amount": 2500}), [])

    def test_provider_envelopes_are_not_guessed(self):
        self.assertEqual(_provider_items("data", {"success": True, "data": [{"id": 1}]}), [{"id": 1}])
        with self.assertRaises(ValueError):
            _provider_items("data", {"success": True, "items": []})

    def test_minimum_profit_is_enforced_for_regular_and_promotional_prices(self):
        with self.assertRaises(ValidationError):
            PriceTerms(active=True, provider_cost_kobo=10000, selling_price_kobo=10100,
                       minimum_profit_kobo=200, minimum_kobo=10000, maximum_kobo=10000)
        with self.assertRaises(ValidationError):
            PriceTerms(active=True, provider_cost_kobo=10000, selling_price_kobo=10500,
                       minimum_profit_kobo=200, minimum_kobo=10000, maximum_kobo=10000,
                       promotion_active=True, promotion_price_kobo=10100,
                       promotion_starts_at=datetime.now(timezone.utc),
                       promotion_expires_at=datetime.now(timezone.utc) + timedelta(days=1))

    def test_variable_amount_uses_markup_not_one_fixed_selling_price(self):
        with self.assertRaises(ValidationError):
            PriceTerms(active=True, selling_price_kobo=5000, minimum_kobo=10000,
                       maximum_kobo=100000, utility={"service": "airtime", "network": 1,
                       "label": "MTN airtime"})

    def test_active_variable_airtime_requires_supplier_rate_evidence(self):
        with self.assertRaises(ValidationError):
            PriceTerms(active=True, fixed_markup_kobo=20, minimum_kobo=2500, maximum_kobo=50000,
                       utility={"service": "airtime", "network": 1, "label": "MTN airtime"})

    def test_airtime_supplier_rate_and_customer_discount_use_integer_kobo(self):
        terms = PriceTerms(
            active=True, airtime_supplier_cost_bps=9600,
            airtime_supplier_rate_evidence="merchant-dashboard-rate-2026-12",
            airtime_customer_discount_bps=200, minimum_profit_kobo=1,
            minimum_kobo=2500, maximum_kobo=50000,
            utility={"service": "airtime", "network": 1, "label": "MTN airtime"},
        )
        # Supplier cost rounds upward and customer discount rounds downward.
        self.assertEqual(terms.cost(2501), 2401)
        self.assertEqual(terms.calculate(2501), (2451, 2451))

    def test_custom_airtime_rate_requires_evidence_and_cannot_apply_to_data(self):
        with self.assertRaises(ValidationError):
            PriceTerms(active=False, airtime_supplier_cost_bps=9600,
                       minimum_kobo=2500, maximum_kobo=50000,
                       utility={"service": "airtime", "network": 1, "label": "MTN airtime"})
        with self.assertRaises(ValidationError):
            PriceTerms(active=False, airtime_supplier_cost_bps=9600,
                       airtime_supplier_rate_evidence="verified-dashboard-rate",
                       minimum_kobo=2500, maximum_kobo=50000,
                       utility={"service": "data", "network": 1, "plan": 123,
                                "label": "MTN data"})

    def test_customer_catalogue_projection_excludes_supplier_cost_and_margin(self):
        terms = PriceTerms(active=True, provider_cost_kobo=50000, fixed_markup_kobo=500,
                           minimum_kobo=50000, maximum_kobo=50000,
                           utility={"service": "data", "network": 1, "plan": 135,
                                    "label": "MTN 1GB"})
        public = customer_catalogue_price(terms.model_dump())
        self.assertEqual(public["selling_price_kobo"], 50500)
        self.assertEqual(public["total_kobo"], 50500)
        self.assertNotIn("provider_cost_kobo", public)
        self.assertNotIn("margin_bps", public)
        self.assertNotIn("markup_bps", public)

    def test_postgres_identity_accepts_ipv4_address_object(self):
        self.assertEqual(normalize_address(ipaddress.ip_address("127.0.0.1")), "127.0.0.1")
        self.assertEqual(identity_mismatches(
            "alpa_galaxy_local", "alpa_local_user", "alpa_local_user",
            ipaddress.ip_address("127.0.0.1"), 5432,
        ), [])

    def test_postgres_identity_accepts_string_address(self):
        self.assertEqual(identity_mismatches(
            "alpa_galaxy_local", "alpa_local_user", "alpa_local_user", "127.0.0.1", "5432",
        ), [])

    def test_postgres_identity_reports_wrong_database_and_user_independently(self):
        mismatches = identity_mismatches(
            "railway", "wrong_user", "wrong_user", "127.0.0.1", 5432,
        )
        self.assertEqual(len(mismatches), 3)
        self.assertTrue(any("database expected='alpa_galaxy_local' actual='railway'" in item for item in mismatches))
        self.assertTrue(any("username expected='alpa_local_user' actual='wrong_user'" in item for item in mismatches))
        self.assertTrue(any("session_user expected='alpa_local_user' actual='wrong_user'" in item for item in mismatches))

    def test_postgres_identity_rejects_wrong_server_port(self):
        self.assertEqual(identity_mismatches(
            "alpa_galaxy_local", "alpa_local_user", "alpa_local_user", "127.0.0.1", 5433,
        ), ["port expected=5432 actual=5433"])


if __name__ == "__main__":
    unittest.main()
