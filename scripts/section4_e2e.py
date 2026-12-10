from __future__ import annotations

import argparse
import os
import sqlite3
import uuid
from pathlib import Path

import httpx


def _env(name: str, default: str) -> str:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Section 4 API contract/E2E smoke test")
    parser.add_argument("--base-url", default=_env("SECTION4_BASE_URL", "http://127.0.0.1:8010"))
    parser.add_argument("--db-path", default=_env("SECTION4_DB_PATH", ""))
    parser.add_argument("--timeout", type=float, default=float(_env("SECTION4_TIMEOUT", "15")))
    parser.add_argument("--keep-db", action="store_true")
    return parser.parse_args()


def _resolve_db_path(arg: str) -> Path:
    if arg:
        return Path(arg)
    return Path(os.getenv("TMPDIR", "/tmp")) / f"section4_e2e_{uuid.uuid4().hex}.db"


def _seed_kyc_and_balances(db_path: Path, *, email: str, from_id: str, to_id: str) -> None:
    with sqlite3.connect(db_path) as connection:
        connection.execute("UPDATE users SET kyc_status = 'verified' WHERE email = ?", (email,))
        connection.execute("UPDATE bank_accounts SET balance = 10000000 WHERE id = ?", (from_id.replace("-", ""),))
        connection.execute("UPDATE bank_accounts SET balance = 0 WHERE id = ?", (to_id.replace("-", ""),))
        connection.commit()


def main() -> None:
    args = parse_args()
    db_path = _resolve_db_path(args.db_path)
    base_url = args.base_url.rstrip("/")
    email = f"mobile-e2e-{uuid.uuid4().hex[:8]}@example.com"
    password = "Password123!"
    full_name = "Mobile E2E Tester"

    with httpx.Client(base_url=base_url, timeout=args.timeout) as client:
        response = client.post("/auth/register", json={"email": email, "full_name": full_name, "password": password})
        response.raise_for_status()
        user = response.json()
        assert isinstance(user["id"], str), user
        assert user["kyc_status"] == "UNVERIFIED", user
        print("register:", user["id"], user["kyc_status"])

        response = client.post("/auth/login", json={"email": email, "password": password})
        response.raise_for_status()
        token_data = response.json()
        token = token_data["access_token"]
        assert isinstance(token_data["user"]["id"], str), token_data
        headers = {"Authorization": f"Bearer {token}"}
        print("login:", token_data["user"]["id"])

        response = client.get("/auth/me", headers=headers)
        response.raise_for_status()
        assert response.json()["id"] == user["id"]
        print("me: ok")

        account_ids = []
        for currency in ("PHP", "PHP"):
            response = client.post("/accounts", json={"currency": currency}, headers=headers)
            response.raise_for_status()
            account = response.json()
            assert isinstance(account["id"], str), account
            assert isinstance(account["user_id"], str), account
            assert isinstance(account["balance"], str), account
            account_ids.append(account["id"])
            print("account:", account["id"], account["currency"], account["balance"])

        response = client.get("/accounts", headers=headers)
        response.raise_for_status()
        accounts = response.json()
        assert len(accounts) == 2, accounts
        assert all(isinstance(item["id"], str) for item in accounts)
        print("accounts: ok")

        response = client.get("/kyc/status", headers=headers)
        response.raise_for_status()
        assert response.json()["kyc_status"] == "UNVERIFIED"
        print("kyc status: ok")

        transfer_payload = {
            "from_account_id": account_ids[0],
            "to_account_id": account_ids[1],
            "amount": "100.00",
            "reference": f"MOBILE-E2E-{uuid.uuid4().hex[:6]}",
            "description": "Mobile E2E transfer",
        }
        response = client.post("/accounts/transfer", json=transfer_payload, headers=headers)
        assert response.status_code == 403, (response.status_code, response.text)
        print("transfer pre-kyc: 403")

        if not db_path.exists():
            raise SystemExit(
                f"DB not found at {db_path}. Run against a local sqlite test DB and pass --db-path (or SECTION4_DB_PATH)."
            )
        _seed_kyc_and_balances(db_path, email=email, from_id=account_ids[0], to_id=account_ids[1])

        response = client.post("/accounts/transfer", json=transfer_payload, headers=headers)
        if response.status_code >= 400:
            print("transfer post-kyc error:", response.status_code, response.text)
        response.raise_for_status()
        transfer = response.json()
        for key in ("reference", "from_account_id", "to_account_id", "amount", "from_balance", "to_balance", "outgoing_transaction_id", "incoming_transaction_id"):
            assert key in transfer, (key, transfer)
        assert transfer["amount"] == "100.00", transfer
        assert transfer["from_balance"] == "900.00", transfer
        assert transfer["to_balance"] == "100.00", transfer
        assert isinstance(transfer["from_account_id"], str), transfer
        assert isinstance(transfer["to_account_id"], str), transfer
        print("transfer: ok", transfer["reference"])

        response = client.get(f"/accounts/{account_ids[0]}/transactions", headers=headers)
        response.raise_for_status()
        outgoing = response.json()
        assert len(outgoing) == 1, outgoing
        assert outgoing[0]["amount"] == "-100.00", outgoing
        assert outgoing[0]["transaction_type"] == "TRANSFER", outgoing

        response = client.get(f"/accounts/{account_ids[1]}/transactions", headers=headers)
        response.raise_for_status()
        incoming = response.json()
        assert len(incoming) == 1, incoming
        assert incoming[0]["amount"] == "100.00", incoming
        assert incoming[0]["transaction_type"] == "TRANSFER", incoming
        print("transaction signs: ok")

    if not args.keep_db and args.db_path == "":
        # only remove temp-generated path
        try:
            db_path.unlink(missing_ok=True)
        except Exception:
            pass

    print("SECTION 4 API CONTRACT TEST PASSED")


if __name__ == "__main__":
    main()
