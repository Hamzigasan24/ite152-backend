from __future__ import annotations

import hmac
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Mapping

import httpx

from app.config import settings

PHP_CURRENCY = "PHP"
MONEY_QUANTUM = Decimal("0.01")
PAID_STATUSES = frozenset({"PAID", "SETTLED"})


class XenditError(Exception):
    pass


class XenditConfigurationError(XenditError):
    pass


class XenditAuthenticationError(XenditError):
    pass


class XenditRateLimitError(XenditError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class XenditAPIError(XenditError):
    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code


class XenditUnavailableError(XenditError):
    pass


class XenditInvoiceNotFoundError(XenditError):
    pass


class XenditWebhookTokenError(XenditError):
    pass


class XenditWebhookPayloadError(XenditError):
    pass


@dataclass(frozen=True)
class Invoice:
    invoice_id: str
    invoice_url: str | None
    status: str
    reference_number: str | None
    metadata: dict[str, Any]
    amount: Decimal | None
    paid_amount: Decimal | None
    currency: str | None
    paid: bool
    payment_id: str | None


@dataclass(frozen=True)
class InvoiceCallback:
    invoice_id: str
    reference_number: str
    status: str
    amount: Decimal
    currency: str
    payment_id: str | None

    @property
    def event_id(self) -> str:
        return f"{self.invoice_id}:{self.status.upper()}"

    @property
    def is_paid(self) -> bool:
        return self.status.upper() in PAID_STATUSES


def _require_config(value: str, name: str) -> str:
    if not value or not value.strip():
        raise XenditConfigurationError(f"{name} is not configured")
    return value.strip()


def _build_client() -> httpx.Client:
    timeout = httpx.Timeout(
        settings.gateway_timeout_seconds,
        connect=settings.gateway_connect_timeout_seconds,
    )
    return httpx.Client(timeout=timeout, follow_redirects=False)


def _auth() -> httpx.BasicAuth:
    secret_key = _require_config(
        settings.xendit_secret_key,
        "XENDIT_SECRET_KEY",
    )
    return httpx.BasicAuth(secret_key, "")


def _headers() -> dict[str, str]:
    return {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _extract_error_detail(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None

    if isinstance(payload, dict):
        detail = payload.get("message") or payload.get("error_code")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
    return None


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        return float(value.strip())
    except ValueError:
        return None


def _raise_for_status(response: httpx.Response) -> None:
    if response.is_success:
        return

    detail = _extract_error_detail(response)
    if response.status_code in {401, 403}:
        raise XenditAuthenticationError(
            detail or "Xendit authentication failed"
        )
    if response.status_code == 429:
        raise XenditRateLimitError(
            detail or "Xendit rate limit exceeded",
            retry_after=_parse_retry_after(response.headers.get("Retry-After")),
        )
    if response.status_code == 404:
        raise XenditInvoiceNotFoundError(
            detail or "Xendit invoice not found"
        )
    if response.status_code >= 500:
        raise XenditUnavailableError(detail or "Xendit is unavailable")
    raise XenditAPIError(
        detail or "Xendit request failed",
        status_code=response.status_code,
    )


def _request(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = f"{settings.xendit_base_url.rstrip('/')}{path}"
    try:
        with _build_client() as client:
            response = client.request(
                method,
                url,
                auth=_auth(),
                headers=_headers(),
                json=json_body,
            )
    except httpx.TimeoutException as exc:
        raise XenditUnavailableError("Xendit request timed out") from exc
    except httpx.HTTPError as exc:
        raise XenditUnavailableError("Xendit is unavailable") from exc

    _raise_for_status(response)

    try:
        payload = response.json()
    except ValueError as exc:
        raise XenditAPIError(
            "Xendit returned an invalid JSON response",
            status_code=response.status_code,
        ) from exc
    if not isinstance(payload, dict):
        raise XenditAPIError(
            "Xendit returned an unexpected response",
            status_code=response.status_code,
        )
    return payload


def _string_or_none(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _amount_or_none(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount < 0:
        return None
    return amount.quantize(MONEY_QUANTUM, rounding=ROUND_HALF_UP)


def _parse_invoice(
    payload: Mapping[str, Any],
    *,
    require_url: bool = False,
) -> Invoice:
    invoice_id = _string_or_none(payload.get("id"))
    if invoice_id is None:
        raise XenditAPIError("Xendit response is missing invoice id")

    invoice_url = _string_or_none(payload.get("invoice_url"))
    if require_url and invoice_url is None:
        raise XenditAPIError("Xendit response is missing invoice_url")

    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        metadata = {}

    status = _string_or_none(payload.get("status")) or "unknown"
    currency = _string_or_none(payload.get("currency"))
    if currency is not None:
        currency = currency.upper()

    return Invoice(
        invoice_id=invoice_id,
        invoice_url=invoice_url,
        status=status,
        reference_number=_string_or_none(payload.get("external_id")),
        metadata=dict(metadata),
        amount=_amount_or_none(payload.get("amount")),
        paid_amount=_amount_or_none(payload.get("paid_amount")),
        currency=currency,
        paid=status.upper() in PAID_STATUSES,
        payment_id=_string_or_none(payload.get("payment_id")),
    )


def create_invoice(
    *,
    amount: Decimal,
    currency: str,
    reference_number: str,
    payer_email: str,
    metadata: Mapping[str, str],
    description: str | None = None,
) -> Invoice:
    _require_config(settings.xendit_secret_key, "XENDIT_SECRET_KEY")

    normalized_currency = currency.strip().upper()
    if normalized_currency != PHP_CURRENCY:
        raise XenditAPIError("Xendit checkout only supports PHP")

    try:
        normalized_amount = Decimal(str(amount)).quantize(
            MONEY_QUANTUM,
            rounding=ROUND_HALF_UP,
        )
    except (InvalidOperation, ValueError) as exc:
        raise XenditAPIError("Invalid checkout amount") from exc
    if normalized_amount <= 0:
        raise XenditAPIError("Checkout amount must be positive")

    metadata_values = {
        str(key): str(value)
        for key, value in metadata.items()
        if value is not None
    }

    body: dict[str, Any] = {
        "external_id": reference_number,
        "amount": float(normalized_amount),
        "payer_email": payer_email,
        "description": description or "Account deposit",
        "currency": PHP_CURRENCY,
        "invoice_duration": settings.xendit_invoice_duration_seconds,
        "should_send_email": False,
        "metadata": metadata_values,
    }
    success_url = (settings.xendit_success_url or "").strip()
    if success_url:
        body["success_redirect_url"] = success_url
    failure_url = (settings.xendit_failure_url or "").strip()
    if failure_url:
        body["failure_redirect_url"] = failure_url

    payload = _request("POST", "/v2/invoices", json_body=body)
    return _parse_invoice(payload, require_url=True)


def retrieve_invoice(invoice_id: str) -> Invoice:
    _require_config(settings.xendit_secret_key, "XENDIT_SECRET_KEY")
    payload = _request("GET", f"/v2/invoices/{invoice_id}")
    return _parse_invoice(payload)


def verify_callback_token(callback_token: str | None) -> None:
    expected = _require_config(
        settings.xendit_callback_token,
        "XENDIT_CALLBACK_TOKEN",
    )
    if callback_token is None or not callback_token.strip():
        raise XenditWebhookTokenError("Missing Xendit callback token")
    if not hmac.compare_digest(
        callback_token.strip().encode("utf-8"),
        expected.encode("utf-8"),
    ):
        raise XenditWebhookTokenError("Invalid Xendit callback token")


def parse_invoice_callback(payload: Mapping[str, Any]) -> InvoiceCallback:
    invoice_id = _string_or_none(payload.get("id"))
    if invoice_id is None:
        raise XenditWebhookPayloadError("Xendit callback is missing invoice id")

    reference_number = _string_or_none(payload.get("external_id"))
    if reference_number is None:
        raise XenditWebhookPayloadError(
            "Xendit callback is missing external_id"
        )

    status = _string_or_none(payload.get("status"))
    if status is None:
        raise XenditWebhookPayloadError("Xendit callback is missing status")
    normalized_status = status.upper()

    amount = _amount_or_none(payload.get("paid_amount"))
    if amount is None or amount <= 0:
        amount = _amount_or_none(payload.get("amount"))
    if amount is None:
        amount = Decimal("0.00")

    currency = _string_or_none(payload.get("currency"))
    if normalized_status in PAID_STATUSES:
        if amount <= 0:
            raise XenditWebhookPayloadError(
                "Xendit callback has an invalid payment amount"
            )
        if currency is None:
            raise XenditWebhookPayloadError(
                "Xendit callback is missing currency"
            )

    return InvoiceCallback(
        invoice_id=invoice_id,
        reference_number=reference_number,
        status=normalized_status,
        amount=amount,
        currency=(currency or "").upper(),
        payment_id=_string_or_none(payload.get("payment_id")),
    )
