from __future__ import annotations

import re
import secrets
import uuid
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import (
    AccountStatus,
    BankAccount,
    IdempotencyRecord,
    LedgerTransaction,
    TransactionStatus,
    User,
)
from app.services import ledger_service
from app.services.audit_service import record_audit_event
from app.services import notification_service
from app.views.account_view import (
    AccountCreateRequest,
    AccountResponse,
    RecipientLookupResponse,
    TransactionListResponse,
    TransactionResponse,
    TransferRequest,
    TransferResponse,
)

HTTP_422_UNPROCESSABLE_CONTENT = getattr(
    status,
    "HTTP_422_UNPROCESSABLE_CONTENT",
    422,
)
ACCOUNT_NUMBER_PATTERN = re.compile(r"^\d{12}$")


def generate_account_number() -> str:
    return f"10{secrets.randbelow(10**10):010d}"


def _generate_account_number() -> str:
    return generate_account_number()


def _is_account_number_conflict(exc: IntegrityError) -> bool:
    message = str(exc.orig).lower()
    return "account_number" in message or "unique" in message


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


def _get_account_and_owner_by_number(
    db: Session,
    account_number: str,
) -> tuple[BankAccount, User]:
    normalized = account_number.strip()
    if not ACCOUNT_NUMBER_PATTERN.fullmatch(normalized):
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Account number must be exactly 12 digits",
        )

    row = db.execute(
        select(BankAccount, User)
        .join(User, BankAccount.user_id == User.id)
        .where(BankAccount.account_number == normalized)
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )
    return row[0], row[1]


def _idempotency_scope(action: str, currency: str) -> str:
    return f"{action}:{currency.upper()}"


def lookup_account_by_number(
    db: Session,
    current_user: User,
    account_number: str,
) -> RecipientLookupResponse:
    account, owner = _get_account_and_owner_by_number(db, account_number)
    if account.is_system_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )
    return RecipientLookupResponse(
        account_number=account.account_number,
        recipient_name=owner.full_name,
        account_status=account.status.name,
        is_self=account.user_id == current_user.id,
    )


def create_account(
    payload: AccountCreateRequest,
    current_user: User,
    db: Session,
    *,
    idempotency_key: str | None = None,
) -> AccountResponse:
    key = (idempotency_key or payload.idempotency_key or "").strip() or None
    scope = _idempotency_scope("create_account", payload.currency)
    if key is not None:
        if len(key) > 64:
            raise HTTPException(
                status_code=HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Idempotency key must be 64 characters or fewer",
            )
        existing_record = db.scalar(
            select(IdempotencyRecord).where(
                IdempotencyRecord.scope == scope,
                IdempotencyRecord.actor_id == current_user.id,
                IdempotencyRecord.idempotency_key == key,
            )
        )
        if existing_record is not None:
            account = db.scalar(
                select(BankAccount).where(
                    BankAccount.id == uuid.UUID(existing_record.resource_id),
                    BankAccount.user_id == current_user.id,
                )
            )
            if account is not None:
                return AccountResponse.model_validate(account)

    for attempt in range(5):
        try:
            account = BankAccount(
                user_id=current_user.id,
                account_number=_generate_account_number(),
                currency=payload.currency,
                balance=Decimal("0.0000"),
                status=AccountStatus.ACTIVE,
            )
            db.add(account)
            db.flush()
            if key is not None:
                db.add(
                    IdempotencyRecord(
                        scope=scope,
                        actor_id=current_user.id,
                        idempotency_key=key,
                        resource_id=str(account.id),
                    )
                )
            db.commit()
        except IntegrityError as exc:
            db.rollback()
            if attempt < 4 and _is_account_number_conflict(exc):
                continue
            if key is not None:
                existing_record = db.scalar(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.scope == scope,
                        IdempotencyRecord.actor_id == current_user.id,
                        IdempotencyRecord.idempotency_key == key,
                    )
                )
                if existing_record is not None:
                    account = db.scalar(
                        select(BankAccount).where(
                            BankAccount.id == uuid.UUID(existing_record.resource_id),
                            BankAccount.user_id == current_user.id,
                        )
                    )
                    if account is not None:
                        return AccountResponse.model_validate(account)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Could not create account",
            ) from exc

        db.refresh(account)
        return AccountResponse.model_validate(account)

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Could not create account",
    )


def list_accounts(current_user: User, db: Session) -> list[AccountResponse]:
    accounts = db.scalars(
        select(BankAccount)
        .where(
            BankAccount.user_id == current_user.id,
            BankAccount.is_system_account.is_(False),
        )
        .order_by(BankAccount.created_at.desc(), BankAccount.id)
    ).all()
    return [AccountResponse.model_validate(account) for account in accounts]


def get_account(
    account_id: uuid.UUID,
    current_user: User,
    db: Session,
) -> AccountResponse:
    account = _get_owned_account(account_id, current_user, db)
    return AccountResponse.model_validate(account)


def list_transactions(
    account_id: uuid.UUID,
    current_user: User,
    db: Session,
    limit: int,
    offset: int,
    *,
    tx_type: str | None = None,
    status_filter: str | None = None,
    search: str | None = None,
) -> TransactionListResponse:
    _get_owned_account(account_id, current_user, db)
    stmt = select(LedgerTransaction).where(LedgerTransaction.account_id == account_id)
    if tx_type:
        try:
            from app.models import TransactionType as _TT
            stmt = stmt.where(LedgerTransaction.transaction_type == _TT(tx_type.lower()))
        except Exception:
            raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid tx_type")
    if status_filter:
        try:
            from app.models import TransactionStatus as _TS
            stmt = stmt.where(LedgerTransaction.status == _TS(status_filter.lower()))
        except Exception:
            raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail="Invalid status")
    if search:
        q = f"%{search.strip()}%"
        stmt = stmt.where(or_(LedgerTransaction.reference.ilike(q), LedgerTransaction.description.ilike(q)))

    total = db.scalar(select(func.count()).select_from(stmt.subquery())) or 0
    rows = db.scalars(stmt.order_by(LedgerTransaction.created_at.desc(), LedgerTransaction.id.desc()).limit(limit).offset(offset)).all()
    items = [TransactionResponse.model_validate(t) for t in rows]
    return TransactionListResponse(items=items, total_count=int(total), limit=limit, offset=offset, has_more=(offset + len(items) < int(total)))


def transfer(
    payload: TransferRequest,
    current_user: User,
    db: Session,
    *,
    idempotency_key: str | None = None,
) -> TransferResponse:
    to_account_id = payload.to_account_id
    if payload.to_account_number is not None:
        to_account, _ = _get_account_and_owner_by_number(
            db,
            payload.to_account_number,
        )
        to_account_id = to_account.id

    if to_account_id is None:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Destination account is required",
        )

    effective_idempotency_key = idempotency_key or payload.idempotency_key

    try:
        result = ledger_service.transfer(
            db=db,
            sender_id=current_user.id,
            from_account_id=payload.from_account_id,
            to_account_id=to_account_id,
            amount=payload.amount,
            reference=payload.reference,
            idempotency_key=effective_idempotency_key,
            description=payload.description,
        )
    except ledger_service.KycRequiredError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except ledger_service.SenderNotEligibleError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except ledger_service.AccountNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc
    except ledger_service.AccountNotActiveError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ledger_service.InsufficientFundsError as exc:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ledger_service.DuplicateReferenceError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ledger_service.InvalidTransferError as exc:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(exc),
        ) from exc
    except ledger_service.ConcurrencyError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc

    record_audit_event(db, action="transfer.completed", resource_type="ledger_transaction", resource_id=result.reference, actor_user_id=current_user.id, details={"from_account_id": str(result.from_account_id), "to_account_id": str(result.to_account_id), "amount": str(result.amount), "reference": result.reference})
    notification_service.notify(db, user_id=current_user.id, title="Transfer sent", body=f"You sent {result.amount} (ref {result.reference}).", category="TRANSFER")
    db.commit()
    return TransferResponse(
        reference=result.reference,
        from_account_id=result.from_account_id,
        to_account_id=result.to_account_id,
        amount=result.amount,
        from_balance=result.from_balance,
        to_balance=result.to_balance,
        status=TransactionStatus.COMPLETED,
        outgoing_transaction_id=result.outgoing_transaction_id,
        incoming_transaction_id=result.incoming_transaction_id,
    )

# -------------------- lifecycle / withdrawals / refunds / recipients / statements --------------------
from datetime import datetime, timezone
from decimal import Decimal
import csv
import io
from fastapi.responses import JSONResponse, Response
from app.models import SavedRecipient
from app.views.account_view import (
    AccountActionRequest,
    RefundRequest,
    RefundResponse,
    RecipientCreateRequest,
    RecipientResponse,
    StatementEntry,
    StatementResponse,
    WithdrawalRequest,
    WithdrawalResponse,
)


def _resolve_owned_account_by_id(db: Session, current_user: User, account_id: uuid.UUID) -> BankAccount:
    return _get_owned_account(account_id, current_user, db)


def freeze_account(payload: AccountActionRequest, current_user: User, db: Session) -> AccountResponse:
    account = _resolve_owned_account_by_id(db, current_user, payload.account_id)
    if account.is_system_account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    if account.status == AccountStatus.CLOSED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Closed accounts cannot be modified")
    account.status = AccountStatus.FROZEN
    db.add(account)
    record_audit_event(db, action="account.freeze", resource_type="bank_account", resource_id=account.id, actor_user_id=current_user.id, details={"account_id": str(account.id)})
    db.commit()
    db.refresh(account)
    return AccountResponse.model_validate(account)


def unfreeze_account(payload: AccountActionRequest, current_user: User, db: Session) -> AccountResponse:
    account = _resolve_owned_account_by_id(db, current_user, payload.account_id)
    if account.is_system_account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    if account.status == AccountStatus.CLOSED:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Closed accounts cannot be reopened")
    if account.status == AccountStatus.FROZEN:
        account.status = AccountStatus.ACTIVE
        db.add(account)
        record_audit_event(db, action="account.unfreeze", resource_type="bank_account", resource_id=account.id, actor_user_id=current_user.id, details={"account_id": str(account.id)})
        db.commit()
        db.refresh(account)
    return AccountResponse.model_validate(account)


def close_account(payload: AccountActionRequest, current_user: User, db: Session) -> AccountResponse:
    account = _resolve_owned_account_by_id(db, current_user, payload.account_id)
    if account.is_system_account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    if account.status == AccountStatus.CLOSED:
        return AccountResponse.model_validate(account)
    if ledger_service.quantize_money(account.balance) != Decimal("0.00"):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Account balance must be zero before close")
    account.status = AccountStatus.CLOSED
    db.add(account)
    record_audit_event(db, action="account.close", resource_type="bank_account", resource_id=account.id, actor_user_id=current_user.id, details={"account_id": str(account.id)})
    db.commit()
    db.refresh(account)
    return AccountResponse.model_validate(account)


def create_withdrawal(payload: WithdrawalRequest, current_user: User, db: Session, *, idempotency_key: str | None = None) -> WithdrawalResponse:
    try:
        result = ledger_service.execute_withdrawal(
            db,
            sender_id=current_user.id,
            account_id=payload.account_id,
            amount=payload.amount,
            reference=payload.reference,
            idempotency_key=idempotency_key or payload.idempotency_key,
            description=payload.description,
        )
    except ledger_service.KycRequiredError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ledger_service.SenderNotEligibleError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ledger_service.AccountNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ledger_service.AccountNotActiveError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ledger_service.InsufficientFundsError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ledger_service.DuplicateReferenceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ledger_service.InvalidTransferError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ledger_service.ConcurrencyError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    record_audit_event(db, action="withdrawal.completed", resource_type="ledger_transaction", resource_id=result.reference, actor_user_id=current_user.id, details={"account_id": str(result.account_id), "amount": str(result.amount), "reference": result.reference})
    notification_service.notify(db, user_id=current_user.id, title="Withdrawal completed", body=f"Withdrawal {result.amount} completed (ref {result.reference}).", category="WITHDRAWAL")
    db.commit()
    return WithdrawalResponse(
        reference=result.reference,
        account_id=result.account_id,
        amount=result.amount,
        balance=result.balance,
        status=TransactionStatus.COMPLETED,
        outgoing_transaction_id=result.outgoing_transaction_id,
        incoming_transaction_id=result.incoming_transaction_id,
    )


def refund_transaction(reference_number: str, payload: RefundRequest, current_user: User, db: Session, *, idempotency_key: str | None = None) -> RefundResponse:
    try:
        result = ledger_service.execute_refund(
            db,
            actor_user_id=current_user.id,
            original_reference=reference_number,
            amount=payload.amount,
            idempotency_key=idempotency_key or payload.idempotency_key,
            description=payload.reason,
        )
    except ledger_service.RefundNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ledger_service.RefundNotEligibleError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ledger_service.RefundAmountExceededError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ledger_service.InsufficientFundsError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ledger_service.DuplicateReferenceError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ledger_service.InvalidTransferError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except ledger_service.ConcurrencyError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    record_audit_event(db, action="refund.completed", resource_type="ledger_transaction", resource_id=result.reference, actor_user_id=current_user.id, details={"original_reference": result.original_reference, "amount": str(result.amount), "reference": result.reference})
    notification_service.notify(db, user_id=current_user.id, title="Refund completed", body=f"Refund {result.amount} completed for {result.original_reference}.", category="REFUND")
    db.commit()
    return RefundResponse(
        reference=result.reference,
        original_reference=result.original_reference,
        account_id=result.account_id,
        counterparty_account_id=result.counterparty_account_id,
        amount=result.amount,
        account_balance=result.account_balance,
        counterparty_balance=result.counterparty_balance,
        status=TransactionStatus.COMPLETED,
        outgoing_transaction_id=result.outgoing_transaction_id,
        incoming_transaction_id=result.incoming_transaction_id,
    )


def list_recipients(current_user: User, db: Session) -> list[RecipientResponse]:
    rows = db.scalars(select(SavedRecipient).where(SavedRecipient.user_id == current_user.id).order_by(SavedRecipient.created_at.desc())).all()
    out: list[RecipientResponse] = []
    for row in rows:
        acct = db.scalar(select(BankAccount).where(BankAccount.account_number == row.recipient_account_number))
        owner_name = None
        acct_status = None
        if acct is not None and not acct.is_system_account:
            owner = db.get(User, acct.user_id)
            owner_name = owner.full_name if owner else None
            acct_status = acct.status.name
        out.append(RecipientResponse(id=row.id, recipient_account_number=row.recipient_account_number, nickname=row.nickname, recipient_name=owner_name, account_status=acct_status, created_at=row.created_at))
    return out


def create_recipient(payload: RecipientCreateRequest, current_user: User, db: Session) -> RecipientResponse:
    account, owner = _get_account_and_owner_by_number(db, payload.recipient_account_number)
    if account.is_system_account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Account not found")
    if account.user_id == current_user.id:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail="Cannot save your own account as recipient")
    existing = db.scalar(select(SavedRecipient).where(SavedRecipient.user_id == current_user.id, SavedRecipient.recipient_account_number == account.account_number))
    if existing is not None:
        return RecipientResponse(id=existing.id, recipient_account_number=existing.recipient_account_number, nickname=existing.nickname, recipient_name=owner.full_name, account_status=account.status.name, created_at=existing.created_at)
    rec = SavedRecipient(user_id=current_user.id, recipient_account_number=account.account_number, nickname=payload.nickname)
    db.add(rec)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(SavedRecipient).where(SavedRecipient.user_id == current_user.id, SavedRecipient.recipient_account_number == account.account_number))
        if existing is None:
            raise
        return RecipientResponse(id=existing.id, recipient_account_number=existing.recipient_account_number, nickname=existing.nickname, recipient_name=owner.full_name, account_status=account.status.name, created_at=existing.created_at)
    db.refresh(rec)
    return RecipientResponse(id=rec.id, recipient_account_number=rec.recipient_account_number, nickname=rec.nickname, recipient_name=owner.full_name, account_status=account.status.name, created_at=rec.created_at)


def delete_recipient(recipient_id: uuid.UUID, current_user: User, db: Session) -> dict:
    rec = db.scalar(select(SavedRecipient).where(SavedRecipient.id == recipient_id, SavedRecipient.user_id == current_user.id))
    if rec is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Recipient not found")
    db.delete(rec)
    db.commit()
    return {"deleted": True}

def _parse_dt(value: str | None, *, name: str) -> datetime | None:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Invalid {name}") from exc
    if dt.tzinfo is None:
        # assume UTC
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _statement_entries(db: Session, account_id: uuid.UUID, *, start_date: datetime | None, end_date: datetime | None):
    stmt = select(LedgerTransaction).where(LedgerTransaction.account_id == account_id)
    if start_date is not None:
        stmt = stmt.where(LedgerTransaction.created_at >= start_date)
    if end_date is not None:
        stmt = stmt.where(LedgerTransaction.created_at <= end_date)
    return db.scalars(stmt.order_by(LedgerTransaction.created_at.asc(), LedgerTransaction.id.asc())).all()


def get_statement(account_id: uuid.UUID, current_user: User, db: Session, *, start_date: str | None = None, end_date: str | None = None) -> StatementResponse:
    account = _get_owned_account(account_id, current_user, db)
    start_dt = _parse_dt(start_date, name="start_date")
    end_dt = _parse_dt(end_date, name="end_date")
    if start_dt and end_dt and start_dt > end_dt:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail="start_date must be before end_date")

    # opening balance: latest balance_after before start, else recompute from current balance minus net after start
    opening = None
    if start_dt is not None:
        prev = db.scalars(
            select(LedgerTransaction)
            .where(LedgerTransaction.account_id == account_id, LedgerTransaction.created_at < start_dt)
            .order_by(LedgerTransaction.created_at.desc(), LedgerTransaction.id.desc())
            .limit(1)
        ).first()
        if prev is not None and prev.balance_after is not None:
            opening = ledger_service.quantize_money(prev.balance_after)
    entries = _statement_entries(db, account_id, start_date=start_dt, end_date=end_dt)
    net = sum((ledger_service.quantize_money(t.amount) for t in entries), Decimal("0.00"))
    if opening is None:
        # derive opening from first entry in range or current balance
        if entries and entries[0].balance_after is not None:
            opening = ledger_service.quantize_money(entries[0].balance_after) - ledger_service.quantize_money(entries[0].amount)
        else:
            # no entries in range: opening is balance at start (or current)
            if start_dt is None:
                opening = ledger_service.quantize_money(account.balance) - net
            else:
                # no tx before start and no entries in range => balance was unchanged since creation; approximate with 0 if no history
                any_tx = db.scalar(select(LedgerTransaction.id).where(LedgerTransaction.account_id == account_id))
                opening = ledger_service.quantize_money(account.balance) if any_tx is None else ledger_service.quantize_money(account.balance) - sum((ledger_service.quantize_money(t.amount) for t in db.scalars(select(LedgerTransaction).where(LedgerTransaction.account_id==account_id, LedgerTransaction.created_at>=start_dt)).all()), Decimal("0.00"))
    total_credits = sum((ledger_service.quantize_money(t.amount) for t in entries if t.amount > 0), Decimal("0.00"))
    total_debits = sum(((-ledger_service.quantize_money(t.amount)) for t in entries if t.amount < 0), Decimal("0.00"))
    closing = opening + net
    return StatementResponse(
        account_id=account.id,
        account_number=account.account_number,
        currency=account.currency,
        start_date=start_dt,
        end_date=end_dt,
        opening_balance=opening,
        total_credits=total_credits,
        total_debits=total_debits,
        closing_balance=closing,
        entries=[StatementEntry(id=t.id, reference=t.reference, transaction_type=t.transaction_type, status=t.status, amount=ledger_service.quantize_money(t.amount), balance_after=(ledger_service.quantize_money(t.balance_after) if t.balance_after is not None else None), description=t.description, created_at=t.created_at) for t in entries],
    )


def export_transactions(account_id: uuid.UUID, current_user: User, db: Session, *, format: str = "csv", start_date: str | None = None, end_date: str | None = None):
    statement = get_statement(account_id, current_user, db, start_date=start_date, end_date=end_date)
    fmt = (format or "csv").lower().strip()
    if fmt == "json":
        return JSONResponse(content=statement.model_dump(mode="json"))
    if fmt == "txt":
        lines = [f"Statement for {statement.account_number} ({statement.currency})", f"Opening: {statement.opening_balance} Closing: {statement.closing_balance}", ""]
        for e in statement.entries:
            lines.append(f"{e.created_at.isoformat()}\t{e.reference}\t{e.transaction_type.name}\t{e.status.name}\t{e.amount}\t{e.balance_after or ''}\t{e.description or ''}")
        return Response(content="\n".join(lines) + "\n", media_type="text/plain", headers={"Content-Disposition": 'attachment; filename="statement.txt"'})
    if fmt == "pdf":
        lines = [f"Statement for {statement.account_number} ({statement.currency})", f"Opening: {statement.opening_balance}  Closing: {statement.closing_balance}", ""]
        for e in statement.entries:
            lines.append(f"{e.created_at.date().isoformat()} {e.reference} {e.transaction_type.name} {e.amount} {e.status.name}")
        text = "\n".join(lines)
        # minimal valid PDF (single page, Helvetica)
        def esc(t): return t.replace('\\','\\\\').replace('(','\\(').replace(')','\\)')
        content = "BT /F1 10 Tf 40 800 Td 12 TL " + " ".join(f"({esc(line)}) Tj T*" for line in lines[:60]) + " ET"
        objects = []
        objects.append("1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj")
        objects.append("2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj")
        objects.append("3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj")
        objects.append("4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj")
        objects.append(f"5 0 obj << /Length {len(content.encode('latin-1', 'replace'))} >> stream\n{content}\nendstream endobj")
        pdf = b"%PDF-1.4\n"
        xref = []
        for obj in objects:
            xref.append(len(pdf))
            pdf += obj.encode('latin-1', 'replace') + b"\n"
        xref_start = len(pdf)
        pdf += f"xref\n0 {len(objects)+1}\n".encode()
        pdf += b"0000000000 65535 f \n"
        for off in xref:
            pdf += f"{off:010d} 00000 n \n".encode()
        pdf += f"trailer << /Size {len(objects)+1} /Root 1 0 R >>\nstartxref\n{xref_start}\n%%EOF".encode()
        return Response(content=pdf, media_type="application/pdf", headers={"Content-Disposition": 'attachment; filename="statement.pdf"'})
    if fmt != "csv":
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_CONTENT, detail="format must be csv, json, txt, or pdf")
    output = io.StringIO()
    writer = csv.writer(output, quoting=csv.QUOTE_MINIMAL)
    writer.writerow(["id", "reference", "type", "status", "amount", "balance_after", "description", "created_at"])
    for e in statement.entries:
        writer.writerow([e.id, e.reference, e.transaction_type.name, e.status.name, str(e.amount), (str(e.balance_after) if e.balance_after is not None else ""), (e.description or ""), e.created_at.isoformat()])
    return Response(content=output.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="statement.csv"'})
