from __future__ import annotations

import os

from app.config import settings
from app.database import SessionLocal
from app.services.webhook_redaction import purge_expired_webhook_events


def main() -> int:
    days = int(os.getenv("WEBHOOK_RETENTION_DAYS", str(settings.webhook_retention_days)))
    with SessionLocal() as db:
        deleted = purge_expired_webhook_events(db, days)
    print(f"deleted={deleted}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
