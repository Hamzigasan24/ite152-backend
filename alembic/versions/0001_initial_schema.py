"""Initial core schema (users, bank_accounts, ledger_transactions, webhook_events).

Revision ID: 0001_initial_schema
Revises: 
Create Date: 2026-12-07 00:00:00
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=False),
        sa.Column("full_name", sa.Unicode(length=255), nullable=False),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("kyc_status", sa.String(length=20), nullable=False, server_default=sa.text("'unverified'")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("kyc_status IN ('unverified', 'pending', 'verified', 'rejected')", name="ck_users_kyc_status"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email", name="uq_users_email"),
    )
    op.create_index("ix_users_email", "users", ["email"], unique=True)

    op.create_table(
        "bank_accounts",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("account_number", sa.String(length=12), nullable=False),
        sa.Column("currency", sa.String(length=3), nullable=False, server_default=sa.text("'PHP'")),
        sa.Column("balance", sa.Numeric(precision=18, scale=4), nullable=False, server_default=sa.text("0")),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'active'")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("balance >= 0", name="ck_bank_accounts_balance_nonnegative"),
        sa.CheckConstraint("length(account_number) = 12", name="ck_bank_accounts_account_number_length"),
        sa.CheckConstraint("status IN ('active', 'frozen', 'closed')", name="ck_bank_accounts_status"),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("account_number", name="uq_bank_accounts_account_number"),
    )
    op.create_index("ix_bank_accounts_account_number", "bank_accounts", ["account_number"], unique=True)
    op.create_index("ix_bank_accounts_user_id", "bank_accounts", ["user_id"], unique=False)

    op.create_table(
        "ledger_transactions",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
        sa.Column("reference", sa.String(length=64), nullable=False),
        sa.Column("account_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("counterparty_account_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("transaction_type", sa.String(length=20), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("amount", sa.Numeric(precision=18, scale=4), nullable=False),
        sa.Column("balance_after", sa.Numeric(precision=18, scale=4), nullable=True),
        sa.Column("description", sa.Unicode(length=512), nullable=True),
        sa.Column("provider_reference", sa.String(length=128), nullable=True),
        sa.Column("external_url", sa.Unicode(length=1024), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount <> 0", name="ck_ledger_transactions_amount_nonzero"),
        sa.CheckConstraint("status IN ('pending', 'completed', 'failed')", name="ck_ledger_transactions_status"),
        sa.CheckConstraint("transaction_type IN ('deposit', 'withdrawal', 'transfer', 'fee')", name="ck_ledger_transactions_type"),
        sa.ForeignKeyConstraint(["account_id"], ["bank_accounts.id"]),
        sa.ForeignKeyConstraint(["counterparty_account_id"], ["bank_accounts.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("reference", name="uq_ledger_transactions_reference"),
    )
    op.create_index("ix_ledger_transactions_account_id", "ledger_transactions", ["account_id"], unique=False)
    op.create_index("ix_ledger_transactions_counterparty_account_id", "ledger_transactions", ["counterparty_account_id"], unique=False)
    op.create_index("ix_ledger_transactions_reference", "ledger_transactions", ["reference"], unique=True)
    op.create_index("ix_ledger_transactions_account_created_at", "ledger_transactions", ["account_id", "created_at"], unique=False)
    op.create_index("ix_ledger_transactions_provider_reference", "ledger_transactions", ["provider_reference"], unique=False)

    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
        sa.Column("scope", sa.String(length=50), nullable=False),
        sa.Column("actor_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope", "actor_id", "idempotency_key", name="uq_idempotency_scope_actor_key"),
    )
    op.create_index("ix_idempotency_records_actor_id", "idempotency_records", ["actor_id"], unique=False)

    op.create_table(
        "webhook_events",
        sa.Column("id", sa.BigInteger().with_variant(sa.Integer(), "sqlite"), autoincrement=True, nullable=False),
        sa.Column("provider", sa.String(length=50), nullable=False, server_default=sa.text("'internal'")),
        sa.Column("provider_event_id", sa.String(length=128), nullable=False),
        sa.Column("event_type", sa.String(length=100), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("processed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("provider", "provider_event_id", name="uq_webhook_events_provider_event"),
    )
    op.create_index("ix_webhook_events_processed_received_at", "webhook_events", ["processed", "received_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_webhook_events_processed_received_at", table_name="webhook_events")
    op.drop_table("webhook_events")
    op.drop_index("ix_idempotency_records_actor_id", table_name="idempotency_records")
    op.drop_table("idempotency_records")
    op.drop_index("ix_ledger_transactions_provider_reference", table_name="ledger_transactions")
    op.drop_index("ix_ledger_transactions_account_created_at", table_name="ledger_transactions")
    op.drop_index("ix_ledger_transactions_reference", table_name="ledger_transactions")
    op.drop_index("ix_ledger_transactions_counterparty_account_id", table_name="ledger_transactions")
    op.drop_index("ix_ledger_transactions_account_id", table_name="ledger_transactions")
    op.drop_table("ledger_transactions")
    op.drop_index("ix_bank_accounts_user_id", table_name="bank_accounts")
    op.drop_index("ix_bank_accounts_account_number", table_name="bank_accounts")
    op.drop_table("bank_accounts")
    op.drop_index("ix_users_email", table_name="users")
    op.drop_table("users")
