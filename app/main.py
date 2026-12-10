from __future__ import annotations

import logging
import hmac
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Depends, Request, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app.config import settings
from app.database import SessionLocal, init_db
from app.metrics import metrics
from app.middleware import observability_middleware
from app.routes.account_routes import (
    recipients_router,
    statements_router,
    export_router,
    api_router as api_account_router,
    refunds_router,
    router as account_router,
    withdrawals_router,
)
from app.routes.auth_routes import router as auth_router
from app.routes.kyc_routes import router as kyc_router
from app.routes.payment_routes import router as payment_router
from app.routes.privacy_routes import router as privacy_router
from app.routes.webhook_routes import router as webhook_router
from app.routes.dev_routes import router as dev_router
from app.routes.notification_routes import router as notification_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    if (
        settings.environment.lower() in {"development", "test"}
        and settings.database_url.startswith("sqlite")
    ):
        init_db()  # non-destructive; use `alembic upgrade head` for versioned migrations
    yield


app = FastAPI(
    title=settings.app_name,
    version="0.3.0",
    description=(
        "ITE 152.1 Bank System - Section 3 backend "
        "(auth, accounts, atomic P2P ledger, Didit KYC, Xendit checkout)"
    ),
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers_and_https(request: Request, call_next):
    local_environment = settings.environment.strip().lower() in {"development", "test"}
    enforce_https = settings.enforce_https or not local_environment
    # Uvicorn sets the ASGI scheme from X-Forwarded-Proto only for trusted peers.
    if enforce_https and request.url.scheme != "https":
        return JSONResponse(status_code=400, content={"detail": "HTTPS is required"})

    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    if enforce_https:
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


app.middleware("http")(observability_middleware)

app.include_router(auth_router)
app.include_router(auth_router, prefix="/api")
app.include_router(account_router)
app.include_router(api_account_router)
app.include_router(kyc_router)
app.include_router(payment_router)
app.include_router(payment_router, prefix="/api")
app.include_router(webhook_router)
app.include_router(webhook_router, prefix="/api")
app.include_router(dev_router)
app.include_router(dev_router, prefix="/api")
app.include_router(withdrawals_router)
app.include_router(refunds_router)
app.include_router(recipients_router)
app.include_router(statements_router)
app.include_router(export_router)
app.include_router(notification_router)
app.include_router(privacy_router)


@app.get("/health", tags=["system"])
def health():
    try:
        with SessionLocal() as db:
            db.execute(text("SELECT 1"))
        return {"status": "ok", "database": "up"}
    except Exception:
        logging.getLogger(__name__).exception("health check failed")
        return JSONResponse(status_code=503, content={"status": "degraded", "database": "down"})


def _metrics_auth(request: Request) -> bool:
    """Verify the METRICS_AUTH_TOKEN bearer header.

    - If METRICS_AUTH_TOKEN is not configured, only allow direct loopback
      (127.0.0.1 or ::1) without a proxy, to permit local dev/test.
    - Otherwise, require a matching Bearer token.
    """
    token_from_header = None
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer ") or auth.startswith("bearer "):
        token_from_header = auth.split(" ", 1)[1]

    # When the token is not configured, deny public access.
    if not settings.metrics_auth_token:
        # Allow only direct loopback without proxy forwarding headers
        host = request.client.host if request.client else ""
        if host in ("127.0.0.1", "::1"):
            return True
        return False

    # Token is configured – require a match via constant-time comparison
    if not token_from_header:
        return False
    # Use hmac.compare_digest for constant-time comparison
    expected = settings.metrics_auth_token
    return hmac.compare_digest(token_from_header, expected)


@app.get("/metrics", tags=["system"])
def get_metrics(
    request: Request,
    _auth: bool = Depends(_metrics_auth),
) -> dict:
    if not _auth:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="metrics auth required")
    return metrics.snapshot()
