from __future__ import annotations

import os
from pathlib import Path

from sqlalchemy.engine.url import make_url


def assert_safe_test_database(database_url: str | None) -> None:
    env = (os.environ.get("ENVIRONMENT") or "").strip().lower()
    if env != "test":
        raise RuntimeError(
            "Destructive test database operations require ENVIRONMENT=test "
            f"(got {os.environ.get('ENVIRONMENT')!r})."
        )

    if not database_url or not str(database_url).strip():
        raise RuntimeError("Destructive test database operations require a non-empty database URL.")

    url = make_url(str(database_url))
    backend = (url.get_backend_name() or "").lower()
    database = url.database

    if backend == "sqlite" and database in (None, "", ":memory:"):
        return

    db_name = (database or "").strip()
    normalized = Path(db_name).name.lower() if db_name else ""
    stem = Path(normalized).stem
    if (
        normalized.endswith("_test")
        or normalized.endswith("_ci")
        or stem.endswith("_test")
        or stem.endswith("_ci")
    ):
        return

    raise RuntimeError(
        "Refusing destructive test database operation on "
        f"{database!r} (backend={backend!r}). Only in-memory SQLite or database "
        "names ending with '_test' or '_ci' are permitted when ENVIRONMENT=test."
    )
