from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.main import app
from app.models import User, WebhookEvent
from app.services.rate_limit_service import login_rate_limiter, reset_rate_limiter
from app.services.webhook_redaction import purge_expired_webhook_events


@pytest.fixture(scope="session")
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture(autouse=True)
def clean_db():
    reset_rate_limiter()
    settings.login_rate_limit_max_attempts = 100
    settings.login_lockout_threshold = 5
    settings.login_lockout_minutes = 15
    with engine.begin() as conn:
        for table in reversed(Base.metadata.sorted_tables):
            conn.execute(table.delete())
    yield
    reset_rate_limiter()


def _register_login(client: TestClient, prefix: str = "sec"):
    email = f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"
    password = "Secur3Pass!"
    r = client.post("/auth/register", json={"email": email, "full_name": "Sec User", "password": password})
    assert r.status_code == 201, r.text
    login = client.post("/auth/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    return email, password, login.json()


def test_refresh_rotation_reuse_detection_and_logout_revocation(client: TestClient):
    _, _, tokens = _register_login(client, "refresh")
    old_refresh = tokens["refresh_token"]
    old_access = tokens["access_token"]
    assert old_refresh
    assert old_access

    refreshed = client.post("/auth/refresh", json={"refresh_token": old_refresh})
    assert refreshed.status_code == 200, refreshed.text
    data = refreshed.json()
    assert data["access_token"] != old_access
    assert data["refresh_token"] != old_refresh

    reuse = client.post("/auth/refresh", json={"refresh_token": old_refresh})
    assert reuse.status_code == 401
    assert "reuse" in reuse.json()["detail"].lower()

    reused_new = client.post("/auth/refresh", json={"refresh_token": data["refresh_token"]})
    assert reused_new.status_code == 401

    _, _, tokens2 = _register_login(client, "logout")
    logout = client.post("/auth/logout", json={"refresh_token": tokens2["refresh_token"]})
    assert logout.status_code == 200
    assert logout.json()["revoked"] is True
    after = client.post("/auth/refresh", json={"refresh_token": tokens2["refresh_token"]})
    assert after.status_code == 401


def test_login_rate_limiting_returns_429(client: TestClient):
    email, password, _ = _register_login(client, "ratelimit")
    settings.login_rate_limit_max_attempts = 2
    settings.login_lockout_threshold = 100

    r1 = client.post("/auth/login", json={"email": email, "password": "wrong-pass"})
    assert r1.status_code == 401
    r2 = client.post("/auth/login", json={"email": email, "password": "wrong-pass"})
    assert r2.status_code in (401, 429)

    limited = client.post("/auth/login", json={"email": email, "password": password})
    assert limited.status_code == 429
    assert "Retry-After" in limited.headers


def test_account_lockout_after_repeated_failures(client: TestClient):
    email, password, _ = _register_login(client, "lockout")
    settings.login_rate_limit_max_attempts = 100
    settings.login_lockout_threshold = 3
    settings.login_lockout_minutes = 15

    last = None
    for _ in range(3):
        last = client.post("/auth/login", json={"email": email, "password": "wrong-pass"})
    assert last is not None
    assert last.status_code in (401, 423)

    locked = client.post("/auth/login", json={"email": email, "password": password})
    assert locked.status_code == 423
    assert "Retry-After" in locked.headers

    with SessionLocal() as db:
        user = db.query(User).filter(User.email == email).first()
        assert user is not None
        user.locked_until = datetime.now(timezone.utc) - timedelta(seconds=1)
        user.failed_login_attempts = 0
        db.add(user)
        db.commit()

    ok = client.post("/auth/login", json={"email": email, "password": password})
    assert ok.status_code == 200


def test_webhook_pii_redaction_and_retention_cleanup(client: TestClient):
    from app.controllers import kyc_controller
    from app.services import didit_service

    raw_payload = {
        "event_id": f"evt_{uuid.uuid4().hex}",
        "webhook_type": "status.updated",
        "session_id": str(uuid.uuid4()),
        "status": "Approved",
        "vendor_data": str(uuid.uuid4()),
        "email": "person@example.com",
        "full_name": "Secret Person",
        "document_number": "ID-12345",
        "selfie": "base64data",
    }
    raw = json.dumps(raw_payload).encode("utf-8")

    real_verify = didit_service.verify_webhook_signature
    didit_service.verify_webhook_signature = lambda *a, **k: None
    try:
        resp = kyc_controller.handle_didit_webhook(raw, "sig", "ts")
    finally:
        didit_service.verify_webhook_signature = real_verify
    assert resp.received is True

    with SessionLocal() as db:
        event = db.query(WebhookEvent).filter(WebhookEvent.provider == "didit").first()
        assert event is not None
        assert event.payload_hash
        summary = event.redacted_summary
        dumped = json.dumps(summary).lower()
        assert "person@example.com" not in dumped
        assert "secret person" not in dumped
        assert "id-12345" not in dumped
        assert "base64data" not in dumped

        event.received_at = datetime.now(timezone.utc) - timedelta(days=40)
        db.add(event)
        db.commit()
        deleted = purge_expired_webhook_events(db, 30)
        assert deleted == 1
        assert db.query(WebhookEvent).count() == 0
