"""Add human approval metadata and status index to transfers (Phase 8 / D4).

Revision ID: 0002_transfer_approval
Revises: 0001_initial_cloud_state
Create Date: 2026-12-23
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_transfer_approval"
down_revision: Union[str, None] = "0001_initial_cloud_state"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("transfers") as batch_op:
        batch_op.add_column(sa.Column("decided_by", sa.String(length=120), nullable=True))
        batch_op.add_column(sa.Column("decided_at", sa.String(length=40), nullable=True))
        batch_op.add_column(sa.Column("decision_note", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("expires_after_day", sa.Integer(), nullable=True))
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default="APPROVED",
        )
        batch_op.create_index("ix_transfers_status", ["status"])

    # Normalize any legacy pre-Phase-8 PENDING rows to APPROVED (Decision A3).
    op.execute(sa.text("UPDATE transfers SET status = 'APPROVED' WHERE status = 'PENDING'"))


def downgrade() -> None:
    op.execute(sa.text("UPDATE transfers SET status = 'PENDING' WHERE status = 'APPROVED'"))

    with op.batch_alter_table("transfers") as batch_op:
        batch_op.drop_index("ix_transfers_status")
        batch_op.alter_column(
            "status",
            existing_type=sa.String(length=32),
            nullable=False,
            server_default="PENDING",
        )
        batch_op.drop_column("expires_after_day")
        batch_op.drop_column("decision_note")
        batch_op.drop_column("decided_at")
        batch_op.drop_column("decided_by")
