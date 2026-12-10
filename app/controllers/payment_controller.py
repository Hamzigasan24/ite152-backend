from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.config import ensure_dev_mock_allowed, settings
from app.database import SessionLocal
from app.models import (
    AccountStatus,
    BankAccount,
    KycStatus,
    LedgerTransaction,
    TransactionStatus,
    TransactionType,
    User,
    WebhookEvent,
)
from app.services import ledger_service, xendit_service
from app.services.ledger_service import ensure_system_clearing_account
from app.services.webhook_redaction import build_redacted_summary, hash_payload
from app.views.payment_view import (
    CheckoutCreateRequest,
    CheckoutResponse,
    CheckoutStatusResponse,
    TopUpStatusResponse,
)
from app.views.webhook_view import WebhookAck
from app.services.audit_service import record_audit_event
from app.services import notification_service

logger = logging.getLogger(__name__)

PAYMENT_CURRENCY = "PHP"
HTTP_422_UNPROCESSABLE_CONTENT = getattr(
    status,
    "HTTP_422_UNPROCESSABLE_CONTENT",
    422,
)


class WebhookConcurrencyError(Exception):
    pass


def _raise_payment_error(exc: xendit_service.XenditError) -> None:
    if isinstance(exc, xendit_service.XenditConfigurationError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment provider is not configured",
        ) from exc
    if isinstance(exc, xendit_service.XenditAuthenticationError):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Payment provider authentication failed",
        ) from exc
    if isinstance(exc, xendit_service.XenditRateLimitError):
        headers = {}
        if exc.retry_after is not None:
            headers["Retry-After"] = str(max(1, int(exc.retry_after)))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment provider rate limit exceeded",
            headers=headers,
        ) from exc
    if isinstance(exc, xendit_service.XenditInvoiceNotFoundError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Checkout session not found",
        ) from exc
    if isinstance(exc, xendit_service.XenditUnavailableError):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment provider is unavailable",
        ) from exc
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Payment provider error",
    ) from exc


def _get_owned_account(
    account_id: uuid.UUID,
    current_user: User,
    db: Session,
) -> BankAccount:
    account = db.scalar(
        select(BankAccount).where(
            BankAccount.id == account_id,
            BankAccount.user_id == current_user.id,
        )
    )
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )
    return account


def _normalize_idempotency_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    normalized = idempotency_key.strip()
    if not normalized:
        return None
    if len(normalized) > 64:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency key must be 64 characters or fewer",
        )
    return normalized


def _matching_checkout_transaction(
    db: Session,
    *,
    reference_number: str,
    account: BankAccount,
    amount: Decimal,
) -> LedgerTransaction | None:
    transaction = db.scalar(
        select(LedgerTransaction).where(
            LedgerTransaction.reference == reference_number
        )
    )
    if transaction is None:
        return None
    if (
        transaction.account_id != account.id
        or transaction.transaction_type != TransactionType.DEPOSIT
        or ledger_service.quantize_money(abs(transaction.amount)) != amount
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Duplicate idempotency key with different request data",
        )
    return transaction


def _checkout_response_from_transaction(
    *,
    transaction: LedgerTransaction,
    account: BankAccount,
    amount: Decimal,
    reference_number: str,
) -> CheckoutResponse | None:
    if (
        transaction.status == TransactionStatus.COMPLETED
        or (
            transaction.status == TransactionStatus.PENDING
            and transaction.provider_reference
            and transaction.external_url
        )
    ):
        return CheckoutResponse(
            account_id=account.id,
            checkout_session_id=transaction.provider_reference or "",
            checkout_url=transaction.external_url or "",
            reference_number=reference_number,
            amount=amount,
            currency=PAYMENT_CURRENCY,
            provider_status=(
                "PAID" if transaction.status == TransactionStatus.COMPLETED else "PENDING"
            ),
            paid=transaction.status == TransactionStatus.COMPLETED,
        )
    if (
        transaction.status in {TransactionStatus.PENDING, TransactionStatus.FAILED}
        and not transaction.provider_reference
    ):
        return None
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Checkout request is already in progress",
    )


def create_checkout(
    payload: CheckoutCreateRequest,
    current_user: User,
    db: Session,
    *,
    idempotency_key: str | None = None,
) -> CheckoutResponse:
    if current_user.kyc_status != KycStatus.VERIFIED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="KYC verification is required to deposit funds",
        )

    account = _get_owned_account(payload.account_id, current_user, db)

    if account.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account must be active",
        )
    if account.currency.upper() != PAYMENT_CURRENCY:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Xendit checkout requires a PHP account",
        )

    amount = ledger_service.quantize_money(payload.amount)
    if amount <= 0:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Checkout amount must be positive",
        )

    key = _normalize_idempotency_key(idempotency_key or payload.idempotency_key)
    reference_number = key or f"DEP-{uuid.uuid4().hex.upper()}"

    existing = _matching_checkout_transaction(
        db,
        reference_number=reference_number,
        account=account,
        amount=amount,
    )
    if existing is not None:
        response = _checkout_response_from_transaction(
            transaction=existing,
            account=account,
            amount=amount,
            reference_number=reference_number,
        )
        if response is not None:
            return response

    if existing is None:
        pending = LedgerTransaction(
            reference=reference_number,
            account_id=account.id,
            transaction_type=TransactionType.DEPOSIT,
            status=TransactionStatus.PENDING,
            amount=amount,
            description=payload.description,
        )
        db.add(pending)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            existing = _matching_checkout_transaction(
                db,
                reference_number=reference_number,
                account=account,
                amount=amount,
            )
            if existing is not None:
                response = _checkout_response_from_transaction(
                    transaction=existing,
                    account=account,
                    amount=amount,
                    reference_number=reference_number,
                )
                if response is not None:
                    return response
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Duplicate checkout request",
            )
    else:
        existing.status = TransactionStatus.PENDING
        existing.description = payload.description
        existing.amount = amount
        existing.provider_reference = None
        existing.external_url = None
        db.add(existing)
        db.commit()

    metadata = {
        "user_id": str(current_user.id),
        "account_id": str(account.id),
        "deposit_reference": reference_number,
        "amount": format(amount, ".2f"),
        "currency": PAYMENT_CURRENCY,
    }

    try:
        if settings.enable_dev_mocks and not (settings.xendit_secret_key or "").strip():
            ensure_dev_mock_allowed(settings)
            invoice = xendit_service.Invoice(
                invoice_id=f"inv_mock_{reference_number.lower()}",
                invoice_url=f"https://mock.xendit.local/checkout/{reference_number}",
                status="PENDING",
                reference_number=reference_number,
                metadata=metadata,
                amount=amount,
                paid_amount=None,
                currency=PAYMENT_CURRENCY,
                paid=False,
                payment_id=None,
            )
        else:
            invoice = xendit_service.create_invoice(
                amount=amount,
                currency=account.currency,
                reference_number=reference_number,
                payer_email=current_user.email,
                metadata=metadata,
                description=payload.description,
            )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except xendit_service.XenditError as exc:
        with SessionLocal() as cleanup_db:
            pending_row = cleanup_db.scalar(
                select(LedgerTransaction).where(
                    LedgerTransaction.reference == reference_number,
                    LedgerTransaction.status == TransactionStatus.PENDING,
                )
            )
            if (
                pending_row is not None
                and pending_row.provider_reference is None
            ):
                pending_row.status = TransactionStatus.FAILED
                cleanup_db.add(pending_row)
                cleanup_db.commit()
        _raise_payment_error(exc)

    with SessionLocal() as update_db:
        pending_row = update_db.scalar(
            select(LedgerTransaction).where(
                LedgerTransaction.reference == reference_number
            )
        )
        if pending_row is not None:
            pending_row.provider_reference = invoice.invoice_id
            pending_row.external_url = invoice.invoice_url
            pending_row.status = TransactionStatus.PENDING
            update_db.add(pending_row)
            update_db.commit()

    return CheckoutResponse(
        account_id=account.id,
        checkout_session_id=invoice.invoice_id,
        checkout_url=invoice.invoice_url or "",
        reference_number=reference_number,
        amount=amount,
        currency=PAYMENT_CURRENCY,
        provider_status=invoice.status,
        paid=invoice.paid,
    )


def get_checkout_status(
    checkout_session_id: str,
    current_user: User,
    db: Session,
) -> CheckoutStatusResponse:
    transaction = db.scalar(
        select(LedgerTransaction)
        .join(BankAccount, LedgerTransaction.account_id == BankAccount.id)
        .where(
            LedgerTransaction.provider_reference == checkout_session_id,
            LedgerTransaction.transaction_type == TransactionType.DEPOSIT,
            BankAccount.user_id == current_user.id,
        )
    )
    if transaction is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Checkout session not found",
        )

    if settings.enable_dev_mocks and not (settings.xendit_secret_key or "").strip():
        paid = transaction.status == TransactionStatus.COMPLETED
        return CheckoutStatusResponse(
            checkout_session_id=checkout_session_id,
            reference_number=transaction.reference,
            amount=ledger_service.quantize_money(abs(transaction.amount)),
            currency=PAYMENT_CURRENCY,
            provider_status="PAID" if paid else "PENDING",
            paid=paid,
            payment_id=None,
        )

    try:
        invoice = xendit_service.retrieve_invoice(checkout_session_id)
    except xendit_service.XenditError as exc:
        _raise_payment_error(exc)

    return CheckoutStatusResponse(
        checkout_session_id=invoice.invoice_id,
        reference_number=invoice.reference_number or transaction.reference,
        amount=(
            invoice.amount
            if invoice.amount is not None
            else ledger_service.quantize_money(abs(transaction.amount))
        ),
        currency=invoice.currency or PAYMENT_CURRENCY,
        provider_status=invoice.status,
        paid=invoice.paid,
        payment_id=invoice.payment_id,
    )


def get_topup_status(
    reference_number: str,
    current_user: User,
    db: Session,
) -> TopUpStatusResponse:
    refs = [reference_number, f"{reference_number}-IN"]
    tx = db.scalar(
        select(LedgerTransaction)
        .join(BankAccount, LedgerTransaction.account_id == BankAccount.id)
        .where(
            BankAccount.user_id == current_user.id,
            LedgerTransaction.transaction_type == TransactionType.DEPOSIT,
            LedgerTransaction.reference.in_(refs),
        )
        .order_by(LedgerTransaction.id.desc())
    )
    if tx is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Top-up not found",
        )
    account = db.get(BankAccount, tx.account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Top-up not found")
    return TopUpStatusResponse(
        reference_number=reference_number,
        transaction_id=tx.id,
        status=tx.status.value.upper(),
        amount=abs(tx.amount),
        credited=tx.status == TransactionStatus.COMPLETED,
        current_balance=account.balance,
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
    provider: str,
    event_id: str,
    event_type: str,
    raw_body: bytes,
    payload: dict[str, Any],
    dialect: str,
) -> tuple[WebhookEvent, bool]:
    if len(event_id) > 128 or len(event_type) > 100:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment webhook event metadata",
        )

    statement = select(WebhookEvent).where(
        WebhookEvent.provider == provider,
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
        provider=provider,
        provider_event_id=event_id,
        event_type=event_type,
        payload_hash=hash_payload(raw_body),
        redacted_summary=build_redacted_summary(
            provider=provider,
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
                "Payment webhook event could not be recorded"
            ) from exc
        return existing, True
    return event, False

def _mark_processed(event: WebhookEvent, db: Session) -> None:
    event.processed = True
    event.processed_at = datetime.now(timezone.utc)
    db.add(event)
    db.commit()


def _lock_account(db: Session, account_id: uuid.UUID, dialect: str) -> BankAccount | None:
    statement = select(BankAccount).where(BankAccount.id == account_id)
    if dialect == "postgresql":
        statement = statement.with_for_update()
    elif dialect == "mssql":
        statement = statement.with_hint(
            BankAccount,
            "WITH (UPDLOCK, HOLDLOCK)",
            dialect_name="mssql",
        )
    return db.scalar(statement)


def _credit_deposit(
    db: Session,
    *,
    event: WebhookEvent,
    duplicate: bool,
    user_id: uuid.UUID,
    account_id: uuid.UUID,
    deposit_reference: str,
    amount: Decimal,
    checkout_session_id: str,
    dialect: str,
) -> WebhookAck:
    # Lock destination and clearing accounts in deterministic order for double-entry posting.
    account = _lock_account(db, account_id, dialect)
    if account is None or account.user_id != user_id:
        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=duplicate)
    if account.status != AccountStatus.ACTIVE:
        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=duplicate)
    if account.currency.upper() != PAYMENT_CURRENCY:
        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=duplicate)

    clearing = ensure_system_clearing_account(db)
    if clearing.currency.upper() != account.currency.upper():
        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=duplicate)

    out_ref = f"{deposit_reference}-OUT"
    in_ref = f"{deposit_reference}-IN"
    rows = db.scalars(
        select(LedgerTransaction).where(LedgerTransaction.reference.in_([out_ref, in_ref, deposit_reference]))
    ).all()
    by_ref = {row.reference: row for row in rows}

    existing_in = by_ref.get(in_ref) or by_ref.get(deposit_reference)
    existing_out = by_ref.get(out_ref)
    if existing_in is not None and existing_in.status == TransactionStatus.COMPLETED and (
        existing_out is None or existing_out.status == TransactionStatus.COMPLETED
    ):
        # Ensure idempotent completion has both legs when possible.
        if existing_out is None:
            clearing.balance = clearing.balance - amount
            db.add(clearing)
            db.add(
                LedgerTransaction(
                    reference=out_ref,
                    account_id=clearing.id,
                    counterparty_account_id=account.id,
                    transaction_type=TransactionType.DEPOSIT,
                    status=TransactionStatus.COMPLETED,
                    amount=-amount,
                    balance_after=clearing.balance,
                    description=f"Xendit invoice {checkout_session_id}",
                    provider_reference=checkout_session_id,
                )
            )
            existing_in.counterparty_account_id = clearing.id
            db.add(existing_in)
            db.flush()
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=True, credited=False)
        _mark_processed(event, db)
        return WebhookAck(processed=True, duplicate=True)

    if existing_in is not None:
        if (
            existing_in.account_id != account.id
            or existing_in.transaction_type != TransactionType.DEPOSIT
        ):
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)
        if ledger_service.quantize_money(abs(existing_in.amount)) != amount:
            existing_in.status = TransactionStatus.FAILED
            db.add(existing_in)
            record_audit_event(db, action="topup.amount_mismatch_rejected", resource_type="ledger_transaction", resource_id=deposit_reference, actor_user_id=user_id, details={"expected": str(abs(existing_in.amount)), "got": str(amount)})
            _mark_processed(event, db)
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Payment amount does not match pending top-up")

    new_user_balance = account.balance + amount
    new_clearing_balance = clearing.balance - amount
    account.balance = new_user_balance
    clearing.balance = new_clearing_balance
    db.add(account)
    db.add(clearing)

    if existing_in is None:
        existing_in = LedgerTransaction(
            reference=in_ref,
            account_id=account.id,
            counterparty_account_id=clearing.id,
            transaction_type=TransactionType.DEPOSIT,
            status=TransactionStatus.COMPLETED,
            amount=amount,
            balance_after=new_user_balance,
            description=f"Xendit invoice {checkout_session_id}",
            provider_reference=checkout_session_id,
        )
    else:
        existing_in.reference = in_ref
        existing_in.account_id = account.id
        existing_in.counterparty_account_id = clearing.id
        existing_in.transaction_type = TransactionType.DEPOSIT
        existing_in.status = TransactionStatus.COMPLETED
        existing_in.amount = amount
        existing_in.balance_after = new_user_balance
        existing_in.description = f"Xendit invoice {checkout_session_id}"
        existing_in.provider_reference = checkout_session_id
    db.add(existing_in)

    if existing_out is None:
        db.add(
            LedgerTransaction(
                reference=out_ref,
                account_id=clearing.id,
                counterparty_account_id=account.id,
                transaction_type=TransactionType.DEPOSIT,
                status=TransactionStatus.COMPLETED,
                amount=-amount,
                balance_after=new_clearing_balance,
                description=f"Xendit invoice {checkout_session_id}",
                provider_reference=checkout_session_id,
            )
        )
    else:
        existing_out.account_id = clearing.id
        existing_out.counterparty_account_id = account.id
        existing_out.transaction_type = TransactionType.DEPOSIT
        existing_out.status = TransactionStatus.COMPLETED
        existing_out.amount = -amount
        existing_out.balance_after = new_clearing_balance
        existing_out.description = f"Xendit invoice {checkout_session_id}"
        existing_out.provider_reference = checkout_session_id
        db.add(existing_out)

    db.flush()
    _mark_processed(event, db)
    return WebhookAck(processed=True, duplicate=duplicate, credited=True)


def handle_xendit_webhook(
    raw_body: bytes,
    callback_token: str | None,
) -> WebhookAck:
    try:
        xendit_service.verify_callback_token(callback_token)
    except xendit_service.XenditConfigurationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment webhook is not configured",
        ) from exc
    except xendit_service.XenditWebhookTokenError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid payment webhook token",
        ) from exc

    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment webhook payload",
        ) from exc
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment webhook payload",
        )

    try:
        parsed = xendit_service.parse_invoice_callback(payload)
    except xendit_service.XenditWebhookPayloadError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment webhook payload",
        ) from exc

    db = SessionLocal()
    try:
        dialect = _begin_webhook_transaction(db)
        event, duplicate = _get_or_create_event(
            db,
            provider="xendit",
            event_id=parsed.event_id,
            event_type=parsed.status,
            raw_body=raw_body,
            payload=payload,
            dialect=dialect,
        )

        if duplicate and event.processed:
            db.rollback()
            return WebhookAck(processed=True, duplicate=True)

        if not parsed.is_paid:
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        deposit_reference = parsed.reference_number
        transaction = db.scalar(
            select(LedgerTransaction).where(
                LedgerTransaction.reference == deposit_reference
            )
        )
        if transaction is None:
            logger.warning(
                "Xendit invoice %s references unknown deposit %s",
                parsed.invoice_id,
                deposit_reference,
            )
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        account = db.get(BankAccount, transaction.account_id)
        if (
            account is None
            or transaction.transaction_type != TransactionType.DEPOSIT
            or account.currency.upper() != PAYMENT_CURRENCY
            or parsed.currency != PAYMENT_CURRENCY
        ):
            _mark_processed(event, db)
            return WebhookAck(processed=True, duplicate=duplicate)

        if (
            transaction.provider_reference
            and transaction.provider_reference != parsed.invoice_id
        ):
            _mark_processed(event, db)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment invoice mismatch",
            )

        transaction.provider_reference = (
            transaction.provider_reference or parsed.invoice_id
        )

        if ledger_service.quantize_money(abs(transaction.amount)) != parsed.amount:
            transaction.status = TransactionStatus.FAILED
            db.add(transaction)
            record_audit_event(
                db,
                action="topup.amount_mismatch_rejected",
                resource_type="ledger_transaction",
                resource_id=deposit_reference,
                actor_user_id=account.user_id,
                details={
                    "expected": str(abs(transaction.amount)),
                    "got": str(parsed.amount),
                },
            )
            _mark_processed(event, db)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payment amount does not match pending top-up",
            )

        return _credit_deposit(
            db,
            event=event,
            duplicate=duplicate,
            user_id=account.user_id,
            account_id=account.id,
            deposit_reference=deposit_reference,
            amount=parsed.amount,
            checkout_session_id=parsed.invoice_id,
            dialect=dialect,
        )
    except HTTPException:
        db.rollback()
        raise
    except WebhookConcurrencyError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment webhook could not be processed",
        ) from exc
    except (IntegrityError, OperationalError) as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Payment webhook could not be processed",
        ) from exc
    except Exception:
        db.rollback()
        logger.exception("Unexpected error processing Xendit webhook")
        raise
    finally:
        db.close()
