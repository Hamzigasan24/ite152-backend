from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, status
from sqlalchemy.orm import Session

from app.auth import get_current_user
from app.controllers import kyc_controller
from app.database import get_db
from app.models import User
from app.views.kyc_view import (
    KycSessionResponse,
    KycSessionStatusResponse,
    KycStatusResponse,
)

router = APIRouter(prefix="/kyc", tags=["kyc"])


@router.post(
    "/session",
    response_model=KycSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_session(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> KycSessionResponse:
    return kyc_controller.create_session(current_user, db)


@router.get("/status", response_model=KycStatusResponse)
def get_status(
    current_user: User = Depends(get_current_user),
) -> KycStatusResponse:
    return kyc_controller.get_status(current_user)


@router.get(
    "/session/{session_id}",
    response_model=KycSessionStatusResponse,
)
def get_session_status(
    session_id: uuid.UUID,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> KycSessionStatusResponse:
    return kyc_controller.get_session_status(
        session_id,
        current_user,
        db,
    )
