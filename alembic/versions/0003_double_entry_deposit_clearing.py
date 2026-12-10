"""Double-entry deposit clearing account support.

Revision ID: 0003_double_entry_deposit_clearing
Revises: 0002_security_webhook_policy
Create Date: 2026-12-07 00:00:02
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003_double_entry_deposit_clearing"
down_revision = "0002_security_webhook_policy"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("bank_accounts") as batch_op:
        batch_op.add_column(
            sa.Column(
                "is_system_account",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("bank_accounts") as batch_op:
        batch_op.drop_column("is_system_account")
