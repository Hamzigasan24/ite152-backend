from html import escape
from pathlib import Path
from string import Template
from urllib.parse import quote

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.config import settings

router = APIRouter(tags=["public"])
_templates = Path(__file__).resolve().parents[1] / "templates"
_policy_template = Template((_templates / "privacy_policy.html").read_text(encoding="utf-8"))
_terms_template = Template((_templates / "terms.html").read_text(encoding="utf-8"))


def _project_contact() -> str:
    email = settings.privacy_contact_email.strip()
    if email:
        address = quote(email, safe="@")
        return f'<a href="mailto:{address}">{escape(email)}</a>'
    return (
        "Contact the project maintainer or course instructor through your course channel. "
        "The placeholder address privacy@example.com is not monitored."
    )


@router.get("/privacy-policy", response_class=HTMLResponse)
def privacy_policy() -> HTMLResponse:
    return HTMLResponse(
        _policy_template.substitute(
            privacy_contact=_project_contact(),
            webhook_retention_days=settings.webhook_retention_days,
        )
    )


@router.get("/terms", response_class=HTMLResponse)
def terms() -> HTMLResponse:
    return HTMLResponse(_terms_template.substitute(project_contact=_project_contact()))
