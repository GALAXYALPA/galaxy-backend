from app.api.v1.routes.device_sessions import router as device_session_router
from app.api.v1.routes.topify import router as topify_router
from app.api.v1.routes.paystack import webhook_router as paystack_webhook_router
from app.api.v1.routes.payment_capabilities import router as payment_capabilities_router
from app.api.v1.routes.pin_recovery import router as pin_recovery_router
from app.api.v1.routes.referrals import router as referral_router
from app.api.v1.routes.verification_capabilities import router as verification_router
from app.api.v1.routes.contact import router as contact_router
from app.api.v1.routes.support import router as support_router, admin_router as support_admin_router, ws_router as support_ws_router
from fastapi import HTTPException
from app.api.v1.routes.sessions import router as sessions_router
from app.core.rate_limits import enforce_rate_limit
from starlette.concurrency import run_in_threadpool
from app.api.v1.routes.customer_history import router as customer_history_router
from app.api.v1.routes.notifications import router as notifications_router
from app.api.v1.routes.accounting_workflows import router as accounting_router
from app.api.v1.routes.reconciliation import router as reconciliation_router
from app.api.v1.routes.utilities import router as utilities_router
from app.api.v1.routes.admin_finance import router as finance_router
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware

from app.api.v1.routes.admin_paystack import router as admin_paystack_router
from app.api.v1.routes.admin_paystack_withdrawals import router as admin_paystack_withdrawals_router
from app.api.v1.routes.paystack_withdrawals import router as paystack_withdrawals_router
from app.api.v1.routes.paystack import router as paystack_router
from app.api.v1.routes.auth import router as auth_router
from app.api.v1.routes.kyc import router as kyc_router
from app.api.v1.routes.login import router as login_router
from app.api.v1.routes.wallet import router as wallet_router
from app.api.v1.routes.monnify import router as monnify_router
from app.api.v1.routes.changenow import router as changenow_router
from app.api.v1.routes.bigisub import router as bigisub_router

from app.api.v1.routes.admin import router as admin_router
from app.api.v1.routes.admin_monnify import router as admin_monnify_router
from app.api.v1.routes.admin_monnify_deposits import router as admin_monnify_deposits_router
from app.api.v1.routes.admin_changenow import router as admin_changenow_router
from app.api.v1.routes.admin_bigisub import router as admin_bigisub_router
from app.api.v1.routes.admin_audit import router as admin_audit_router

from app.api.v1.routes.pricing import router as pricing_router
from app.core.config import settings
from app.core.deployment import cors_origins, lifespan, readiness, trusted_hosts


# =========================================================
# Application
# =========================================================

app = FastAPI(
    title=settings.PROJECT_NAME,
    version=settings.APP_VERSION,
    description="Alpha Galaxy Fintech API",
    lifespan=lifespan,
)


# =========================================================
# CORS
# =========================================================
#
# Local development:
#
# Next.js Admin:
#   http://localhost:3000
#
# FastAPI:
#   http://localhost:8000
#
# We allow both localhost and 127.0.0.1 because browsers
# treat them as different origins.
#

@app.middleware("http")
async def response_security(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.middleware("http")
async def distributed_http_rate_limit(request: Request, call_next):
    try:
        await run_in_threadpool(enforce_rate_limit, request)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )
    return await call_next(request)


@app.exception_handler(RequestValidationError)
async def redact_sensitive_validation_errors(request: Request, exc: RequestValidationError):
    if request.url.path.startswith((
        "/api/v1/utilities/", "/api/v1/auth/email-change/", "/api/v1/admin/",
        "/api/v1/auth/transaction-pin/", "/api/v1/auth/device-session/",
    )) or request.url.path in (
        "/api/v1/paystack/withdraw", "/api/v1/monnify/withdraw", "/api/v1/auth/transaction-pin",
        "/api/v1/bigisub/airtime/purchase", "/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/auth/reset-password",
    ):
        return JSONResponse(status_code=422, content={
            "detail": [{"loc": error["loc"], "msg": error["msg"], "type": error["type"]}
                       for error in exc.errors()],
        })
    return await request_validation_exception_handler(request, exc)


app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins(settings),
    allow_credentials=False,
    allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
    allow_headers=["Authorization", "Content-Type", "Idempotency-Key"],
)

if settings.ALPA_HOSTED_SECURITY or settings.ALPA_DEPLOYMENT_PREVIEW:
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=trusted_hosts(settings))


# =========================================================
# Authentication
# =========================================================

app.include_router(
    auth_router,
    prefix="/api/v1",
)

app.include_router(
    login_router,
    prefix="/api/v1",
)

app.include_router(utilities_router, prefix="/api/v1")
app.add_api_route("/ready", readiness, methods=["GET"], include_in_schema=False)
app.include_router(reconciliation_router, prefix="/api/v1")
app.include_router(accounting_router, prefix="/api/v1")
app.include_router(finance_router, prefix="/api/v1")
app.include_router(topify_router, prefix="/api/v1")
app.include_router(paystack_webhook_router, prefix="/api/v1")
app.include_router(device_session_router, prefix="/api/v1")
app.include_router(payment_capabilities_router, prefix="/api/v1")
app.include_router(pin_recovery_router, prefix="/api/v1")
app.include_router(referral_router, prefix="/api/v1")
app.include_router(verification_router, prefix="/api/v1")
app.include_router(notifications_router, prefix="/api/v1")
app.include_router(sessions_router, prefix="/api/v1")
app.include_router(contact_router, prefix="/api/v1")
app.include_router(support_router, prefix="/api/v1")
app.include_router(support_admin_router, prefix="/api/v1")
app.include_router(support_ws_router, prefix="/api/v1")
app.include_router(customer_history_router, prefix="/api/v1")
app.include_router(pricing_router, prefix="/api/v1")
app.include_router(kyc_router, prefix="/api/v1")
app.include_router(paystack_router, prefix="/api/v1")
app.include_router(admin_paystack_router, prefix="/api/v1")
app.include_router(paystack_withdrawals_router, prefix="/api/v1")
app.include_router(admin_paystack_withdrawals_router, prefix="/api/v1")


# =========================================================
# Wallet
# =========================================================

app.include_router(
    wallet_router,
    prefix="/api/v1",
)


# =========================================================
# Monnify
# =========================================================

app.include_router(
    monnify_router,
    prefix="/api/v1",
)


# =========================================================
# ChangeNOW
# =========================================================

app.include_router(
    changenow_router,
    prefix="/api/v1",
)


# =========================================================
# Bigisub
# =========================================================

app.include_router(
    bigisub_router,
    prefix="/api/v1",
)


# =========================================================
# Admin
# =========================================================

app.include_router(
    admin_router,
    prefix="/api/v1",
)


# =========================================================
# Admin - Monnify
# =========================================================

app.include_router(
    admin_monnify_router,
    prefix="/api/v1",
)
app.include_router(admin_monnify_deposits_router, prefix="/api/v1")


# =========================================================
# Admin - ChangeNOW
# =========================================================

app.include_router(
    admin_changenow_router,
    prefix="/api/v1",
)


# =========================================================
# Admin - Bigisub
# =========================================================

app.include_router(
    admin_bigisub_router,
    prefix="/api/v1",
)


# =========================================================
# Admin - Audit
# =========================================================

app.include_router(
    admin_audit_router,
    prefix="/api/v1",
)


# =========================================================
# Root
# =========================================================

@app.get("/")
async def home():
    return {
        "project": settings.PROJECT_NAME,
        "version": settings.APP_VERSION,
        "status": "running",
    }


# =========================================================
# Health
# =========================================================

@app.get("/health")
async def health():
    return {
        "status": "healthy",
    }
