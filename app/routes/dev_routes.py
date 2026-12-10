from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.config import ensure_dev_mock_allowed, settings
from app.database import get_db
from app.models import KycStatus, User
from app.services import dev_mock_service
from app.views.kyc_view import KycStatusResponse
from app.views.payment_view import TopUpStatusResponse

router = APIRouter(prefix="/dev", tags=["dev"])


class MockKycRequest(BaseModel):
    status: str = "VERIFIED"


class MockSettleTopupRequest(BaseModel):
    reference_number: str


@router.post("/mock-kyc/approve", response_model=KycStatusResponse)
def mock_kyc_approve(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> KycStatusResponse:
    try:
        ensure_dev_mock_allowed(settings)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    user = mock_dev_service_set(current_user, "VERIFIED", db)
    return KycStatusResponse(kyc_status=user.kyc_status, updated_at=user.updated_at)


def mock_dev_service_set(user: User, status_name: str, db: Session) -> User:
    status = KycStatus[status_name]
    return dev_mock_service.mock_set_kyc_status(user, status, db)


@router.post("/mock-topup/settle", response_model=TopUpStatusResponse)
def mock_settle_topup(
    payload: MockSettleTopupRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> TopUpStatusResponse:
    try:
        ensure_dev_mock_allowed(settings)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    from app.controllers.payment_controller import get_topup_status
    try:
        dev_mock_service.mock_settle_topup(payload.reference_number, db)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return get_topup_status(payload.reference_number, current_user, db)
