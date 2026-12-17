import os
import re

from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from fastapi import HTTPException

from app.core.config import Settings


_LOCAL_HOSTS = ["localhost", "127.0.0.1", "testserver"]
_HOST_LABEL = re.compile(r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")


def cors_origins(config: Settings) -> list[str]:
    if not (config.ALPA_DEPLOYMENT_PREVIEW or config.ALPA_HOSTED_SECURITY):
        return ["http://localhost:3000", "http://127.0.0.1:3000"]
    values = [value.strip() for value in config.ALPA_CORS_ORIGINS.split(",") if value.strip()]
    for value in values:
        try:
            url = urlsplit(value)
            if (url.scheme != "https" or not url.hostname or "*" in url.netloc
                    or url.username is not None or url.password is not None
                    or url.path or url.query or url.fragment or value != f"https://{url.netloc}"):
                raise ValueError()
        except ValueError:
            raise RuntimeError("Hosted CORS requires explicit HTTPS origins.") from None
    if not values:
        raise RuntimeError("Hosted CORS requires explicit HTTPS origins.")
    return values


def trusted_hosts(config: Settings) -> list[str]:
    values = [value.strip().lower() for value in config.ALPA_TRUSTED_HOSTS.split(",") if value.strip()]
    railway_domain = os.environ.get("RAILWAY_PUBLIC_DOMAIN", "").strip().lower()
    if railway_domain:
        values.append(railway_domain)

    if not values:
        if config.ALPA_HOSTED_SECURITY:
            raise RuntimeError("Hosted startup requires explicit trusted hostnames.")
        if config.ALPA_DEPLOYMENT_PREVIEW:
            return _LOCAL_HOSTS.copy()
        return ["*"]

    normalized: list[str] = []
    for value in values:
        labels = value.rstrip(".").split(".")
        if (value.endswith(".") or not labels or any(not _HOST_LABEL.fullmatch(label) for label in labels)
                or value in {"*", "*.*"}):
            raise RuntimeError("Trusted hosts must be explicit DNS hostnames without wildcards.")
        if config.ALPA_HOSTED_SECURITY and value in _LOCAL_HOSTS:
            raise RuntimeError("Hosted trusted hosts cannot include local development hostnames.")
        normalized.append(value)
    return list(dict.fromkeys(normalized))


def _validate_signing_and_network(config: Settings) -> None:
    if config.DEBUG or len(config.SECRET_KEY) < 32 or config.SECRET_KEY == "CHANGE_THIS_IN_PRODUCTION":
        raise RuntimeError("Hosted startup requires debug disabled and a configured signing secret.")
    cors_origins(config)
    trusted_hosts(config)


def _private_or_verified_postgres(database_url: str) -> bool:
    try:
        url = make_url(database_url)
        return bool(
            url.get_backend_name() == "postgresql"
            and url.host
            and url.database
            and url.username
            and url.password
            and url.host not in {"localhost", "127.0.0.1", "::1"}
            and (url.host.endswith(".railway.internal") or url.query.get("sslmode") == "verify-full")
        )
    except (ValueError, SQLAlchemyError):
        return False


def _https_provider_url(value: str, allowed_hosts: set[str]) -> bool:
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme == "https"
            and parsed.hostname in allowed_hosts
            and parsed.username is None
            and parsed.password is None
            and not parsed.query
            and not parsed.fragment
        )
    except ValueError:
        return False


def _present(value) -> bool:
    if hasattr(value, "get_secret_value"):
        value = value.get_secret_value()
    return bool(value)


def _validate_authorized_provider_config(config: Settings) -> None:
    """Validate explicitly enabled production providers without activating any of them."""
    if config.LEGACY_OPENING_FIXTURE_ENABLED:
        raise RuntimeError("Hosted startup forbids legacy opening-balance fixtures.")
    if config.CHANGENOW_WEBHOOK_ALLOW_UNSIGNED:
        raise RuntimeError("Hosted startup forbids unsigned ChangeNOW callbacks.")

    if config.PAYSTACK_ENABLED:
        key = config.PAYSTACK_SECRET_KEY.get_secret_value()
        if (not key.startswith(("sk_test_", "sk_live_"))
                or config.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co"):
            raise RuntimeError("Enabled Paystack configuration is invalid.")
    if config.PAYSTACK_LIVE_ENABLED:
        if not config.PAYSTACK_ENABLED or not config.PAYSTACK_SECRET_KEY.get_secret_value().startswith("sk_live_"):
            raise RuntimeError("Live Paystack requires an enabled live merchant credential.")
    if config.PAYSTACK_DVA_ENABLED:
        if (not config.PAYSTACK_ENABLED or not config.PAYSTACK_DVA_BANK_SLUG
                or not re.fullmatch(r"[a-z0-9-]{1,80}", config.PAYSTACK_DVA_BANK_SLUG)):
            raise RuntimeError("Paystack dedicated accounts require an enabled provider and bank selection.")
    if config.PAYSTACK_WITHDRAWALS_ENABLED and not config.PAYSTACK_LIVE_ENABLED:
        raise RuntimeError("Paystack withdrawals require separately enabled live Paystack.")
    if config.PAYSTACK_WITHDRAWALS_ENABLED and any(value is None for value in (
        config.PAYSTACK_WITHDRAWAL_MIN_KOBO,
        config.PAYSTACK_WITHDRAWAL_MAX_KOBO,
        config.PAYSTACK_WITHDRAWAL_DAILY_KOBO,
        config.PAYSTACK_WITHDRAWAL_FEE_KOBO,
    )):
        raise RuntimeError("Paystack withdrawals require explicit fee and limit configuration.")

    if config.BIGISUB_PURCHASES_ENABLED:
        if (not _https_provider_url(config.BIGISUB_BASE_URL, {"api.bigisub.ng"})
                or not _present(config.BIGISUB_API_KEY)
                or not _present(config.BIGISUB_MERCHANT_PIN)
                or not config.BIGISUB_VERIFIED_SERVICES.strip()):
            raise RuntimeError("Enabled BigiSub configuration is incomplete or uses an unverified origin.")

    if config.CHANGENOW_LIVE_ENABLED:
        if (config.CHANGENOW_BASE_URL.rstrip("/") != "https://api.changenow.io"
                or not _present(config.CHANGENOW_API_KEY)
                or not _present(config.CHANGENOW_WEBHOOK_SECRET)):
            raise RuntimeError("Enabled ChangeNOW requires its verified origin and authenticated credentials.")

    if config.MONNIFY_WITHDRAWALS_ENABLED:
        if (not _https_provider_url(config.MONNIFY_BASE_URL, {"api.monnify.com"})
                or not _present(config.MONNIFY_API_KEY)
                or not _present(config.MONNIFY_SECRET_KEY)
                or not _present(config.MONNIFY_CONTRACT_CODE)):
            raise RuntimeError("Enabled Monnify withdrawals require complete verified provider configuration.")


def validate_preview(config: Settings) -> None:
    """Preview deployments retain the existing no-money-movement policy."""
    if not config.ALPA_DEPLOYMENT_PREVIEW:
        return
    _validate_signing_and_network(config)
    if (
        config.BIGISUB_PURCHASES_ENABLED or config.ACCOUNTING_POSTING_ENABLED
        or config.LEGACY_OPENING_FIXTURE_ENABLED or config.PAYSTACK_ENABLED
        or config.PAYSTACK_LIVE_ENABLED or config.PAYSTACK_WITHDRAWALS_ENABLED
        or config.PAYSTACK_DVA_ENABLED or config.CHANGENOW_LIVE_ENABLED
        or config.MONNIFY_WITHDRAWALS_ENABLED or config.CHANGENOW_WEBHOOK_ALLOW_UNSIGNED
        or config.REFERRALS_MONETARY_ENABLED or config.MONNIFY_API_KEY
        or config.MONNIFY_SECRET_KEY
    ):
        raise RuntimeError("Preview startup requires financial initiation and historical Monnify credentials disabled.")


def validate_hosted(config: Settings) -> None:
    """Enforce hosted security while permitting only individually configured capabilities."""
    if not config.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Railway requires ALPA_HOSTED_SECURITY.")
    _validate_signing_and_network(config)
    if not _private_or_verified_postgres(config.DATABASE_URL):
        raise RuntimeError("Hosted startup requires private PostgreSQL or verified TLS.")
    if config.CHANGENOW_BASE_URL.rstrip("/") != "https://api.changenow.io":
        raise RuntimeError("Invalid hosted ChangeNOW origin.")
    _validate_authorized_provider_config(config)


@asynccontextmanager
async def lifespan(_app):
    from app.core.config import settings

    is_railway = bool(os.environ.get("RAILWAY_ENVIRONMENT_ID"))
    if is_railway and not (settings.ALPA_HOSTED_SECURITY or settings.ALPA_DEPLOYMENT_PREVIEW):
        raise RuntimeError("Railway requires hosted security or an explicit restricted preview environment.")
    if settings.ALPA_HOSTED_SECURITY:
        validate_hosted(settings)
    if settings.ALPA_DEPLOYMENT_PREVIEW:
        validate_preview(settings)
    from app.database.database import engine
    try:
        yield
    finally:
        engine.dispose()


def readiness() -> dict:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    expected = set(ScriptDirectory.from_config(config).get_heads())
    try:
        from app.database.database import engine
        with engine.connect() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '3s'"))
            current = set(MigrationContext.configure(connection).get_current_heads())
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database is not ready.") from exc
    if current != expected:
        raise HTTPException(503, "Database schema is not ready.")
    return {"status": "ready"}
