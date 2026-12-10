"""Add saved recipients and refund/withdrawal lifecycle constraints.

Revision ID: 0005_recipients_refunds_withdrawals
Revises: 0004_allow_negative_clearing_balance
Create Date: 2026-12-07 00:00:04
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0005_recipients_refunds_withdrawals"
down_revision = "0004_allow_negative_clearing_balance"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "saved_recipients",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("user_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("recipient_account_number", sa.String(length=32), nullable=False),
        sa.Column("nickname", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "recipient_account_number", name="uq_saved_recipients_user_account"),
    )
    op.create_index("ix_saved_recipients_user_id", "saved_recipients", ["user_id"], unique=False)

    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect != "sqlite":
        # widen/replace check constraints for enums stored as strings
        with op.batch_alter_table("ledger_transactions") as batch_op:
            batch_op.drop_constraint("ck_ledger_transactions_type", type_="check")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_type",
                "transaction_type IN ('deposit', 'withdrawal', 'transfer', 'fee', 'refund')",
            )
            batch_op.drop_constraint("ck_ledger_transactions_status", type_="check")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_status",
                "status IN ('pending', 'completed', 'failed', 'reversed')",
            )
    else:
        # SQLite: table rebuild needed to alter CHECK constraint; easiest to recreate constraint via batch copy.
        with op.batch_alter_table("ledger_transactions", recreate="always") as batch_op:
            # batch_alter recreate copies data and applies model/table args; constraints named below will be created.
            batch_op.create_check_constraint("ck_ledger_transactions_amount_nonzero", "amount <> 0")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_type",
                "transaction_type IN ('deposit', 'withdrawal', 'transfer', 'fee', 'refund')",
            )
            batch_op.create_check_constraint(
                "ck_ledger_transactions_status",
                "status IN ('pending', 'completed', 'failed', 'reversed')",
            )


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    if dialect != "sqlite":
        with op.batch_alter_table("ledger_transactions") as batch_op:
            batch_op.drop_constraint("ck_ledger_transactions_type", type_="check")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_type",
                "transaction_type IN ('deposit', 'withdrawal', 'transfer', 'fee')",
            )
            batch_op.drop_constraint("ck_ledger_transactions_status", type_="check")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_status",
                "status IN ('pending', 'completed', 'failed')",
            )
    else:
        with op.batch_alter_table("ledger_transactions", recreate="always") as batch_op:
            batch_op.create_check_constraint("ck_ledger_transactions_amount_nonzero", "amount <> 0")
            batch_op.create_check_constraint(
                "ck_ledger_transactions_type",
                "transaction_type IN ('deposit', 'withdrawal', 'transfer', 'fee')",
            )
            batch_op.create_check_constraint(
                "ck_ledger_transactions_status",
                "status IN ('pending', 'completed', 'failed')",
            )
    op.drop_index("ix_saved_recipients_user_id", table_name="saved_recipients")
    op.drop_table("saved_recipients")
