from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    String,
    Uuid,
    false,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base, Money, UTCDateTime
from app.models.enums import AccountStatus, enum_type

if TYPE_CHECKING:
    from app.models.transaction import LedgerTransaction
    from app.models.user import User


class BankAccount(Base):
    __tablename__ = "bank_accounts"
    __table_args__ = (
        CheckConstraint(
            "balance >= 0 OR is_system_account",
            name="ck_bank_accounts_balance_nonnegative",
        ),
        CheckConstraint(
            "currency = UPPER(currency)",
            name="ck_bank_accounts_currency_uppercase",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    account_number: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        unique=True,
        index=True,
    )
    currency: Mapped[str] = mapped_column(
        String(3),
        nullable=False,
        default="USD",
        server_default=text("'USD'"),
    )
    balance: Mapped[Decimal] = mapped_column(
        Money(),
        nullable=False,
        default=Decimal("0.0000"),
        server_default=text("0"),
    )
    status: Mapped[AccountStatus] = mapped_column(
        enum_type(AccountStatus, name="ck_bank_accounts_status"),
        nullable=False,
        default=AccountStatus.ACTIVE,
        server_default=text("'active'"),
    )
    is_system_account: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    user: Mapped["User"] = relationship(back_populates="accounts")
    transactions: Mapped[list["LedgerTransaction"]] = relationship(
        back_populates="account",
        foreign_keys="LedgerTransaction.account_id",
    )
