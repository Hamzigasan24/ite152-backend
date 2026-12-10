from __future__ import annotations

from pydantic import BaseModel


class WebhookAck(BaseModel):
    received: bool = True
    processed: bool
    duplicate: bool = False
    credited: bool = False
