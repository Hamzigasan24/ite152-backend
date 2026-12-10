from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.concurrency import run_in_threadpool

from app.controllers import kyc_controller, payment_controller
from app.views.webhook_view import WebhookAck

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


@router.post("/didit", response_model=WebhookAck)
async def didit_webhook(request: Request) -> WebhookAck:
    raw_body = await request.body()
    headers = request.headers
    return await run_in_threadpool(
        kyc_controller.handle_didit_webhook,
        raw_body,
        headers.get("X-Signature"),
        headers.get("X-Timestamp"),
        headers.get("X-Signature-V2"),
        headers.get("X-Signature-Simple"),
        signature_previous=headers.get("X-Signature-Previous"),
        signature_v2_previous=headers.get("X-Signature-V2-Previous"),
        signature_simple_previous=headers.get("X-Signature-Simple-Previous"),
    )


@router.post("/xendit", response_model=WebhookAck)
async def xendit_webhook(request: Request) -> WebhookAck:
    raw_body = await request.body()
    callback_token = request.headers.get("X-Callback-Token")
    return await run_in_threadpool(
        payment_controller.handle_xendit_webhook,
        raw_body,
        callback_token,
    )
