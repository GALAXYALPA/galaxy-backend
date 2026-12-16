import httpx

from app.core.config import settings


class ProviderError(RuntimeError):
    def __init__(self, status_code: int | None = None):
        super().__init__("ChangeNOW request could not be confirmed.")
        self.status_code = status_code


class ChangeNOWClient:
    def __init__(self):
        self.base_url = settings.CHANGENOW_BASE_URL.rstrip("/")
        self.api_key = settings.CHANGENOW_API_KEY

    def _url(self, path: str) -> str:
        if self.base_url != "https://api.changenow.io" or not self.api_key:
            raise ProviderError()
        return self.base_url + path

    def _headers(self) -> dict[str, str]:
        return {"x-changenow-api-key": self.api_key, "Accept": "application/json"}

    def request(self, method: str, path: str, **kwargs):
        url = self._url(path)
        try:
            transport = httpx.get if method == "GET" else httpx.post
            response = transport(url, headers=self._headers(), timeout=httpx.Timeout(8, connect=3), **kwargs)
            response.raise_for_status()
            return response.json(parse_float=str)
        except httpx.HTTPStatusError as exc:
            raise ProviderError(exc.response.status_code) from None
        except (httpx.HTTPError, ValueError):
            raise ProviderError() from None

    def get_available_currencies(self, flow: str = "standard") -> list:
        return self.request("GET", "/v2/exchange/currencies", params={"active": "", "flow": flow})

    def create_exchange(self, payload: dict) -> dict:
        if not settings.CHANGENOW_LIVE_ENABLED:
            raise ProviderError()
        return self.request("POST", "/v2/exchange", json=payload)

    def get_exchange_status(self, transaction_id: str) -> dict:
        return self.request("GET", "/v2/exchange/by-id", params={"id": transaction_id})
