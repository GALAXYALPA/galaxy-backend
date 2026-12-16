import os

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

from app.core.config import Settings, settings
from app.database.database import engine


def cors_origins(config: Settings) -> list[str]:
    if not (config.ALPA_DEPLOYMENT_PREVIEW or config.ALPA_HOSTED_SECURITY):
        return ["http://localhost:3000", "http://127.0.0.1:3000"]
    values = [value.strip() for value in config.ALPA_CORS_ORIGINS.split(",") if value.strip()]
    for value in values:
        try:
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or "*" in url.netloc or url.username is not None or value != f"https://{url.netloc}":
                raise ValueError()
        except ValueError:
            raise RuntimeError("Preview CORS requires explicit HTTPS origins.") from None
    if not values:
        raise RuntimeError("Preview CORS requires explicit HTTPS origins.")
    return values


def validate_preview(config: Settings) -> None:
    if not (config.ALPA_DEPLOYMENT_PREVIEW or config.ALPA_HOSTED_SECURITY):
        return
    if config.DEBUG or len(config.SECRET_KEY) < 32 or config.SECRET_KEY == "CHANGE_THIS_IN_PRODUCTION":
        raise RuntimeError("Preview startup requires debug disabled and a configured signing secret.")
    if (
        config.BIGISUB_PURCHASES_ENABLED or config.ACCOUNTING_POSTING_ENABLED or config.LEGACY_OPENING_FIXTURE_ENABLED or config.PAYSTACK_ENABLED or config.PAYSTACK_LIVE_ENABLED or config.PAYSTACK_WITHDRAWALS_ENABLED
        or config.PAYSTACK_DVA_ENABLED or config.CHANGENOW_LIVE_ENABLED or config.MONNIFY_WITHDRAWALS_ENABLED
        or config.CHANGENOW_WEBHOOK_ALLOW_UNSIGNED or config.REFERRALS_MONETARY_ENABLED
        or config.MONNIFY_API_KEY or config.MONNIFY_SECRET_KEY
    ):
        raise RuntimeError("Preview startup requires financial initiation and historical Monnify credentials disabled.")
    cors_origins(config)
    if config.ALPA_HOSTED_SECURITY:
        try:
            url = make_url(config.DATABASE_URL)
            if (url.get_backend_name() != "postgresql" or not url.host or not url.database
                    or not url.username or not url.password or url.host in {"localhost", "127.0.0.1", "::1"}
                    or (not url.host.endswith(".railway.internal") and url.query.get("sslmode") != "verify-full")):
                raise ValueError()
        except (ValueError, SQLAlchemyError):
            raise RuntimeError("Hosted startup requires private PostgreSQL or verified TLS.") from None
        if config.CHANGENOW_BASE_URL.rstrip("/") != "https://api.changenow.io":
            raise RuntimeError("Invalid hosted ChangeNOW origin.")


@asynccontextmanager
async def lifespan(_app):
    if os.environ.get("RAILWAY_ENVIRONMENT_ID") and not settings.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Railway requires ALPA_HOSTED_SECURITY.")
    validate_preview(settings)
    try:
        yield
    finally:
        engine.dispose()


def readiness() -> dict:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).resolve().parents[2] / "alembic"))
    expected = set(ScriptDirectory.from_config(config).get_heads())
    try:
        with engine.connect() as connection:
            connection.execute(text("SET LOCAL statement_timeout = '3s'"))
            current = set(MigrationContext.configure(connection).get_current_heads())
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Database is not ready.") from exc
    if current != expected:
        raise HTTPException(503, "Database schema is not ready.")
    return {"status": "ready"}
