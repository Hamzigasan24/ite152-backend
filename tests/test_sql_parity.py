from __future__ import annotations

import os
import re
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from tests.db_guard import assert_safe_test_database

ROOT = Path(__file__).resolve().parents[1]
TSQL_PATH = ROOT / "sql" / "schema_tsql.sql"
PG_PATH = ROOT / "sql" / "schema_postgres.sql"


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_tsql_schema_has_required_structures_and_reference_framing():
    sql = _read(TSQL_PATH)
    lower = sql.lower()

    assert "reference" in lower
    assert "sqlalchemy" in lower
    assert "dbo.users" in lower
    assert "dbo.bank_accounts" in lower
    assert "dbo.ledger_transactions" in lower
    assert "dbo.webhook_events" in lower

    for table in ["bank_accounts", "ledger_transactions"]:
        assert re.search(rf"create\s+table\s+dbo\.{table}", sql, re.IGNORECASE)

    assert "DECIMAL(18,2)" in sql.upper().replace(" ", "")
    assert "ck_bank_accounts_balance_nonnegative" in lower
    assert "balance >= 0" in lower
    assert "is_system_account" in lower
    assert "ck_ledger_transactions_amount_nonzero" in lower
    assert "amount <> 0" in lower

    assert "sp_ExecuteInternalTransfer" in sql
    assert "BEGIN TRANSACTION" in sql.upper()
    assert "COMMIT" in sql.upper() or "COMMIT TRANSACTION" in sql.upper()
    assert "ROLLBACK" in sql.upper()
    assert "VERIFIED" in sql


def test_postgres_schema_has_required_structures_and_reference_framing():
    sql = _read(PG_PATH)
    lower = sql.lower()
    assert "reference" in lower
    assert "sqlalchemy" in lower
    assert "create table if not exists users" in lower
    assert "create table if not exists bank_accounts" in lower
    assert "create table if not exists ledger_transactions" in lower
    assert "create table if not exists webhook_events" in lower
    assert "numeric(18,2)" in lower.replace(" ", "")
    assert "balance >= 0" in lower
    assert "is_system_account" in lower
    assert "amount <> 0" in lower
    assert "create or replace function transfer_funds" in lower
    assert "kyc" in lower


def _postgres_url() -> str | None:
    url = os.getenv("POSTGRES_TEST_URL") or os.getenv("TEST_DATABASE_URL")
    if not url:
        return None
    if url.startswith("postgres://") or url.startswith("postgresql"):
        return url
    return None


def _exec_sql_script(conn, sql: str) -> None:
    statements = []
    buff = []
    in_dollar = False
    i = 0
    while i < len(sql):
        if sql.startswith("$$", i):
            in_dollar = not in_dollar
            buff.append("$$")
            i += 2
            continue
        char = sql[i]
        if char == ";" and not in_dollar:
            statement = "".join(buff).strip()
            if statement:
                statements.append(statement)
            buff = []
        else:
            buff.append(char)
        i += 1
    tail = "".join(buff).strip()
    if tail:
        statements.append(tail)
    for statement in statements:
        upper = statement.upper()
        if upper in {"BEGIN", "COMMIT"}:
            continue
        conn.exec_driver_sql(statement)


@pytest.mark.skipif(_postgres_url() is None, reason="PostgreSQL test database not configured")
def test_postgres_reference_schema_and_native_transfer_routine():
    url = _postgres_url()
    assert url is not None
    assert_safe_test_database(url)
    engine = create_engine(url, future=True)
    sql = _read(PG_PATH)
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        _exec_sql_script(conn, sql)

    with engine.begin() as conn:
        conn.execute(text(
            """
            INSERT INTO users (email, full_name, password_hash, kyc_status, is_active)
            VALUES ('a@example.com','Alice','hash','verified',TRUE),
                   ('b@example.com','Bob','hash','verified',TRUE)
            """
        ))
        alice = conn.execute(text("SELECT id FROM users WHERE email='a@example.com'")).scalar_one()
        bob = conn.execute(text("SELECT id FROM users WHERE email='b@example.com'")).scalar_one()
        conn.execute(text(
            """
            INSERT INTO bank_accounts (user_id, account_number, currency, balance, status)
            VALUES (:a,'100000000001','USD',100.00,'active'),
                   (:b,'100000000002','USD',0.00,'active')
            """
        ), {"a": alice, "b": bob})
        from_id = conn.execute(text("SELECT id FROM bank_accounts WHERE account_number='100000000001'")).scalar_one()
        to_id = conn.execute(text("SELECT id FROM bank_accounts WHERE account_number='100000000002'")).scalar_one()
        row = conn.execute(text(
            """
            SELECT * FROM transfer_funds(:from_id, :to_id, 25.00, 'REF-0001', 'test', :sender)
            """
        ), {"from_id": from_id, "to_id": to_id, "sender": alice}).mappings().one()
        assert row["success"] is True
        assert str(row["transfer_reference"]) == "REF-0001"
        balances = conn.execute(text(
            "SELECT account_number, balance FROM bank_accounts ORDER BY account_number"
        )).all()
        assert [(r[0], float(r[1])) for r in balances] == [("100000000001", 75.0), ("100000000002", 25.0)]
        ledger = conn.execute(text(
            "SELECT reference, amount, balance_after FROM ledger_transactions ORDER BY reference"
        )).all()
        assert [(r[0], float(r[1]), float(r[2])) for r in ledger] == [
            ("REF-0001-IN", 25.0, 25.0),
            ("REF-0001-OUT", -25.0, 75.0),
        ]
