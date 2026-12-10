from __future__ import annotations

import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.database import engine, SessionLocal


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    retry_after_seconds: int = 0


# Ensure the rate_limit_events table exists (idempotent)
def _ensure_rate_limit_table() -> None:
    with engine.connect() as conn:
        conn.execute(
            text(
                "CREATE TABLE IF NOT EXISTS rate_limit_events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "key TEXT NOT NULL, "
                "event_at INTEGER NOT NULL, "
                "expires_at INTEGER NOT NULL"
                ")"
            )
        )
        conn.commit()


# Database‑backed rate limit check
def _check_rate_limit_db(key: str, *, limit: int, window_seconds: int) -> RateLimitDecision:
    _ensure_rate_limit_table()

    db: Session = SessionLocal()
    try:
        now = int(time.time())
        cutoff = now - window_seconds

        # Prune stale rows (older than window + 1s margin)
        db.execute(
            text("DELETE FROM rate_limit_events WHERE expires_at < :cutoff"),
            {"cutoff": cutoff},
        )
        db.commit()

        # Count events for this key within the window
        count = db.execute(
            text("SELECT COUNT(*) FROM rate_limit_events WHERE key = :key AND event_at >= :cutoff"),
            {"key": key, "cutoff": cutoff},
        ).scalar_one()

        if count >= limit:
            # compute retry_after from the oldest event at or after cutoff
            oldest = db.execute(
                text(
                    "SELECT event_at FROM rate_limit_events WHERE key = :key AND event_at >= :cutoff ORDER BY event_at ASC LIMIT 1"
                ),
                {"key": key, "cutoff": cutoff},
            ).fetchone()
            if oldest:
                retry_after = max(1, int(oldest[0] - now + window_seconds + 1))
            else:
                retry_after = 1
            return RateLimitDecision(False, retry_after)

        # Record new event (store as integer unix timestamp)
        db.execute(
            text(
                "INSERT INTO rate_limit_events (key, event_at, expires_at) VALUES (:key, :event_at, :expires_at)"
            ),
            {
                "key": key,
                "event_at": now,
                "expires_at": now + window_seconds + 1,
            },
        )
        db.commit()

        return RateLimitDecision(True, 0)
    finally:
        db.close()


# In‑memory fallback (used when DB is unavailable)
_inmemory_limiter: defaultdict | None = None
_inmemory_lock = threading.Lock()


def _init_inmemory() -> defaultdict:
    global _inmemory_limiter
    if _inmemory_limiter is None:
        _inmemory_limiter = defaultdict(deque)
    return _inmemory_limiter


def _check_rate_limit_inmemory(key: str, *, limit: int, window_seconds: int) -> RateLimitDecision:
    """Fallback in‑memory sliding‑window check (thread‑safe)."""
    now = int(time.time())
    cutoff = now - window_seconds
    with _inmemory_lock:
        events = _inmemory_limiter[key]
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= limit:
            retry_after = max(1, int(window_seconds - (now - events[0]) + 0.999))
            return RateLimitDecision(False, retry_after)
        events.append(now)
        return RateLimitDecision(True, 0)


# Public API
def reset_rate_limiter() -> None:
    _ensure_rate_limit_table()
    with engine.connect() as conn:
        conn.execute(text("DELETE FROM rate_limit_events"))
        conn.commit()

    global _inmemory_limiter
    with _inmemory_lock:
        _inmemory_limiter = None  # type: ignore[assignment]


login_rate_limiter = _check_rate_limit_db  # type: ignore[assignment]