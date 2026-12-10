from __future__ import annotations
import uuid
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.orm import Session
from app.models import Notification, User
from app.views.account_view import NotificationResponse

def list_notifications(current_user: User, db: Session, limit: int = 50) -> list[NotificationResponse]:
    rows = db.scalars(select(Notification).where(Notification.user_id==current_user.id).order_by(Notification.created_at.desc(), Notification.id.desc()).limit(limit)).all()
    return [NotificationResponse(id=r.id,title=r.title,body=r.body,category=r.category,is_read=r.is_read,created_at=r.created_at) for r in rows]

def mark_read(notification_id: int, current_user: User, db: Session) -> dict:
    row = db.scalar(select(Notification).where(Notification.id==notification_id, Notification.user_id==current_user.id))
    if row is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    row.is_read = True
    db.add(row); db.commit(); return {"ok": True}

def mark_all_read(current_user: User, db: Session) -> dict:
    rows = db.scalars(select(Notification).where(Notification.user_id==current_user.id, Notification.is_read==False)).all()  # noqa: E712
    for r in rows: r.is_read=True; db.add(r)
    db.commit(); return {"ok": True, "count": len(rows)}
