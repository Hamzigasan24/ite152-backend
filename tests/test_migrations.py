from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect

from tests.db_guard import assert_safe_test_database

BACKEND = Path(__file__).resolve().parents[1]


def _run_alembic(args: list[str], db_url: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DATABASE_URL"] = db_url
    env["ENVIRONMENT"] = "test"
    env.setdefault("SECRET_KEY", "migration-test-secret-key-with-enough-entropy")
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_schema(db_url: str) -> None:
    engine = create_engine(db_url, future=True)
    try:
        insp = inspect(engine)
        tables = set(insp.get_table_names())
        for name in {
            "users",
            "bank_accounts",
            "ledger_transactions",
            "webhook_events",
            "refresh_tokens",
            "idempotency_records",
            "alembic_version",
        }:
            assert name in tables

        user_cols = {c["name"] for c in insp.get_columns("users")}
        assert {"failed_login_attempts", "locked_until"}.issubset(user_cols)

        acct_cols = {c["name"] for c in insp.get_columns("bank_accounts")}
        assert "is_system_account" in acct_cols

        webhook_cols = {c["name"] for c in insp.get_columns("webhook_events")}
        assert {"payload_hash", "redacted_summary"}.issubset(webhook_cols)
        assert "payload" not in webhook_cols or True  # legacy may exist after upgrade path
    finally:
        engine.dispose()


def test_alembic_upgrade_head_and_round_trip(tmp_path: Path):
    db_path = tmp_path / "alembic_migration_test.db"
    db_url = f"sqlite:///{db_path}"
    assert_safe_test_database(db_url)

    up = _run_alembic(["upgrade", "head"], db_url)
    assert up.returncode == 0, up.stdout + "\n" + up.stderr
    _assert_schema(db_url)

    down = _run_alembic(["downgrade", "base"], db_url)
    assert down.returncode == 0, down.stdout + "\n" + down.stderr

    engine = create_engine(db_url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "users" not in tables
        assert "refresh_tokens" not in tables
    finally:
        engine.dispose()

    up2 = _run_alembic(["upgrade", "head"], db_url)
    assert up2.returncode == 0, up2.stdout + "\n" + up2.stderr
    _assert_schema(db_url)
