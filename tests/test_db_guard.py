from __future__ import annotations

import pytest

from tests.db_guard import assert_safe_test_database


def test_guard_rejects_when_environment_missing(monkeypatch):
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with pytest.raises(RuntimeError, match="ENVIRONMENT=test"):
        assert_safe_test_database("sqlite:///./bank_test.db")


@pytest.mark.parametrize("env", ["development", "production", "dev", ""])
def test_guard_rejects_non_test_environment_even_for_test_db(monkeypatch, env):
    monkeypatch.setenv("ENVIRONMENT", env)
    with pytest.raises(RuntimeError, match="ENVIRONMENT=test"):
        assert_safe_test_database("postgresql+psycopg://user:pass@localhost:5432/bank_test")


@pytest.mark.parametrize(
    "db_url",
    [
        "postgresql+psycopg://user:pass@localhost:5432/bank_system",
        "postgresql://user:pass@localhost:5432/postgres",
        "mssql+pyodbc://sa:pass@localhost:1433/master?driver=ODBC+Driver+18+for+SQL+Server",
        "sqlite:///./bank.db",
    ],
)
def test_guard_rejects_non_test_database_names(monkeypatch, db_url):
    monkeypatch.setenv("ENVIRONMENT", "test")
    with pytest.raises(RuntimeError, match=r"ending with '_test' or '_ci'"):
        assert_safe_test_database(db_url)


@pytest.mark.parametrize(
    "db_url",
    [
        "postgresql+psycopg://user:pass@localhost:5432/bank_test",
        "postgresql://user:pass@localhost:5432/bank_ci",
        "mssql+pyodbc://sa:pass@localhost:1433/bank_test?driver=ODBC+Driver+18+for+SQL+Server",
        "sqlite:///:memory:",
        "sqlite://",
    ],
)
def test_guard_allows_safe_test_databases(monkeypatch, db_url):
    monkeypatch.setenv("ENVIRONMENT", "test")
    assert_safe_test_database(db_url)
