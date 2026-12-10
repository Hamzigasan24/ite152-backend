from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models.audit_log import AuditLog
from app.request_context import get_client_ip, get_request_id

SENSITIVE_KEYS = {
    "password", "token", "access_token", "refresh_token", "secret", "authorization",
    "api_key", "webhook_secret", "signature", "raw_body", "payload", "full_name", "email",
}


def _redact(value: Any, key_hint: str | None = None) -> Any:
    if key_hint and key_hint.lower() in SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if isinstance(value, tuple):
        return [_redact(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def record_audit_event(
    db: Session,
    *,
    action: str,
    resource_type: str,
    resource_id: str | uuid.UUID | None = None,
    actor_user_id: uuid.UUID | None = None,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
    ip_address: str | None = None,
    commit: bool = False,
) -> AuditLog:
    rid = request_id or get_request_id()
    ip = ip_address or get_client_ip()
    row = AuditLog(
        actor_user_id=actor_user_id,
        action=action,
        resource_type=resource_type,
        resource_id=str(resource_id) if resource_id is not None else None,
        request_id=None if rid in (None, "-", "") else rid,
        ip_address=None if ip in (None, "-", "") else ip,
        details_json=_redact(details or {}),
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    else:
        db.flush()
    return row
