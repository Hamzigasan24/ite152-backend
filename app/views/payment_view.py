from __future__ import annotations

import uuid
from decimal import Decimal

from pydantic import BaseModel, Field, field_validator

from app.views.account_view import MoneyAmount


class CheckoutCreateRequest(BaseModel):
    account_id: uuid.UUID
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=4)
    description: str | None = Field(default=None, max_length=512)
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
    )

    @field_validator("description", "idempotency_key", mode="before")
    @classmethod
    def _strip_optional_text(cls, value):
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value


class CheckoutResponse(BaseModel):
    account_id: uuid.UUID
    checkout_session_id: str
    checkout_url: str
    reference_number: str
    amount: MoneyAmount
    currency: str
    provider_status: str
    paid: bool = False


class CheckoutStatusResponse(BaseModel):
    checkout_session_id: str
    reference_number: str | None
    amount: MoneyAmount | None
    currency: str | None
    provider_status: str
    paid: bool
    payment_id: str | None


class TopUpStatusResponse(BaseModel):
    reference_number: str
    transaction_id: int | None = None
    status: str
    amount: MoneyAmount | None = None
    credited: bool
    current_balance: MoneyAmount
