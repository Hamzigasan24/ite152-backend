from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def test_privacy_policy_is_public_html_with_required_topics():
    response = TestClient(app).get("/privacy-policy")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    for term in ("Didit", "kyc_status", "Xendit", "PayMongo", "DEP-", "retention", "Contact"):
        assert term in response.text


def test_policy_shows_the_configured_contact_and_webhook_window(monkeypatch):
    monkeypatch.setattr(settings, "privacy_contact_email", "privacy@school.example")
    monkeypatch.setattr(settings, "webhook_retention_days", 45)

    response = TestClient(app).get("/privacy-policy")

    assert response.status_code == 200
    assert 'href="mailto:privacy@school.example"' in response.text
    assert "45 days" in response.text
