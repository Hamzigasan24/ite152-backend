from fastapi.testclient import TestClient

from app.config import settings
from app.main import app


def test_terms_are_public_html_with_project_rules_and_contact(monkeypatch):
    monkeypatch.setattr(settings, "privacy_contact_email", "project@school.example")

    response = TestClient(app).get("/terms")

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/html; charset=utf-8"
    assert 'href="mailto:project@school.example"' in response.text
    assert 'href="/privacy-policy"' in response.text
    for topic in ("academic", "ACTIVE", "FROZEN", "CLOSED", "Didit", "Xendit", "PayMongo", "refunds", "Acceptable use", "Limitation of liability"):
        assert topic in response.text
