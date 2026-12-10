from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.database import SessionLocal
from app.models import KycStatus, User, WebhookEvent
from app.services import didit_service
from app.services import dev_mock_service
from app.services.webhook_redaction import build_redacted_summary, hash_payload
from app.config import ensure_dev_mock_allowed, settings
from app.views.kyc_view import (
    KycSessionResponse,
    KycSessionStatusResponse,
    KycStatusResponse,
)
from app.views.webhook_view import WebhookAck
from app.services.audit_service import record_audit_event
from app.services import notification_service

logger = logging.getLogger(__name__)

_SESSION_VERIFICATION_EVENTS = {"status.updated", "data.updated"}
_ACK_ONLY_EVENTS = {
    "user.status.updated",
    "user.data.updated",
    "business.status.updated",
    "business.data.updated",
    "activity.created",
    "transaction.created",
    "transaction.status.updated",
    "travel_rule.status.updated",
    "workflow.compliance_changed",
}


class WebhookConcurrencyError(Exception):
    pass


def _parse_uuid(value: Any) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return uuid.UUID(value.strip())
    except (ValueError, AttributeError):
        return None


def _next_kyc_status(current: KycStatus, mapped: KycStatus) -> KycStatus:
    if current == KycStatus.VERIFIED and mapped == KycStatus.PENDING:
        return current
    return mapped


def _raise_didit_error(exc: didit_service.DiditError) -> None:
    if isinstance(exc, didit_service.DiditConfigurationError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC provider is not configured",
        ) from exc
    if isinstance(exc, didit_service.DiditAuthenticationError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="KYC provider authentication failed",
        ) from exc
    if isinstance(exc, didit_service.DiditRateLimitError):
        headers = {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(max(1, int(exc.retry_after)))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC provider rate limit exceeded",
            headers=headers,
        ) from exc
    if isinstance(exc, didit_service.DiditSessionNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="KYC session not found",
        ) from exc
    if isinstance(exc, didit_service.DiditUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC provider is unavailable",
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="KYC provider error",
    ) from exc


def create_session(
    current_user: User,
    db: Session,
) -> KycSessionResponse:
    if current_user.kyc_status == KycStatus.VERIFIED:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="KYC is already verified",
        )

    try:
        if settings.enable_dev_mocks and not (settings.didit_api_key or "").strip():
            ensure_dev_mock_allowed(settings)
            session = dev_mock_service.mock_create_kyc_session(current_user, db)
            return KycSessionResponse(
                session_id=session.session_id,
                session_url=session.url,
                provider_status=session.status,
                kyc_status=current_user.kyc_status,
                expires_at=session.expires_at,
            )
        session = didit_service.create_session(current_user)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except didit_service.DiditError as exc:
        _raise_didit_error(exc)

    if session.session_kind.lower() != "user":
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="KYC provider returned an unexpected session type",
        )
    if (
        session.vendor_data is not None
        and session.vendor_data != str(current_user.id)
    ):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="KYC provider returned an unexpected user",
        )

    current_user.kyc_status = KycStatus.PENDING
    db.add(current_user)
    try:
        record_audit_event(db, action="kyc.session.created", resource_type="user", resource_id=current_user.id, actor_user_id=current_user.id, details={"provider_status": session.status, "kyc_status": current_user.kyc_status.value})
        notification_service.notify(db, user_id=current_user.id, title="KYC submitted", body="Your KYC verification session was created.", category="KYC")
        db.commit()
    except Exception:
        db.rollback()
        raise
    db.refresh(current_user)

    return KycSessionResponse(
        session_id=session.session_id,
        session_url=session.url,
        provider_status=session.status,
        kyc_status=current_user.kyc_status,
        expires_at=session.expires_at,
    )


def get_status(current_user: User) -> KycStatusResponse:
    return KycStatusResponse(
        kyc_status=current_user.kyc_status,
        updated_at=current_user.updated_at,
    )


def get_session_status(
    session_id: uuid.UUID,
    current_user: User,
    db: Session,
) -> KycSessionStatusResponse:
    try:
        decision = didit_service.get_session_decision(session_id)
    except didit_service.DiditError as exc:
        _raise_didit_error(exc)

    if (
        decision.session_kind.lower() != "user"
        or decision.vendor_data != str(current_user.id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="KYC session not found",
        )

    mapped = didit_service.map_kyc_status(decision.status)
    if mapped is not None:
        new_status = _next_kyc_status(current_user.kyc_status, mapped)
        if new_status != current_user.kyc_status:
            current_user.kyc_status = new_status
            db.add(current_user)
            try:
                record_audit_event(db, action="kyc.status.updated", resource_type="user", resource_id=current_user.id, actor_user_id=current_user.id, details={"provider_status": decision.status, "kyc_status": new_status.value})
                db.commit()
            except Exception:
                db.rollback()
                raise
            db.refresh(current_user)

    return KycSessionStatusResponse(
        session_id=decision.session_id,
        provider_status=decision.status,
        kyc_status=current_user.kyc_status,
        session_kind=decision.session_kind,
        expires_at=decision.expires_at,
    )


def _begin_webhook_transaction(db: Session) -> str:
    dialect = db.get_bind().dialect.name
    db.rollback()
    if dialect == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    return dialect


def _get_or_create_event(
    db: Session,
    *,
    event_id: str,
    event_type: str,
    raw_body: bytes,
    payload: dict[str, Any],
    dialect: str,
) -> tuple[WebhookEvent, bool]:
    if len(event_id) > 128 or len(event_type) > 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid KYC webhook event metadata",
        )

    statement = select(WebhookEvent).where(
        WebhookEvent.provider == "didit",
        WebhookEvent.provider_event_id == event_id,
    )
    if dialect == "postgresql":
        statement = statement.with_for_update()
    elif dialect == "mssql":
        statement = statement.with_hint(
            WebhookEvent,
            "WITH (UPDLOCK, HOLDLOCK)",
            dialect_name="mssql",
        )

    existing = db.scalar(statement)
    if existing is not None:
        return existing, True

    event = WebhookEvent(
        provider="didit",
        provider_event_id=event_id,
        event_type=event_type,
        payload_hash=hash_payload(raw_body),
        redacted_summary=build_redacted_summary(
            provider="didit",
            event_id=event_id,
            event_type=event_type,
            payload=payload,
        ),
    )
    db.add(event)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        if dialect == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        existing = db.scalar(statement)
        if existing is None:
            raise WebhookConcurrencyError(
                "KYC webhook event could not be recorded"
            ) from exc
        return existing, True
    return event, False


def _mark_processed(event: WebhookEvent, db: Session) -> None:
    event.processed = True
    event.processed_at = datetime.now(timezone.utc)
    db.add(event)
    db.commit()


def _log_signature_failure(raw_body: bytes) -> None:
    body = raw_body.decode("utf-8", errors="replace")
    if len(body) > 4096:
        body = body[:4096] + "...[truncated]"
    logger.warning("Rejected Didit webhook signature; raw body: %s", body)


def handle_didit_webhook(
    raw_body: bytes,
    signature: str | None = None,
    timestamp: str | None = None,
    signature_v2: str | None = None,
    signature_simple: str | None = None,
    *,
    signature_previous: str | None = None,
    signature_v2_previous: str | None = None,
    signature_simple_previous: str | None = None,
) -> WebhookAck:
    try:
        verified_payload = didit_service.verify_webhook_signature(
            raw_body,
            signature,
            timestamp,
            signature_v2=signature_v2,
            signature_simple=signature_simple,
            signature_previous=signature_previous,
            signature_v2_previous=signature_v2_previous,
            signature_simple_previous=signature_simple_previous,
        )
    except didit_service.DiditConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC webhook is not configured",
        ) from exc
    except didit_service.DiditWebhookSignatureError as exc:
        _log_signature_failure(raw_body)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid KYC webhook signature",
        ) from exc

    if isinstance(verified_payload, dict):
        payload = verified_payload
    else:
        try:
            payload = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid KYC webhook payload",
            ) from exc
        if not isinstance(payload, dict):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid KYC webhook payload",
            )

    try:
        parsed = didit_service.parse_webhook_event(payload)
    except didit_service.DiditWebhookPayloadError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid KYC webhook payload",
        ) from exc

    db = SessionLocal()
    try:
        dialect = _begin_webhook_transaction(db)
        event, duplicate = _get_or_create_event(
            db,
            event_id=parsed.event_id,
            event_type=parsed.event_type,
            raw_body=raw_body,
            payload=payload,
            dialect=dialect,
        )

        if duplicate and event.processed:
            db.rollback()
            return WebhookAck(processed=True, duplicate=True)

        if event.event_type in _ACK_ONLY_EVENTS:
            # Entity, transaction and activity families are persisted for
            # idempotency/audit; they do not change local KYC state here.
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        if event.event_type not in _SESSION_VERIFICATION_EVENTS:
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        if (
            parsed.session_kind is not None
            and parsed.session_kind.lower() != "user"
        ):
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        vendor_data = parsed.vendor_data
        if vendor_data is None:
            vendor_data = parsed.metadata.get("user_id")
        user_id = _parse_uuid(vendor_data)
        if user_id is None:
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        statement = select(User).where(User.id == user_id)
        if dialect == "postgresql":
            statement = statement.with_for_update()
        elif dialect == "mssql":
            statement = statement.with_hint(
                User,
                "WITH (UPDLOCK, HOLDLOCK)",
                dialect_name="mssql",
            )
        user = db.scalar(statement)
        if user is None:
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        mapped = didit_service.map_kyc_status(parsed.status)
        if mapped is None:
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        new_status = _next_kyc_status(user.kyc_status, mapped)
        if new_status != user.kyc_status:
            user.kyc_status = new_status
            db.add(user)
            details: dict[str, Any] = {
                "provider_status": parsed.status,
                "kyc_status": new_status.value,
                "source": "webhook",
            }
            warnings = didit_service.extract_decision_warnings(
                payload.get("decision")
            )
            if warnings:
                details["warnings"] = warnings
            record_audit_event(db, action="kyc.status.updated", resource_type="user", resource_id=user.id, actor_user_id=user.id, details=details)
            notification_service.notify(db, user_id=user.id, title="KYC status updated", body=f"Your KYC status is now {new_status.value}.", category="KYC")

        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=duplicate)
    except HTTPException:
        db.rollback()
        raise
    except WebhookConcurrencyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC webhook could not be processed",
        ) from exc
    except (IntegrityError, OperationalError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="KYC webhook could not be processed",
        ) from exc
    except Exception:
        db.rollback()
        logger.exception("Unexpected error processing Didit webhook")
        raise
    finally:
        db.close()
