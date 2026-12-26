"""Add store_metrics_by_day table for exact-day coordination snapshots (Phase 13B-5).

Revision ID: 0004_store_metrics_by_day
Revises: 0003_transfer_dispatch_accounting
Create Date: 2026-12-25
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_store_metrics_by_day"
down_revision: Union[str, None] = "0003_transfer_dispatch_accounting"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create store_metrics_by_day without altering or backfilling store_metrics."""
    op.create_table(
        "store_metrics_by_day",
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("sim_day", sa.Integer(), primary_key=True),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_store_metrics_by_day_sim_day", "store_metrics_by_day", ["sim_day"])


def downgrade() -> None:
    """Drop only store_metrics_by_day and its index."""
    op.drop_index("ix_store_metrics_by_day_sim_day", table_name="store_metrics_by_day")
    op.drop_table("store_metrics_by_day")
