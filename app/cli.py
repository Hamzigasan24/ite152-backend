from __future__ import annotations

import argparse
import os
import sys
import uuid
from decimal import Decimal

from sqlalchemy import select


def _bootstrap_env(*, database_url: str | None = None) -> None:
    # verify-local runs against a safe local/test DB; use test env for DB guard.
    os.environ.setdefault("ENVIRONMENT", "test")
    os.environ.setdefault("ENABLE_DEV_MOCKS", "true")
    os.environ.setdefault("SECRET_KEY", "dev-only-insecure-secret-change-me")
    if database_url:
        os.environ["DATABASE_URL"] = database_url


def verify_local(database_url: str | None = None) -> int:
    db_url = database_url or os.environ.get("DATABASE_URL") or "sqlite:///./local_demo_test.db"
    _bootstrap_env(database_url=db_url)

    from app.config import ensure_dev_mock_allowed, get_settings
    from tests.db_guard import assert_safe_test_database

    # Force reload-safe settings usage
    get_settings.cache_clear()  # type: ignore[attr-defined]
    settings = get_settings()
    if settings.environment.strip().lower() == "production":
        print("ERROR: verify-local is blocked in production")
        return 2
    if not settings.enable_dev_mocks:
        # allow explicit local command in dev/test by enabling mock mode
        os.environ["ENABLE_DEV_MOCKS"] = "true"
        get_settings.cache_clear()  # type: ignore[attr-defined]
        settings = get_settings()

    try:
        ensure_dev_mock_allowed(settings)
    except Exception as exc:
        print(f"ERROR: {exc}")
        return 2

    assert_safe_test_database(settings.database_url)

    # Migrate/init schema cleanly (non-destructive create for sqlite demo).
    from app.database import Base, SessionLocal, engine
    import app.models  # noqa: F401

    Base.metadata.create_all(bind=engine)

    from fastapi.testclient import TestClient
    from app.main import app
    from app.models import BankAccount, KycStatus, LedgerTransaction, TransactionStatus, TransactionType, User
    from app.services.dev_mock_service import DEMO_PASSWORD, seed_demo_accounts, mock_set_kyc_status, mock_settle_topup
    from app.services import ledger_service

    report: list[str] = []
    ok = True

    def step(name: str, fn):
        nonlocal ok
        try:
            result = fn()
            report.append(f"[PASS] {name}{': ' + result if result else ''}")
            return result
        except Exception as exc:
            ok = False
            report.append(f"[FAIL] {name}: {exc}")
            return None

    with TestClient(app) as client:
        def do_seed():
            with SessionLocal() as db:
                accounts = seed_demo_accounts(db)
            return f"alice={accounts.get('alice.demo@example.com')} bob={accounts.get('bob.demo@example.com')}"
        step("seed demo accounts (idempotent)", do_seed)
        step("seed demo accounts again (idempotent)", do_seed)

        email = f"verify-{uuid.uuid4().hex[:8]}@example.com"
        password = "VerifyPass123!"

        def do_register():
            r = client.post("/auth/register", json={"email": email, "full_name": "Verify User", "password": password})
            assert r.status_code == 201, r.text
            return "201"
        step("register", do_register)

        token = {}
        def do_login():
            r = client.post("/auth/login", json={"email": email, "password": password})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body.get("access_token")
            assert body.get("refresh_token")
            token["h"] = {"Authorization": f"Bearer {body['access_token']}"}
            token["user_id"] = body["user"]["id"]
            return "token+refresh issued"
        step("login", do_login)

        def do_kyc():
            # mock KYC session + verify via dev mock service
            r = client.post("/kyc/session", headers=token["h"])
            assert r.status_code == 201, r.text
            with SessionLocal() as db:
                user = db.get(User, uuid.UUID(token["user_id"]))
                assert user is not None
                mock_set_kyc_status(user, KycStatus.VERIFIED, db)
            r2 = client.get("/kyc/status", headers=token["h"])
            assert r2.status_code == 200
            assert r2.json()["kyc_status"] == "VERIFIED"
            return "VERIFIED"
        step("mock Didit KYC verification", do_kyc)

        acct = {}
        def do_account():
            r = client.post("/accounts", headers=token["h"], json={"currency": "PHP"})
            assert r.status_code == 201, r.text
            acct.update(r.json())
            return acct["account_number"]
        step("create PHP account", do_account)

        topup = {}
        def do_topup():
            r = client.post("/payments/checkout", headers=token["h"], json={"account_id": acct["id"], "amount": "500.00", "description": "Demo topup"})
            assert r.status_code == 201, r.text
            topup.update(r.json())
            with SessionLocal() as db:
                mock_settle_topup(topup["reference_number"], db)
            status = client.get(f"/api/payments/topup/{topup['reference_number']}", headers=token["h"])
            assert status.status_code == 200, status.text
            body = status.json()
            assert body["credited"] is True
            assert body["status"] == "COMPLETED"
            return f"credited ref={topup['reference_number']}"
        step("mock Xendit top-up settlement", do_topup)

        def do_ledger_check():
            with SessionLocal() as db:
                account = db.get(BankAccount, uuid.UUID(acct["id"]))
                assert account is not None
                assert account.balance == Decimal("500.0000")
                rows = db.scalars(select(LedgerTransaction).where(LedgerTransaction.reference.in_([f"{topup['reference_number']}-IN", f"{topup['reference_number']}-OUT"]))).all()
                assert len(rows) == 2
                amounts = sorted([ledger_service.quantize_money(r.amount) for r in rows])
                assert amounts == [Decimal("-500.00"), Decimal("500.00")]
            return "double-entry balanced, balance=500.00"
        step("double-entry ledger/balance check", do_ledger_check)

        def do_transfer():
            # transfer to seeded bob demo
            with SessionLocal() as db:
                bob = db.scalar(select(User).where(User.email == "bob.demo@example.com"))
                assert bob is not None
                bob_acct = db.scalar(select(BankAccount).where(BankAccount.user_id == bob.id, BankAccount.currency == "PHP", BankAccount.is_system_account == False))  # noqa: E712
                assert bob_acct is not None
                bob_before = bob_acct.balance
                bob_number = bob_acct.account_number
            r = client.post("/accounts/transfer", headers=token["h"], json={"from_account_id": acct["id"], "to_account_number": bob_number, "amount": "125.00", "reference": f"DEMO-{uuid.uuid4().hex[:8].upper()}"})
            assert r.status_code == 200, r.text
            body = r.json()
            assert Decimal(str(body["from_balance"])) == Decimal("375.00")
            with SessionLocal() as db:
                bob_acct2 = db.scalar(select(BankAccount).where(BankAccount.account_number == bob_number))
                assert bob_acct2 is not None
                assert bob_acct2.balance == bob_before + Decimal("125.0000")
            return "125.00 PHP transferred to Bob demo"
        step("P2P transfer between demo accounts", do_transfer)

    print("\n=== Local Demo Verification ===")
    for line in report:
        print(line)
    print(f"RESULT: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    p_verify = sub.add_parser("verify-local", help="Run offline local demo verification")
    p_verify.add_argument("--database-url", default=None, help="Safe test database URL (defaults to sqlite:///./local_demo_test.db)")
    args = parser.parse_args(argv)

    if args.command == "verify-local":
        return verify_local(database_url=args.database_url)
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
