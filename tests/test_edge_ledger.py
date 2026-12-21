"""Phase 7 tests for the durable per-store SQLite edge ledger."""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from common.config import AppConfig
from edge_service.ledger_store import (
    SCHEMA_VERSION,
    AppliedTransferRecord,
    EdgeCounters,
    EdgeLedgerStore,
    LedgerCorruptionError,
    LedgerSchemaVersionError,
    OutboxItem,
)
from edge_service.local_state import InventorySnapshot, LocalInventory, ProductSnapshot, Shipment
from simulation.demand_model import DemandModel


def _make_inventory(cfg: AppConfig, store_id: str = "S1") -> LocalInventory:
    dm = DemandModel(cfg)
    return LocalInventory(cfg, store_id, dm, history=None)


def test_ledger_pragmas_and_schema_version(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1.db"
    with EdgeLedgerStore(db, "S1") as store:
        assert store.schema_version() == SCHEMA_VERSION
        assert not store.exists_state()

    conn = sqlite3.connect(str(db))
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        assert str(mode).lower() == "wal"
        assert int(version) == SCHEMA_VERSION
    finally:
        conn.close()


def test_round_trip_preserves_state_deques_shipments_and_counters(
    tmp_path: Path, cfg: AppConfig
) -> None:
    db = tmp_path / "edge_S1.db"
    inv = _make_inventory(cfg, "S1")
    inv.advance_day()
    inv.sell_one_day()
    inv.advance_day()
    inv.schedule("P01", 25, 3, "transfer", "T-100")
    inv.schedule("P02", 15, 2, "supplier", "")
    # Push >60 entries to verify maxlen=60 truncation & preservation on restore.
    p01 = inv.products["P01"]
    p01.recent_sales.clear()
    p01.censored_days.clear()
    for i in range(60):
        p01.recent_sales.append(float(i))
        p01.censored_days.append(i % 5 == 0)

    counters = EdgeCounters(
        transfers_in=2,
        transfers_out=1,
        units_in=40,
        units_out=15,
        offline_ticks=3,
        last_synced_day=1,
    )
    alerts = [{"level": "CRITICAL", "kind": "SHORTAGE", "product_id": "P01"}]
    with EdgeLedgerStore(db, "S1") as store:
        store.save_tick_state(inv.export_snapshot(), counters, local_alerts=alerts)

    # Reopen from scratch (simulates process restart).
    inv2 = _make_inventory(cfg, "S1")
    with EdgeLedgerStore(db, "S1") as store:
        stored = store.load_state(cfg.product_ids)
        assert stored is not None
        inv2.restore_snapshot(stored.inventory, cfg.product_ids)
        loaded_alerts = store.load_local_alerts()

    assert inv2.sim_day == inv.sim_day
    assert inv2.current_date == inv.current_date
    assert inv2.holding_cost_accrued == pytest.approx(inv.holding_cost_accrued)
    assert inv2.products["P01"].on_hand == inv.products["P01"].on_hand
    assert inv2.products["P01"].recent_sales.maxlen == 60
    assert inv2.products["P01"].censored_days.maxlen == 60
    assert list(inv2.products["P01"].recent_sales) == list(inv.products["P01"].recent_sales)
    assert list(inv2.products["P01"].censored_days) == list(inv.products["P01"].censored_days)
    assert len(inv2.shipments) == 2
    assert inv2.shipments[0].reference == "T-100"
    assert stored.counters == counters
    assert loaded_alerts == alerts


def test_store_isolation_rejects_wrong_store_id(tmp_path: Path, cfg: AppConfig) -> None:
    db = tmp_path / "edge_S1.db"
    inv = _make_inventory(cfg, "S1")
    with EdgeLedgerStore(db, "S1") as store:
        store.save_tick_state(inv.export_snapshot(), EdgeCounters())

    with pytest.raises(ValueError, match="belongs to store 'S1', not 'S2'"):
        EdgeLedgerStore(db, "S2")


def test_applied_transfers_idempotency_across_restart(tmp_path: Path, cfg: AppConfig) -> None:
    db = tmp_path / "edge_S3.db"
    inv = _make_inventory(cfg, "S3")
    initial_on_hand = inv.products["P01"].on_hand
    shipped = inv.dispatch("P01", 10)
    counters = EdgeCounters(transfers_out=1, units_out=shipped)
    record = AppliedTransferRecord(
        transfer_id="T-DUP-1",
        direction="OUT",
        product_id="P01",
        recommended_qty=10,
        actual_qty=shipped,
        applied_day=1,
    )

    with EdgeLedgerStore(db, "S3") as store:
        assert store.record_transfer_and_state(record, inv.export_snapshot(), counters) is True

    # Simulate restart and replay of the exact same transfer_id with tampered state.
    with EdgeLedgerStore(db, "S3") as store:
        assert store.has_applied_transfer("T-DUP-1") is True
        tampered = inv.export_snapshot()
        tampered.products[0].on_hand = 0
        applied = store.record_transfer_and_state(
            record, tampered, EdgeCounters(transfers_out=99, units_out=999)
        )
        assert applied is False
        stored = store.load_state(cfg.product_ids)
        assert stored is not None
        assert stored.counters.transfers_out == 1
        assert stored.counters.units_out == shipped
        by_pid = {p.product_id: p.on_hand for p in stored.inventory.products}
        assert by_pid["P01"] == initial_on_hand - shipped


def test_interrupted_write_rolls_back_atomically(tmp_path: Path, cfg: AppConfig) -> None:
    db = tmp_path / "edge_S1.db"
    inv = _make_inventory(cfg, "S1")
    inv.advance_day()
    day1_snap = inv.export_snapshot()

    with EdgeLedgerStore(db, "S1") as store:
        store.save_tick_state(day1_snap, EdgeCounters())

        # Attempt a day-2 save with an invalid shipment quantity (violates CHECK > 0)
        # so the transaction fails mid-write after edge_meta and product_state updates.
        inv.advance_day()
        bad_snap = inv.export_snapshot()
        bad_snap.shipments.append(
            Shipment(arrival_day=5, product_id="P01", quantity=0, source="supplier")
        )
        with pytest.raises(sqlite3.IntegrityError):
            store.save_tick_state(bad_snap, EdgeCounters(offline_ticks=9))

    # Prior day-1 state must remain completely intact.
    with EdgeLedgerStore(db, "S1") as store:
        stored = store.load_state(cfg.product_ids)
        assert stored is not None
        assert stored.inventory.sim_day == 1
        assert stored.counters.offline_ticks == 0
        assert stored.inventory.shipments == []


def test_corrupted_db_fails_loudly_without_reset(tmp_path: Path) -> None:
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"this is definitely not a valid sqlite database" * 20)

    with pytest.raises(LedgerCorruptionError, match="corrupt.db"):
        EdgeLedgerStore(db, "S1")


def test_newer_schema_version_refused(tmp_path: Path) -> None:
    db = tmp_path / "future.db"
    with EdgeLedgerStore(db, "S1"):
        pass

    conn = sqlite3.connect(str(db))
    try:
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
    finally:
        conn.close()

    with pytest.raises(LedgerSchemaVersionError, match="99"):
        EdgeLedgerStore(db, "S1")


def test_missing_product_row_raises_corruption_error(tmp_path: Path, cfg: AppConfig) -> None:
    db = tmp_path / "edge_S1.db"
    inv = _make_inventory(cfg, "S1")
    with EdgeLedgerStore(db, "S1") as store:
        store.save_tick_state(inv.export_snapshot(), EdgeCounters())

    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DELETE FROM product_state WHERE product_id = 'P01'")
        conn.commit()
    finally:
        conn.close()

    with EdgeLedgerStore(db, "S1") as store:
        with pytest.raises(LedgerCorruptionError, match="P01"):
            store.load_state(cfg.product_ids)


def test_outbox_dedupe_retry_tracking_and_reset(tmp_path: Path, cfg: AppConfig) -> None:
    db = tmp_path / "edge_S1.db"
    inv = _make_inventory(cfg, "S1")
    item = OutboxItem(
        dedupe_key="receipt:T-1",
        kind="RECEIPT_CONFIRM",
        payload={"transfer_id": "T-1"},
        sim_day=2,
    )
    sales_item = OutboxItem(
        dedupe_key="sales:S1:2025-07-02",
        kind="SALES_BATCH",
        payload={"store_id": "S1", "events": []},
        sim_day=2,
    )
    with EdgeLedgerStore(db, "S1") as store:
        store.save_tick_state(inv.export_snapshot(), EdgeCounters(), enqueue_outbox=[item, item])
        store.record_sync_outcome(2, 1, synced=False, enqueue_sales=sales_item)
        store.record_sync_outcome(2, 2, synced=False, enqueue_sales=sales_item)

    with EdgeLedgerStore(db, "S1") as store:
        rows = store.pending_outbox()
        assert [r.dedupe_key for r in rows] == ["receipt:T-1", "sales:S1:2025-07-02"]
        store.mark_outbox_failed(rows[0].event_id, "HTTP 503")
        store.mark_outbox_sent(rows[1].event_id)

    with EdgeLedgerStore(db, "S1") as store:
        rows = store.pending_outbox()
        assert len(rows) == 1
        assert rows[0].attempts == 1
        assert rows[0].last_error == "HTTP 503"
        store.reset()
        assert not store.exists_state()
        assert store.pending_outbox() == []


def test_restore_snapshot_rejects_invalid_values(cfg: AppConfig) -> None:
    inv = _make_inventory(cfg, "S1")
    bad = InventorySnapshot(
        store_id="S1",
        sim_day=1,
        current_date=date(2025, 7, 1),
        holding_cost_accrued=0.0,
        products=[ProductSnapshot(product_id="P01", on_hand=-5, recent_sales=[], censored_days=[])],
        shipments=[],
    )
    with pytest.raises(ValueError, match="missing configured product_id"):
        inv.restore_snapshot(bad, cfg.product_ids)
