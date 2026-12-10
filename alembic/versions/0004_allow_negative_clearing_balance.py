"""Allow system clearing account to carry negative balance.

Revision ID: 0004_allow_negative_clearing_balance
Revises: 0003_double_entry_deposit_clearing
Create Date: 2026-12-07 00:00:03
"""
from __future__ import annotations

from alembic import op

revision = "0004_allow_negative_clearing_balance"
down_revision = "0003_double_entry_deposit_clearing"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bank_accounts") as batch_op:
        batch_op.drop_constraint("ck_bank_accounts_balance_nonnegative", type_="check")
        batch_op.create_check_constraint(
            "ck_bank_accounts_balance_nonnegative",
            "balance >= 0 OR is_system_account",
        )


def downgrade() -> None:
    with op.batch_alter_table("bank_accounts") as batch_op:
        batch_op.drop_constraint("ck_bank_accounts_balance_nonnegative", type_="check")
        batch_op.create_check_constraint(
            "ck_bank_accounts_balance_nonnegative",
            "balance >= 0",
        )
