from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from importlib import import_module

from sqlalchemy import BigInteger, DateTime, Numeric, create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker
from sqlalchemy.pool import StaticPool
from sqlalchemy.types import TypeDecorator

from app.config import settings

MONEY_SCALE = 4
MONEY_QUANTUM = Decimal("0.0001")
MONEY_FACTOR = 10**MONEY_SCALE
SQLITE_INT64_MIN = -(2**63)
SQLITE_INT64_MAX = 2**63 - 1


class Base(DeclarativeBase):
    pass


class Money(TypeDecorator):
    """Exact monetary value: NUMERIC(18,4) natively, scaled BIGINT on SQLite."""

    impl = Numeric(18, 4)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(BigInteger())
        return dialect.type_descriptor(Numeric(18, 4))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        amount = Decimal(str(value)).quantize(
            MONEY_QUANTUM,
            rounding=ROUND_HALF_UP,
        )
        if dialect.name == "sqlite":
            scaled = int(amount * MONEY_FACTOR)
            if scaled < SQLITE_INT64_MIN or scaled > SQLITE_INT64_MAX:
                raise ValueError(
                    "monetary value exceeds SQLite exact-integer storage range"
                )
            return scaled
        return amount

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if dialect.name == "sqlite":
            return (Decimal(int(value)) / MONEY_FACTOR).quantize(MONEY_QUANTUM)
        return Decimal(str(value)).quantize(MONEY_QUANTUM)

    @property
    def python_type(self):
        return Decimal


class UTCDateTime(TypeDecorator):
    """Stores UTC and always returns timezone-aware UTC datetimes."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name == "sqlite":
            return dialect.type_descriptor(DateTime(timezone=False))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        if dialect.name == "sqlite":
            return value.replace(tzinfo=None)
        return value

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


def _build_engine_kwargs() -> dict:
    url = settings.database_url
    kwargs: dict = {
        "echo": settings.sql_echo,
        "pool_pre_ping": True,
        "future": True,
    }
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
    else:
        kwargs.update(
            pool_size=settings.db_pool_size,
            max_overflow=settings.db_max_overflow,
            pool_recycle=settings.db_pool_recycle_seconds,
        )
    return kwargs


engine: Engine = create_engine(settings.database_url, **_build_engine_kwargs())


@event.listens_for(engine, "connect")
def _configure_sqlite(dbapi_connection, connection_record) -> None:
    if engine.dialect.name != "sqlite":
        return
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=5000")
        if ":memory:" not in settings.database_url:
            cursor.execute("PRAGMA journal_mode=WAL")
    finally:
        cursor.close()


SessionLocal = sessionmaker(
    bind=engine,
    class_=Session,
    autoflush=False,
    expire_on_commit=False,
    autocommit=False,
)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def init_db() -> None:
    """Non-destructive schema bootstrap.

    Primary workflow: run `alembic upgrade head` before starting the API.
    For local dev/test SQLite convenience this creates missing tables without
    dropping existing data.
    """
    import_module("app.models")
    Base.metadata.create_all(bind=engine)
    _ensure_sqlite_compat_columns()


def create_db_and_tables() -> None:
    """Backward-compatible alias for non-destructive init_db()."""
    init_db()


def _ensure_sqlite_compat_columns() -> None:
    if engine.dialect.name != "sqlite":
        return
    with engine.begin() as connection:
        columns = {
            row[1]
            for row in connection.exec_driver_sql(
                "PRAGMA table_info(ledger_transactions)"
            ).fetchall()
        }
        if "provider_reference" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE ledger_transactions "
                "ADD COLUMN provider_reference VARCHAR(128)"
            )
        if "external_url" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE ledger_transactions "
                "ADD COLUMN external_url VARCHAR(1024)"
            )
