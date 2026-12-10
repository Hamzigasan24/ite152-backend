from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from sqlalchemy import delete
from sqlalchemy.orm import Session

from app.models import WebhookEvent

SENSITIVE_KEYS = {
    "email",
    "phone",
    "address",
    "document_number",
    "id_number",
    "full_name",
    "first_name",
    "last_name",
    "birth_date",
    "selfie",
    "raw_payload",
    "password",
    "token",
    "authorization",
}


def hash_payload(raw_body: bytes) -> str:
    return hashlib.sha256(raw_body).hexdigest()


def redact_value(value: Any, *, key: str | None = None) -> Any:
    if key is not None and key.strip().lower() in SENSITIVE_KEYS:
        return "[REDACTED]"
    if isinstance(value, Mapping):
        return {str(k): redact_value(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(item) for item in value[:25]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        if isinstance(value, str) and len(value) > 256:
            return value[:256] + "...[TRUNCATED]"
        return value
    return str(value)


def build_redacted_summary(
    *,
    provider: str,
    event_id: str,
    event_type: str,
    payload: Mapping[str, Any] | None,
) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "provider": provider,
        "event_id": event_id,
        "event_type": event_type,
    }
    if not payload:
        return summary
    # keep only minimal non-PII identifiers/status fields
    for key in (
        "session_id",
        "vendor_data",
        "status",
        "session_kind",
        "timestamp",
        "livemode",
        "type",
    ):
        if key in payload and payload[key] is not None:
            summary[key] = redact_value(payload[key], key=key)

    decision = payload.get("decision")
    if isinstance(decision, Mapping):
        decision_summary: dict[str, Any] = {}
        status = decision.get("status")
        if isinstance(status, str) and status.strip():
            decision_summary["status"] = status.strip()[:64]
        features = decision.get("features")
        if isinstance(features, list):
            decision_summary["features"] = [
                str(feature)[:64] for feature in features[:25]
            ]
        warning_count = 0
        for key, value in decision.items():
            if key.endswith("s") and isinstance(value, list):
                for item in value:
                    if isinstance(item, Mapping):
                        warnings = item.get("warnings")
                        if isinstance(warnings, list):
                            warning_count += len(warnings)
        if warning_count:
            decision_summary["warning_count"] = warning_count
        if decision_summary:
            summary["decision"] = decision_summary

    data = payload.get("data")
    if isinstance(data, Mapping):
        attrs = data.get("attributes")
        if isinstance(attrs, Mapping):
            attr_summary = {}
            for key in ("type", "livemode", "status", "payment_intent_id"):
                if key in attrs and attrs[key] is not None:
                    attr_summary[key] = redact_value(attrs[key], key=key)
            if attr_summary:
                summary["data_attributes"] = attr_summary
        data_id = data.get("id")
        if data_id is not None:
            summary["data_id"] = redact_value(data_id, key="id")
    return summary


def purge_expired_webhook_events(db: Session, retention_days: int) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    result = db.execute(
        delete(WebhookEvent).where(WebhookEvent.received_at < cutoff)
    )
    db.commit()
    return int(result.rowcount or 0)
