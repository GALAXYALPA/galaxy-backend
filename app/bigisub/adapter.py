"""BigiSub v2 adapter for explicitly configured merchant products."""
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
from typing import Callable
import re

from app.bigisub.catalogue import AMOUNT_SERVICES, NETWORKS, VERIFY_CUSTOMER, UtilityProduct
from app.bigisub.errors import ProviderUncertain
from app.bigisub.mock_contracts import CONTRACTS
from app.bigisub.transport import BigisubTransport, provider_id


STATUS_SERVICE = {"airtime": "airtime", "data": "data", "electricity": "electricity",
                  "cable": "cable", "exam": "result_checker", "recharge": "recharge_pin",
                  "betting": "betting"}
# ISP service_type and voucher failed-cost restoration are not documented in the
# generic lookup examples. Such outcomes require separate merchant evidence.
REQUERY_SERVICES = {"airtime", "data", "electricity", "cable"}
RECIPIENT_FIELDS = {
    "airtime": "phone_number", "data": "phone_number", "electricity": "meter_no",
    "cable": "card_number", "smile": "account_id", "betting": "customer_id",
}
COST_FIELDS = {"electricity": "total_amount", "cable": "total_amount", "betting": "pay_amount",
               "exam": "total_amount", "recharge": "total_amount"}


def kobo(value):
    if type(value) not in (int, str, Decimal):
        raise ProviderUncertain()
    try:
        amount = Decimal(value)
        minor = amount * 100
        if not minor.is_finite() or minor != minor.to_integral_value() or not 0 < minor <= 10**15:
            raise ProviderUncertain()
    except (InvalidOperation, ValueError, OverflowError) as exc:
        raise ProviderUncertain() from exc
    return int(minor)


def nonempty(value, maximum=180):
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or not value.isprintable():
        raise ProviderUncertain()
    return value


def fields_for(product: UtilityProduct, recipient: str, face: int, *, phone=None, email=None,
               name=None, verified=None):
    service = product.service
    if not product.accepts_recipient(recipient) or type(face) is not int or face <= 0:
        raise ValueError("Invalid recipient or amount for this utility product.")
    amount = face // 100
    if service in AMOUNT_SERVICES - {"airtime"} and face % 100:
        raise ValueError("This product currently accepts whole NGN amounts.")
    if service == "airtime":
        if face < 2500:
            raise ValueError("Airtime starts at NGN 25.")
        return {"network": product.network, "phone_number": recipient,
                "amount": f"{amount}.{face % 100:02d}", "airtime_type": "vtu"}
    if service == "data":
        return {"network": product.network, "plan": product.plan, "phone_number": recipient}
    if service == "exam":
        return {"exam": product.code, "quantity": 1}
    if service == "recharge":
        return {"plan": product.plan, "quantity": 1, "name_on_card": nonempty(name)}
    verified = verified or {}
    if service in {"electricity", "cable", "smile"} and not re.fullmatch(r"0[0-9]{10}", phone or ""):
        raise ValueError("A Nigerian phone number is required in the customer profile.")
    if service == "electricity":
        return {"company": product.code, "meter_no": recipient, "meter_type": product.meter_type,
                "phone_number": phone, "amount": amount, "Customer_name": nonempty(verified.get("customer_name"))}
    if service == "cable":
        if face < 50_000:
            raise ValueError("Cable payments start at NGN 500.")
        return {"cable_type": product.code, "card_no": recipient, "phone_number": phone,
                "amount": amount, "Customer": nonempty(verified.get("customer_name"))}
    if service == "smile":
        return {"plan": product.plan, "phone_number": phone, "email": nonempty(email, 254), "account_id": recipient}
    result = {"biller_code": product.code, "customer_id": recipient, "amount": amount}
    if product.product_code:
        result["product_code"] = product.product_code
    if verified.get("customer_name"):
        result["customer_name"] = nonempty(verified["customer_name"])
    if verified.get("requires_validation_ref") is True:
        result["validation_reference"] = nonempty(verified.get("validation_reference"), 600)
    return result


class BigisubAdapter:
    def __init__(self, wire: BigisubTransport, merchant_pin: str, product_spec: Callable,
                 customer_profile: Callable, receipt_cipher=None, *, approved_services=frozenset()):
        if not re.fullmatch(r"[0-9]{4}", merchant_pin):
            raise ValueError("A four-digit merchant PIN is required.")
        self.wire = wire
        self._pin = merchant_pin
        self.product_spec = product_spec
        self.customer_profile = customer_profile
        self.receipt_cipher = receipt_cipher
        self.approved_services = frozenset(approved_services)

    def discover(self, service):
        if service == "airtime":
            return [{"network": code, "name": name} for code, name in NETWORKS.items()]
        catalogue = self.wire.request("GET", CONTRACTS[service].catalogue)
        if not isinstance(catalogue, (list, dict)):
            raise ProviderUncertain()
        return catalogue

    def available_balance_kobo(self) -> int:
        """Return documented spendable supplier balance in integer minor units.

        BigiSub documents balance and pending_amount as Naira values and defines
        available spend as balance minus pending_amount. A malformed or
        contradictory response is ambiguous and must block a purchase.
        """
        data = self.wire.request("GET", "/financial/wallet/balance/")
        if not isinstance(data, dict):
            raise ProviderUncertain()

        def amount(value):
            if isinstance(value, bool) or not isinstance(value, (int, str, Decimal)):
                raise ProviderUncertain()
            try:
                parsed = Decimal(str(value))
                minor = parsed * 100
            except (InvalidOperation, ValueError, OverflowError) as exc:
                raise ProviderUncertain() from exc
            if not parsed.is_finite() or parsed < 0 or minor != minor.to_integral_value():
                raise ProviderUncertain()
            return int(minor)

        balance = amount(data.get("balance"))
        pending = amount(data.get("pending_amount"))
        if pending > balance:
            raise ProviderUncertain()
        return balance - pending

    def product_available(self, service):
        return (service in self.approved_services and service in STATUS_SERVICE
                and (service not in {"exam", "recharge", "electricity"} or self.receipt_cipher is not None))

    def supports(self, product, recipient, face):
        spec = self.product_spec(product)
        return spec is not None and self.product_available(spec.service) and spec.accepts_recipient(recipient) and face > 0

    def validate_recipient(self, spec, recipient, face):
        service = spec.service
        if not spec.accepts_recipient(recipient):
            raise ValueError("Invalid recipient for this product.")
        if service not in VERIFY_CUSTOMER:
            return None
        if service == "electricity":
            payload, field = {"company": spec.code, "meter_no": recipient, "meter_type": spec.meter_type}, "meter_number"
        elif service == "cable":
            payload, field = {"cable_name": spec.code, "card_no": recipient}, "card_number"
        elif service == "smile":
            payload, field = {"account_id": recipient}, "account_id"
        else:
            payload, field = {"biller_code": spec.code, "customer_id": recipient}, "customer_id"
        if service == "betting" and spec.product_code:
            payload["product_code"] = spec.product_code
        info = self.wire.request("POST", CONTRACTS[service].validation, payload=payload)
        if not isinstance(info, dict):
            raise ProviderUncertain()
        if info.get(field) != recipient:
            raise ProviderUncertain()
        if service == "cable" and (info.get("valid") is not True or info.get("cable_provider") != spec.code):
            raise ProviderUncertain()
        if service in {"smile", "betting"} and (
            info.get(field) != recipient or info.get("verified" if service == "smile" else "valid") is not True
        ):
            raise ProviderUncertain()
        if service == "electricity" and (info.get(field) != recipient or info.get("meter_type") != spec.meter_type):
            raise ProviderUncertain()
        if service == "betting":
            if info.get("biller_code") != spec.code:
                raise ProviderUncertain()
            if info.get("min_amount") is not None and face < kobo(info["min_amount"]):
                raise ValueError("Below the provider minimum.")
            if info.get("max_amount") is not None and face > kobo(info["max_amount"]):
                raise ValueError("Above the provider maximum.")
        nonempty(info.get("customer_name"))
        return info

    def preflight(self, product, recipient, face, user_id, version):
        spec = self.product_spec(product, version)
        if spec is None or not self.product_available(spec.service):
            raise ValueError("This product has no approved provider mapping.")
        if spec.service == "cable":
            plans = self.wire.request("GET", CONTRACTS["cable"].catalogue, params={"cable_name": spec.code})
            if not isinstance(plans, list):
                raise ProviderUncertain()
            codes = {
                nonempty(plan.get("variation_code"))
                for plan in plans
                if isinstance(plan, dict) and str(plan.get("cable_name")).lower() == spec.code
                and kobo(plan.get("amount")) == face
            }
            if codes != {spec.variation_code}:
                raise ValueError("The provider does not identify this cable package by a unique amount.")
        info = self.validate_recipient(spec, recipient, face)
        payload = fields_for(spec, recipient, face, verified=info, **self.customer_profile(user_id))
        return spec, payload, info

    def submit(self, intent, prepared=None):
        from app.bigisub.purchases import ProviderSubmission

        spec, payload, _ = prepared or self.preflight(
            intent.product, intent.recipient, intent.face_kobo, intent.user_id, intent.price_version,
        )
        contract = CONTRACTS[spec.service]
        data = self.wire.request("POST", contract.purchase, payload={**payload, contract.merchant_pin_field: self._pin})
        if not isinstance(data, dict):
            raise ProviderUncertain()
        identifier = provider_id(data.get("transaction_id"))
        expected_amount = intent.face_kobo if spec.service == "airtime" else intent.cost_kobo
        try:
            amount_matches = kobo(data.get(COST_FIELDS.get(spec.service, "amount"))) == expected_amount
        except ProviderUncertain:
            amount_matches = False
        if amount_matches:
            recipient_field = RECIPIENT_FIELDS.get(spec.service)
            if recipient_field is not None and data.get(recipient_field) != intent.recipient:
                amount_matches = False
        if amount_matches and spec.service == "exam" and data.get("exam_type") != spec.code:
            amount_matches = False
        if amount_matches and spec.service in {"exam", "recharge"} and data.get("quantity") != 1:
            amount_matches = False
        try:
            receipt = self._voucher(spec.service, data) if amount_matches and data.get("status") == "successful" else {}
        except ProviderUncertain:
            receipt = {}
        sealed = self.receipt_cipher.seal(intent.id, receipt) if receipt and self.receipt_cipher else None
        return ProviderSubmission(identifier, None if sealed is None else {"sealed_voucher": sealed},
                                  verified_cost=amount_matches and spec.service != "airtime",
                                  verified_amount=amount_matches)

    @staticmethod
    def _voucher(service, data):
        if service == "electricity" and data.get("token"):
            return {"Token": nonempty(data["token"])}
        if service in {"exam", "recharge"} and isinstance(data.get("pins"), list):
            if len(data["pins"]) != 1:
                raise ProviderUncertain()
            row = data["pins"][0]
            if service == "exam":
                return {"PIN": nonempty(row)}
            if not isinstance(row, dict):
                raise ProviderUncertain()
            return {"PIN": nonempty(row.get("pin")), "Serial": nonempty(row.get("card_serial"))}
        return {}

    def lookup(self, reference):
        ref = provider_id(reference)
        data = self.wire.request("GET", f"/anubis/transactions/{ref}/")
        if not isinstance(data, dict) or data.get("tranx_id") != ref:
            raise ProviderUncertain()
        return data

    def verify_intent(self, intent, *, reference=None, restore=False):
        from app.bigisub.purchases import PurchaseObservation

        ref = reference or intent.provider_id
        service = intent.product.split(".")[1]
        data = self.lookup(ref)
        context = intent.fulfillment or {}
        if data.get("service_type") != STATUS_SERVICE.get(service) or service not in STATUS_SERVICE:
            raise ProviderUncertain()
        if data.get("status") not in {"successful", "processing", "failed"}:
            raise ProviderUncertain()
        amount = kobo(data.get("amount"))
        recipient_field = RECIPIENT_FIELDS.get(service)
        recipient_matches = (data.get(recipient_field) == intent.recipient if recipient_field else
                             context.get("submission_cost_verified") is True and reference is None)
        if service == "airtime":
            # BigiSub's airtime purchase and status contracts report the
            # requested face value in `amount`. The supplier cost is the
            # approved, evidence-backed merchant rate saved in the quote,
            # not the face-value field returned by this provider endpoint.
            confirmed_cost = (
                amount == intent.face_kobo
                and (
                    intent.cost_kobo == intent.face_kobo
                    or (
                        context.get("submission_amount_verified") is True
                        and context.get("submission_expected_amount_kobo") == intent.face_kobo
                        and context.get("submission_supplier_cost_kobo") == intent.cost_kobo
                    )
                )
            )
        else:
            confirmed_cost = (amount == intent.cost_kobo or (
                reference is None and context.get("submission_cost_verified") is True
                and service in {"electricity", "cable", "betting"} and amount == intent.face_kobo
            ))
        if not confirmed_cost or not recipient_matches:
            raise ProviderUncertain()
        placed = placement(data.get("timestamp"))
        status = data["status"]
        restored = False
        if restore and status == "processing" and service in REQUERY_SERVICES and data.get("can_requery") is True:
            proof = self.wire.request("POST", f"/anubis/transactions/{ref}/requery/")
            if (isinstance(proof, dict) and proof.get("tranx_id") == ref
                    and proof.get("service_type") == service and proof.get("old_status") == "processing"):
                restored = proof.get("new_status") == "failed"
                if restored:
                    status = "failed"
                elif proof.get("new_status") == "successful":
                    status = "successful"
                    receipt = self._voucher(service, proof)
                    if receipt and self.receipt_cipher:
                        context = {**context, "sealed_voucher": self.receipt_cipher.seal(intent.id, receipt)}
        spec = self.product_spec(intent.product, intent.price_version)
        if status == "successful" and (
            service in {"exam", "recharge"} or (service == "electricity" and spec and spec.meter_type == "prepaid")
        ) and not context.get("sealed_voucher"):
            raise ProviderUncertain()
        return PurchaseObservation(ref, intent.product, intent.recipient, intent.cost_kobo, status,
                                   context if reference is None else None, restored, placed)

    def recover_candidates(self, intent, since):
        service = intent.product.split(".")[1]
        if service not in RECIPIENT_FIELDS or service not in STATUS_SERVICE:
            raise ProviderUncertain()
        now = datetime.now(timezone.utc)
        if now - since > timedelta(days=31):
            raise ProviderUncertain()
        local = timezone(timedelta(hours=1))
        base = {"unique_element": intent.recipient, "date_from": since.astimezone(local).date().isoformat(),
                "date_to": now.astimezone(local).date().isoformat(), "limit": 100}
        matches = set()
        seen = set()
        expected_count = None
        for page in range(1, 11):
            data = self.wire.request("GET", "/financial/transactions/",
                                     params={**base, "page": page}, paginated=True)
            count = data.get("count")
            if type(count) is not int or count < 0 or count > 1000 or (expected_count is not None and count != expected_count):
                raise ProviderUncertain()
            expected_count = count
            for row in data["results"]:
                if not isinstance(row, dict):
                    raise ProviderUncertain()
                identifier = provider_id(row.get("tranx_id"))
                if identifier in seen:
                    raise ProviderUncertain()
                seen.add(identifier)
                if row.get("unique_element") == intent.recipient and row.get("service_type") == service:
                    placed = placement(row.get("date_created"))
                    if since <= placed <= now and kobo(row.get("transaction_amount")) == intent.cost_kobo:
                        matches.add(identifier)
            if data["next"] is None:
                if len(seen) != expected_count:
                    raise ProviderUncertain()
                return sorted(matches)
        raise ProviderUncertain()


def placement(value):
    try:
        stamp = datetime.fromisoformat(value)
    except (ValueError, TypeError) as exc:
        raise ProviderUncertain() from exc
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone(timedelta(hours=1)))
