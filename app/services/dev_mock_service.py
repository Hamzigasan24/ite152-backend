from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import hash_password
from app.config import ensure_dev_mock_allowed, settings
from app.models import (
    AccountStatus,
    BankAccount,
    KycStatus,
    LedgerTransaction,
    TransactionStatus,
    TransactionType,
    User,
)
from app.services import ledger_service
from app.services.ledger_service import ensure_system_clearing_account


DEMO_PASSWORD = "DemoPass123!"


def mock_create_kyc_session(current_user: User, db: Session):
    ensure_dev_mock_allowed(settings)
    if current_user.kyc_status == KycStatus.VERIFIED:
        raise ValueError("KYC is already verified")
    session_id = uuid.uuid4()
    current_user.kyc_status = KycStatus.PENDING
    db.add(current_user)
    db.commit()
    db.refresh(current_user)
    from app.services.didit_service import DiditSession
    return DiditSession(
        session_id=session_id,
        session_kind="user",
        url=f"https://mock.didit.local/session/{session_id}",
        status="Not Started",
        expires_at=None,
        vendor_data=str(current_user.id),
    )


def mock_set_kyc_status(user: User, status: KycStatus, db: Session) -> User:
    ensure_dev_mock_allowed(settings)
    user.kyc_status = status
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def mock_settle_topup(reference_number: str, db: Session) -> LedgerTransaction:
    ensure_dev_mock_allowed(settings)
    refs = [reference_number, f"{reference_number}-IN"]
    tx = db.scalar(
        select(LedgerTransaction).where(
            LedgerTransaction.reference.in_(refs),
            LedgerTransaction.transaction_type == TransactionType.DEPOSIT,
        ).order_by(LedgerTransaction.id.desc())
    )
    if tx is None:
        raise LookupError("Top-up not found")

    account = db.get(BankAccount, tx.account_id)
    if account is None:
        raise LookupError("Account not found")
    if account.status != AccountStatus.ACTIVE or account.currency.upper() != "PHP":
        raise ValueError("Account is not eligible for PHP deposit settlement")

    amount = ledger_service.quantize_money(abs(tx.amount))
    clearing = ensure_system_clearing_account(db)
    out_ref = f"{reference_number}-OUT"
    in_ref = f"{reference_number}-IN"

    existing_out = db.scalar(select(LedgerTransaction).where(LedgerTransaction.reference == out_ref))
    existing_in = db.scalar(select(LedgerTransaction).where(LedgerTransaction.reference.in_([in_ref, reference_number])))

    if existing_in is not None and existing_in.status == TransactionStatus.COMPLETED and existing_out is not None and existing_out.status == TransactionStatus.COMPLETED:
        return existing_in

    if existing_in is None:
        existing_in = tx
    if existing_out is None:
        existing_out = LedgerTransaction(reference=out_ref, account_id=clearing.id)

    new_user_balance = account.balance + (amount if existing_in.status != TransactionStatus.COMPLETED else Decimal("0.00"))
    if existing_in.status != TransactionStatus.COMPLETED:
        account.balance = new_user_balance
        clearing.balance = clearing.balance - amount
        db.add(account)
        db.add(clearing)

    existing_in.reference = in_ref
    existing_in.account_id = account.id
    existing_in.counterparty_account_id = clearing.id
    existing_in.transaction_type = TransactionType.DEPOSIT
    existing_in.status = TransactionStatus.COMPLETED
    existing_in.amount = amount
    existing_in.balance_after = account.balance
    existing_in.provider_reference = existing_in.provider_reference or f"mock_{reference_number}"
    existing_in.description = existing_in.description or f"Mock Xendit top-up {reference_number}"
    db.add(existing_in)

    existing_out.account_id = clearing.id
    existing_out.counterparty_account_id = account.id
    existing_out.transaction_type = TransactionType.DEPOSIT
    existing_out.status = TransactionStatus.COMPLETED
    existing_out.amount = -amount
    existing_out.balance_after = clearing.balance
    existing_out.provider_reference = existing_in.provider_reference
    existing_out.description = existing_in.description
    db.add(existing_out)

    db.commit()
    db.refresh(existing_in)
    return existing_in


def seed_demo_accounts(db: Session) -> dict[str, str]:
    ensure_dev_mock_allowed(settings)
    demos = [
        ("alice.demo@example.com", "Alice Demo", KycStatus.VERIFIED, Decimal("1000.00")),
        ("bob.demo@example.com", "Bob Demo", KycStatus.VERIFIED, Decimal("250.00")),
    ]
    result: dict[str, str] = {}
    for email, full_name, kyc, balance in demos:
        user = db.scalar(select(User).where(User.email == email))
        if user is None:
            user = User(email=email, full_name=full_name, password_hash=hash_password(DEMO_PASSWORD), kyc_status=kyc, is_active=True)
            db.add(user)
            db.flush()
        else:
            user.full_name = full_name
            user.kyc_status = kyc
            user.is_active = True
            db.add(user)

        account = db.scalar(select(BankAccount).where(BankAccount.user_id == user.id, BankAccount.currency == "PHP", BankAccount.is_system_account == False))  # noqa: E712
        if account is None:
            account = BankAccount(user_id=user.id, account_number=_demo_account_number(email), currency="PHP", balance=balance, status=AccountStatus.ACTIVE, is_system_account=False)
            db.add(account)
        else:
            account.status = AccountStatus.ACTIVE
            account.balance = balance
            db.add(account)
        db.flush()
        result[email] = account.account_number
    db.commit()
    return result


def _demo_account_number(email: str) -> str:
    # Deterministic (no Python hash randomization).
    import hashlib
    digest = hashlib.sha256(email.encode("utf-8")).hexdigest()
    base = int(digest[:10], 16) % 10_000_000_000
    return f"99{base:010d}"[:12]
