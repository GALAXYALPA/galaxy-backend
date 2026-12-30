from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.database.url import normalize_database_url


class Settings(BaseSettings):
    PROJECT_NAME: str = "Alpha Galaxy"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = True
    ACCOUNTING_POSTING_ENABLED: bool = False
    REFERRALS_MONETARY_ENABLED: bool = False
    REFERRALS_WEBSITE_ORIGIN: str = ""
    LEGACY_OPENING_FIXTURE_ENABLED: bool = False
    ALPA_HOSTED_SECURITY: bool = False
    ALPA_DEPLOYMENT_PREVIEW: bool = False
    ALPA_CORS_ORIGINS: str = ""
    ALPA_TRUSTED_HOSTS: str = ""
    SUPPORT_ATTACHMENTS_ENABLED: bool = False
    # Optional application-level BytID gate for ordinary NGN wallet services.
    # Regulatory and provider-specific checks remain enforced independently.
    NGN_BYTID_REQUIRED: bool = False

    DATABASE_URL: str = (
        "postgresql+psycopg2://postgres:postgres@localhost:5432/galaxyalpa"
    )

    @field_validator("DATABASE_URL", mode="before")
    @classmethod
    def normalize_postgresql_url(cls, value: str) -> str:
        return normalize_database_url(value)

    REDIS_URL: str = "redis://localhost:6379/0"

    SECRET_KEY: str = "CHANGE_THIS_IN_PRODUCTION"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60

    # Paystack
    PAYSTACK_BASE_URL: str = "https://api.paystack.co"
    PAYSTACK_SECRET_KEY: SecretStr = SecretStr("")
    PAYSTACK_PUBLIC_KEY: str = ""
    PAYSTACK_WEBHOOK_SECRET: SecretStr = SecretStr("")
    TOPIFY_SANDBOX_ENABLED: bool = False
    TOPIFY_SECRET_KEY: SecretStr = SecretStr("")
    TOPIFY_WEBHOOK_SECRET: SecretStr = SecretStr("")
    TOPIFY_BUSINESS_ID: str = ""
    TOPIFY_BANK_CODES: str = ""
    TOPIFY_TIMEOUT_SECONDS: float = Field(8, ge=1, le=30)
    TOPIFY_TEST_WALLET_CREDIT_ENABLED: bool = False
    PAYSTACK_ENABLED: bool = False
    # Test-mode credits may only be enabled for an explicitly named isolated
    # loopback PostgreSQL test database. Hosted startup rejects this setting.
    PAYSTACK_TEST_WALLET_CREDIT_ENABLED: bool = False
    PAYSTACK_LIVE_ENABLED: bool = False
    PAYSTACK_DVA_ENABLED: bool = False
    PAYSTACK_WITHDRAWALS_ENABLED: bool = False
    PAYSTACK_WITHDRAWAL_MIN_KOBO: int | None = Field(None, ge=100, le=10**15)
    PAYSTACK_WITHDRAWAL_MAX_KOBO: int | None = Field(None, ge=100, le=10**15)
    PAYSTACK_WITHDRAWAL_DAILY_KOBO: int | None = Field(None, ge=100, le=10**15)
    PAYSTACK_WITHDRAWAL_FEE_KOBO: int | None = Field(None, ge=0, le=10**15)
    # Conservative all-in Paystack transfer charge reserve, configured from the
    # merchant's current pricing (including applicable statutory charges).
    PAYSTACK_WITHDRAWAL_PROVIDER_RESERVE_KOBO: int | None = Field(None, ge=0, le=10**15)
    PAYSTACK_DVA_BANK_SLUG: str = ""
    PAYSTACK_MIN_KOBO: int = Field(10000, ge=100, le=10**15)
    PAYSTACK_MAX_KOBO: int = Field(100000000, ge=100, le=10**15)
    PAYSTACK_DEPOSIT_RECONCILE_INTERVAL_SECONDS: int = Field(300, ge=60, le=3600)
    PAYSTACK_DEPOSIT_RECONCILE_BATCH: int = Field(20, ge=1, le=100)
    RECONCILIATION_INSPECTION_ENABLED: bool = False
    RECONCILIATION_INSPECTION_INTERVAL_SECONDS: int = Field(300, ge=30, le=86400)
    RECONCILIATION_INSPECTION_MAX_RETRIES: int = Field(3, ge=1, le=5)

    # Monnify
    MONNIFY_WITHDRAWALS_ENABLED: bool = False
    MONNIFY_BASE_URL: str = ""
    MONNIFY_API_KEY: str = ""
    MONNIFY_SECRET_KEY: str = ""
    MONNIFY_CONTRACT_CODE: str = ""

    # BTPass
    BTPASS_BASE_URL: str = ""
    BTPASS_API_KEY: str = ""

    # BytID
    BYTID_API_KEY: str = ""
    BYTID_WEBHOOK_SECRET: str = ""
    BYTID_ENVIRONMENT: Literal["live", "sandbox"] = "live"
    BYTID_REDIRECT_URL: str = ""

    # ChangeNOW
    CHANGENOW_BASE_URL: str = "https://api.changenow.io"
    CHANGENOW_LIVE_ENABLED: bool = False
    CHANGENOW_WEBHOOK_ALLOW_UNSIGNED: bool = False
    CHANGENOW_PARTNER_PAYLOAD_ENABLED: bool = False
    CHANGENOW_API_KEY: str = ""
    CHANGENOW_WEBHOOK_SECRET: str = ""

    # Bigisub
    BIGISUB_BASE_URL: str = "https://api.bigisub.ng"
    BIGISUB_API_KEY: str = ""
    BIGISUB_PURCHASES_ENABLED: bool = False
    # Catalogue and reconciliation may remain available while outbound, chargeable
    # supplier purchases stay paused until an operator separately approves release.
    BIGISUB_LIVE_DISPATCH_ENABLED: bool = False
    BIGISUB_VERIFIED_SERVICES: str = ""
    BIGISUB_LOW_BALANCE_THRESHOLD_KOBO: int = Field(default=0, ge=0, le=10**15)
    BIGISUB_RECONCILIATION_BATCH: int = Field(default=5, ge=1, le=50)
    BIGISUB_RECONCILIATION_MAX_ATTEMPTS: int = Field(default=8, ge=1, le=20)
    BIGISUB_RECONCILIATION_BASE_SECONDS: int = Field(default=30, ge=5, le=3600)
    BIGISUB_RECONCILIATION_WORKER_ENABLED: bool = False
    BIGISUB_RECONCILIATION_INTERVAL_SECONDS: int = Field(default=300, ge=30, le=86400)
    BIGISUB_MERCHANT_PIN: SecretStr = SecretStr("")
    BIGISUB_VOUCHER_KEY: SecretStr = SecretStr("")
    BIGISUB_CATALOGUE_AUTO_SYNC_ENABLED: bool = True
    BIGISUB_CATALOGUE_SYNC_INTERVAL_MINUTES: int = Field(default=30, ge=5, le=1440)

    @field_validator("BIGISUB_BASE_URL", mode="before")
    @classmethod
    def normalize_bigisub_api_origin(cls, value: str) -> str:
        value = (value or "").strip().rstrip("/")
        # Legacy configuration pointed at the customer website. The provider
        # documents its v2 API on this dedicated origin.
        if value == "https://bigisub.ng":
            return "https://api.bigisub.ng"
        return value

    # Other crypto provider
    CRYPTO_API_BASE_URL: str = ""
    CRYPTO_API_KEY: str = ""

    # SMTP / Email
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_FROM_NAME: str = "Alpha Galaxy"

    # Frontend
    FRONTEND_URL: str = "http://localhost:3000"

    @field_validator("BYTID_REDIRECT_URL")
    @classmethod
    def validate_bytid_redirect(cls, value: str) -> str:
        if value:
            parts = urlsplit(value)
            if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                    or "#" in value or any(character.isspace() for character in value)):
                raise ValueError("BytID redirect must be an HTTPS URL with no credentials or fragment.")
        return value

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
