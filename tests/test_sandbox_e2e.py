from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient


def _truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


RUN_SANDBOX = _truthy(os.getenv("RUN_SANDBOX_E2E"))

pytestmark = pytest.mark.sandbox


def _skip_unless(condition: bool, reason: str) -> None:
    if not condition:
        pytest.skip(reason)


def _sandbox_db_url() -> str | None:
    return os.getenv("SANDBOX_DATABASE_URL") or os.getenv("TEST_DATABASE_URL")


@pytest.fixture(scope="module")
def sandbox_client():
    db_url = _sandbox_db_url()
    _skip_unless(bool(db_url), "SANDBOX_DATABASE_URL/TEST_DATABASE_URL not set")

    os.environ.setdefault("ENVIRONMENT", "test")
    os.environ["DATABASE_URL"] = db_url
    os.environ.setdefault("SECRET_KEY", "sandbox-e2e-secret-key-with-enough-entropy")

    from tests.db_guard import assert_safe_test_database

    assert_safe_test_database(db_url)

    from app.database import Base, engine
    from app.main import app

    Base.metadata.create_all(bind=engine)
    with TestClient(app) as client:
        yield client
    Base.metadata.drop_all(bind=engine)
    engine.dispose()


def _register_and_login(client: TestClient, prefix: str) -> tuple[dict, dict[str, str]]:
    email = f"{prefix}-{uuid.uuid4().hex[:10]}@example.com"
    password = "Secur3Pass!"
    reg = client.post(
        "/auth/register",
        json={"email": email, "full_name": f"{prefix} user", "password": password},
    )
    assert reg.status_code == 201, reg.text
    login = client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    return reg.json(), {"Authorization": f"Bearer {token}"}


def _unique_account_number() -> str:
    return f"9{uuid.uuid4().int % 10**11:011d}"


def _create_php_account(user_id: str):
    from app.database import SessionLocal
    from app.models import BankAccount, KycStatus, User

    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(user_id))
        assert user is not None
        user.kyc_status = KycStatus.VERIFIED
        db.add(user)
        account = BankAccount(
            user_id=user.id,
            account_number=_unique_account_number(),
            currency="PHP",
        )
        db.add(account)
        db.commit()
        db.refresh(account)
        return str(account.id)


def _set_didit_sandbox_env():
    from app.config import settings

    for key in [
        "DIDIT_API_KEY",
        "DIDIT_WORKFLOW_ID",
        "DIDIT_BASE_URL",
        "DIDIT_WEBHOOK_SECRET",
        "DIDIT_CALLBACK_URL",
    ]:
        value = os.getenv(key)
        if value is not None:
            setattr(settings, key.lower(), value)


def _set_xendit_sandbox_env():
    from app.config import settings

    for key in [
        "XENDIT_SECRET_KEY",
        "XENDIT_CALLBACK_TOKEN",
        "XENDIT_BASE_URL",
        "XENDIT_SUCCESS_URL",
        "XENDIT_FAILURE_URL",
        "XENDIT_INVOICE_DURATION_SECONDS",
    ]:
        value = os.getenv(key)
        if value is None:
            continue
        if key == "XENDIT_INVOICE_DURATION_SECONDS":
            setattr(settings, key.lower(), int(value))
        else:
            setattr(settings, key.lower(), value)


def test_didit_live_create_session_and_status(sandbox_client: TestClient):
    _skip_unless(RUN_SANDBOX, "RUN_SANDBOX_E2E not enabled")
    _skip_unless(
        bool(os.getenv("DIDIT_API_KEY") and os.getenv("DIDIT_WORKFLOW_ID")),
        "DIDIT_API_KEY/DIDIT_WORKFLOW_ID not set",
    )
    _set_didit_sandbox_env()

    from types import SimpleNamespace

    from app.models import KycStatus
    from app.services import didit_service

    user, headers = _register_and_login(sandbox_client, "didit-sandbox")

    session = didit_service.create_session(SimpleNamespace(id=user["id"]))
    assert str(session.session_id)
    assert session.url.startswith("https://")

    response = sandbox_client.post("/kyc/session", headers=headers)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["session_url"].startswith("https://")
    assert body["session_id"]
    session_id = body["session_id"]

    decision = didit_service.get_session_decision(uuid.UUID(session_id))
    assert decision.session_kind
    mapped = didit_service.map_kyc_status(decision.status)
    assert mapped is None or isinstance(mapped, KycStatus)

    status_response = sandbox_client.get(f"/kyc/session/{session_id}", headers=headers)
    assert status_response.status_code == 200, status_response.text
    status_body = status_response.json()
    assert status_body["session_id"] == session_id
    assert status_body["kyc_status"] in {
        "UNVERIFIED",
        "PENDING",
        "VERIFIED",
        "REJECTED",
    }


def test_didit_live_webhook_signature_and_handling(sandbox_client: TestClient):
    _skip_unless(RUN_SANDBOX, "RUN_SANDBOX_E2E not enabled")
    _skip_unless(bool(os.getenv("DIDIT_WEBHOOK_SECRET")), "DIDIT_WEBHOOK_SECRET not set")
    raw = os.getenv("SANDBOX_DIDIT_RAW_PAYLOAD")
    signature = os.getenv("SANDBOX_DIDIT_SIGNATURE")
    timestamp = os.getenv("SANDBOX_DIDIT_TIMESTAMP")
    _skip_unless(
        bool(raw and signature and timestamp),
        "SANDBOX_DIDIT_RAW_PAYLOAD/SANDBOX_DIDIT_SIGNATURE/SANDBOX_DIDIT_TIMESTAMP not set",
    )
    _set_didit_sandbox_env()

    response = sandbox_client.post(
        "/webhooks/didit",
        content=raw.encode("utf-8"),
        headers={
            "X-Signature": signature,
            "X-Signature-V2": signature,
            "X-Timestamp": timestamp,
            "Content-Type": "application/json",
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["received"] is True
    assert "processed" in body


def test_xendit_live_create_invoice_and_optional_webhook(
    sandbox_client: TestClient,
):
    _skip_unless(RUN_SANDBOX, "RUN_SANDBOX_E2E not enabled")
    _skip_unless(bool(os.getenv("XENDIT_SECRET_KEY")), "XENDIT_SECRET_KEY not set")
    _set_xendit_sandbox_env()

    from app.services import xendit_service

    user, headers = _register_and_login(sandbox_client, "xn-sandbox")
    account_id = _create_php_account(user["id"])
    reference = f"DEP-SANDBOX-{uuid.uuid4().hex[:10].upper()}"

    invoice = xendit_service.create_invoice(
        amount=Decimal("100.00"),
        currency="PHP",
        reference_number=reference,
        payer_email=user["email"],
        metadata={
            "user_id": user["id"],
            "account_id": account_id,
            "amount": "100.00",
            "currency": "PHP",
            "deposit_reference": reference,
        },
        description="Sandbox checkout",
    )
    assert invoice.invoice_id
    assert (invoice.invoice_url or "").startswith("https://")

    response = sandbox_client.post(
        "/payments/checkout",
        json={
            "account_id": account_id,
            "amount": "100.00",
            "description": "Sandbox topup",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["checkout_session_id"]
    assert body["checkout_url"].startswith("https://")
    assert body["amount"] == "100.00"

    from app.database import SessionLocal
    from app.models import LedgerTransaction, TransactionStatus, TransactionType

    with SessionLocal() as db:
        tx = (
            db.query(LedgerTransaction)
            .filter(
                LedgerTransaction.reference == body["reference_number"],
                LedgerTransaction.transaction_type == TransactionType.DEPOSIT,
            )
            .first()
        )
        assert tx is not None
        assert tx.status in {TransactionStatus.PENDING, TransactionStatus.COMPLETED}

    raw = os.getenv("SANDBOX_XENDIT_RAW_PAYLOAD")
    callback_token = os.getenv("SANDBOX_XENDIT_CALLBACK_TOKEN")
    if raw and callback_token:
        wh = sandbox_client.post(
            "/webhooks/xendit",
            content=raw.encode("utf-8"),
            headers={
                "X-Callback-Token": callback_token,
                "Content-Type": "application/json",
            },
        )
        assert wh.status_code == 200, wh.text
        assert wh.json()["received"] is True
