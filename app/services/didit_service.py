from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

import httpx

from app.config import settings
from app.models import KycStatus, User


class DiditError(Exception):
    pass


class DiditConfigurationError(DiditError):
    pass


class DiditAuthenticationError(DiditError):
    pass


class DiditRateLimitError(DiditError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class DiditAPIError(DiditError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class DiditUnavailableError(DiditError):
    pass


class DiditSessionNotFoundError(DiditError):
    pass


class DiditWebhookSignatureError(DiditError):
    pass


class DiditWebhookPayloadError(DiditError):
    pass


@dataclass(frozen=True)
class DiditSession:
    session_id: uuid.UUID
    session_kind: str
    url: str
    status: str
    expires_at: datetime | None
    vendor_data: str | None


@dataclass(frozen=True)
class DiditDecision:
    session_id: uuid.UUID
    session_kind: str
    status: str
    vendor_data: str | None
    metadata: dict[str, Any]
    expires_at: datetime | None


@dataclass(frozen=True)
class DiditWebhookEvent:
    event_id: str
    event_type: str
    session_id: uuid.UUID | None
    session_kind: str | None
    status: str | None
    vendor_data: str | None
    timestamp: int | None
    metadata: dict[str, Any]


_STATUS_MAP = {
    "approved": KycStatus.VERIFIED,
    "declined": KycStatus.REJECTED,
    "not started": KycStatus.PENDING,
    "in progress": KycStatus.PENDING,
    "awaiting user": KycStatus.PENDING,
    "resubmitted": KycStatus.PENDING,
    "in review": KycStatus.PENDING,
    "expired": KycStatus.UNVERIFIED,
    "kyc expired": KycStatus.UNVERIFIED,
    "abandoned": KycStatus.UNVERIFIED,
}


def _require_config(value: str, name: str) -> str:
    if not value or not value.strip():
        raise DiditConfigurationError(f"{name} is not configured")
    return value.strip()


def _build_client() -> httpx.Client:
    timeout = httpx.Timeout(
        settings.gateway_timeout_seconds,
        connect=settings.gateway_connect_timeout_seconds,
    )
    return httpx.Client(timeout=timeout, follow_redirects=False)


def _headers() -> dict[str, str]:
    return {
        "x-api-key": _require_config(settings.didit_api_key, "DIDIT_API_KEY"),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _extract_error_detail(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None

    detail = payload.get("detail")
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    if isinstance(detail, list):
        parts = [str(item) for item in detail if item is not None]
        if parts:
            return "; ".join(parts)

    parts = []
    for key, value in payload.items():
        if key in {"detail", "code", "message"}:
            continue
        if isinstance(value, list):
            parts.append(f"{key}: {', '.join(str(item) for item in value)}")
        elif isinstance(value, str) and value.strip():
            parts.append(f"{key}: {value.strip()}")
    return "; ".join(parts) or None


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return

    detail = _extract_error_detail(response)
    if response.status_code in {401, 403}:
        raise DiditAuthenticationError(
            detail or "Didit authentication failed"
        )
    if response.status_code == 429:
        raise DiditRateLimitError(
            detail or "Didit rate limit exceeded",
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
    if response.status_code == 404:
        raise DiditSessionNotFoundError(detail or "Didit session not found")
    if response.status_code >= 500:
        raise DiditUnavailableError(detail or "Didit is unavailable")
    raise DiditAPIError(
        detail or "Didit request failed",
        status_code=response.status_code,
    )


def _request(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{settings.didit_base_url.rstrip('/')}{path}"
    try:
        with _build_client() as client:
            response = client.request(
                method,
                url,
                headers=_headers(),
                json=json_body,
            )
    except httpx.TimeoutException as exc:
        raise DiditUnavailableError("Didit request timed out") from exc
    except httpx.HTTPError as exc:
        raise DiditUnavailableError("Didit is unavailable") from exc

    _raise_for_status(response)

    try:
        payload = response.json()
    except ValueError as exc:
        raise DiditAPIError(
            "Didit returned an invalid JSON response",
            status_code=response.status_code,
        ) from exc
    if not isinstance(payload, dict):
        raise DiditAPIError(
            "Didit returned an unexpected response",
            status_code=response.status_code,
        )
    return payload


def _parse_uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        return None


def _string_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_iso_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def create_session(user: User) -> DiditSession:
    workflow_id = _require_config(
        settings.didit_workflow_id,
        "DIDIT_WORKFLOW_ID",
    )
    body: dict[str, Any] = {
        "workflow_id": workflow_id,
        "vendor_data": str(user.id),
        "metadata": {
            "user_id": str(user.id),
            "email": user.email,
        },
    }
    callback_url = settings.didit_callback_url.strip()
    if callback_url:
        body["callback"] = callback_url
        body["callback_method"] = "both"

    payload = _request("POST", "/v3/session/", json_body=body)

    session_id = _parse_uuid(payload.get("session_id"))
    url = payload.get("url")
    if not isinstance(url, str) or not url.strip():
        url = payload.get("session_url")
    if session_id is None or not isinstance(url, str) or not url.strip():
        raise DiditAPIError("Didit returned an incomplete session response")

    return DiditSession(
        session_id=session_id,
        session_kind=_string_or_none(payload.get("session_kind")) or "user",
        url=url.strip(),
        status=_string_or_none(payload.get("status")) or "Not Started",
        expires_at=_parse_iso_datetime(payload.get("expires_at")),
        vendor_data=_string_or_none(payload.get("vendor_data")),
    )


def get_session_decision(session_id: uuid.UUID) -> DiditDecision:
    payload = _request(
        "GET",
        f"/v3/session/{session_id}/decision/",
    )

    status = _string_or_none(payload.get("status"))
    if status is None:
        raise DiditAPIError("Didit decision is missing status")

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return DiditDecision(
        session_id=_parse_uuid(payload.get("session_id")) or session_id,
        session_kind=_string_or_none(payload.get("session_kind")) or "user",
        status=status,
        vendor_data=_string_or_none(payload.get("vendor_data")),
        metadata=metadata,
        expires_at=_parse_iso_datetime(payload.get("expires_at")),
    )


def map_kyc_status(status: str | None) -> KycStatus | None:
    if not status:
        return None
    return _STATUS_MAP.get(status.strip().lower())


_DECISION_FEATURE_KEYS = (
    "id_verifications",
    "nfc_verifications",
    "liveness_checks",
    "face_matches",
    "aml_screenings",
    "poa_verifications",
    "phone_verifications",
    "email_verifications",
    "ip_analyses",
    "database_validations",
    "bank_verifications",
    "reviews",
    "signatures",
)


def extract_decision_warnings(
    decision: object,
    *,
    limit: int = 20,
) -> list[str]:
    """Collect warning strings from V3 plural decision arrays (bounded)."""
    if not isinstance(decision, Mapping):
        return []
    warnings: list[str] = []
    for feature in _DECISION_FEATURE_KEYS:
        items = decision.get(feature)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw = item.get("warnings")
            if isinstance(raw, str):
                raw = [raw]
            if not isinstance(raw, list):
                continue
            for warning in raw:
                text = str(warning).strip()
                if text:
                    warnings.append(text[:256])
                if len(warnings) >= limit:
                    return warnings
    return warnings


def _shorten_floats(data: Any) -> Any:
    """Match Didit's canonical form: whole-valued floats serialise as ints."""
    if isinstance(data, dict):
        return {key: _shorten_floats(value) for key, value in data.items()}
    if isinstance(data, list):
        return [_shorten_floats(item) for item in data]
    if isinstance(data, float) and data.is_integer():
        return int(data)
    return data


def canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    """Sorted, Unicode-preserved compact JSON used by X-Signature-V2."""
    return json.dumps(
        _shorten_floats(dict(payload)),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def _normalize_signature(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        return None
    if normalized.lower().startswith("sha256="):
        normalized = normalized.split("=", 1)[1].strip()
    return normalized or None


def _collect_signatures(*values: str | None) -> list[str]:
    signatures = []
    for value in values:
        normalized = _normalize_signature(value)
        if normalized is not None:
            signatures.append(normalized)
    return signatures


def _signature_matches(
    secret: str,
    message: bytes,
    candidates: list[str],
) -> bool:
    expected = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    matched = False
    for candidate in candidates:
        if hmac.compare_digest(expected, candidate):
            matched = True
    return matched


def _parse_signed_timestamp(value: object) -> int:
    if isinstance(value, bool):
        raise DiditWebhookSignatureError("Invalid Didit webhook timestamp")
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str) and value.strip():
        try:
            return int(float(value.strip()))
        except ValueError as exc:
            raise DiditWebhookSignatureError(
                "Invalid Didit webhook timestamp"
            ) from exc
    raise DiditWebhookSignatureError("Missing Didit webhook timestamp")


def _verify_signed_timestamp(value: object) -> None:
    """Freshness check against the signed body timestamp, never X-Timestamp."""
    sent_at = _parse_signed_timestamp(value)
    if abs(int(time.time()) - sent_at) > settings.webhook_timestamp_tolerance_seconds:
        raise DiditWebhookSignatureError(
            "Didit webhook timestamp is outside the allowed window"
        )


def verify_webhook_signature(
    raw_body: bytes,
    signature: str | None = None,
    timestamp: str | None = None,
    signature_v2: str | None = None,
    signature_simple: str | None = None,
    *,
    signature_previous: str | None = None,
    signature_v2_previous: str | None = None,
    signature_simple_previous: str | None = None,
) -> dict[str, Any] | None:
    """Verify a Didit destination webhook.

    Tries X-Signature-V2 (canonical JSON), then X-Signature (raw bytes), then the
    deprecated X-Signature-Simple envelope signature. A ``-Previous`` header is
    accepted alongside its current header for secret rotation. Freshness is
    checked against the *signed* body ``timestamp`` field; the unsigned
    X-Timestamp header is never trusted. Returns the parsed JSON payload.
    """
    secret = _require_config(
        settings.didit_webhook_secret,
        "DIDIT_WEBHOOK_SECRET",
    )

    payload: dict[str, Any] | None = None
    try:
        decoded = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        decoded = None
    if isinstance(decoded, dict):
        payload = decoded

    v2_signatures = _collect_signatures(signature_v2, signature_v2_previous)
    raw_signatures = _collect_signatures(signature, signature_previous)
    simple_signatures = _collect_signatures(
        signature_simple,
        signature_simple_previous,
    )

    if not (v2_signatures or raw_signatures or simple_signatures):
        raise DiditWebhookSignatureError("Missing Didit signature")

    verified_variant: str | None = None
    if payload is not None and v2_signatures:
        if _signature_matches(secret, canonical_json_bytes(payload), v2_signatures):
            verified_variant = "v2"
    if verified_variant is None and raw_signatures:
        if _signature_matches(secret, raw_body, raw_signatures):
            verified_variant = "raw"
    if verified_variant is None and payload is not None and simple_signatures:
        simple_message = ":".join(
            [
                str(payload.get("timestamp", "")),
                str(payload.get("session_id", "")),
                str(payload.get("status", "")),
                str(payload.get("webhook_type", "")),
            ]
        ).encode("utf-8")
        if _signature_matches(secret, simple_message, simple_signatures):
            verified_variant = "simple"

    if verified_variant is None:
        raise DiditWebhookSignatureError("Invalid Didit webhook signature")

    _verify_signed_timestamp(payload.get("timestamp") if payload else None)
    return payload


def parse_webhook_event(payload: Mapping[str, Any]) -> DiditWebhookEvent:
    event_id = _string_or_none(payload.get("event_id"))
    event_type = _string_or_none(payload.get("webhook_type"))
    if event_id is None:
        raise DiditWebhookPayloadError("Didit webhook is missing event_id")
    if event_type is None:
        raise DiditWebhookPayloadError("Didit webhook is missing webhook_type")

    raw_timestamp = payload.get("timestamp")
    if isinstance(raw_timestamp, (int, float)):
        event_timestamp = int(raw_timestamp)
    elif isinstance(raw_timestamp, str) and raw_timestamp.strip().isdigit():
        event_timestamp = int(raw_timestamp.strip())
    else:
        event_timestamp = None

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    return DiditWebhookEvent(
        event_id=event_id,
        event_type=event_type,
        session_id=_parse_uuid(payload.get("session_id")),
        session_kind=_string_or_none(payload.get("session_kind")),
        status=_string_or_none(payload.get("status")),
        vendor_data=_string_or_none(payload.get("vendor_data")),
        timestamp=event_timestamp,
        metadata=metadata,
    )
