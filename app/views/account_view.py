from __future__ import annotations

import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Annotated

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    WithJsonSchema,
    field_validator,
    model_validator,
)

from app.models import AccountStatus, TransactionStatus, TransactionType

MONEY_QUANTUM = Decimal("0.01")


def _serialize_money(value: Decimal) -> str:
    return format(value.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP), ".2f")


def _enum_name(value: Enum) -> str:
    return value.name


def _enum_name_schema(enum_cls: type[Enum]) -> dict:
    return {"type": "string", "enum": [member.name for member in enum_cls]}


MoneyAmount = Annotated[
    Decimal,
    PlainSerializer(_serialize_money, return_type=str, when_used="always"),
    WithJsonSchema(
        {"type": "string", "pattern": r"^-?\d+\.\d{2}$"},
        mode="serialization",
    ),
]

AccountStatusName = Annotated[
    AccountStatus,
    PlainSerializer(_enum_name, return_type=str, when_used="always"),
    WithJsonSchema(_enum_name_schema(AccountStatus), mode="serialization"),
]

TransactionTypeName = Annotated[
    TransactionType,
    PlainSerializer(_enum_name, return_type=str, when_used="always"),
    WithJsonSchema(_enum_name_schema(TransactionType), mode="serialization"),
]

TransactionStatusName = Annotated[
    TransactionStatus,
    PlainSerializer(_enum_name, return_type=str, when_used="always"),
    WithJsonSchema(_enum_name_schema(TransactionStatus), mode="serialization"),
]


class AccountCreateRequest(BaseModel):
    currency: str = Field(
        default="USD",
        min_length=3,
        max_length=3,
        pattern=r"^[A-Z]{3}$",
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
    )

    @field_validator("currency", mode="before")
    @classmethod
    def _normalize_currency(cls, value):
        if isinstance(value, str):
            return value.strip().upper()
        return value

    @field_validator("idempotency_key", mode="before")
    @classmethod
    def _normalize_idempotency_key(cls, value):
        if isinstance(value, str):
            normalized = value.strip()
            return normalized or None
        return value


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    user_id: uuid.UUID
    account_number: str
    currency: str
    balance: MoneyAmount
    status: AccountStatusName
    created_at: datetime
    updated_at: datetime


class RecipientLookupResponse(BaseModel):
    account_number: str
    recipient_name: str
    account_status: str
    is_self: bool


class TransferRequest(BaseModel):
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID | None = None
    to_account_number: str | None = Field(
        default=None,
        min_length=12,
        max_length=12,
        pattern=r"^\d{12}$",
    )
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    reference: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
    )
    description: str | None = Field(default=None, max_length=512)

    @field_validator(
        "to_account_number",
        "reference",
        "idempotency_key",
        "description",
        mode="before",
    )
    @classmethod
    def _strip_optional_text(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @model_validator(mode="after")
    def _validate_transfer(self) -> "TransferRequest":
        if (self.to_account_id is None) == (self.to_account_number is None):
            raise ValueError(
                "Provide exactly one of to_account_id or to_account_number"
            )
        if (
            self.to_account_id is not None
            and self.from_account_id == self.to_account_id
        ):
            raise ValueError("from_account_id and to_account_id must differ")
        return self


class TransferResponse(BaseModel):
    reference: str
    from_account_id: uuid.UUID
    to_account_id: uuid.UUID
    amount: MoneyAmount
    from_balance: MoneyAmount
    to_balance: MoneyAmount
    status: TransactionStatusName = TransactionStatus.COMPLETED
    outgoing_transaction_id: int
    incoming_transaction_id: int


class TransactionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    reference: str
    account_id: uuid.UUID
    counterparty_account_id: uuid.UUID | None
    transaction_type: TransactionTypeName
    status: TransactionStatusName
    amount: MoneyAmount
    balance_after: MoneyAmount | None
    description: str | None
    created_at: datetime


class WithdrawalRequest(BaseModel):
    account_id: uuid.UUID
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    reference: str | None = Field(default=None, max_length=64)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=512)

    @field_validator("reference", "idempotency_key", "description", mode="before")
    @classmethod
    def _strip_optional(cls, value):
        if isinstance(value, str):
            v = value.strip()
            return v or None
        return value


class WithdrawalResponse(BaseModel):
    reference: str
    account_id: uuid.UUID
    amount: MoneyAmount
    balance: MoneyAmount
    status: TransactionStatusName = TransactionStatus.COMPLETED
    outgoing_transaction_id: int
    incoming_transaction_id: int


class RefundRequest(BaseModel):
    amount: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=4)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=512)

    @field_validator("idempotency_key", "reason", mode="before")
    @classmethod
    def _strip_optional(cls, value):
        if isinstance(value, str):
            v = value.strip()
            return v or None
        return value


class RefundResponse(BaseModel):
    reference: str
    original_reference: str
    account_id: uuid.UUID
    counterparty_account_id: uuid.UUID | None
    amount: MoneyAmount
    account_balance: MoneyAmount
    counterparty_balance: MoneyAmount | None
    status: TransactionStatusName = TransactionStatus.COMPLETED
    outgoing_transaction_id: int
    incoming_transaction_id: int


class AccountActionRequest(BaseModel):
    account_id: uuid.UUID


class RecipientCreateRequest(BaseModel):
    recipient_account_number: str = Field(min_length=12, max_length=12, pattern=r"^\d{12}$")
    nickname: str | None = Field(default=None, max_length=64)

    @field_validator("recipient_account_number", "nickname", mode="before")
    @classmethod
    def _strip(cls, value):
        if isinstance(value, str):
            v = value.strip()
            return v or None
        return value


class RecipientResponse(BaseModel):
    id: uuid.UUID
    recipient_account_number: str
    nickname: str | None
    recipient_name: str | None = None
    account_status: str | None = None
    created_at: datetime


class StatementEntry(BaseModel):
    id: int
    reference: str
    transaction_type: TransactionTypeName
    status: TransactionStatusName
    amount: MoneyAmount
    balance_after: MoneyAmount | None
    description: str | None
    created_at: datetime


class StatementResponse(BaseModel):
    account_id: uuid.UUID
    account_number: str
    currency: str
    start_date: datetime | None
    end_date: datetime | None
    opening_balance: MoneyAmount
    total_credits: MoneyAmount
    total_debits: MoneyAmount
    closing_balance: MoneyAmount
    entries: list[StatementEntry]


class TransactionListResponse(BaseModel):
    items: list[TransactionResponse]
    total_count: int
    limit: int
    offset: int
    has_more: bool


class NotificationResponse(BaseModel):
    id: int
    title: str
    body: str
    category: str
    is_read: bool
    created_at: datetime
