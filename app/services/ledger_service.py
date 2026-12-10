from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from app.models import (
    AccountStatus,
    BankAccount,
    KycStatus,
    LedgerTransaction,
    TransactionStatus,
    TransactionType,
    User,
)

MONEY_QUANTUM = Decimal("0.01")
MAX_REFERENCE_LENGTH = 64
MAX_DESCRIPTION_LENGTH = 512

SYSTEM_USER_EMAIL = "system-clearing@ite152.local"
SYSTEM_CLEARING_ACCOUNT_NUMBER = "900000000001"
SYSTEM_WITHDRAWAL_ACCOUNT_NUMBER = "900000000002"
SYSTEM_CLEARING_CURRENCY = "PHP"



class LedgerError(Exception):
    """Base class for domain-level transfer failures."""


class InvalidTransferError(LedgerError):
    pass


class SenderNotEligibleError(LedgerError):
    pass


class KycRequiredError(LedgerError):
    pass


class AccountNotFoundError(LedgerError):
    pass


class SourceAccountNotFoundError(AccountNotFoundError):
    pass


class DestinationAccountNotFoundError(AccountNotFoundError):
    pass


class AccountNotActiveError(LedgerError):
    pass


class InsufficientFundsError(LedgerError):
    pass


class DuplicateReferenceError(LedgerError):
    pass

class RefundNotFoundError(LedgerError):
    pass

class RefundNotEligibleError(LedgerError):
    pass

class RefundAmountExceededError(LedgerError):
    pass



class ConcurrencyError(LedgerError):
    pass


@dataclass(frozen=True)
class TransferResult:
    reference: str
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    amount: Decimal
    from_balance: Decimal
    to_balance: Decimal
    outgoing_transaction_id: int
    incoming_transaction_id: int

@dataclass(frozen=True)
class WithdrawalResult:
    reference: str
    account_id: uuid.UUID
    amount: Decimal
    balance: Decimal
    outgoing_transaction_id: int
    incoming_transaction_id: int

@dataclass(frozen=True)
class RefundResult:
    reference: str
    original_reference: str
    account_id: uuid.UUID
    counterparty_account_id: uuid.UUID | None
    amount: Decimal
    account_balance: Decimal
    counterparty_balance: Decimal | None
    outgoing_transaction_id: int
    incoming_transaction_id: int



def quantize_money(value: Decimal | str | int) -> Decimal:
    return Decimal(str(value)).quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _generate_reference() -> str:
    return f"TXN-{uuid.uuid4().hex.upper()}"


def _normalize_reference(reference: str | None) -> str:
    if reference is None:
        return _generate_reference()

    normalized = reference.strip()
    if not normalized:
        raise InvalidTransferError("Transfer reference is required")
    if len(normalized) > MAX_REFERENCE_LENGTH:
        raise InvalidTransferError(
            f"Transfer reference must be {MAX_REFERENCE_LENGTH} characters or fewer"
        )
    return normalized


def journal_ref_base(reference: str) -> str:
    """Return a deterministic ref base that fits `<base>-OUT/-IN` within 64 chars."""
    if len(reference) <= MAX_REFERENCE_LENGTH - 4:
        return reference
    import hashlib
    digest = hashlib.sha256(reference.encode("utf-8")).hexdigest()[: MAX_REFERENCE_LENGTH - 8]
    return f"JR-{digest}"


def _normalize_idempotency_key(idempotency_key: str | None) -> str | None:
    if idempotency_key is None:
        return None
    normalized = idempotency_key.strip()
    if not normalized:
        raise InvalidTransferError("Idempotency key is required")
    if len(normalized) > MAX_REFERENCE_LENGTH:
        raise InvalidTransferError(
            f"Idempotency key must be {MAX_REFERENCE_LENGTH} characters or fewer"
        )
    return normalized


def _lock_accounts(
    db: Session,
    account_ids: tuple[uuid.UUID, uuid.UUID],
) -> dict[uuid.UUID, BankAccount]:
    dialect = db.get_bind().dialect.name
    statement = (
        select(BankAccount)
        .where(BankAccount.id.in_(account_ids))
        .order_by(BankAccount.id)
    )

    if dialect == "postgresql":
        statement = statement.with_for_update()
    elif dialect == "mssql":
        statement = statement.with_hint(
            BankAccount,
            "WITH (UPDLOCK, HOLDLOCK)",
            dialect_name="mssql",
        )

    accounts = db.scalars(statement).all()
    return {account.id: account for account in accounts}


def _is_reference_conflict(exc: IntegrityError) -> bool:
    message = str(exc.orig).lower()
    return "reference" in message or "unique" in message or "duplicate" in message


def _is_retryable_concurrency_error(exc: OperationalError) -> bool:
    message = str(exc.orig).lower()
    return any(
        marker in message
        for marker in ("locked", "busy", "deadlock", "serialize")
    )


def _reference_rows(
    db: Session,
    reference: str,
) -> dict[str, LedgerTransaction]:
    base = journal_ref_base(reference)
    outgoing_reference = f"{base}-OUT"
    incoming_reference = f"{base}-IN"
    rows = db.scalars(
        select(LedgerTransaction).where(
            LedgerTransaction.reference.in_(
                [outgoing_reference, incoming_reference]
            )
        )
    ).all()
    return {row.reference: row for row in rows}


def _ensure_system_account(db: Session, *, account_number: str, full_name: str) -> BankAccount:
    account = db.scalar(select(BankAccount).where(BankAccount.account_number == account_number))
    if account is not None:
        return account
    user = db.scalar(select(User).where(User.email == SYSTEM_USER_EMAIL))
    if user is None:
        user = User(
            email=SYSTEM_USER_EMAIL,
            full_name=full_name,
            password_hash="!system-account-no-login!",
            kyc_status=KycStatus.VERIFIED,
            is_active=False,
        )
        db.add(user)
        db.flush()
    account = BankAccount(
        user_id=user.id,
        account_number=account_number,
        currency=SYSTEM_CLEARING_CURRENCY,
        balance=Decimal("0.0000"),
        status=AccountStatus.ACTIVE,
        is_system_account=True,
    )
    db.add(account)
    db.flush()
    return account


def ensure_system_clearing_account(db: Session) -> BankAccount:
    return _ensure_system_account(db, account_number=SYSTEM_CLEARING_ACCOUNT_NUMBER, full_name="System Clearing")


def ensure_system_withdrawal_account(db: Session) -> BankAccount:
    return _ensure_system_account(db, account_number=SYSTEM_WITHDRAWAL_ACCOUNT_NUMBER, full_name="System Withdrawal Clearing")


def _completed_transfer_result(
    *,
    reference: str,
    from_account_id: uuid.UUID,
    to_account_id: uuid.UUID,
    amount: Decimal,
    rows: dict[str, LedgerTransaction],
) -> TransferResult | None:
    base = journal_ref_base(reference)
    outgoing = rows.get(f"{base}-OUT")
    incoming = rows.get(f"{base}-IN")
    if outgoing is None or incoming is None:
        return None
    if (
        outgoing.status != TransactionStatus.COMPLETED
        or incoming.status != TransactionStatus.COMPLETED
    ):
        return None
    if (
        outgoing.account_id != from_account_id
        or outgoing.counterparty_account_id != to_account_id
        or incoming.account_id != to_account_id
        or incoming.counterparty_account_id != from_account_id
        or outgoing.amount != -amount
        or incoming.amount != amount
    ):
        return None
    if outgoing.balance_after is None or incoming.balance_after is None:
        return None
    return TransferResult(
        reference=reference,
        from_account_id=from_account_id,
        to_account_id=to_account_id,
        amount=amount,
        from_balance=outgoing.balance_after,
        to_balance=incoming.balance_after,
        outgoing_transaction_id=outgoing.id,
        incoming_transaction_id=incoming.id,
    )


def _find_existing_transfer_result(
    db: Session,
    *,
    reference: str,
    from_account_id: uuid.UUID,
    to_account_id: uuid.UUID,
    amount: Decimal,
) -> TransferResult | None:
    rows = _reference_rows(db, reference)
    if not rows:
        return None
    result = _completed_transfer_result(
        reference=reference,
        from_account_id=from_account_id,
        to_account_id=to_account_id,
        amount=amount,
        rows=rows,
    )
    if result is not None:
        return result
    raise DuplicateReferenceError("Duplicate transfer reference")


def _execute_transfer(
    db: Session,
    *,
    sender_id: uuid.UUID,
    from_account_id: uuid.UUID,
    to_account_id: uuid.UUID,
    amount: Decimal,
    reference: str,
    description: str | None,
) -> TransferResult:
    dialect = db.get_bind().dialect.name
    db.rollback()

    if dialect == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))

    try:
        existing = _find_existing_transfer_result(
            db,
            reference=reference,
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount=amount,
        )
        if existing is not None:
            db.rollback()
            return existing

        sender = db.get(User, sender_id)
        if sender is None or not sender.is_active:
            raise SenderNotEligibleError("Sender is not eligible to transfer funds")
        if sender.kyc_status != KycStatus.VERIFIED:
            raise KycRequiredError(
                "KYC verification is required to transfer funds"
            )

        accounts = _lock_accounts(db, (from_account_id, to_account_id))
        from_account = accounts.get(from_account_id)
        to_account = accounts.get(to_account_id)

        if from_account is None or from_account.user_id != sender_id:
            raise SourceAccountNotFoundError("Source account not found")
        if to_account is None:
            raise DestinationAccountNotFoundError("Destination account not found")
        if (
            from_account.status != AccountStatus.ACTIVE
            or to_account.status != AccountStatus.ACTIVE
        ):
            raise AccountNotActiveError("Both accounts must be active")
        if from_account.currency != to_account.currency:
            raise InvalidTransferError("Accounts must use the same currency")
        if from_account.balance < amount:
            raise InsufficientFundsError("Insufficient funds")

        base = journal_ref_base(reference)
        outgoing_reference = f"{base}-OUT"
        incoming_reference = f"{base}-IN"
        existing_rows = _reference_rows(db, reference)
        if existing_rows:
            result = _completed_transfer_result(
                reference=reference,
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                amount=amount,
                rows=existing_rows,
            )
            if result is not None:
                db.rollback()
                return result
            raise DuplicateReferenceError("Duplicate transfer reference")

        new_from_balance = from_account.balance - amount
        new_to_balance = to_account.balance + amount

        from_account.balance = new_from_balance
        to_account.balance = new_to_balance

        outgoing = LedgerTransaction(
            reference=outgoing_reference,
            account_id=from_account_id,
            counterparty_account_id=to_account_id,
            transaction_type=TransactionType.TRANSFER,
            status=TransactionStatus.COMPLETED,
            amount=-amount,
            balance_after=new_from_balance,
            description=description,
        )
        incoming = LedgerTransaction(
            reference=incoming_reference,
            account_id=to_account_id,
            counterparty_account_id=from_account_id,
            transaction_type=TransactionType.TRANSFER,
            status=TransactionStatus.COMPLETED,
            amount=amount,
            balance_after=new_to_balance,
            description=description,
        )
        db.add_all([outgoing, incoming])
        db.flush()

        result = TransferResult(
            reference=reference,
            from_account_id=from_account_id,
            to_account_id=to_account_id,
            amount=amount,
            from_balance=new_from_balance,
            to_balance=new_to_balance,
            outgoing_transaction_id=outgoing.id,
            incoming_transaction_id=incoming.id,
        )
        db.commit()
        return result
    except IntegrityError as exc:
        db.rollback()
        if _is_reference_conflict(exc):
            db.rollback()
            existing_rows = _reference_rows(db, reference)
            result = _completed_transfer_result(
                reference=reference,
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                amount=amount,
                rows=existing_rows,
            )
            if result is not None:
                return result
            raise DuplicateReferenceError("Duplicate transfer reference") from exc
        raise
    except OperationalError as exc:
        db.rollback()
        if _is_retryable_concurrency_error(exc):
            raise ConcurrencyError(
                "Transfer could not be completed due to concurrent activity"
            ) from exc
        raise
    except Exception:
        db.rollback()
        raise


def transfer(
    db: Session,
    *,
    sender_id: uuid.UUID,
    from_account_id: uuid.UUID,
    to_account_id: uuid.UUID,
    amount: Decimal,
    reference: str | None = None,
    idempotency_key: str | None = None,
    description: str | None = None,
) -> TransferResult:
    normalized_amount = quantize_money(amount)
    if normalized_amount <= 0:
        raise InvalidTransferError("Transfer amount must be positive")
    if from_account_id == to_account_id:
        raise InvalidTransferError("Source and destination accounts must differ")

    if description is not None:
        description = description.strip() or None
    if description is not None and len(description) > MAX_DESCRIPTION_LENGTH:
        raise InvalidTransferError(
            f"Description must be {MAX_DESCRIPTION_LENGTH} characters or fewer"
        )

    if reference is not None and idempotency_key is not None:
        raise InvalidTransferError(
            "Provide only one of reference or idempotency_key"
        )
    provided_reference = reference if reference is not None else idempotency_key
    normalized_reference = _normalize_reference(
        _normalize_idempotency_key(provided_reference)
        if provided_reference is not None
        else None
    )

    for attempt in range(2):
        try:
            return _execute_transfer(
                db,
                sender_id=sender_id,
                from_account_id=from_account_id,
                to_account_id=to_account_id,
                amount=normalized_amount,
                reference=normalized_reference,
                description=description,
            )
        except ConcurrencyError:
            if attempt == 0:
                continue
            raise

# -------------------- withdrawals/refunds --------------------

def _lock_account(db: Session, account_id: uuid.UUID) -> BankAccount | None:
    dialect = db.get_bind().dialect.name
    statement = select(BankAccount).where(BankAccount.id == account_id)
    if dialect == "postgresql":
        statement = statement.with_for_update()
    elif dialect == "mssql":
        statement = statement.with_hint(BankAccount, "WITH (UPDLOCK, HOLDLOCK)", dialect_name="mssql")
    return db.scalar(statement)


def execute_withdrawal(
    db: Session,
    *,
    sender_id: uuid.UUID,
    account_id: uuid.UUID,
    amount: Decimal,
    reference: str | None = None,
    idempotency_key: str | None = None,
    description: str | None = None,
) -> WithdrawalResult:
    normalized_amount = quantize_money(amount)
    if normalized_amount <= 0:
        raise InvalidTransferError("Withdrawal amount must be positive")
    if reference is not None and idempotency_key is not None:
        raise InvalidTransferError("Provide only one of reference or idempotency_key")
    provided_reference = reference if reference is not None else idempotency_key
    normalized_reference = _normalize_reference(
        _normalize_idempotency_key(provided_reference) if provided_reference is not None else _generate_reference()
    )
    if description is not None:
        description = description.strip() or None
    if description is not None and len(description) > MAX_DESCRIPTION_LENGTH:
        raise InvalidTransferError(f"Description must be {MAX_DESCRIPTION_LENGTH} characters or fewer")

    dialect = db.get_bind().dialect.name
    db.rollback()
    if dialect == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    try:
        base = journal_ref_base(normalized_reference)
        out_ref, in_ref = f"{base}-OUT", f"{base}-IN"
        rows = db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference.in_([out_ref, in_ref]))).all()
        rowmap = {r.reference: r for r in rows}
        if rowmap:
            out, inn = rowmap.get(out_ref), rowmap.get(in_ref)
            if out and inn and out.status == TransactionStatus.COMPLETED and inn.status == TransactionStatus.COMPLETED:
                if out.account_id != account_id or inn.counterparty_account_id != account_id or out.amount != -normalized_amount or inn.amount != normalized_amount:
                    raise DuplicateReferenceError("Duplicate withdrawal reference")
                if out.balance_after is None:
                    raise DuplicateReferenceError("Duplicate withdrawal reference")
                db.rollback()
                return WithdrawalResult(normalized_reference, account_id, normalized_amount, out.balance_after, out.id, inn.id)
            raise DuplicateReferenceError("Duplicate withdrawal reference")

        sender = db.get(User, sender_id)
        if sender is None or not sender.is_active:
            raise SenderNotEligibleError("Sender is not eligible to withdraw funds")
        if sender.kyc_status != KycStatus.VERIFIED:
            raise KycRequiredError("KYC verification is required to withdraw funds")

        account = _lock_account(db, account_id)
        if account is None or account.user_id != sender_id:
            raise SourceAccountNotFoundError("Source account not found")
        if account.status != AccountStatus.ACTIVE:
            raise AccountNotActiveError("Account must be active")
        if account.balance < normalized_amount:
            raise InsufficientFundsError("Insufficient funds")

        clearing = ensure_system_withdrawal_account(db)
        clearing = _lock_account(db, clearing.id) or clearing
        if clearing.currency != account.currency:
            # keep same-currency invariant simple for demo currency
            clearing.currency = account.currency

        new_balance = account.balance - normalized_amount
        clearing_new = clearing.balance + normalized_amount
        account.balance = new_balance
        clearing.balance = clearing_new

        outgoing = LedgerTransaction(
            reference=out_ref,
            account_id=account.id,
            counterparty_account_id=clearing.id,
            transaction_type=TransactionType.WITHDRAWAL,
            status=TransactionStatus.COMPLETED,
            amount=-normalized_amount,
            balance_after=new_balance,
            description=description,
        )
        incoming = LedgerTransaction(
            reference=in_ref,
            account_id=clearing.id,
            counterparty_account_id=account.id,
            transaction_type=TransactionType.WITHDRAWAL,
            status=TransactionStatus.COMPLETED,
            amount=normalized_amount,
            balance_after=clearing_new,
            description=description,
        )
        db.add_all([outgoing, incoming])
        db.flush()
        db.commit()
        return WithdrawalResult(normalized_reference, account.id, normalized_amount, new_balance, outgoing.id, incoming.id)
    except IntegrityError as exc:
        db.rollback()
        if _is_reference_conflict(exc):
            base = journal_ref_base(normalized_reference)
            rowmap = {r.reference: r for r in db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference.in_([f"{base}-OUT", f"{base}-IN"]))).all()}
            out, inn = rowmap.get(f"{base}-OUT"), rowmap.get(f"{base}-IN")
            if out and inn and out.status == TransactionStatus.COMPLETED and inn.amount == normalized_amount and out.account_id == account_id and out.balance_after is not None:
                return WithdrawalResult(normalized_reference, account_id, normalized_amount, out.balance_after, out.id, inn.id)
            raise DuplicateReferenceError("Duplicate withdrawal reference") from exc
        raise
    except OperationalError as exc:
        db.rollback()
        if _is_retryable_concurrency_error(exc):
            raise ConcurrencyError("Withdrawal could not be completed due to concurrent activity") from exc
        raise
    except Exception:
        db.rollback()
        raise


def _completed_pair_result_for_refund(*, original_reference: str, amount: Decimal, rows: dict[str, LedgerTransaction], account_id: uuid.UUID, counterparty_account_id: uuid.UUID | None):
    base = journal_ref_base(original_reference)
    out, inn = rows.get(f"{base}-OUT"), rows.get(f"{base}-IN")
    if not out or not inn:
        return None
    if out.status != TransactionStatus.COMPLETED or inn.status != TransactionStatus.COMPLETED:
        return None
    if out.account_id != account_id or out.amount != -amount or inn.amount != amount or out.balance_after is None:
        return None
    if counterparty_account_id is not None and inn.account_id != counterparty_account_id:
        return None
    return RefundResult(original_reference=original_reference.rsplit('-REFUND-',1)[0] if '-REFUND-' in original_reference else original_reference,
                        reference=original_reference,
                        account_id=account_id,
                        counterparty_account_id=inn.account_id,
                        amount=amount,
                        account_balance=out.balance_after,
                        counterparty_balance=inn.balance_after,
                        outgoing_transaction_id=out.id,
                        incoming_transaction_id=inn.id)


def execute_refund(
    db: Session,
    *,
    actor_user_id: uuid.UUID,
    original_reference: str,
    amount: Decimal | None = None,
    idempotency_key: str | None = None,
    description: str | None = None,
) -> RefundResult:
    if not original_reference or not original_reference.strip():
        raise InvalidTransferError("Original reference is required")
    original_reference = original_reference.strip()
    key = _normalize_idempotency_key(idempotency_key) or f"RFD-{original_reference}"
    refund_reference = f"{original_reference}-REFUND-{key}" if not key.startswith("RFD-") else f"{original_reference}-{key}"
    refund_reference = _normalize_reference(refund_reference)

    dialect = db.get_bind().dialect.name
    db.rollback()
    if dialect == "sqlite":
        db.execute(text("BEGIN IMMEDIATE"))
    try:
        # locate original completed transaction rows (prefer OUT row owned by actor)
        original_rows = db.scalars(select(LedgerTransaction).where(
            (LedgerTransaction.reference == original_reference) | (LedgerTransaction.reference == f"{journal_ref_base(original_reference)}-OUT") | (LedgerTransaction.reference == f"{journal_ref_base(original_reference)}-IN")
        )).all()
        if not original_rows:
            raise RefundNotFoundError("Original transaction not found")
        # pick a completed row that represents money leaving an owned account (negative amount) when possible
        original = None
        for row in original_rows:
            if row.status == TransactionStatus.COMPLETED and row.amount < 0:
                acct = db.get(BankAccount, row.account_id)
                if acct and acct.user_id == actor_user_id:
                    original = row
                    break
        if original is None:
            # deposit refund case: original completed credit owned by actor
            for row in original_rows:
                if row.status == TransactionStatus.COMPLETED and row.amount > 0:
                    acct = db.get(BankAccount, row.account_id)
                    if acct and acct.user_id == actor_user_id:
                        original = row
                        break
        if original is None:
            raise RefundNotFoundError("Original refundable transaction not found")
        if original.status != TransactionStatus.COMPLETED:
            raise RefundNotEligibleError("Only completed transactions can be refunded")
        if original.transaction_type == TransactionType.REFUND:
            raise RefundNotEligibleError("Refund transactions cannot be refunded")

        original_amount = quantize_money(abs(original.amount))
        refund_amount = quantize_money(amount) if amount is not None else original_amount
        if refund_amount <= 0 or refund_amount > original_amount:
            raise RefundAmountExceededError("Refund amount is invalid")

        # idempotency: if this exact refund reference exists completed return it
        base = journal_ref_base(refund_reference)
        rows = db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference.in_([f"{base}-OUT", f"{base}-IN"]))).all()
        rowmap = {r.reference: r for r in rows}
        if rowmap:
            out, inn = rowmap.get(f"{base}-OUT"), rowmap.get(f"{base}-IN")
            if out and inn and out.status == TransactionStatus.COMPLETED and inn.status == TransactionStatus.COMPLETED and inn.amount == refund_amount and out.balance_after is not None:
                db.rollback()
                return RefundResult(refund_reference, original_reference, out.account_id, inn.account_id, refund_amount, out.balance_after, inn.balance_after, out.id, inn.id)
            raise DuplicateReferenceError("Duplicate refund reference")

        # prevent over-refund by summing prior completed refund IN rows for same original reference
        orig_base = journal_ref_base(original_reference)
        prior_rows = db.scalars(select(LedgerTransaction).where(LedgerTransaction.status == TransactionStatus.COMPLETED, LedgerTransaction.transaction_type == TransactionType.REFUND)).all()
        refunded = Decimal("0.00")
        for r in prior_rows:
            if r.amount > 0 and (r.description == f"refund:{original_reference}" or (r.reference.startswith(orig_base) and "-RFD-" in r.reference and r.reference.endswith("-IN"))):
                refunded += quantize_money(r.amount)
        if refunded + refund_amount > original_amount:
            raise RefundAmountExceededError("Refund exceeds remaining refundable amount")

        # determine accounts: refund reverses original money movement
        # original.amount < 0 means original.account_id sent money to counterparty
        source_account = _lock_account(db, original.account_id)
        if source_account is None:
            raise RefundNotFoundError("Original account not found")
        if source_account.user_id != actor_user_id:
            # allow only owner-initiated refunds in this API
            raise RefundNotFoundError("Original refundable transaction not found")

        counterparty = None
        if original.counterparty_account_id is not None:
            counterparty = _lock_account(db, original.counterparty_account_id)
        if counterparty is None:
            # fallback to clearing account
            counterparty = ensure_system_clearing_account(db)
            counterparty = _lock_account(db, counterparty.id) or counterparty

        # if original was debit (money left source), refund credits source and debits counterparty
        if original.amount < 0:
            credit_acct, debit_acct = source_account, counterparty
        else:
            # original was credit; refund debits source and credits counterparty
            credit_acct, debit_acct = counterparty, source_account

        if debit_acct.status != AccountStatus.ACTIVE and not debit_acct.is_system_account:
            raise RefundNotEligibleError("Refund counterparty account is not active")
        if credit_acct.status != AccountStatus.ACTIVE and not credit_acct.is_system_account:
            raise RefundNotEligibleError("Refund account is not active")
        if not debit_acct.is_system_account and debit_acct.balance < refund_amount:
            raise InsufficientFundsError("Insufficient funds to refund")
        if debit_acct.currency != credit_acct.currency:
            raise InvalidTransferError("Accounts must use the same currency")

        debit_new = debit_acct.balance - refund_amount
        credit_new = credit_acct.balance + refund_amount
        debit_acct.balance = debit_new
        credit_acct.balance = credit_new

        out = LedgerTransaction(
            reference=f"{base}-OUT",
            account_id=debit_acct.id,
            counterparty_account_id=credit_acct.id,
            transaction_type=TransactionType.REFUND,
            status=TransactionStatus.COMPLETED,
            amount=-refund_amount,
            balance_after=debit_new,
            description=description or f"refund:{original_reference}",
        )
        inn = LedgerTransaction(
            reference=f"{base}-IN",
            account_id=credit_acct.id,
            counterparty_account_id=debit_acct.id,
            transaction_type=TransactionType.REFUND,
            status=TransactionStatus.COMPLETED,
            amount=refund_amount,
            balance_after=credit_new,
            description=description or f"refund:{original_reference}",
        )
        db.add_all([out, inn])
        db.flush()
        db.commit()
        return RefundResult(refund_reference, original_reference, credit_acct.id, debit_acct.id, refund_amount, credit_new, debit_new, out.id, inn.id)
    except IntegrityError as exc:
        db.rollback()
        if _is_reference_conflict(exc):
            raise DuplicateReferenceError("Duplicate refund reference") from exc
        raise
    except OperationalError as exc:
        db.rollback()
        if _is_retryable_concurrency_error(exc):
            raise ConcurrencyError("Refund could not be completed due to concurrent activity") from exc
        raise
    except Exception:
        db.rollback()
        raise
