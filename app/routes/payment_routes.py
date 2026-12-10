from __future__ import annotations

from typing import Annotated
from fastapi import APIRouter, Depends, Header, Path, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_verified_kyc
from app.controllers import payment_controller
from app.database import get_db
from app.models import User
from app.views.payment_view import (
    CheckoutCreateRequest,
    CheckoutResponse,
    CheckoutStatusResponse,
    TopUpStatusResponse,
)
from fastapi.responses import HTMLResponse

router = APIRouter(prefix="/payments", tags=["payments"])


CheckoutSessionId = Annotated[
    str,
    Path(pattern=r"^[A-Za-z0-9_-]{1,128}$"),
]


@router.post(
    "/checkout",
    response_model=CheckoutResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_checkout(
    payload: CheckoutCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_verified_kyc),
    db: Session = Depends(get_db),
) -> CheckoutResponse:
    return payment_controller.create_checkout(
        payload,
        current_user,
        db,
        idempotency_key=idempotency_key,
    )


@router.get(
    "/checkout/{checkout_session_id}",
    response_model=CheckoutStatusResponse,
)
def get_checkout_status(
    checkout_session_id: CheckoutSessionId,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> CheckoutStatusResponse:
    return payment_controller.get_checkout_status(
        checkout_session_id,
        current_user,
        db,
    )


@router.get("/topup/{reference_number}", response_model=TopUpStatusResponse)
def get_topup_status(
    reference_number: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopUpStatusResponse:
    return payment_controller.get_topup_status(reference_number, current_user, db)


@router.get("/success", include_in_schema=False)
def payment_success() -> HTMLResponse:
    return HTMLResponse(
        content="""<h1>Payment Successful</h1>
<p>Your deposit has been received and your account has been credited.</p>
<p>You can now return to the ITE 152.1 Bank app.</p>""",
        status_code=200,
    )


@router.get("/failed", include_in_schema=False)
def payment_failed() -> HTMLResponse:
    return HTMLResponse(
        content="""<h1>Payment Cancelled</h1>
<p>The payment was cancelled or timed out.</p>
<p>You can return to the ITE 152.1 Bank app and try again.</p>""",
        status_code=200,
    )
