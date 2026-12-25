"""Add delivery_offers table to prove prior eligibility for late acks (Phase 13B-6.1).

Revision ID: 0006_delivery_offers
Revises: 0005_delivery_acknowledgements
Create Date: 2026-12-25
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_delivery_offers"
down_revision: Union[str, None] = "0005_delivery_acknowledgements"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create delivery_offers without backfilling delivery_log or transfers."""
    op.create_table(
        "delivery_offers",
        sa.Column(
            "transfer_id",
            sa.String(length=64),
            sa.ForeignKey("transfers.transfer_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("stage", sa.String(length=16), primary_key=True),
        sa.Column("delivery_id", sa.String(length=160), nullable=False, unique=True),
        sa.Column("offered_at", sa.String(length=40), nullable=False),
        sa.CheckConstraint("stage IN ('DONOR_OUT', 'RECEIVER_IN')", name="ck_delivery_offers_stage"),
    )


def downgrade() -> None:
    """Drop only delivery_offers; preserve transfers, delivery_log, and acknowledgements."""
    op.drop_table("delivery_offers")
