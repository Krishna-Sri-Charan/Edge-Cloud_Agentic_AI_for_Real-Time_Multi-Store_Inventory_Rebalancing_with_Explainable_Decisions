"""Add delivery_acknowledgements table for durable edge ack (Phase 13B-6).

Revision ID: 0005_delivery_acknowledgements
Revises: 0004_store_metrics_by_day
Create Date: 2026-12-25
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_delivery_acknowledgements"
down_revision: Union[str, None] = "0004_store_metrics_by_day"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create delivery_acknowledgements without backfilling legacy delivery_log rows."""
    op.create_table(
        "delivery_acknowledgements",
        sa.Column(
            "transfer_id",
            sa.String(length=64),
            sa.ForeignKey("transfers.transfer_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("stage", sa.String(length=16), primary_key=True),
        sa.Column("delivery_id", sa.String(length=160), nullable=False, unique=True),
        sa.Column("acknowledged_at", sa.String(length=40), nullable=False),
        sa.CheckConstraint("stage IN ('DONOR_OUT', 'RECEIVER_IN')", name="ck_delivery_ack_stage"),
    )


def downgrade() -> None:
    """Drop only delivery_acknowledgements; preserve transfers and legacy delivery_log."""
    op.drop_table("delivery_acknowledgements")
