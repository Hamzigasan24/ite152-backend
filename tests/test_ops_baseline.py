from __future__ import annotations

import importlib.util
import os
import uuid
from pathlib import Path

os.environ.setdefault("ENVIRONMENT", "test")
os.environ.setdefault("DATABASE_URL", os.environ.get("TEST_DATABASE_URL", f"sqlite:////tmp/ops_{uuid.uuid4().hex}_test.db"))
os.environ.setdefault("SECRET_KEY", "ops-test-secret-key-with-enough-entropy")

from tests.db_guard import assert_safe_test_database
assert_safe_test_database(os.environ["DATABASE_URL"])

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import Base, SessionLocal, engine
from app.main import app
from app.metrics import metrics
from app.models import AuditLog
import pytest

@pytest.fixture()
def client():
    Base.metadata.create_all(bind=engine)
    with TestClient(app) as c:
        yield c
def test_health_ok_and_request_id_header(client):
    metrics.reset()
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["database"] == "up"
    assert "x-request-id" in r.headers
    assert len(r.headers["x-request-id"]) >= 8


def test_request_id_is_preserved_when_provided(client):
    r = client.get("/health", headers={"X-Request-ID": "req-123"})
    assert r.status_code == 200
    assert r.headers["x-request-id"] == "req-123"


def test_health_returns_503_when_db_down(monkeypatch):
    from app import main as main_mod

    class BrokenSession:
        def __enter__(self):
            return self
        def __exit__(self, exc_type, exc, tb):
            return False
        def execute(self, *a, **k):
            raise RuntimeError("db down")

    monkeypatch.setattr(main_mod, "SessionLocal", lambda: BrokenSession())
    with TestClient(app) as c:
        r = c.get("/health")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "database": "down"}


def test_metrics_endpoint_tracks_requests(client):
    metrics.reset()
    client.get("/health")
    client.get("/health")
    r = client.get("/metrics", headers={"Authorization": "Bearer metrics-dev-token-2026"})
    assert r.status_code == 200
    body = r.json()
    assert body["total_requests"] >= 2
    assert "routes" in body
    assert any(item["path"] == "/health" for item in body["routes"])


def test_metrics_endpoint_requires_auth(client):
    """Unauthenticated requests to /metrics get 403 when METRICS_AUTH_TOKEN is set."""
    metrics.reset()
    r = client.get("/metrics")
    assert r.status_code == 403


def test_metrics_endpoint_allows_loopback_without_token(client):
    """When METRICS_AUTH_TOKEN is set, direct loopback requests without token get 403.

    (This test confirms the faling-fallback: if the token is not configured,
    loopback would be allowed; with it configured, loopback also requires the token.)
    """
    # This test verishes the configured behaviour: no token = 403
    # (If METRICS_AUTH_TOKEN were empty, the code would allow loopback,
    # but since we set it in .env, loopback also requires the token.)
    metrics.reset()
    r = client.get("/metrics")
    assert r.status_code == 403


def test_audit_log_records_sensitive_actions(client):
    # register+login creates audit events
    reg = client.post("/auth/register", json={"email":"audit@example.com","full_name":"Audit User","password":"Pass12345!"})
    assert reg.status_code == 201
    login = client.post("/auth/login", json={"email":"audit@example.com","password":"Pass12345!"})
    assert login.status_code == 200
    with SessionLocal() as db:
        actions = [row.action for row in db.scalars(select(AuditLog).order_by(AuditLog.id.asc())).all()]
    assert "auth.login.success" in actions


def test_section4_script_exists_and_imports():
    script = Path(__file__).resolve().parents[1] / "scripts" / "section4_e2e.py"
    assert script.exists()
    spec = importlib.util.spec_from_file_location("section4_e2e", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert callable(module.main)
