"""Focused schema and migration tests for Phase 13B-1 transfer dispatch accounting."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import create_engine, inspect, text

from common.config import ROOT_DIR
from common.schemas import TransferRecommendation, TransferStatus
from edge_service.ledger_store import (
    SCHEMA_VERSION,
    EdgeLedgerStore,
    OutboxItem,
    _SCHEMA_V1_STATEMENTS,
)


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    return cfg


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve().as_posix()}"


def test_cloud_migration_0003_upgrade_downgrade_and_preserves_existing_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cloud_13b1.db"
    url = _sqlite_url(db_path)
    cfg = _alembic_config(url)

    # Start at Phase 8 revision 0002 with a pre-existing transfer row.
    command.upgrade(cfg, "0002_transfer_approval")
    engine = create_engine(url, future=True)
    legacy_payload = json.dumps(
        {
            "transfer_id": "LEGACY-0002",
            "sim_day": 3,
            "from_store_id": "S3",
            "to_store_id": "S1",
            "product_id": "P01",
            "quantity": 50,
            "status": "DISPATCHED",
        }
    )
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO transfers (
                    transfer_id, sim_day, created_at, from_store_id, to_store_id,
                    product_id, quantity, status, payload
                ) VALUES (
                    'LEGACY-0002', 3, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                    'P01', 50, 'DISPATCHED', :payload
                )
                """
            ),
            {"payload": legacy_payload},
        )
    engine.dispose()

    # Upgrade to 0003 head.
    command.upgrade(cfg, "0003_transfer_dispatch_accounting")
    engine = create_engine(url, future=True)
    try:
        cols = {c["name"]: c for c in inspect(engine).get_columns("transfers")}
        for col in ("shipped_qty", "dispatched_at", "received_qty", "received_at"):
            assert col in cols
            assert cols[col]["nullable"] is True

        with engine.begin() as conn:
            # Existing row survives with NULL accounting fields (no fabrication).
            legacy = conn.execute(
                text(
                    "SELECT transfer_id, quantity, status, shipped_qty, dispatched_at, "
                    "received_qty, received_at FROM transfers WHERE transfer_id = 'LEGACY-0002'"
                )
            ).mappings().one()
            assert legacy["quantity"] == 50
            assert legacy["status"] == "DISPATCHED"
            assert legacy["shipped_qty"] is None
            assert legacy["dispatched_at"] is None
            assert legacy["received_qty"] is None
            assert legacy["received_at"] is None

            # New rows accept shipped/received quantities (including zero) and timestamps.
            conn.execute(
                text(
                    """
                    INSERT INTO transfers (
                        transfer_id, sim_day, created_at, from_store_id, to_store_id,
                        product_id, quantity, status, shipped_qty, dispatched_at,
                        received_qty, received_at, payload
                    ) VALUES (
                        'NEW-PARTIAL', 4, '2026-12-25T01:00:00+00:00', 'S3', 'S1',
                        'P02', 80, 'RECEIVED', 30, '2026-12-25T01:05:00+00:00',
                        30, '2026-12-25T02:00:00+00:00', '{}'
                    ), (
                        'NEW-ZERO', 4, '2026-12-25T01:00:00+00:00', 'S3', 'S1',
                        'P03', 45, 'CANCELLED', 0, '2026-12-25T01:06:00+00:00',
                        NULL, NULL, '{}'
                    )
                    """
                )
            )
            partial = conn.execute(
                text(
                    "SELECT quantity, status, shipped_qty, dispatched_at, received_qty, received_at "
                    "FROM transfers WHERE transfer_id = 'NEW-PARTIAL'"
                )
            ).mappings().one()
            assert partial["quantity"] == 80
            assert partial["shipped_qty"] == 30
            assert partial["dispatched_at"] == "2026-12-25T01:05:00+00:00"
            assert partial["received_qty"] == 30
            assert partial["received_at"] == "2026-12-25T02:00:00+00:00"

            zero = conn.execute(
                text(
                    "SELECT quantity, status, shipped_qty, dispatched_at, received_qty, received_at "
                    "FROM transfers WHERE transfer_id = 'NEW-ZERO'"
                )
            ).mappings().one()
            assert zero["quantity"] == 45
            assert zero["status"] == "CANCELLED"
            assert zero["shipped_qty"] == 0
            assert zero["received_qty"] is None
    finally:
        engine.dispose()

    # F-06: Downgrade back to 0002 MUST refuse when CANCELLED rows or accounting values exist.
    with pytest.raises(RuntimeError, match="Refusing to downgrade migration 0003"):
        command.downgrade(cfg, "0002_transfer_approval")
    engine = create_engine(url, future=True)
    try:
        cols_after = {c["name"] for c in inspect(engine).get_columns("transfers")}
        for col in ("shipped_qty", "dispatched_at", "received_qty", "received_at"):
            assert col in cols_after
        with engine.connect() as conn:
            count = conn.execute(text("SELECT COUNT(*) FROM transfers")).scalar_one()
            assert count == 3
    finally:
        engine.dispose()


def test_transfer_schema_cancelled_and_optional_accounting_fields() -> None:
    assert TransferStatus.CANCELLED.value == "CANCELLED"

    # Legacy serialized JSON without new fields still validates with None defaults.
    legacy = TransferRecommendation.model_validate_json(
        json.dumps(
            {
                "transfer_id": "T-OLD",
                "from_store_id": "S3",
                "to_store_id": "S1",
                "product_id": "P01",
                "quantity": 40,
                "status": "APPROVED",
            }
        )
    )
    assert legacy.shipped_qty is None
    assert legacy.dispatched_at is None
    assert legacy.received_qty is None
    assert legacy.received_at is None

    # CANCELLED status and accounting fields round-trip cleanly.
    ts = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    rec = TransferRecommendation(
        transfer_id="T-ZERO",
        from_store_id="S3",
        to_store_id="S1",
        product_id="P01",
        quantity=45,
        status=TransferStatus.CANCELLED,
        shipped_qty=0,
        dispatched_at=ts,
        received_qty=0,
        received_at=ts,
    )
    dumped = json.loads(rec.model_dump_json())
    assert dumped["status"] == "CANCELLED"
    assert dumped["shipped_qty"] == 0
    assert dumped["received_qty"] == 0
    reparsed = TransferRecommendation.model_validate_json(rec.model_dump_json())
    assert reparsed == rec

    # Non-positive recommended quantity and negative physical quantities are rejected.
    for bad_qty in (0, -1):
        with pytest.raises(ValidationError):
            TransferRecommendation(
                transfer_id="T-BAD-REC-QTY",
                from_store_id="S3",
                to_store_id="S1",
                product_id="P01",
                quantity=bad_qty,
            )
    with pytest.raises(ValidationError):
        TransferRecommendation(
            transfer_id="T-BAD-SHIP",
            from_store_id="S3",
            to_store_id="S1",
            product_id="P01",
            quantity=10,
            shipped_qty=-1,
        )
    with pytest.raises(ValidationError):
        TransferRecommendation(
            transfer_id="T-BAD-RECV",
            from_store_id="S3",
            to_store_id="S1",
            product_id="P01",
            quantity=10,
            received_qty=-1,
        )


def test_edge_ledger_v1_to_v2_migration_preserves_data_and_accepts_dispatch_confirm(
    tmp_path: Path,
) -> None:
    db = tmp_path / "edge_S1_v1.db"

    # Build a genuine v1 ledger directly using _SCHEMA_V1_STATEMENTS.
    conn = sqlite3.connect(str(db))
    try:
        for stmt in _SCHEMA_V1_STATEMENTS:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            """
            INSERT INTO edge_meta (
                id, store_id, sim_day, current_date, holding_cost_accrued,
                transfers_in, transfers_out, units_in, units_out,
                offline_ticks, last_synced_day, updated_at
            ) VALUES (1, 'S1', 5, '2025-07-04', 120.5, 1, 2, 40, 60, 0, 5, '2026-12-25T00:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO applied_transfers (
                transfer_id, direction, product_id, recommended_qty,
                actual_qty, applied_day, applied_at
            ) VALUES ('TX-EXISTING', 'OUT', 'P01', 40, 30, 4, '2026-12-25T00:00:00+00:00')
            """
        )
        conn.execute(
            """
            INSERT INTO outbox_events (
                event_id, dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
            ) VALUES
                (1, 'receipt:TX-OLD', 'RECEIPT_CONFIRM', '{"transfer_id":"TX-OLD"}', 4, 2, 'HTTP 503', '2026-12-25T00:00:00+00:00'),
                (7, 'sales:S1:2025-07-04', 'SALES_BATCH', '{"store_id":"S1","events":[]}', 5, 0, '', '2026-12-25T00:01:00+00:00')
            """
        )
        # Confirm v1 rejects DISPATCH_CONFIRM before migration.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO outbox_events (
                    dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
                ) VALUES ('dispatch:TX-PRE', 'DISPATCH_CONFIRM', '{}', 5, 0, '', '2026-12-25T00:02:00+00:00')
                """
            )
        conn.commit()
    finally:
        conn.close()

    # Open with EdgeLedgerStore -> migrates v1 through v2 to v3 atomically.
    with EdgeLedgerStore(db, "S1") as store:
        assert SCHEMA_VERSION == 3
        assert store.schema_version() == 3
        assert store.has_applied_transfer("TX-EXISTING")

        existing = store.pending_outbox()
        assert len(existing) == 2
        assert existing[0].event_id == 1
        assert existing[0].dedupe_key == "receipt:TX-OLD"
        assert existing[0].kind == "RECEIPT_CONFIRM"
        assert existing[0].attempts == 2
        assert existing[0].last_error == "HTTP 503"
        assert existing[1].event_id == 7
        assert existing[1].dedupe_key == "sales:S1:2025-07-04"
        assert existing[1].kind == "SALES_BATCH"

        # Insert DISPATCH_CONFIRM and verify duplicate dedupe_key is ignored.
        dispatch_item = OutboxItem(
            dedupe_key="dispatch:TX-NEW",
            kind="DISPATCH_CONFIRM",
            payload={"transfer_id": "TX-NEW", "shipped_qty": 25},
            sim_day=5,
        )
        dup_existing = OutboxItem(
            dedupe_key="receipt:TX-OLD",
            kind="RECEIPT_CONFIRM",
            payload={"transfer_id": "TX-OLD"},
            sim_day=5,
        )
        with store._transaction() as tx:
            store._insert_outbox_items(tx, [dispatch_item, dispatch_item, dup_existing], "2026-12-25T00:05:00+00:00")

        after_insert = store.pending_outbox()
        assert [r.dedupe_key for r in after_insert] == [
            "receipt:TX-OLD",
            "sales:S1:2025-07-04",
            "dispatch:TX-NEW",
        ]
        assert after_insert[2].event_id > 7
        assert after_insert[2].kind == "DISPATCH_CONFIRM"
        assert after_insert[2].payload == {"transfer_id": "TX-NEW", "shipped_qty": 25}

        # Invalid outbox kind is still rejected by CHECK constraint (direct INSERT).
        with pytest.raises(sqlite3.IntegrityError):
            with store._transaction() as tx:
                tx.execute(
                    """
                    INSERT INTO outbox_events (
                        dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
                    ) VALUES ('bad:1', 'UNKNOWN_KIND', '{}', 5, 0, '', '2026-12-25T00:06:00+00:00')
                    """
                )

    # Reopening a migrated v3 ledger is a safe no-op with integrity intact.
    with EdgeLedgerStore(db, "S1") as reopened:
        assert reopened.schema_version() == 3
        assert reopened.has_applied_transfer("TX-EXISTING")
        rows = reopened.pending_outbox()
        assert [r.dedupe_key for r in rows] == [
            "receipt:TX-OLD",
            "sales:S1:2025-07-04",
            "dispatch:TX-NEW",
        ]

    # Verify SQLite quick_check and applied_transfers row directly.
    verify_conn = sqlite3.connect(str(db))
    try:
        assert verify_conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert verify_conn.execute("PRAGMA user_version").fetchone()[0] == 3
        applied = verify_conn.execute(
            "SELECT transfer_id, direction, product_id, recommended_qty, actual_qty, applied_day "
            "FROM applied_transfers"
        ).fetchall()
        assert applied == [("TX-EXISTING", "OUT", "P01", 40, 30, 4)]
    finally:
        verify_conn.close()
