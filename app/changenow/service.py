from datetime import datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import urlsplit

from fastapi import HTTPException

from app.changenow.client import ChangeNOWClient, ProviderError


IDENTIFIER = re.compile(r"[a-z0-9][a-z0-9._-]{0,49}")
PROVIDER_ID = re.compile(r"[A-Za-z0-9_-]{1,255}")
FUNDING_STATES = {"new", "waiting"}
REVIEW_STATES = {"hold", "verifying"}
TERMINAL_STATES = {"finished", "failed", "refunded", "expired"}
PROGRESS = ["new", "waiting", "confirming", "exchanging", "sending", "finished"]
KNOWN_STATES = set(PROGRESS) | REVIEW_STATES | TERMINAL_STATES


def amount_or_none(value) -> Decimal | None:
    try:
        amount = Decimal(str(value))
        if amount.is_finite() and 0 <= amount < Decimal("1e12"):
            return amount
    except (ValueError, TypeError, InvalidOperation):
        pass
    return None


def provider_datetime(value) -> datetime | None:
    if isinstance(value, str):
        try:
            result = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return result if result.utcoffset() is not None else None
        except ValueError:
            pass
    return None


def bounded_text(value, limit: int) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= limit and value.isprintable() else None


def provider_icon(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 500:
        return None
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme == "https" and (host == "changenow.io" or host.endswith(".changenow.io"))
                and url.netloc == host and not url.query and not url.fragment
                and url.path.lower().endswith((".svg", ".png", ".webp"))):
            return value
    except ValueError:
        pass
    return None


def code(value: str) -> str:
    result = value.strip().lower()
    if not IDENTIFIER.fullmatch(result):
        raise HTTPException(422, "Invalid asset or network identifier.")
    return result


def amount_text(value: Decimal) -> str:
    whole, dot, fraction = format(value, "f").partition(".")
    fraction = fraction.rstrip("0")
    return whole + (dot + fraction if fraction else "")


def enforce_limits(amount: Decimal, minimum: Decimal, maximum: Decimal | None) -> None:
    if amount < minimum or (maximum is not None and amount > maximum):
        raise HTTPException(422, "Amount is outside the ChangeNOW limits.")


class ChangeNOWService:
    def __init__(self):
        self.client = ChangeNOWClient()

    def read(self, path: str, params: dict) -> dict:
        try:
            data = self.client.request("GET", path, params=params)
        except ProviderError as exc:
            if exc.status_code in (400, 404):
                raise HTTPException(422, "ChangeNOW could not validate or support this request.") from None
            if exc.status_code in (401, 403, 429):
                raise HTTPException(503, "ChangeNOW capability is temporarily unavailable.") from None
            raise HTTPException(502, "ChangeNOW request could not be confirmed.") from None
        if not isinstance(data, dict):
            raise HTTPException(502, "Invalid ChangeNOW response.")
        return data

    def get_currencies(self, flow: str = "standard") -> list[dict]:
        try:
            data = self.client.get_available_currencies(flow)
        except ProviderError:
            raise HTTPException(502, "ChangeNOW currency catalogue is unavailable.") from None
        if not isinstance(data, list):
            raise HTTPException(502, "Invalid ChangeNOW currency catalogue.")
        result = []
        for item in data:
            if not isinstance(item, dict) or item.get("isFiat") is not False:
                continue
            ticker, network = item.get("ticker"), item.get("network")
            if not all(isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (ticker, network)):
                continue
            if flow == "fixed-rate" and item.get("supportsFixedRate") is not True:
                continue
            result.append({
                "ticker": ticker, "network": network, "name": bounded_text(item.get("name"), 200) or ticker,
                "image": provider_icon(item.get("image")),
                "buy": item.get("buy") is True, "sell": item.get("sell") is True,
                "isFiat": False, "supportsFixedRate": item.get("supportsFixedRate") is True,
                "hasExternalId": item.get("hasExternalId") is True,
                "isExtraIdSupported": item.get("isExtraIdSupported") is True,
                "tokenContract": bounded_text(item.get("tokenContract"), 255),
                "legacyTicker": bounded_text(item.get("legacyTicker"), 50),
            })
        if not result:
            raise HTTPException(502, "ChangeNOW returned no eligible crypto assets.")
        return result

    def asset(self, catalogue: list[dict], ticker: str, network: str | None, direction: str) -> dict:
        ticker = code(ticker)
        network = code(network) if network is not None else None
        matches = [item for item in catalogue if item["ticker"] == ticker
                   and (network is None or item["network"] == network)]
        if len(matches) > 1:
            raise HTTPException(422, "Select an explicit network for this currency.")
        if not matches or not matches[0][direction]:
            raise HTTPException(422, "Currency and network are unavailable for this direction.")
        return matches[0]

    def validate_currency_pair(self, *, from_currency: str, to_currency: str, from_network=None, to_network=None,
                               flow: str = "standard") -> dict:
        catalogue = self.get_currencies(flow)
        source = self.asset(catalogue, from_currency, from_network, "sell")
        target = self.asset(catalogue, to_currency, to_network, "buy")
        if (source["ticker"], source["network"]) == (target["ticker"], target["network"]):
            raise HTTPException(422, "Choose different source and destination assets.")
        return {"valid": True, "from": source, "to": target}

    @staticmethod
    def pair_params(pair: dict, flow: str) -> dict:
        return {
            "fromCurrency": pair["from"]["ticker"], "fromNetwork": pair["from"]["network"],
            "toCurrency": pair["to"]["ticker"], "toNetwork": pair["to"]["network"], "flow": flow,
        }

    @staticmethod
    def match_pair(response: dict, params: dict) -> None:
        if any(response.get(key) != value for key, value in params.items()):
            raise HTTPException(502, "ChangeNOW returned a different pair or rate flow.")

    def limits(self, params: dict) -> tuple[Decimal, Decimal | None]:
        data = self.read("/v2/exchange/range", params)
        self.match_pair(data, params)
        minimum, maximum = amount_or_none(data.get("minAmount")), amount_or_none(data.get("maxAmount"))
        if not minimum or "maxAmount" not in data or (data["maxAmount"] is not None
                                                      and (maximum is None or maximum < minimum)):
            raise HTTPException(502, "Invalid ChangeNOW exchange limits.")
        return minimum, maximum

    def quote(self, params: dict, amount: Decimal) -> dict:
        query = {**params, "type": "direct", "fromAmount": amount_text(amount)}
        if params["flow"] == "fixed-rate":
            query["useRateId"] = "true"
        data = self.read("/v2/exchange/estimated-amount", query)
        self.match_pair(data, {**params, "type": "direct"})
        estimated = amount_or_none(data.get("toAmount"))
        if not estimated or amount_or_none(data.get("fromAmount")) != amount:
            raise HTTPException(502, "ChangeNOW returned a mismatched quote amount.")
        return {
            "to_amount": estimated, "deposit_fee": amount_or_none(data.get("depositFee")),
            "withdrawal_fee": amount_or_none(data.get("withdrawalFee")),
            "rate_id": bounded_text(data.get("rateId"), 255), "valid_until": provider_datetime(data.get("validUntil")),
            "warning": bounded_text(data.get("warningMessage"), 500),
        }

    def validate_address(self, asset: dict, address: str, memo: str | None) -> dict:
        if not address.isascii() or not address.isprintable() or any(c.isspace() for c in address):
            raise HTTPException(422, "Invalid destination address format.")
        if memo is not None:
            if not asset["isExtraIdSupported"]:
                raise HTTPException(422, "This asset does not support a memo.")
            network = asset["network"]
            if network == "xrp":
                valid = re.fullmatch(r"[0-9]{1,10}", memo) and int(memo) <= 2**32 - 1
            elif network == "xlm":
                valid = bool(memo.strip()) and memo.isprintable() and len(memo.encode()) <= 28
                if valid and re.fullmatch(r"[0-9]+", memo):
                    valid = int(memo) <= 2**64 - 1
            else:
                raise HTTPException(422, "Memo validation is unavailable for this network.")
            if not valid:
                raise HTTPException(422, "Memo format is invalid for this network.")
        data = self.read("/v2/validate/address", {
            "currency": asset["ticker"], "network": asset["network"], "address": address,
        })
        if type(data.get("result")) is not bool or not (data.get("isActivated") is None
                                                       or type(data["isActivated"]) is bool):
            raise HTTPException(502, "Invalid ChangeNOW address validation result.")
        return {"valid": data["result"] and data.get("isActivated") is not False,
                "activated": data.get("isActivated"), "memo_checked": memo is not None}

    def create_exchange(self, payload: dict) -> dict:
        return self.client.create_exchange(payload)

    def get_exchange_status(self, transaction_id: str) -> dict:
        return self.client.get_exchange_status(transaction_id)

    def normalize_status(self, status: str | None) -> str:
        return status.strip().lower() if status else "unknown"

    def is_valid_status_transition(self, current_status: str | None, new_status: str | None) -> bool:
        current, target = self.normalize_status(current_status), self.normalize_status(new_status)
        if target not in KNOWN_STATES:
            return False
        if current == target:
            return True
        if current in TERMINAL_STATES:
            return current in {"failed", "expired"} and target == "refunded"
        if target in REVIEW_STATES or target in TERMINAL_STATES or current in REVIEW_STATES:
            return True
        if current not in PROGRESS:
            return current in {"unknown", "creation_unknown"}
        return PROGRESS.index(target) >= PROGRESS.index(current)
