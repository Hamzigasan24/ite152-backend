from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

PASSWORD = "Secur3Pass!"
DIDIT_WEBHOOK_SECRET = "section5-didit-webhook-secret"
XENDIT_CALLBACK_TOKEN = "section5-xendit-callback-token"
TEST_DB_PATH = Path("/tmp") / f"section5_bank_{uuid.uuid4().hex}_test.db"
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    f"sqlite:///{TEST_DB_PATH}",
)

os.environ.setdefault("ENVIRONMENT", "test")
os.environ["DATABASE_URL"] = TEST_DB_URL
os.environ["SECRET_KEY"] = "section5-test-secret-key-with-enough-entropy"
os.environ["DIDIT_WEBHOOK_SECRET"] = DIDIT_WEBHOOK_SECRET
os.environ["XENDIT_CALLBACK_TOKEN"] = XENDIT_CALLBACK_TOKEN
os.environ["WEBHOOK_TIMESTAMP_TOLERANCE_SECONDS"] = "300"

from tests.db_guard import assert_safe_test_database

assert_safe_test_database(TEST_DB_URL)

from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import BankAccount, KycStatus, User
from app.config import settings as app_settings

app_settings.didit_webhook_secret = DIDIT_WEBHOOK_SECRET
app_settings.xendit_callback_token = XENDIT_CALLBACK_TOKEN
app_settings.webhook_timestamp_tolerance_seconds = 300
from app.services.webhook_redaction import purge_expired_webhook_events


@pytest.fixture(scope="session", autouse=True)
def database_lifecycle():
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)
    engine.dispose()
    for suffix in ("", "-wal", "-shm"):
        Path(f"{TEST_DB_PATH}{suffix}").unlink(missing_ok=True)


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def clean_database(client):
    from app.services.rate_limit_service import login_rate_limiter, reset_rate_limiter
    from app.config import settings
    reset_rate_limiter()
    settings.login_rate_limit_max_attempts = 100
    settings.login_lockout_threshold = 5
    with engine.begin() as connection:
        for table in reversed(Base.metadata.sorted_tables):
            connection.execute(table.delete())


def unique_email(prefix: str = "user") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}@example.com"


def register_user(client: TestClient, prefix: str = "user") -> tuple[dict, str]:
    email = unique_email(prefix)
    response = client.post(
        "/auth/register",
        json={
            "email": email,
            "full_name": f"Section Five {prefix}",
            "password": PASSWORD,
        },
    )
    assert response.status_code == 201, response.text
    return response.json(), email


def login_headers(client: TestClient, email: str) -> dict[str, str]:
    response = client.post(
        "/auth/login",
        json={"email": email, "password": PASSWORD},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    token = body["access_token"]
    assert body["refresh_token"]
    return {"Authorization": f"Bearer {token}"}


def create_account(
    client: TestClient,
    headers: dict[str, str],
    currency: str = "USD",
) -> dict:
    response = client.post(
        "/accounts",
        json={"currency": currency},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    return response.json()


def set_kyc_status(user_id: str, status: KycStatus = KycStatus.VERIFIED) -> None:
    with SessionLocal() as db:
        user = db.get(User, uuid.UUID(user_id))
        assert user is not None
        user.kyc_status = status
        db.commit()


def set_balance(account_id: str, amount: str) -> None:
    with SessionLocal() as db:
        account = db.get(BankAccount, uuid.UUID(account_id))
        assert account is not None
        account.balance = Decimal(amount)
        db.commit()


def get_balance(account_id: str) -> Decimal:
    with SessionLocal() as db:
        account = db.get(BankAccount, uuid.UUID(account_id))
        assert account is not None
        return account.balance


def didit_headers(
    body: bytes,
    *,
    timestamp: int | None = None,
    secret: str = DIDIT_WEBHOOK_SECRET,
) -> dict[str, str]:
    sent_at = int(time.time()) if timestamp is None else timestamp
    signature = hmac.new(
        secret.encode("utf-8"),
        body,
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Signature": signature,
        "X-Timestamp": str(sent_at),
    }


def didit_canonical(payload: dict) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def didit_v2_headers(
    payload: dict,
    *,
    secret: str = DIDIT_WEBHOOK_SECRET,
) -> dict[str, str]:
    signature = hmac.new(
        secret.encode("utf-8"),
        didit_canonical(payload),
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Signature-V2": signature,
        "X-Timestamp": str(int(time.time())),
    }


def didit_simple_headers(
    payload: dict,
    *,
    secret: str = DIDIT_WEBHOOK_SECRET,
) -> dict[str, str]:
    message = ":".join(
        [
            str(payload.get("timestamp", "")),
            str(payload.get("session_id", "")),
            str(payload.get("status", "")),
            str(payload.get("webhook_type", "")),
        ]
    ).encode("utf-8")
    signature = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Signature-Simple": signature,
        "X-Timestamp": str(int(time.time())),
    }


def xendit_headers(
    *,
    token: str = XENDIT_CALLBACK_TOKEN,
) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-Callback-Token": token,
    }


def didit_payload(
    user_id: str,
    *,
    event_id: str | None = None,
    status: str = "approved",
) -> dict:
    return {
        "event_id": event_id or f"evt_{uuid.uuid4().hex}",
        "webhook_type": "status.updated",
        "session_id": str(uuid.uuid4()),
        "session_kind": "user",
        "status": status,
        "vendor_data": user_id,
        "timestamp": int(time.time()),
        "metadata": {"user_id": user_id},
    }


def xendit_payload(
    *,
    invoice_id: str,
    deposit_reference: str,
    account_id: str,
    user_id: str,
    amount: float = 25.0,
    currency: str = "PHP",
    status: str = "PAID",
) -> dict:
    return {
        "id": invoice_id,
        "external_id": deposit_reference,
        "status": status,
        "amount": amount,
        "paid_amount": amount,
        "currency": currency,
        "payment_method": "BANK_TRANSFER",
        "payment_channel": "BCA",
        "paid_at": "2026-01-01T00:00:00.000Z",
        "metadata": {
            "user_id": user_id,
            "account_id": account_id,
            "deposit_reference": deposit_reference,
            "amount": f"{amount:.2f}",
            "currency": currency,
        },
    }


def test_health_and_database_dialect(client: TestClient):
    response = client.get("/health")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["database"] == "up"
    assert engine.dialect.name in {"sqlite", "postgresql", "mssql"}
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar() == 1


def test_registration_login_profile_and_duplicate_email(client: TestClient):
    user, email = register_user(client, "auth")

    assert user["email"] == email
    assert user["kyc_status"] == "UNVERIFIED"
    assert user["is_active"] is True

    duplicate = client.post(
        "/auth/register",
        json={
            "email": email,
            "full_name": "Duplicate User",
            "password": PASSWORD,
        },
    )
    assert duplicate.status_code == 409

    headers = login_headers(client, email)
    profile = client.get("/auth/me", headers=headers)
    assert profile.status_code == 200
    assert profile.json()["id"] == user["id"]

    invalid = client.post(
        "/auth/login",
        json={"email": email, "password": "WrongPass1!"},
    )
    assert invalid.status_code == 401


def test_account_creation_listing_and_ownership(client: TestClient):
    alice, alice_email = register_user(client, "alice")
    _, bob_email = register_user(client, "bob")
    alice_headers = login_headers(client, alice_email)
    bob_headers = login_headers(client, bob_email)

    account = create_account(client, alice_headers)

    assert account["user_id"] == alice["id"]
    assert account["currency"] == "USD"
    assert account["balance"] == "0.00"
    assert account["status"] == "ACTIVE"
    assert len(account["account_number"]) == 12
    assert str(uuid.UUID(account["id"])) == account["id"]

    listing = client.get("/accounts", headers=alice_headers)
    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()] == [account["id"]]

    owned = client.get(f"/accounts/{account['id']}", headers=alice_headers)
    assert owned.status_code == 200
    assert owned.json()["id"] == account["id"]

    hidden = client.get(f"/accounts/{account['id']}", headers=bob_headers)
    assert hidden.status_code == 404


def test_account_lookup_and_cross_user_transfer_by_number(client: TestClient):
    alice, alice_email = register_user(client, "p2p-alice")
    bob, bob_email = register_user(client, "p2p-bob")
    alice_headers = login_headers(client, alice_email)
    bob_headers = login_headers(client, bob_email)

    sender = create_account(client, alice_headers)
    recipient = create_account(client, bob_headers)
    set_kyc_status(alice["id"])
    set_balance(sender["id"], "100.00")

    lookup = client.get(
        f"/api/accounts/lookup/{recipient['account_number']}",
        headers=alice_headers,
    )
    assert lookup.status_code == 200, lookup.text
    assert lookup.json() == {
        "account_number": recipient["account_number"],
        "recipient_name": bob["full_name"],
        "account_status": "ACTIVE",
        "is_self": False,
    }
    assert "balance" not in lookup.json()
    assert "email" not in lookup.json()
    assert "password_hash" not in lookup.json()

    own_lookup = client.get(
        f"/api/accounts/lookup/{sender['account_number']}",
        headers=alice_headers,
    )
    assert own_lookup.status_code == 200
    assert own_lookup.json()["is_self"] is True

    missing = client.get(
        "/api/accounts/lookup/999999999999",
        headers=alice_headers,
    )
    assert missing.status_code == 404

    invalid = client.get(
        "/api/accounts/lookup/123",
        headers=alice_headers,
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"] == (
        "Account number must be exactly 12 digits"
    )

    transfer = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_number": recipient["account_number"],
            "amount": "25.00",
            "reference": "P2P-SECTION5",
        },
        headers=alice_headers,
    )
    assert transfer.status_code == 200, transfer.text
    assert transfer.json()["amount"] == "25.00"
    assert get_balance(sender["id"]) == Decimal("75.0000")
    assert get_balance(recipient["id"]) == Decimal("25.0000")

    bob_accounts = client.get("/accounts", headers=bob_headers)
    assert bob_accounts.status_code == 200
    bob_account = next(
        item for item in bob_accounts.json()
        if item["id"] == recipient["id"]
    )
    assert bob_account["balance"] == "25.00"

    self_transfer = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_number": sender["account_number"],
            "amount": "1.00",
        },
        headers=alice_headers,
    )
    assert self_transfer.status_code == 422
    assert self_transfer.json()["detail"] == (
        "Source and destination accounts must differ"
    )


def test_transfer_requires_verified_kyc(client: TestClient):
    alice, alice_email = register_user(client, "kyc-alice")
    _, bob_email = register_user(client, "kyc-bob")
    alice_headers = login_headers(client, alice_email)
    bob_headers = login_headers(client, bob_email)

    sender = create_account(client, alice_headers)
    recipient = create_account(client, bob_headers)
    set_balance(sender["id"], "10.00")

    blocked = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "1.00",
        },
        headers=alice_headers,
    )
    assert blocked.status_code == 403
    assert blocked.json()["detail"] == (
        "KYC verification is required for this operation"
    )

    set_kyc_status(alice["id"])

    allowed = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "1.00",
        },
        headers=alice_headers,
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["from_balance"] == "9.00"
    assert allowed.json()["to_balance"] == "1.00"


def test_transfer_moves_money_and_writes_signed_ledger(client: TestClient):
    alice, alice_email = register_user(client, "ledger-alice")
    _, bob_email = register_user(client, "ledger-bob")
    alice_headers = login_headers(client, alice_email)
    bob_headers = login_headers(client, bob_email)

    sender = create_account(client, alice_headers)
    recipient = create_account(client, bob_headers)
    set_kyc_status(alice["id"])
    set_balance(sender["id"], "100.00")
    reference = f"TEST-{uuid.uuid4().hex[:12].upper()}"

    response = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "25.50",
            "reference": reference,
            "description": "Section 5 ledger test",
        },
        headers=alice_headers,
    )

    assert response.status_code == 200, response.text
    transfer = response.json()
    assert transfer["reference"] == reference
    assert transfer["amount"] == "25.50"
    assert transfer["from_balance"] == "74.50"
    assert transfer["to_balance"] == "25.50"
    assert transfer["status"] == "COMPLETED"

    outgoing_response = client.get(
        f"/accounts/{sender['id']}/transactions",
        headers=alice_headers,
    )
    incoming_response = client.get(
        f"/accounts/{recipient['id']}/transactions",
        headers=bob_headers,
    )
    assert outgoing_response.status_code == 200
    assert incoming_response.status_code == 200

    outgoing_json = outgoing_response.json()
    incoming_json = incoming_response.json()
    outgoing_items = outgoing_json["items"] if isinstance(outgoing_json, dict) else outgoing_json
    incoming_items = incoming_json["items"] if isinstance(incoming_json, dict) else incoming_json
    outgoing = {item["reference"]: item for item in outgoing_items}
    incoming = {item["reference"]: item for item in incoming_items}
    assert outgoing[f"{reference}-OUT"]["amount"] == "-25.50"
    assert outgoing[f"{reference}-OUT"]["transaction_type"] == "TRANSFER"
    assert outgoing[f"{reference}-OUT"]["status"] == "COMPLETED"
    assert outgoing[f"{reference}-OUT"]["counterparty_account_id"] == (
        recipient["id"]
    )
    assert incoming[f"{reference}-IN"]["amount"] == "25.50"
    assert incoming[f"{reference}-IN"]["counterparty_account_id"] == sender["id"]
    assert get_balance(sender["id"]) == Decimal("74.5000")
    assert get_balance(recipient["id"]) == Decimal("25.5000")

    duplicate = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "25.50",
            "reference": reference,
        },
        headers=alice_headers,
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["reference"] == reference
    assert duplicate.json()["outgoing_transaction_id"] == transfer["outgoing_transaction_id"]
    assert duplicate.json()["incoming_transaction_id"] == transfer["incoming_transaction_id"]
    assert get_balance(sender["id"]) == Decimal("74.5000")
    assert get_balance(recipient["id"]) == Decimal("25.5000")

    conflict = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "10.00",
            "reference": reference,
        },
        headers=alice_headers,
    )
    assert conflict.status_code == 409

    insufficient = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": sender["id"],
            "to_account_id": recipient["id"],
            "amount": "1000.00",
        },
        headers=alice_headers,
    )
    assert insufficient.status_code == 422
    assert insufficient.json()["detail"] == "Insufficient funds"


def test_transfer_rejects_currency_mismatch_and_self_transfer(client: TestClient):
    alice, alice_email = register_user(client, "multi-alice")
    alice_headers = login_headers(client, alice_email)
    usd_account = create_account(client, alice_headers, "USD")
    eur_account = create_account(client, alice_headers, "EUR")
    set_kyc_status(alice["id"])
    set_balance(usd_account["id"], "10.00")

    mismatch = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": usd_account["id"],
            "to_account_id": eur_account["id"],
            "amount": "1.00",
        },
        headers=alice_headers,
    )
    assert mismatch.status_code == 422
    assert mismatch.json()["detail"] == "Accounts must use the same currency"

    self_transfer = client.post(
        "/accounts/transfer",
        json={
            "from_account_id": usd_account["id"],
            "to_account_id": usd_account["id"],
            "amount": "1.00",
        },
        headers=alice_headers,
    )
    assert self_transfer.status_code == 422


def test_didit_webhook_verifies_kyc_and_is_idempotent(client: TestClient):
    user, email = register_user(client, "didit")
    headers = login_headers(client, email)
    payload = didit_payload(user["id"])
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature_headers = didit_headers(body)

    first = client.post(
        "/webhooks/didit",
        content=body,
        headers=signature_headers,
    )
    assert first.status_code == 200, first.text
    assert first.json() == {
        "received": True,
        "processed": True,
        "duplicate": False,
        "credited": False,
    }

    status_response = client.get("/kyc/status", headers=headers)
    assert status_response.status_code == 200
    assert status_response.json()["kyc_status"] == "VERIFIED"

    duplicate = client.post(
        "/webhooks/didit",
        content=body,
        headers=signature_headers,
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True

    invalid_signature = client.post(
        "/webhooks/didit",
        content=body,
        headers=didit_headers(body, secret="wrong-secret"),
    )
    assert invalid_signature.status_code == 401

    # Freshness must come from the signed body timestamp, not X-Timestamp.
    stale_payload = {**payload, "timestamp": int(time.time()) - 10000}
    stale_body = json.dumps(stale_payload, separators=(",", ":")).encode("utf-8")
    stale_timestamp = client.post(
        "/webhooks/didit",
        content=stale_body,
        headers=didit_headers(stale_body),
    )
    assert stale_timestamp.status_code == 401


def test_didit_webhook_accepts_v2_signature_and_api_alias(client: TestClient):
    user, email = register_user(client, "didit-v2")
    headers = login_headers(client, email)
    payload = didit_payload(user["id"])

    response = client.post(
        "/api/webhooks/didit",
        content=didit_canonical(payload),
        headers=didit_v2_headers(payload),
    )
    assert response.status_code == 200, response.text
    assert response.json()["processed"] is True
    assert response.json()["duplicate"] is False

    status_response = client.get("/kyc/status", headers=headers)
    assert status_response.json()["kyc_status"] == "VERIFIED"


def test_didit_webhook_v2_rejects_old_signed_body_with_fresh_header(
    client: TestClient,
):
    user, _ = register_user(client, "didit-replay")
    payload = didit_payload(user["id"])
    payload["timestamp"] = int(time.time()) - 10000
    headers = didit_v2_headers(payload)
    # The unsigned header looks fresh, but only the signed body timestamp counts.
    headers["X-Timestamp"] = str(int(time.time()))

    response = client.post(
        "/webhooks/didit",
        content=didit_canonical(payload),
        headers=headers,
    )
    assert response.status_code == 401


def test_didit_webhook_accepts_unicode_v2_canonical_form(client: TestClient):
    user, email = register_user(client, "didit-unicode")
    headers = login_headers(client, email)
    payload = didit_payload(user["id"])
    payload["metadata"] = {"user_id": user["id"], "name": "José Núñez"}

    response = client.post(
        "/webhooks/didit",
        content=didit_canonical(payload),
        headers=didit_v2_headers(payload),
    )
    assert response.status_code == 200, response.text
    assert client.get("/kyc/status", headers=headers).json()["kyc_status"] == (
        "VERIFIED"
    )


def test_didit_webhook_accepts_simple_signature_fallback(client: TestClient):
    user, email = register_user(client, "didit-simple")
    headers = login_headers(client, email)
    payload = didit_payload(user["id"])

    response = client.post(
        "/webhooks/didit",
        content=didit_canonical(payload),
        headers=didit_simple_headers(payload),
    )
    assert response.status_code == 200, response.text
    assert client.get("/kyc/status", headers=headers).json()["kyc_status"] == (
        "VERIFIED"
    )


def test_didit_webhook_acks_entity_and_transaction_events(
    client: TestClient,
):
    entity_payload = {
        "event_id": f"evt_{uuid.uuid4().hex}",
        "webhook_type": "user.status.updated",
        "timestamp": int(time.time()),
        "created_at": int(time.time()),
        "status": "FLAGGED",
        "previous_status": "ACTIVE",
        "vendor_data": str(uuid.uuid4()),
    }
    first = client.post(
        "/webhooks/didit",
        content=didit_canonical(entity_payload),
        headers=didit_v2_headers(entity_payload),
    )
    assert first.status_code == 200, first.text
    assert first.json()["processed"] is True
    assert first.json()["duplicate"] is False

    duplicate = client.post(
        "/webhooks/didit",
        content=didit_canonical(entity_payload),
        headers=didit_v2_headers(entity_payload),
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["duplicate"] is True

    transaction_payload = {
        "event_id": f"evt_{uuid.uuid4().hex}",
        "webhook_type": "transaction.created",
        "timestamp": int(time.time()),
        "created_at": int(time.time()),
        "status": "APPROVED",
        "transaction_id": str(uuid.uuid4()),
        "txn_id": "finance-0001",
        "amount": "1200.00",
        "currency": "PHP",
        "direction": "OUTBOUND",
    }
    txn = client.post(
        "/webhooks/didit",
        content=didit_canonical(transaction_payload),
        headers=didit_v2_headers(transaction_payload),
    )
    assert txn.status_code == 200, txn.text
    assert txn.json()["processed"] is True


def test_xendit_webhook_credits_php_deposit_once(client: TestClient):
    from app.models import LedgerTransaction, TransactionStatus, TransactionType

    user, email = register_user(client, "xendit")
    headers = login_headers(client, email)
    account = create_account(client, headers, "PHP")
    invoice_id = f"inv_{uuid.uuid4().hex}"
    deposit_reference = f"DEP-{uuid.uuid4().hex.upper()}"
    with SessionLocal() as db:
        db.add(
            LedgerTransaction(
                reference=deposit_reference,
                account_id=uuid.UUID(account["id"]),
                transaction_type=TransactionType.DEPOSIT,
                status=TransactionStatus.PENDING,
                amount=Decimal("25.00"),
                provider_reference=invoice_id,
            )
        )
        db.commit()
    payload = xendit_payload(
        invoice_id=invoice_id,
        deposit_reference=deposit_reference,
        account_id=account["id"],
        user_id=user["id"],
    )
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")

    first = client.post(
        "/webhooks/xendit",
        content=body,
        headers=xendit_headers(),
    )
    assert first.status_code == 200, first.text
    assert first.json() == {
        "received": True,
        "processed": True,
        "duplicate": False,
        "credited": True,
    }
    assert get_balance(account["id"]) == Decimal("25.0000")

    transactions = client.get(
        f"/accounts/{account['id']}/transactions",
        headers=headers,
    )
    assert transactions.status_code == 200
    tx_body = transactions.json()
    tx_items = tx_body["items"] if isinstance(tx_body, dict) else tx_body
    deposit_rows = [
        item for item in tx_items
        if item["reference"] == f"{deposit_reference}-IN"
    ]
    assert len(deposit_rows) == 1
    assert deposit_rows[0]["transaction_type"] == "DEPOSIT"
    assert deposit_rows[0]["amount"] == "25.00"
    assert deposit_rows[0]["balance_after"] == "25.00"

    # Double-entry invariant: paired clearing debit + user credit, same amount/reference.
    with SessionLocal() as db:
        from app.models import LedgerTransaction
        rows = (
            db.query(LedgerTransaction)
            .filter(LedgerTransaction.reference.in_([f"{deposit_reference}-OUT", f"{deposit_reference}-IN"]))
            .order_by(LedgerTransaction.reference.asc())
            .all()
        )
        assert len(rows) == 2
        by_ref = {row.reference: row for row in rows}
        out_row = by_ref[f"{deposit_reference}-OUT"]
        in_row = by_ref[f"{deposit_reference}-IN"]
        assert out_row.amount == Decimal("-25.0000")
        assert in_row.amount == Decimal("25.0000")
        assert out_row.account_id == in_row.counterparty_account_id
        assert in_row.account_id == out_row.counterparty_account_id
        assert out_row.status.value == "completed"
        assert in_row.status.value == "completed"
        assert out_row.transaction_type.value == "deposit"
        assert in_row.transaction_type.value == "deposit"
        clearing_account = db.get(BankAccount, out_row.account_id)
        assert clearing_account is not None and clearing_account.is_system_account is True


def test_xendit_mock_checkout_status_and_webhook(client: TestClient, monkeypatch):
    user, email = register_user(client, "xendit-mock")
    set_kyc_status(user["id"])
    headers = login_headers(client, email)
    account = create_account(client, headers, "PHP")

    monkeypatch.setattr(app_settings, "enable_dev_mocks", True)
    monkeypatch.setattr(app_settings, "xendit_secret_key", "")

    created = client.post(
        "/payments/checkout",
        json={"account_id": account["id"], "amount": "25.00"},
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["checkout_session_id"].startswith("inv_mock_")
    assert body["checkout_url"].startswith("https://mock.xendit.local/")
    assert body["reference_number"].startswith("DEP-")
    assert body["provider_status"] == "PENDING"
    assert body["paid"] is False

    status = client.get(
        f"/payments/checkout/{body['checkout_session_id']}",
        headers=headers,
    )
    assert status.status_code == 200, status.text
    assert status.json()["provider_status"] == "PENDING"
    assert status.json()["paid"] is False

    payload = xendit_payload(
        invoice_id=body["checkout_session_id"],
        deposit_reference=body["reference_number"],
        account_id=account["id"],
        user_id=user["id"],
    )
    webhook = client.post(
        "/webhooks/xendit",
        content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=xendit_headers(),
    )
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["credited"] is True
    assert get_balance(account["id"]) == Decimal("25.0000")

    repeat = client.post(
        "/webhooks/xendit",
        content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=xendit_headers(),
    )
    assert repeat.status_code == 200
    assert repeat.json()["duplicate"] is True
    assert get_balance(account["id"]) == Decimal("25.0000")

    paid_status = client.get(
        f"/payments/checkout/{body['checkout_session_id']}",
        headers=headers,
    )
    assert paid_status.status_code == 200
    assert paid_status.json()["provider_status"] == "PAID"
    assert paid_status.json()["paid"] is True

    topup = client.get(
        f"/payments/topup/{body['reference_number']}",
        headers=headers,
    )
    assert topup.status_code == 200
    assert topup.json()["credited"] is True


# -------------------- new core ops --------------------

def test_withdrawal_happy_path_is_double_entry_and_idempotent(client):
    from app.database import SessionLocal
    from app.models import LedgerTransaction
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, KycStatus, User
    # register+login user
    r = client.post("/auth/register", json={"email":"wd@example.com","full_name":"WD User","password":"Pass12345!"})
    assert r.status_code == 201
    login = client.post("/auth/login", json={"email":"wd@example.com","password":"Pass12345!"})
    token = login.json()["access_token"]
    h = {"Authorization": f"Bearer {token}"}
    # verify user directly and create funded account
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email=="wd@example.com"))
        user.kyc_status = KycStatus.VERIFIED
        acct = BankAccount(user_id=user.id, account_number="200000000001", currency="PHP", balance=Decimal("500.0000"), status=AccountStatus.ACTIVE)
        db.add_all([user, acct]); db.commit(); db.refresh(acct); acct_id=str(acct.id)
    payload = {"account_id": acct_id, "amount": "100.00", "idempotency_key":"wd-1", "description":"ATM"}
    r1 = client.post("/api/withdrawals", json=payload, headers=h)
    assert r1.status_code == 200, r1.text
    body1 = r1.json()
    assert body1["balance"] == "400.00"
    r2 = client.post("/api/withdrawals", json=payload, headers=h)
    assert r2.status_code == 200
    assert r2.json()["reference"] == body1["reference"]
    with SessionLocal() as db:
        acct = db.get(BankAccount, uuid.UUID(acct_id))
        assert acct.balance == Decimal("400.0000")
        rows = db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference.like(f"{body1['reference'][:60]}%"))).all()
        # two rows
        refs = {row.reference for row in rows}
        assert len(rows) == 2
        assert sum(Decimal(str(r.amount)) for r in rows) == Decimal("0.0000")


def test_withdrawal_rejects_frozen_or_unverified(client):
    from app.database import SessionLocal
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, KycStatus, User
    r = client.post("/auth/register", json={"email":"wd2@example.com","full_name":"WD2","password":"Pass12345!"})
    login = client.post("/auth/login", json={"email":"wd2@example.com","password":"Pass12345!"})
    token = login.json()["access_token"]
    h = {"Authorization": f"Bearer {token}"}
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email=="wd2@example.com"))
        acct = BankAccount(user_id=user.id, account_number="200000000002", currency="PHP", balance=Decimal("500.0000"), status=AccountStatus.ACTIVE)
        db.add_all([user, acct]); db.commit(); db.refresh(acct); acct_id=str(acct.id)
    # unverified
    r1 = client.post("/api/withdrawals", json={"account_id":acct_id,"amount":"10.00","idempotency_key":"w2"}, headers=h)
    assert r1.status_code == 403
    # verify but freeze
    with SessionLocal() as db:
        user = db.scalar(select(User).where(User.email=="wd2@example.com"))
        user.kyc_status = KycStatus.VERIFIED
        acct = db.get(BankAccount, uuid.UUID(acct_id))
        acct.status = AccountStatus.FROZEN
        db.add_all([user, acct]); db.commit()
    r2 = client.post("/api/withdrawals", json={"account_id":acct_id,"amount":"10.00","idempotency_key":"w3"}, headers=h)
    assert r2.status_code == 409


def test_refund_creates_reversing_entries_and_blocks_over_refund(client):
    from app.database import SessionLocal
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, KycStatus, User
    # setup two users
    for email, acct_no in [("ra@example.com","300000000001"), ("rb@example.com","300000000002")]:
        client.post("/auth/register", json={"email":email,"full_name":email,"password":"Pass12345!"})
    login = client.post("/auth/login", json={"email":"ra@example.com","password":"Pass12345!"})
    ha = {"Authorization": f"Bearer {login.json()['access_token']}"}
    loginb = client.post("/auth/login", json={"email":"rb@example.com","password":"Pass12345!"})
    with SessionLocal() as db:
        ua = db.scalar(select(User).where(User.email=="ra@example.com")); ua.kyc_status=KycStatus.VERIFIED
        ub = db.scalar(select(User).where(User.email=="rb@example.com")); ub.kyc_status=KycStatus.VERIFIED
        a = BankAccount(user_id=ua.id, account_number="300000000001", currency="PHP", balance=Decimal("100.0000"), status=AccountStatus.ACTIVE)
        b = BankAccount(user_id=ub.id, account_number="300000000002", currency="PHP", balance=Decimal("50.0000"), status=AccountStatus.ACTIVE)
        db.add_all([ua,ub,a,b]); db.commit(); db.refresh(a); db.refresh(b); aid=str(a.id); bid=str(b.id)
    tr = client.post("/accounts/transfer", json={"from_account_id":aid,"to_account_id":bid,"amount":"25.00","reference":"tx-ref-1"}, headers=ha)
    assert tr.status_code == 200, tr.text
    # refund
    rf = client.post("/api/transactions/tx-ref-1/refund", json={"idempotency_key":"r1"}, headers=ha)
    assert rf.status_code == 200, rf.text
    body = rf.json()
    assert body["amount"] == "25.00"
    # idempotent
    rf2 = client.post("/api/transactions/tx-ref-1/refund", json={"idempotency_key":"r1"}, headers=ha)
    assert rf2.status_code == 200
    assert rf2.json()["reference"] == body["reference"]
    # over-refund blocked
    rf3 = client.post("/api/transactions/tx-ref-1/refund", json={"idempotency_key":"r2"}, headers=ha)
    assert rf3.status_code in (409,422)
    with SessionLocal() as db:
        a = db.get(BankAccount, uuid.UUID(aid)); b = db.get(BankAccount, uuid.UUID(bid))
        assert a.balance == Decimal("100.0000")
        assert b.balance == Decimal("50.0000")


def test_account_freeze_unfreeze_close_guards(client):
    from app.database import SessionLocal
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, KycStatus, User
    r = client.post("/auth/register", json={"email":"fc@example.com","full_name":"FC","password":"Pass12345!"})
    login = client.post("/auth/login", json={"email":"fc@example.com","password":"Pass12345!"})
    h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.email=="fc@example.com")); u.kyc_status=KycStatus.VERIFIED
        a = BankAccount(user_id=u.id, account_number="400000000001", currency="PHP", balance=Decimal("0.0000"), status=AccountStatus.ACTIVE)
        b = BankAccount(user_id=u.id, account_number="400000000002", currency="PHP", balance=Decimal("10.0000"), status=AccountStatus.ACTIVE)
        db.add_all([u,a,b]); db.commit(); db.refresh(a); db.refresh(b); aid=str(a.id); bid=str(b.id)
    # freeze
    fr = client.post("/api/accounts/freeze", json={"account_id":aid}, headers=h)
    assert fr.status_code == 200
    assert fr.json()["status"] == "FROZEN"
    # frozen cannot withdraw
    wd = client.post("/api/withdrawals", json={"account_id":aid,"amount":"1.00","idempotency_key":"x1"}, headers=h)
    assert wd.status_code == 409
    # unfreeze
    uf = client.post("/api/accounts/unfreeze", json={"account_id":aid}, headers=h)
    assert uf.status_code == 200 and uf.json()["status"] == "ACTIVE"
    # close zero-balance ok
    cl = client.post("/api/accounts/close", json={"account_id":aid}, headers=h)
    assert cl.status_code == 200 and cl.json()["status"] == "CLOSED"
    # cannot close non-zero
    cl2 = client.post("/api/accounts/close", json={"account_id":bid}, headers=h)
    assert cl2.status_code == 409


def test_saved_recipients_crud_and_self_block(client):
    from app.database import SessionLocal
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, User
    client.post("/auth/register", json={"email":"rp@example.com","full_name":"RP","password":"Pass12345!"})
    login = client.post("/auth/login", json={"email":"rp@example.com","password":"Pass12345!"})
    h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    client.post("/auth/register", json={"email":"rp2@example.com","full_name":"RP2","password":"Pass12345!"})
    with SessionLocal() as db:
        u1 = db.scalar(select(User).where(User.email=="rp@example.com"))
        u2 = db.scalar(select(User).where(User.email=="rp2@example.com"))
        a1 = BankAccount(user_id=u1.id, account_number="500000000001", currency="PHP", balance=Decimal("0.0000"), status=AccountStatus.ACTIVE)
        a2 = BankAccount(user_id=u2.id, account_number="500000000002", currency="PHP", balance=Decimal("0.0000"), status=AccountStatus.ACTIVE)
        db.add_all([a1,a2]); db.commit()
    # self blocked
    bad = client.post("/api/recipients", json={"recipient_account_number":"500000000001","nickname":"me"}, headers=h)
    assert bad.status_code in (400,422)
    ok = client.post("/api/recipients", json={"recipient_account_number":"500000000002","nickname":"Friend"}, headers=h)
    assert ok.status_code == 201, ok.text
    rid = ok.json()["id"]
    ls = client.get("/api/recipients", headers=h)
    assert ls.status_code == 200 and len(ls.json()) == 1
    de = client.delete(f"/api/recipients/{rid}", headers=h)
    assert de.status_code == 200
    ls2 = client.get("/api/recipients", headers=h)
    assert ls2.status_code == 200 and ls2.json() == []


def test_statement_and_export_csv_json(client):
    from app.database import SessionLocal
    from sqlalchemy import select
    from app.models import AccountStatus, BankAccount, KycStatus, LedgerTransaction, TransactionStatus, TransactionType, User
    client.post("/auth/register", json={"email":"st@example.com","full_name":"ST","password":"Pass12345!"})
    login = client.post("/auth/login", json={"email":"st@example.com","password":"Pass12345!"})
    h = {"Authorization": f"Bearer {login.json()['access_token']}"}
    with SessionLocal() as db:
        u = db.scalar(select(User).where(User.email=="st@example.com")); u.kyc_status=KycStatus.VERIFIED
        a = BankAccount(user_id=u.id, account_number="600000000001", currency="PHP", balance=Decimal("100.0000"), status=AccountStatus.ACTIVE)
        db.add(u); db.add(a); db.commit(); db.refresh(a); aid=str(a.id)
        # add a ledger row
        t = LedgerTransaction(reference="ST-1-IN", account_id=a.id, transaction_type=TransactionType.DEPOSIT, status=TransactionStatus.COMPLETED, amount=Decimal("100.0000"), balance_after=Decimal("100.0000"), description="seed")
        db.add(t); db.commit()
    st = client.get(f"/api/statements?account_id={aid}", headers=h)
    assert st.status_code == 200, st.text
    body = st.json()
    assert body["closing_balance"] == "100.00"
    assert len(body["entries"]) == 1
    ex = client.get(f"/api/transactions/export?account_id={aid}&format=csv", headers=h)
    assert ex.status_code == 200
    assert "text/csv" in ex.headers.get("content-type","")
    assert "ST-1-IN" in ex.text
    exj = client.get(f"/api/transactions/export?account_id={aid}&format=json", headers=h)
    assert exj.status_code == 200
    assert exj.json()["entries"][0]["reference"] == "ST-1-IN"
