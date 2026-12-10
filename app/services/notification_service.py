from __future__ import annotations
import uuid
from sqlalchemy.orm import Session
from app.models.notification import Notification

def notify(db: Session, *, user_id: uuid.UUID, title: str, body: str, category: str = "GENERAL") -> Notification:
    n = Notification(user_id=user_id, title=title[:120], body=body[:512], category=category[:32].upper())
    db.add(n)
    db.flush()
    return n
