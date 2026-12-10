from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import Request
from fastapi.responses import JSONResponse

from app.metrics import metrics
from app.request_context import client_ip_ctx, request_id_ctx

logger = logging.getLogger("bank.audit_http")
_REQUEST_ID_MAX = 64


def _sanitize_request_id(value: str | None) -> str:
    if not value:
        return str(uuid.uuid4())
    cleaned = "".join(ch for ch in value.strip() if ch.isprintable() and ch not in "\r\n")
    if not cleaned:
        return str(uuid.uuid4())
    return cleaned[:_REQUEST_ID_MAX]


def _client_ip(request: Request) -> str:
    forwarded = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if forwarded:
        return forwarded[:64]
    if request.client and request.client.host:
        return request.client.host[:64]
    return "-"


async def observability_middleware(request: Request, call_next):
    request_id = _sanitize_request_id(request.headers.get("X-Request-ID"))
    ip = _client_ip(request)
    request.state.request_id = request_id
    request.state.client_ip = ip
    rid_token = request_id_ctx.set(request_id)
    ip_token = client_ip_ctx.set(ip)
    start = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
    except Exception:
        duration_ms = (time.perf_counter() - start) * 1000
        metrics.observe(method=request.method, path=request.url.path, status_code=500, duration_ms=duration_ms)
        _log(request, 500, duration_ms, request_id)
        request_id_ctx.reset(rid_token)
        client_ip_ctx.reset(ip_token)
        raise
    duration_ms = (time.perf_counter() - start) * 1000
    metrics.observe(method=request.method, path=request.url.path, status_code=status_code, duration_ms=duration_ms)
    response.headers["X-Request-ID"] = request_id
    _log(request, status_code, duration_ms, request_id)
    request_id_ctx.reset(rid_token)
    client_ip_ctx.reset(ip_token)
    return response


def _log(request: Request, status_code: int, duration_ms: float, request_id: str) -> None:
    payload = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": "ERROR" if status_code >= 500 else "INFO",
        "request_id": request_id,
        "method": request.method,
        "path": request.url.path,
        "status_code": status_code,
        "duration_ms": round(duration_ms, 3),
    }
    logger.log(logging.ERROR if status_code >= 500 else logging.INFO, json.dumps(payload, separators=(",", ":")))
