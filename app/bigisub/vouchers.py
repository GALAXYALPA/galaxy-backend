"""Encrypted, purchase-bound utility receipt secrets."""
import json

from cryptography.fernet import Fernet, InvalidToken


class VoucherCipher:
    def __init__(self, key: str):
        self._cipher = Fernet(key.encode("ascii"))

    def seal(self, identifier, values: dict[str, str]) -> str:
        raw = json.dumps({"purchase": str(identifier), "values": values}).encode()
        return self._cipher.encrypt(raw).decode("ascii")

    def open(self, identifier, token: str) -> dict[str, str] | None:
        try:
            raw = json.loads(self._cipher.decrypt(token.encode("ascii")))
        except (InvalidToken, ValueError, UnicodeError):
            return None
        if raw.get("purchase") != str(identifier):
            return None
        values = raw.get("values")
        return values if isinstance(values, dict) else None
