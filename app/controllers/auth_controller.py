from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import (
    create_access_token,
    get_active_refresh_token,
    hash_password,
    hash_refresh_token,
    issue_refresh_token,
    revoke_refresh_token,
    revoke_user_refresh_tokens,
    verify_password,
)
from app.config import settings
from app.models import RefreshToken, User
from app.services.audit_service import record_audit_event
from app.services.rate_limit_service import login_rate_limiter, reset_rate_limiter
from app.views.auth_view import (
    LoginRequest,
    LogoutRequest,
    RefreshRequest,
    RegisterRequest,
    TokenResponse,
    UserResponse,
)


def _invalid_credentials() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid email or password",
        headers={"WWW-Authenticate": "Bearer"},
    )


def _locked_error(until: datetime) -> HTTPException:
    retry_after = max(1, int((until - datetime.now(timezone.utc)).total_seconds()))
    return HTTPException(
        status_code=status.HTTP_423_LOCKED,
        detail="Account is temporarily locked due to repeated failed login attempts",
        headers={"Retry-After": str(retry_after)},
    )


def _rate_limited_error(retry_after: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail="Too many attempts. Please try again later.",
        headers={"Retry-After": str(max(1, retry_after))},
    )


def _client_ip(request: Request | None) -> str:
    """Extract client IP, respecting reverse proxies (X-Forwarded-For).

    ngrok and most trusted proxies set X-Forwarded-For with the real IP first.
    Fallback to request.client.host when no proxy header is present.
    """
    if request is None or request.client is None or not request.client.host:
        return "unknown"
    # Check X-Forwarded-For (comma-separated, first untrusted entry is the client)
    xff = request.headers.get("X-Forwarded-For")
    if xff:
        # Take the leftmost IP as the original client; strip whitespace
        return xff.split(",")[0].strip()
    return request.client.host


def _enforce_rate_limit(key: str, *, limit: int, window_seconds: int) -> None:
    """Raise HTTP 429 if *key* exceeded *limit* within *window_seconds*."""
    decision = login_rate_limiter(key, limit=limit, window_seconds=window_seconds)
    if not decision.allowed:
        raise _rate_limited_error(decision.retry_after_seconds)


def _issue_tokens(user: User, db: Session) -> TokenResponse:
    refresh_token = issue_refresh_token(db, user)
    access_token = create_access_token(user.id)
    db.commit()
    db.refresh(user)
    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.access_token_expire_minutes * 60,
        user=UserResponse.model_validate(user),
    )


def _authenticate(
    email: str,
    password: str,
    db: Session,
    request: Request | None = None,
) -> User:
    normalized_email = email.strip().lower()

    # Rate limiting for login (and now also for registration)
    ip = _client_ip(request)
    rate_key = f"auth:ip:{ip}:email:{normalized_email}"
    _enforce_rate_limit(
        rate_key,
        limit=settings.login_rate_limit_max_attempts,
        window_seconds=settings.login_rate_limit_window_seconds,
    )

    user = db.scalar(select(User).where(User.email == normalized_email))

    if user is None:
        verify_password(password, None)
        raise _invalid_credentials()

    now = datetime.now(timezone.utc)
    if user.locked_until is not None and user.locked_until > now:
        record_audit_event(db, action="auth.login.locked", resource_type="user", resource_id=user.id, details={"reason": "locked"})
        db.commit()
        raise _locked_error(user.locked_until)

    if not verify_password(password, user.password_hash):
        user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
        locked = False
        if user.failed_login_attempts >= settings.login_lockout_threshold:
            user.locked_until = now + timedelta(minutes=settings.login_lockout_minutes)
            user.failed_login_attempts = 0
            locked = True
        db.add(user)
        record_audit_event(
            db,
            action="auth.login.lockout" if locked else "auth.login.failed",
            resource_type="user",
            resource_id=user.id,
            details={"locked": locked},
        )
        db.commit()
        if locked and user.locked_until is not None and user.locked_until > now:
            raise _locked_error(user.locked_until)
        raise _invalid_credentials()

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is disabled",
        )

    user.failed_login_attempts = 0
    user.locked_until = None
    db.add(user)
    db.flush()
    record_audit_event(db, action="auth.login.success", resource_type="user", resource_id=user.id, actor_user_id=user.id)
    return user


def register(payload: RegisterRequest, db: Session, request: Request | None = None) -> UserResponse:
    email = str(payload.email).strip().lower()

    # ── Rate limit registration by IP ───────────────────────────────────────
    ip = _client_ip(request)
    reg_key = f"register:ip:{ip}:email:{email}"
    _enforce_rate_limit(
        reg_key,
        limit=settings.login_rate_limit_max_attempts,
        window_seconds=settings.login_rate_limit_window_seconds,
    )

    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email is already registered",
        )

    user = User(
        email=email,
        full_name=payload.full_name,
        password_hash=hash_password(payload.password),
    )
    db.add(user)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Email is already registered",
        ) from exc

    db.refresh(user)
    return UserResponse.model_validate(user)


def login(payload: LoginRequest, db: Session, request: Request | None = None) -> TokenResponse:
    user = _authenticate(str(payload.email), payload.password, db, request)
    return _issue_tokens(user, db)


def login_form(
    form: OAuth2PasswordRequestForm,
    db: Session,
    request: Request | None = None,
) -> TokenResponse:
    user = _authenticate(form.username, form.password, db, request)
    return _issue_tokens(user, db)


def refresh_tokens(payload: RefreshRequest, db: Session) -> TokenResponse:
    token_hash = hash_refresh_token(payload.refresh_token)
    record = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    now = datetime.now(timezone.utc)

    if record is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid refresh token")

    if record.revoked_at is not None:
        revoke_user_refresh_tokens(db, record.user_id)
        record_audit_event(db, action="auth.refresh.reuse_detected", resource_type="user", resource_id=record.user_id, actor_user_id=record.user_id)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token reuse detected")

    if record.expires_at <= now:
        revoke_refresh_token(record)
        db.add(record)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Refresh token expired")

    user = db.get(User, record.user_id)
    if user is None or not user.is_active:
        revoke_refresh_token(record)
        db.add(record)
        db.commit()
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User is inactive or does not exist")

    revoke_refresh_token(record)
    db.add(record)
    new_refresh = issue_refresh_token(db, user)
    access_token = create_access_token(user.id)
    record_audit_event(db, action="auth.refresh.rotate", resource_type="user", resource_id=user.id, actor_user_id=user.id)
    db.commit()
    db.refresh(user)
    return TokenResponse(
        access_token=access_token,
        refresh_token=new_refresh,
        expires_in=settings.access_token_expire_minutes * 60,
        user=UserResponse.model_validate(user),
    )


def logout(payload: LogoutRequest, db: Session) -> dict[str, bool]:
    token_hash = hash_refresh_token(payload.refresh_token)
    record = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    if record is not None and record.revoked_at is None:
        revoke_refresh_token(record)
        db.add(record)
        record_audit_event(db, action="auth.logout", resource_type="user", resource_id=record.user_id, actor_user_id=record.user_id)
        db.commit()
    return {"revoked": True}


def me(current_user: User) -> UserResponse:
    return UserResponse.model_validate(current_user)