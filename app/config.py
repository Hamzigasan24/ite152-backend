from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import re

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BACKEND_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = "ITE 152.1 Bank System"
    environment: str = "development"
    debug: bool = False

    database_url: str = "sqlite:///./bank.db"
    sql_echo: bool = False
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_recycle_seconds: int = 1800

    secret_key: str = "dev-only-insecure-secret-change-me"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = Field(default=15, ge=1, le=10080)
    refresh_token_expire_days: int = Field(default=7, ge=1, le=90)
    login_rate_limit_window_seconds: int = Field(default=300, ge=1, le=3600)
    login_rate_limit_max_attempts: int = Field(default=10, ge=1, le=1000)
    login_lockout_threshold: int = Field(default=5, ge=1, le=100)
    login_lockout_minutes: int = Field(default=15, ge=1, le=1440)
    enforce_https: bool = False
    webhook_retention_days: int = Field(default=30, ge=1, le=3650)
    privacy_contact_email: str = ""
    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
    )

    didit_api_key: str = ""
    didit_workflow_id: str = ""
    didit_webhook_secret: str = ""
    didit_base_url: str = "https://verification.didit.me"
    didit_callback_url: str = ""

    xendit_secret_key: str = ""
    xendit_callback_token: str = ""
    xendit_base_url: str = "https://api.xendit.co"
    xendit_success_url: str = "http://localhost:3000/payments/success"
    xendit_failure_url: str = "http://localhost:3000/payments/cancel"
    xendit_invoice_duration_seconds: int = Field(default=86400, ge=60)

    @field_validator("xendit_success_url", "xendit_failure_url")
    @classmethod
    def _reject_loopback_redirect_urls(cls, value: str, info: any) -> str:
        """Reject localhost/127.0.0.1 redirect URLs when Xendit is configured."""
        stripped = value.strip()
        if not stripped:
            return stripped
        # Check for loopback hosts (localhost, 127.0.0.1, [::1])
        lower = stripped.lower()
        if any(
            lower.startswith(prefix)
            for prefix in ("http://localhost:", "https://localhost:",
                           "http://127.0.0.1:", "https://127.0.0.1:",
                           "http://[::1]:", "https://[::1]:")
        ):
            raise ValueError(
                f"{info.field_name}: loopback redirect URLs are not allowed. "
                "Use an HTTPS URL reachable from the client (e.g. ngrok or production domain)."
            )
        # Also reject bare host without scheme that could be loopback
        host_part = lower.split("/")[2] if "/" in lower else ""
        if host_part in ("localhost", "127.0.0.1", "::1"):
            raise ValueError(
                f"{info.field_name}: loopback redirect URLs are not allowed. "
                "Use an HTTPS URL reachable from the client (e.g. ngrok or production domain)."
            )
        return stripped

    gateway_timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    gateway_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    webhook_timestamp_tolerance_seconds: int = Field(
        default=300,
        ge=30,
        le=3600,
    )

    enable_dev_mocks: bool = False
    metrics_auth_token: str = ""
    theme_mode: str = "light"  # "light" or "dark"

    @field_validator("database_url")
    @classmethod
    def _select_driver(cls, value: str) -> str:
        value = value.strip()
        if value.startswith("postgres://"):
            return "postgresql+psycopg://" + value.removeprefix("postgres://")
        if value.startswith("postgresql://"):
            return "postgresql+psycopg://" + value.removeprefix("postgresql://")
        if value.startswith("mssql://"):
            return "mssql+pyodbc://" + value.removeprefix("mssql://")
        return value

    @model_validator(mode="after")
    def _require_production_secret(self) -> "Settings":
        if (
            self.environment.lower() not in {"development", "test"}
            and self.secret_key == "dev-only-insecure-secret-change-me"
        ):
            raise ValueError(
                "SECRET_KEY must be set to a strong value outside development/test"
            )
        if self.environment.strip().lower() == "production" and self.enable_dev_mocks:
            raise ValueError("ENABLE_DEV_MOCKS must be false in production")
        return self


def ensure_dev_mock_allowed(settings_obj: Settings | None = None) -> None:
    cfg = settings_obj or settings
    env = cfg.environment.strip().lower()
    if env == "production":
        raise PermissionError("Dev mock/seed mode is blocked in production")
    if env not in {"development", "test"}:
        raise PermissionError("Dev mock/seed mode is only allowed in development/test")
    if not cfg.enable_dev_mocks:
        raise PermissionError("Dev mock/seed mode is disabled (set ENABLE_DEV_MOCKS=true)")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
