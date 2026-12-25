"""Add transfer integrity CHECK constraints (Phase 13C-5 / F-04).

Revision ID: 0007_transfer_check_constraints
Revises: 0006_delivery_offers
Create Date: 2026-12-26
"""

from __future__ import annotations

from typing import Callable, Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0007_transfer_check_constraints"
down_revision: Union[str, None] = "0006_delivery_offers"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TRANSFER_CHECK_CONSTRAINTS: tuple[tuple[str, str], ...] = (
    (
        "ck_transfers_status_valid",
        "status IN ('PROPOSED', 'APPROVED', 'REJECTED', 'EXPIRED', 'CANCELLED', 'DISPATCHED', 'RECEIVED')",
    ),
    (
        "ck_transfers_quantity_positive",
        "quantity > 0",
    ),
    (
        "ck_transfers_shipped_qty_non_negative",
        "shipped_qty IS NULL OR shipped_qty >= 0",
    ),
    (
        "ck_transfers_received_qty_non_negative",
        "received_qty IS NULL OR received_qty >= 0",
    ),
    (
        "ck_transfers_shipped_lte_quantity",
        "shipped_qty IS NULL OR shipped_qty <= quantity",
    ),
    (
        "ck_transfers_dispatched_shipped_qty",
        "status <> 'DISPATCHED' OR shipped_qty IS NULL OR shipped_qty > 0",
    ),
    (
        "ck_transfers_cancelled_shipped_qty",
        "status <> 'CANCELLED' OR (shipped_qty IS NOT NULL AND shipped_qty = 0)",
    ),
    (
        "ck_transfers_received_accounting",
        "status <> 'RECEIVED' "
        "OR (shipped_qty IS NULL AND received_qty IS NULL) "
        "OR (shipped_qty IS NOT NULL AND shipped_qty > 0 AND received_qty IS NOT NULL AND received_qty >= 0)",
    ),
    (
        "ck_transfers_shipped_dispatched_pair",
        "(shipped_qty IS NULL AND dispatched_at IS NULL) "
        "OR (shipped_qty IS NOT NULL AND dispatched_at IS NOT NULL)",
    ),
    (
        "ck_transfers_received_timestamp",
        "received_qty IS NULL OR received_at IS NOT NULL",
    ),
)


def _preflight_validate_existing_rows(bind: sa.Connection) -> None:
    """Refuse to add CHECK constraints if existing rows violate any invariant (never rewrites rows)."""
    violations: list[str] = []
    for name, expr in _TRANSFER_CHECK_CONSTRAINTS:
        bad = int(
            bind.execute(
                sa.text(
                    f"SELECT COUNT(*) FROM transfers WHERE CASE WHEN ({expr}) THEN 0 ELSE 1 END = 1"
                )
            ).scalar_one()
        )
        if bad > 0:
            violations.append(f"{name}={bad}")
    if violations:
        raise RuntimeError(
            "Refusing to apply migration 0007_transfer_check_constraints: existing rows "
            f"in transfers violate constraint(s): {', '.join(violations)}. "
            "No rows were modified. Audit and remediate violating records before retrying."
        )


def _sqlite_rebuild_transfers(bind: sa.Connection, mutate_fn: Callable[[], None]) -> None:
    """
    Safely run batch_alter_table('transfers') on SQLite without ON DELETE CASCADE data loss.

    SQLite ignores PRAGMA foreign_keys=OFF inside an active transaction, so we exit
    Alembic's transaction via autocommit_block(), verify PRAGMA foreign_keys actually
    switched off, rebuild inside an explicit BEGIN IMMEDIATE transaction, verify
    PRAGMA foreign_key_check is empty, and always restore and verify PRAGMA foreign_keys=ON.
    """
    with op.get_context().autocommit_block():
        orig_fk = int(bind.exec_driver_sql("PRAGMA foreign_keys").scalar_one())
        if orig_fk:
            bind.exec_driver_sql("PRAGMA foreign_keys = OFF")
            after_off = int(bind.exec_driver_sql("PRAGMA foreign_keys").scalar_one())
            if after_off != 0:
                raise RuntimeError(
                    "Failed to disable SQLite PRAGMA foreign_keys before rebuilding transfers"
                )
        try:
            bind.exec_driver_sql("BEGIN IMMEDIATE")
            try:
                mutate_fn()
                fk_violations = bind.exec_driver_sql("PRAGMA foreign_key_check").fetchall()
                if fk_violations:
                    raise RuntimeError(
                        f"SQLite foreign_key_check failed after rebuilding transfers: {fk_violations[:5]}"
                    )
                bind.exec_driver_sql("COMMIT")
            except Exception:
                driver_conn = getattr(bind.connection, "driver_connection", None)
                if driver_conn is not None and getattr(driver_conn, "in_transaction", False):
                    bind.exec_driver_sql("ROLLBACK")
                raise
        finally:
            if orig_fk:
                bind.exec_driver_sql("PRAGMA foreign_keys = ON")
                restored_fk = int(bind.exec_driver_sql("PRAGMA foreign_keys").scalar_one())
                if restored_fk != 1:
                    raise RuntimeError(
                        "Failed to restore SQLite PRAGMA foreign_keys=ON after rebuilding transfers"
                    )


def upgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name
    _preflight_validate_existing_rows(bind)

    if dialect == "sqlite":
        def _add_checks_sqlite() -> None:
            with op.batch_alter_table("transfers", recreate="always") as batch_op:
                for name, expr in _TRANSFER_CHECK_CONSTRAINTS:
                    batch_op.create_check_constraint(name, expr)

        _sqlite_rebuild_transfers(bind, _add_checks_sqlite)
        return

    if dialect == "postgresql":
        for name, expr in _TRANSFER_CHECK_CONSTRAINTS:
            op.execute(
                sa.text(
                    f"ALTER TABLE transfers ADD CONSTRAINT {name} CHECK ({expr}) NOT VALID"
                )
            )
        for name, _expr in _TRANSFER_CHECK_CONSTRAINTS:
            op.execute(
                sa.text(f"ALTER TABLE transfers VALIDATE CONSTRAINT {name}")
            )
        return

    with op.batch_alter_table("transfers") as batch_op:
        for name, expr in _TRANSFER_CHECK_CONSTRAINTS:
            batch_op.create_check_constraint(name, expr)


def downgrade() -> None:
    bind = op.get_bind()
    dialect = bind.dialect.name

    if dialect == "sqlite":
        def _drop_checks_sqlite() -> None:
            with op.batch_alter_table("transfers", recreate="always") as batch_op:
                for name, _expr in reversed(_TRANSFER_CHECK_CONSTRAINTS):
                    batch_op.drop_constraint(name, type_="check")

        _sqlite_rebuild_transfers(bind, _drop_checks_sqlite)
        return

    if dialect == "postgresql":
        for name, _expr in reversed(_TRANSFER_CHECK_CONSTRAINTS):
            op.execute(sa.text(f"ALTER TABLE transfers DROP CONSTRAINT {name}"))
        return

    with op.batch_alter_table("transfers") as batch_op:
        for name, _expr in reversed(_TRANSFER_CHECK_CONSTRAINTS):
            batch_op.drop_constraint(name, type_="check")
