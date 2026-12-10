import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.config import settings
from app.main import app


@pytest.mark.parametrize("environment", ["production", "staging"])
@pytest.mark.parametrize("method,path", [("GET", "/terms"), ("HEAD", "/terms"), ("POST", "/auth/login")])
def test_nonlocal_environments_reject_plain_http(monkeypatch, environment, method, path):
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "enforce_https", False)

    response = TestClient(app).request(method, path, follow_redirects=False)

    assert response.status_code == 400
    assert "strict-transport-security" not in response.headers
    if method != "HEAD":
        assert response.json() == {"detail": "HTTPS is required"}


@pytest.mark.parametrize("environment", ["development", "test"])
def test_local_environments_allow_plain_http_by_default(monkeypatch, environment):
    monkeypatch.setattr(settings, "environment", environment)
    monkeypatch.setattr(settings, "enforce_https", False)

    response = TestClient(app).get("/terms")

    assert response.status_code == 200
    assert "strict-transport-security" not in response.headers


def test_local_environment_can_opt_in_to_https(monkeypatch):
    monkeypatch.setattr(settings, "environment", "development")
    monkeypatch.setattr(settings, "enforce_https", True)

    assert TestClient(app).get("/terms").status_code == 400


def test_direct_https_gets_security_headers(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")

    response = TestClient(app, base_url="https://bank.test").get("/terms")

    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_forwarded_scheme_is_honored_only_from_trusted_proxy(monkeypatch):
    monkeypatch.setattr(settings, "environment", "production")
    proxied_app = ProxyHeadersMiddleware(app, trusted_hosts="127.0.0.1")
    headers = {"X-Forwarded-Proto": "https"}

    accepted = TestClient(proxied_app, client=("127.0.0.1", 1234)).get("/terms", headers=headers)
    rejected = TestClient(proxied_app, client=("192.0.2.10", 1234)).get("/terms", headers=headers)

    assert accepted.status_code == 200
    assert "strict-transport-security" in accepted.headers
    assert rejected.status_code == 400
