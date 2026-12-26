"""Add nullable dispatch and receipt accounting columns to transfers (Phase 13B-1).

Revision ID: 0003_transfer_dispatch_accounting
Revises: 0002_transfer_approval
Create Date: 2026-12-25
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003_transfer_dispatch_accounting"
down_revision: Union[str, None] = "0002_transfer_approval"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add nullable physical dispatch/receipt columns without fabricating historical values."""
    with op.batch_alter_table("transfers") as batch_op:
        batch_op.add_column(sa.Column("shipped_qty", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("dispatched_at", sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column("received_qty", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("received_at", sa.String(length=40), nullable=True))


def downgrade() -> None:
    """Drop dispatch/receipt accounting columns only when no CANCELLED rows or accounting history exist."""
    bind = op.get_bind()
    cancelled_count = int(
        bind.execute(
            sa.text("SELECT COUNT(*) FROM transfers WHERE status = 'CANCELLED'")
        ).scalar_one()
    )
    accounting_count = int(
        bind.execute(
            sa.text(
                """
                SELECT COUNT(*) FROM transfers
                WHERE shipped_qty IS NOT NULL
                   OR dispatched_at IS NOT NULL
                   OR received_qty IS NOT NULL
                   OR received_at IS NOT NULL
                """
            )
        ).scalar_one()
    )
    if cancelled_count > 0 or accounting_count > 0:
        raise RuntimeError(
            "Refusing to downgrade migration 0003_transfer_dispatch_accounting: "
            f"found {cancelled_count} row(s) with status='CANCELLED' and "
            f"{accounting_count} row(s) with non-NULL dispatch/receipt accounting fields "
            "(shipped_qty, dispatched_at, received_qty, received_at). "
            "Dropping these columns would lose transfer status compatibility or accounting history. "
            "Take a verified backup and perform explicit, audited remediation before retrying downgrade, "
            "or roll forward instead."
        )
    with op.batch_alter_table("transfers") as batch_op:
        batch_op.drop_column("received_at")
        batch_op.drop_column("received_qty")
        batch_op.drop_column("dispatched_at")
        batch_op.drop_column("shipped_qty")
