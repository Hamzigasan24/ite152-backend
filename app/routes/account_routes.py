from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.orm import Session

from app.auth import get_current_user, require_verified_kyc
from app.controllers import account_controller
from app.database import get_db
from app.models import User
from app.views.account_view import (
    AccountActionRequest,
    AccountCreateRequest,
    AccountResponse,
    RecipientCreateRequest,
    RecipientLookupResponse,
    RecipientResponse,
    RefundRequest,
    RefundResponse,
    StatementResponse,
    TransactionListResponse,
    TransactionResponse,
    TransferRequest,
    TransferResponse,
    WithdrawalRequest,
    WithdrawalResponse,
)

router = APIRouter(prefix="/accounts", tags=["accounts"])
api_router = APIRouter(
    prefix="/api/accounts",
    tags=["accounts"],
    include_in_schema=False,
)


@router.post(
    "",
    response_model=AccountResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_account(
    payload: AccountCreateRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AccountResponse:
    return account_controller.create_account(
        payload,
        current_user,
        db,
        idempotency_key=idempotency_key,
    )


@router.get("", response_model=list[AccountResponse])
def list_accounts(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> list[AccountResponse]:
    return account_controller.list_accounts(current_user, db)


@router.post("/transfer", response_model=TransferResponse)
def transfer(
    payload: TransferRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    current_user: User = Depends(require_verified_kyc),
    db: Session = Depends(get_db),
) -> TransferResponse:
    return account_controller.transfer(
        payload,
        current_user,
        db,
        idempotency_key=idempotency_key,
    )


@router.get(
    "/lookup/{account_number}",
    response_model=RecipientLookupResponse,
)
def lookup_account(
    account_number: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> RecipientLookupResponse:
    return account_controller.lookup_account_by_number(
        db,
        current_user,
        account_number,
    )


api_router.add_api_route(
    "/lookup/{account_number}",
    lookup_account,
    methods=["GET"],
    response_model=RecipientLookupResponse,
    include_in_schema=False,
)


@router.get("/{account_id}", response_model=AccountResponse)
def get_account(
    account_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> AccountResponse:
    return account_controller.get_account(account_id, current_user, db)


@router.get(
    "/{account_id}/transactions",
    response_model=TransactionListResponse,
)
def list_transactions(
    account_id: uuid.UUID,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    tx_type: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TransactionListResponse:
    return account_controller.list_transactions(
        account_id,
        current_user,
        db,
        limit,
        offset,
        tx_type=tx_type,
        status_filter=status_filter,
        search=search,
    )

# ---- extended operations ----

@router.post("/freeze", response_model=AccountResponse)
def freeze_account(payload: AccountActionRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> AccountResponse:
    return account_controller.freeze_account(payload, current_user, db)

@router.post("/unfreeze", response_model=AccountResponse)
def unfreeze_account(payload: AccountActionRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> AccountResponse:
    return account_controller.unfreeze_account(payload, current_user, db)

@router.post("/close", response_model=AccountResponse)
def close_account(payload: AccountActionRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)) -> AccountResponse:
    return account_controller.close_account(payload, current_user, db)

api_router.add_api_route("/freeze", freeze_account, methods=["POST"], response_model=AccountResponse, include_in_schema=False)
api_router.add_api_route("/unfreeze", unfreeze_account, methods=["POST"], response_model=AccountResponse, include_in_schema=False)
api_router.add_api_route("/close", close_account, methods=["POST"], response_model=AccountResponse, include_in_schema=False)

# recipients
recipients_router = APIRouter(prefix="/api/recipients", tags=["recipients"])

@recipients_router.get("", response_model=list[RecipientResponse])
def list_recipients(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.list_recipients(current_user, db)

@recipients_router.post("", response_model=RecipientResponse, status_code=status.HTTP_201_CREATED)
def create_recipient(payload: RecipientCreateRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.create_recipient(payload, current_user, db)

@recipients_router.delete("/{recipient_id}")
def delete_recipient(recipient_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.delete_recipient(recipient_id, current_user, db)

# also expose under accounts paths for compatibility
@router.get("/recipients", response_model=list[RecipientResponse], include_in_schema=False)
def list_recipients_accounts(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.list_recipients(current_user, db)

@router.post("/recipients", response_model=RecipientResponse, status_code=status.HTTP_201_CREATED, include_in_schema=False)
def create_recipient_accounts(payload: RecipientCreateRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.create_recipient(payload, current_user, db)

@router.delete("/recipients/{recipient_id}", include_in_schema=False)
def delete_recipient_accounts(recipient_id: uuid.UUID, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.delete_recipient(recipient_id, current_user, db)


# statements / export
statements_router = APIRouter(prefix="/api/statements", tags=["statements"])

@statements_router.get("", response_model=StatementResponse)
def get_statement(account_id: uuid.UUID = Query(...), start_date: str | None = Query(default=None), end_date: str | None = Query(default=None), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.get_statement(account_id, current_user, db, start_date=start_date, end_date=end_date)

export_router = APIRouter(prefix="/api/transactions", tags=["transactions"])



@export_router.get("", response_model=TransactionListResponse)
def list_transactions_api(
    account_id: uuid.UUID = Query(...),
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    tx_type: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    search: str | None = Query(default=None),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TransactionListResponse:
    return account_controller.list_transactions(account_id, current_user, db, limit, offset, tx_type=tx_type, status_filter=status_filter, search=search)
@export_router.get("/export")
def export_transactions(account_id: uuid.UUID = Query(...), format: str = Query(default="csv"), start_date: str | None = Query(default=None), end_date: str | None = Query(default=None), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.export_transactions(account_id, current_user, db, format=format, start_date=start_date, end_date=end_date)

# compatibility under accounts
@router.get("/statements", response_model=StatementResponse, include_in_schema=False)
def get_statement_accounts(account_id: uuid.UUID = Query(...), start_date: str | None = Query(default=None), end_date: str | None = Query(default=None), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.get_statement(account_id, current_user, db, start_date=start_date, end_date=end_date)

@router.get("/transactions/export", include_in_schema=False)
def export_transactions_accounts(account_id: uuid.UUID = Query(...), format: str = Query(default="csv"), start_date: str | None = Query(default=None), end_date: str | None = Query(default=None), current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return account_controller.export_transactions(account_id, current_user, db, format=format, start_date=start_date, end_date=end_date)


# withdrawals / refunds
withdrawals_router = APIRouter(prefix="/api/withdrawals", tags=["withdrawals"])

@withdrawals_router.post("", response_model=WithdrawalResponse)
def create_withdrawal(payload: WithdrawalRequest, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), current_user: User = Depends(require_verified_kyc), db: Session = Depends(get_db)):
    return account_controller.create_withdrawal(payload, current_user, db, idempotency_key=idempotency_key)

refunds_router = APIRouter(prefix="/api/transactions", tags=["transactions"])

@refunds_router.post("/{reference_number}/refund", response_model=RefundResponse)
def refund_transaction(reference_number: str, payload: RefundRequest, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"), current_user: User = Depends(require_verified_kyc), db: Session = Depends(get_db)):
    return account_controller.refund_transaction(reference_number, payload, current_user, db, idempotency_key=idempotency_key)
