from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel

from app.views.auth_view import KycStatusName


class KycSessionResponse(BaseModel):
    session_id: uuid.UUID
    session_url: str
    provider_status: str
    kyc_status: KycStatusName
    expires_at: datetime | None = None


class KycStatusResponse(BaseModel):
    kyc_status: KycStatusName
    updated_at: datetime


class KycSessionStatusResponse(BaseModel):
    session_id: uuid.UUID
    provider_status: str
    kyc_status: KycStatusName
    session_kind: str
    expires_at: datetime | None = None
