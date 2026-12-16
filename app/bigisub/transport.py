"""Wire implementation shared by real merchant and isolated mock transports."""
from decimal import Decimal
import json
import re

import httpx

from app.bigisub.errors import ProviderUncertain


class BigisubTransport:
    BASE = "https://api.bigisub.ng/api/v2/"

    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None):
        self._token = token
        self._transport = transport

    @property
    def is_live(self) -> bool:
        return self._transport is None

    def request(self, method: str, path: str, *, payload=None, params=None, paginated=False):
        # Decimal amount fields must be JSON numbers. The adapter accepts whole NGN
        # for these fields and uses integer JSON, so no float is sent on the wire.
        try:
            with httpx.Client(base_url=self.BASE, transport=self._transport, follow_redirects=False,
                              timeout=10, trust_env=False, headers={"Authorization": "Token " + self._token}) as client:
                response = client.request(method, path.lstrip("/"), json=payload, params=params)
                response.raise_for_status()
                envelope = json.loads(response.content, parse_float=Decimal)
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUncertain() from exc
        if paginated:
            if not isinstance(envelope, dict) or not isinstance(envelope.get("results"), list) or "next" not in envelope:
                raise ProviderUncertain()
            return envelope
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            raise ProviderUncertain()
        return envelope.get("data")


def provider_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,120}", value) or value in {".", ".."}:
        raise ProviderUncertain()
    return value
