import httpx
from urllib.parse import urlsplit

from app.core.config import settings


class BigisubClient:
    def __init__(self, transport: httpx.BaseTransport | None = None):
        self.base_url = settings.BIGISUB_BASE_URL.rstrip("/")
        self.api_key = settings.BIGISUB_API_KEY
        self.transport = transport

    # ============================================================
    # HEADERS
    # ============================================================

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Token {self.api_key}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    # ============================================================
    # URL
    # ============================================================

    def _url(self, path: str) -> str:
        origin = urlsplit(self.base_url)
        if (origin.scheme != "https" or origin.hostname != "api.bigisub.ng"
                or origin.port is not None or origin.path or origin.query or origin.fragment
                or origin.username is not None or origin.password is not None):
            raise RuntimeError("Invalid BigiSub API origin")
        return f"{self.base_url}{path}"

    def _get_catalogue(self, path: str) -> dict:
        """Retry safe catalogue GETs once on transport or provider-server failure."""
        if not self.api_key:
            raise RuntimeError("BigiSub catalogue access is not configured")
        for attempt in range(2):
            try:
                with httpx.Client(
                    http2=False,
                    follow_redirects=False,
                    trust_env=False,
                    timeout=httpx.Timeout(10.0, connect=3.0),
                    transport=self.transport,
                ) as client:
                    response = client.get(self._url(path), headers=self._headers())
                    if response.status_code >= 500 and attempt == 0:
                        continue
                    return self._handle_response(response)
            except httpx.TransportError as exc:
                if attempt:
                    raise RuntimeError("BigiSub catalogue request timed out or failed") from exc
        raise RuntimeError("BigiSub catalogue request failed")

    # ============================================================
    # RESPONSE HANDLER
    # ============================================================

    def _handle_response(self, response: httpx.Response) -> dict:
        if not response.is_success:
            raise RuntimeError(
                f"Bigisub HTTP {response.status_code}"
            )

        return response.json()

    # ============================================================
    # LOGIN
    # ============================================================

    def login(
        self,
        email_or_username: str,
        password: str,
    ) -> dict:
        payload = {
            "email_or_username": email_or_username,
            "password": password,
        }

        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.post(
                self._url("/api/v2/auth/login/"),
                headers=self._headers(),
                json=payload,
            )

        return self._handle_response(response)

    # ============================================================
    # WALLET BALANCE
    # ============================================================

    def get_wallet_balance(self) -> dict:
        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.get(
                self._url("/api/v2/financial/wallet/balance/"),
                headers=self._headers(),
            )

        return self._handle_response(response)

    # ============================================================
    # AIRTIME
    # ============================================================

    def purchase_airtime(
        self,
        network: int,
        phone_number: str,
        amount: str,
        airtime_type: str,
        pin: str,
    ) -> dict:
        payload = {
            "network": network,
            "phone_number": phone_number,
            "amount": amount,
            "airtime_type": airtime_type,
            "pin": pin,
        }

        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=60.0,
        ) as client:
            response = client.post(
                self._url("/api/v2/vtu/airtime/purchase/"),
                headers=self._headers(),
                json=payload,
            )

        return self._handle_response(response)

    # ============================================================
    # DATA PLANS
    # ============================================================

    def get_data_plans(self) -> dict:
        return self._get_catalogue("/api/v2/vtu/data/plans/")

    # ============================================================
    # CABLE TV PLANS
    # ============================================================

    def get_cable_plans(self) -> dict:
        return self._get_catalogue("/api/v2/vtu/cable/plans/")

    # ============================================================
    # RECHARGE PIN PLANS
    # ============================================================

    def get_recharge_pin_plans(self) -> dict:
        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.get(
                self._url("/api/v2/vtu/recharge-pin/plans/"),
                headers=self._headers(),
            )

        return self._handle_response(response)

    # ============================================================
    # RESULT CHECKER PRICES
    # ============================================================

    def get_result_checker_prices(self) -> dict:
        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.get(
                self._url("/api/v2/bills/result-checker/prices/"),
                headers=self._headers(),
            )

        return self._handle_response(response)

    # ============================================================
    # SMILE INTERNET PLANS
    # ============================================================

    def get_smile_plans(self) -> dict:
        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.get(
                self._url("/api/v2/isp/smile/plans/"),
                headers=self._headers(),
            )

        return self._handle_response(response)

    # ============================================================
    # BETTING BILLERS
    # ============================================================

    def get_betting_billers(self) -> dict:
        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=30.0,
        ) as client:
            response = client.get(
                self._url("/api/v2/betting/billers/"),
                headers=self._headers(),
            )

        return self._handle_response(response)

    # ============================================================
    # ELECTRICITY
    # ============================================================

    def purchase_electricity(
        self,
        disco: str,
        meter_number: str,
        meter_type: str,
        amount: str,
    ) -> dict:
        payload = {
            "disco": disco,
            "meter_number": meter_number,
            "meter_type": meter_type,
            "amount": amount,
        }

        with httpx.Client(
            http2=False,
            follow_redirects=False,
            timeout=60.0,
        ) as client:
            response = client.post(
                self._url("/api/v2/electricity/purchase"),
                headers=self._headers(),
                json=payload,
            )

        return self._handle_response(response)
