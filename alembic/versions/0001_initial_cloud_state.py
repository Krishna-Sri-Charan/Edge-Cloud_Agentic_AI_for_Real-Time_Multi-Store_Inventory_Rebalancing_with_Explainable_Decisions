"""Initial cloud state persistence schema (Phase 5).

Revision ID: 0001_initial_cloud_state
Revises:
Create Date: 2026-12-19
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_cloud_state"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BigIntPK = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "cloud_runtime",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sim_day", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_coordinated_day", sa.Integer(), nullable=False, server_default="-1"),
        sa.Column("total_units_lost", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("units_lost_by_store_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_cloud_runtime_singleton"),
    )

    op.create_table(
        "store_state",
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("sim_day", sa.Integer(), nullable=False),
        sa.Column("as_of_date", sa.String(length=10), nullable=False),
        sa.Column("received_at", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )

    op.create_table(
        "store_metrics",
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("sim_day", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
    )

    op.create_table(
        "transfers",
        sa.Column("seq", _BigIntPK, primary_key=True, autoincrement=True),
        sa.Column("transfer_id", sa.String(length=64), nullable=False, unique=True),
        sa.Column("sim_day", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.String(length=40), nullable=False),
        sa.Column("from_store_id", sa.String(length=64), nullable=False),
        sa.Column("to_store_id", sa.String(length=64), nullable=False),
        sa.Column("product_id", sa.String(length=64), nullable=False),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("expected_benefit", sa.Float(), nullable=False, server_default="0"),
        sa.Column("transfer_cost", sa.Float(), nullable=False, server_default="0"),
        sa.Column("net_benefit", sa.Float(), nullable=False, server_default="0"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("payload", sa.Text(), nullable=False),
    )
    op.create_index("ix_transfers_sim_day", "transfers", ["sim_day"])
    op.create_index("ix_transfers_from_store_id", "transfers", ["from_store_id"])
    op.create_index("ix_transfers_to_store_id", "transfers", ["to_store_id"])

    op.create_table(
        "delivery_log",
        sa.Column(
            "transfer_id",
            sa.String(length=64),
            sa.ForeignKey("transfers.transfer_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("delivered_at", sa.String(length=40), nullable=False),
    )

    op.create_table(
        "coordination_runs",
        sa.Column("run_id", _BigIntPK, primary_key=True, autoincrement=True),
        sa.Column("sim_day", sa.Integer(), nullable=False),
        sa.Column("generated_at", sa.String(length=40), nullable=False),
        sa.Column("transfer_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("alerts_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("rejected_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.create_index("ix_coordination_runs_sim_day", "coordination_runs", ["sim_day"])

    op.create_table(
        "sales_events",
        sa.Column("store_id", sa.String(length=64), primary_key=True),
        sa.Column("product_id", sa.String(length=64), primary_key=True),
        sa.Column("sale_date", sa.String(length=10), primary_key=True),
        sa.Column("quantity", sa.Float(), nullable=False),
        sa.Column("censored", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("received_at", sa.String(length=40), nullable=False),
        sa.CheckConstraint("quantity >= 0", name="ck_sales_events_quantity_non_negative"),
    )


def downgrade() -> None:
    op.drop_table("sales_events")
    op.drop_index("ix_coordination_runs_sim_day", table_name="coordination_runs")
    op.drop_table("coordination_runs")
    op.drop_table("delivery_log")
    op.drop_index("ix_transfers_to_store_id", table_name="transfers")
    op.drop_index("ix_transfers_from_store_id", table_name="transfers")
    op.drop_index("ix_transfers_sim_day", table_name="transfers")
    op.drop_table("transfers")
    op.drop_table("store_metrics")
    op.drop_table("store_state")
    op.drop_table("cloud_runtime")
