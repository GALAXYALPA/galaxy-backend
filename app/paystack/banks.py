import re
import time
from typing import NamedTuple
from threading import Lock

from fastapi import HTTPException

from app.paystack.client import api, enabled
from app.paystack.customers import provider_id


class Bank(NamedTuple):
    code: str
    name: str
    id: int


_cache: dict[str, tuple[float, tuple[Bank, ...]]] = {}
_lock = Lock()


def fetch_banks() -> tuple[Bank, ...]:
    params = {"country": "nigeria", "currency": "NGN", "use_cursor": "true", "perPage": 100}
    banks_by_provider_id = {}
    seen = set()
    for _ in range(30):
        result = api("GET", "/bank", params=params, envelope=True, retry_safe=True)
        rows, meta = result.get("data"), result.get("meta")
        if not isinstance(rows, list) or not isinstance(meta, dict):
            break
        for item in rows:
            if not isinstance(item, dict):
                continue
            code, name, identifier = item.get("code"), item.get("name"), provider_id(item.get("id"))
            if (
                item.get("active") is True and item.get("is_deleted") is not True
                and item.get("type") == "nuban" and item.get("currency") == "NGN"
                and item.get("country") == "Nigeria" and identifier
                and isinstance(code, str) and re.fullmatch(r"[0-9]{3,12}", code)
                and isinstance(name, str) and 0 < len(name.strip()) <= 180
            ):
                bank = Bank(code, name.strip(), identifier)
                if identifier in banks_by_provider_id and banks_by_provider_id[identifier] != bank:
                    raise HTTPException(502, "Paystack returned conflicting bank records.")
                banks_by_provider_id[identifier] = bank
        cursor = meta.get("next")
        if cursor is None and banks_by_provider_id:
            return tuple(sorted(banks_by_provider_id.values(), key=lambda bank: (bank.name.casefold(), bank.code, bank.id)))
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 500 or cursor in seen:
            break
        seen.add(cursor)
        params["next"] = cursor
    raise HTTPException(502, "Paystack did not return a complete bank directory.")


def directory() -> tuple[tuple[Bank, ...], bool]:
    current = enabled()
    with _lock:
        cached = _cache.get(current)
        if cached and time.monotonic() - cached[0] < 300:
            return cached[1], False
        try:
            data = fetch_banks()
        except HTTPException:
            if cached and time.monotonic() - cached[0] < 3600:
                return cached[1], True
            raise
        _cache[current] = time.monotonic(), data
        return data, False


def resolve(bank_code: str, account_number: str) -> tuple[Bank, str]:
    banks, _ = directory()
    candidates = tuple(item for item in banks if item.code == bank_code)
    if not candidates:
        raise HTTPException(422, "Unsupported Nigerian bank code.")
    result = api("GET", "/bank/resolve", invalid_account=True, params={
        "account_number": account_number, "bank_code": bank_code,
    })
    if not isinstance(result, dict):
        raise HTTPException(502, "Invalid Paystack account resolution response.")
    bank = next((item for item in candidates if result.get("bank_id") == item.id), None)
    name = result.get("account_name")
    if (
        result.get("account_number") != account_number or bank is None
        or not isinstance(name, str) or not 0 < len(name.strip()) <= 180
    ):
        raise HTTPException(502, "Paystack could not confirm the account details.")
    return bank, name.strip()
