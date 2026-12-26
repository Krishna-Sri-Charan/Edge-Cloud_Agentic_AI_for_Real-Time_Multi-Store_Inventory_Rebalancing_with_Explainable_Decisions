"""Focused Phase 13B-5 tests for exact-day metrics snapshots and coordination."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator, List

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, select, text

from cloud_service.db import store_metrics, store_metrics_by_day
from cloud_service.state_store import (
    InMemoryStateStore,
    SqlStateStore,
    StateStoreProtocol,
    build_state_store,
)
from common.config import ROOT_DIR
from common.schemas import (
    CoordinationResult,
    ProductMetrics,
    ProductState,
    StockStatus,
    StoreStateUpdate,
)

EXPECTED = ["S1", "S2", "S3"]


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve().as_posix()}"


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    cfg.attributes["database_url"] = db_url
    return cfg


def _make_update(store_id: str, sim_day: int, on_hand: int = 50) -> StoreStateUpdate:
    return StoreStateUpdate(
        store_id=store_id,
        store_name=f"Store {store_id}",
        sim_day=sim_day,
        as_of_date=date(2025, 7, 1),
        products=[
            ProductState(
                product_id="P01",
                on_hand=on_hand,
                recent_sales=[10.0] * 7,
                units_lost_yesterday=0,
            )
        ],
    )


def _make_metrics(store_id: str, on_hand: int) -> List[ProductMetrics]:
    return [
        ProductMetrics(
            store_id=store_id,
            store_name=f"Store {store_id}",
            product_id="P01",
            product_name="Toned Milk 1L",
            on_hand=on_hand,
            in_transit=0,
            available=on_hand,
            forecast_daily=[10.0] * 7,
            forecast_horizon_total=70.0,
            avg_daily_demand=10.0,
            days_of_cover=on_hand / 10.0,
            status=StockStatus.SHORTAGE if on_hand < 30 else StockStatus.EXCESS,
        )
    ]


@pytest.fixture(params=["memory", "sqlite"])
def store_pair(request, tmp_path: Path) -> Iterator[StateStoreProtocol]:
    if request.param == "memory":
        store: StateStoreProtocol = InMemoryStateStore()
    else:
        store = build_state_store(
            _sqlite_url(tmp_path / "exact_day.db"),
            auto_migrate=True,
        )
    try:
        yield store
    finally:
        store.close()


def _record_coord(sim_day: int, seen: List[List[ProductMetrics]]):
    def _fn(metrics: List[ProductMetrics]) -> CoordinationResult:
        seen.append(metrics)
        return CoordinationResult(
            generated_at=datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
            sim_day=sim_day,
            metrics=metrics,
        )

    return _fn


def test_exact_day_gate_allows_only_when_all_expected_stores_match_day(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    seen: List[List[ProductMetrics]] = []

    # Missing S3 -> blocked.
    store.record_metrics("S1", _make_metrics("S1", 10), sim_day=2)
    store.record_metrics("S2", _make_metrics("S2", 20), sim_day=2)
    assert store.all_stores_reported_day(EXPECTED, 2) is False
    assert store.coordinate_once(2, EXPECTED, _record_coord(2, seen)) is None
    assert seen == []

    # S3 reports D-1 (day 1) -> blocked.
    store.record_metrics("S3", _make_metrics("S3", 30), sim_day=1)
    assert store.all_stores_reported_day(EXPECTED, 2) is False
    assert store.coordinate_once(2, EXPECTED, _record_coord(2, seen)) is None
    assert seen == []

    # S3 reports D+1 (day 3) -> MUST NOT satisfy day 2.
    store.record_metrics("S3", _make_metrics("S3", 99), sim_day=3)
    assert store.all_stores_reported_day(EXPECTED, 2) is False
    assert store.coordinate_once(2, EXPECTED, _record_coord(2, seen)) is None
    assert seen == []

    # Extra non-expected store S4 reports day 2 -> excluded from loaded metrics.
    store.record_metrics("S4", _make_metrics("S4", 444), sim_day=2)
    assert store.all_stores_reported_day(EXPECTED, 2) is False

    # S3 reports exactly day 2 -> coordination runs with exact day-2 expected-store set only.
    store.record_metrics("S3", _make_metrics("S3", 35), sim_day=2)
    assert store.all_stores_reported_day(EXPECTED, 2) is True
    res = store.coordinate_once(2, EXPECTED, _record_coord(2, seen))
    assert res is not None and res.sim_day == 2
    assert len(seen) == 1
    assert [(m.store_id, m.on_hand) for m in seen[0]] == [
        ("S1", 10),
        ("S2", 20),
        ("S3", 35),
    ]

    # Repeated call for day 2 is idempotent (exactly-once).
    res_again = store.coordinate_once(2, EXPECTED, _record_coord(2, seen))
    assert res_again is not None and res_again.sim_day == 2
    assert len(seen) == 1

    # Later day 3 coordinates once all stores report day 3.
    store.record_metrics("S1", _make_metrics("S1", 110), sim_day=3)
    store.record_metrics("S2", _make_metrics("S2", 120), sim_day=3)
    assert store.all_stores_reported_day(EXPECTED, 3) is True
    res3 = store.coordinate_once(3, EXPECTED, _record_coord(3, seen))
    assert res3 is not None and res3.sim_day == 3
    assert len(seen) == 2
    assert [(m.store_id, m.on_hand) for m in seen[1]] == [
        ("S1", 110),
        ("S2", 120),
        ("S3", 99),
    ]


def test_newer_day_does_not_overwrite_historical_and_delayed_does_not_overwrite_latest(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    seen: List[List[ProductMetrics]] = []

    # S1 reports day 1, then advances to day 2 before S2/S3 finish day 1.
    store.record_metrics("S1", _make_metrics("S1", 11), sim_day=1)
    store.record_metrics("S1", _make_metrics("S1", 222), sim_day=2)
    # Same-day re-report updates day 1 snapshot cleanly.
    store.record_metrics("S2", _make_metrics("S2", 20), sim_day=1)
    store.record_metrics("S2", _make_metrics("S2", 22), sim_day=1)
    # S3 posts day 2 first, then delayed day 1.
    store.record_metrics("S3", _make_metrics("S3", 333), sim_day=2)
    store.record_metrics("S3", _make_metrics("S3", 33), sim_day=1)

    # Latest view MUST keep S1=222 and S3=333 (delayed day 1 must not clobber day 2).
    latest = {m.store_id: m.on_hand for m in store.all_metrics()}
    assert latest == {"S1": 222, "S2": 22, "S3": 333}

    # Coordination for day 1 loads exact preserved day-1 metrics (NOT S1=222 or S3=333).
    res = store.coordinate_once(1, EXPECTED, _record_coord(1, seen))
    assert res is not None and res.sim_day == 1
    assert [(m.store_id, m.on_hand) for m in seen[0]] == [
        ("S1", 11),
        ("S2", 22),
        ("S3", 33),
    ]

    # Reset clears historical snapshots as well as latest view.
    store.reset()
    assert store.all_metrics() == []
    assert store.all_stores_reported_day(EXPECTED, 1) is False
    assert store.all_stores_reported_day(EXPECTED, 2) is False


def test_persisted_per_store_sim_day_uses_store_day_not_global_runtime_day(
    tmp_path: Path,
) -> None:
    db_url = _sqlite_url(tmp_path / "per_store_day.db")
    store = build_state_store(db_url, auto_migrate=True)
    assert isinstance(store, SqlStateStore)
    try:
        # Advance global runtime sim_day to 5 via S3.
        store.record_state(_make_update("S3", sim_day=5))
        store.record_metrics("S3", _make_metrics("S3", 500), sim_day=5)
        assert store.sim_day == 5

        # S1 is on day 2; omitting sim_day must fall back to S1's store_state (2), NEVER 5.
        store.record_state(_make_update("S1", sim_day=2))
        store.record_metrics("S1", _make_metrics("S1", 20))

        # S2 has no state and no explicit sim_day -> raises loudly without writing.
        with pytest.raises(ValueError, match="without sim_day or prior store state"):
            store.record_metrics("S2", _make_metrics("S2", 10))

        # Negative / bool sim_day rejected loudly.
        with pytest.raises(ValueError, match=">= 0"):
            store.record_metrics("S2", _make_metrics("S2", 10), sim_day=-1)
        with pytest.raises(ValueError, match="not bool"):
            store.record_metrics("S2", _make_metrics("S2", 10), sim_day=True)  # type: ignore[arg-type]

        with store._engine.connect() as conn:
            latest_rows = dict(
                conn.execute(select(store_metrics.c.store_id, store_metrics.c.sim_day)).all()
            )
            history_rows = sorted(
                conn.execute(
                    select(store_metrics_by_day.c.store_id, store_metrics_by_day.c.sim_day)
                ).all()
            )
        assert latest_rows == {"S1": 2, "S3": 5}
        assert history_rows == [("S1", 2), ("S3", 5)]

        # Delayed day-1 write for S1 writes history (S1, 1) while latest remains day 2.
        store.record_metrics("S1", _make_metrics("S1", 10), sim_day=1)
        with store._engine.connect() as conn:
            s1_latest = conn.execute(
                select(store_metrics.c.sim_day).where(store_metrics.c.store_id == "S1")
            ).scalar_one()
            s1_hist = sorted(
                conn.execute(
                    select(store_metrics_by_day.c.sim_day).where(
                        store_metrics_by_day.c.store_id == "S1"
                    )
                ).scalars()
            )
        assert s1_latest == 2
        assert s1_hist == [1, 2]
    finally:
        store.close()


def test_in_memory_record_metrics_validation_and_day_fallback() -> None:
    store = InMemoryStateStore()
    store.record_state(_make_update("S3", sim_day=5))
    store.record_state(_make_update("S1", sim_day=2))
    store.record_metrics("S1", _make_metrics("S1", 20))
    assert store.latest_metrics_day["S1"] == 2
    assert store.all_stores_reported_day(["S1"], 2) is True
    assert store.all_stores_reported_day(["S1"], 5) is False

    with pytest.raises(ValueError, match="without sim_day or prior store state"):
        store.record_metrics("S2", _make_metrics("S2", 10))
    with pytest.raises(ValueError, match=">= 0"):
        store.record_metrics("S2", _make_metrics("S2", 10), sim_day=-1)
    with pytest.raises(ValueError, match="not bool"):
        store.record_metrics("S2", _make_metrics("S2", 10), sim_day=True)  # type: ignore[arg-type]


def test_sql_and_in_memory_exact_day_parity(tmp_path: Path) -> None:
    mem = InMemoryStateStore()
    sql = build_state_store(_sqlite_url(tmp_path / "parity_exact.db"), auto_migrate=True)
    try:
        for store in (mem, sql):
            store.record_metrics("S1", _make_metrics("S1", 10), sim_day=1)
            store.record_metrics("S1", _make_metrics("S1", 100), sim_day=2)
            store.record_metrics("S2", _make_metrics("S2", 20), sim_day=1)
            store.record_metrics("S3", _make_metrics("S3", 30), sim_day=2)

        assert mem.all_stores_reported_day(EXPECTED, 1) == sql.all_stores_reported_day(EXPECTED, 1) is False
        assert mem.all_stores_reported_day(EXPECTED, 2) == sql.all_stores_reported_day(EXPECTED, 2) is False

        mem_seen: List[List[ProductMetrics]] = []
        sql_seen: List[List[ProductMetrics]] = []
        assert mem.coordinate_once(1, EXPECTED, _record_coord(1, mem_seen)) is None
        assert sql.coordinate_once(1, EXPECTED, _record_coord(1, sql_seen)) is None

        # Delayed S3 day 1 unblocks day 1 identically in both backends.
        mem.record_metrics("S3", _make_metrics("S3", 3), sim_day=1)
        sql.record_metrics("S3", _make_metrics("S3", 3), sim_day=1)
        assert mem.all_stores_reported_day(EXPECTED, 1) == sql.all_stores_reported_day(EXPECTED, 1) is True

        mem_res = mem.coordinate_once(1, EXPECTED, _record_coord(1, mem_seen))
        sql_res = sql.coordinate_once(1, EXPECTED, _record_coord(1, sql_seen))
        assert mem_res is not None and sql_res is not None
        assert [(m.store_id, m.on_hand) for m in mem_seen[0]] == [
            (m.store_id, m.on_hand) for m in sql_seen[0]
        ] == [("S1", 10), ("S2", 20), ("S3", 3)]

        # Latest view matches across both backends.
        mem_latest = sorted((m.store_id, m.on_hand) for m in mem.all_metrics())
        sql_latest = sorted((m.store_id, m.on_hand) for m in sql.all_metrics())
        assert mem_latest == sql_latest == [("S1", 100), ("S2", 20), ("S3", 30)]

        # Reset matches across both backends.
        mem.reset()
        sql.reset()
        assert mem.all_stores_reported_day(EXPECTED, 1) == sql.all_stores_reported_day(EXPECTED, 1) is False
        assert mem.all_metrics() == sql.all_metrics() == []
    finally:
        sql.close()


def test_record_metrics_updates_both_tables_atomically_on_failure(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "atomic_metrics.db")
    store = build_state_store(db_url, auto_migrate=True)
    assert isinstance(store, SqlStateStore)
    try:
        store.record_metrics("S1", _make_metrics("S1", 10), sim_day=1)

        # Force failure on the second statement (store_metrics upsert) via SQLite trigger.
        with store._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TRIGGER fail_latest_metrics
                    BEFORE UPDATE ON store_metrics
                    BEGIN
                        SELECT RAISE(ABORT, 'injected latest failure');
                    END;
                    """
                )
            )

        with pytest.raises(Exception, match="injected latest failure"):
            store.record_metrics("S1", _make_metrics("S1", 99), sim_day=2)

        # Neither store_metrics nor store_metrics_by_day may contain day 2.
        with store._engine.connect() as conn:
            latest_day = conn.execute(
                select(store_metrics.c.sim_day).where(store_metrics.c.store_id == "S1")
            ).scalar_one()
            history_days = list(
                conn.execute(
                    select(store_metrics_by_day.c.sim_day).where(
                        store_metrics_by_day.c.store_id == "S1"
                    )
                ).scalars()
            )
        assert latest_day == 1
        assert history_days == [1]
    finally:
        store.close()


def test_migration_0004_upgrade_downgrade_no_backfill(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "mig_0004.db")
    cfg = _alembic_config(db_url)

    # Upgrade to 0003 and insert a pre-existing store_metrics row with a stale/global sim_day.
    command.upgrade(cfg, "0003_transfer_dispatch_accounting")
    engine = create_engine(db_url, future=True)
    existing_payload = json.dumps([m.model_dump(mode="json") for m in _make_metrics("S1", 42)])
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO store_metrics (store_id, sim_day, updated_at, payload)
                VALUES ('S1', 9, '2026-12-25T00:00:00+00:00', :payload)
                """
            ),
            {"payload": existing_payload},
        )
    engine.dispose()

    # Upgrade to 0004 head: table created, NO backfill from store_metrics, existing row preserved.
    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)
    try:
        insp = inspect(engine)
        assert "store_metrics_by_day" in insp.get_table_names()
        pk_cols = insp.get_pk_constraint("store_metrics_by_day")["constrained_columns"]
        assert pk_cols == ["store_id", "sim_day"]
        idx_names = {idx["name"] for idx in insp.get_indexes("store_metrics_by_day")}
        assert "ix_store_metrics_by_day_sim_day" in idx_names

        with engine.connect() as conn:
            hist_count = conn.execute(
                text("SELECT COUNT(*) FROM store_metrics_by_day")
            ).scalar_one()
            latest_row = conn.execute(
                text("SELECT store_id, sim_day FROM store_metrics")
            ).all()
        assert hist_count == 0
        assert latest_row == [("S1", 9)]

        # Coordinate must NOT fall back to store_metrics when store_metrics_by_day is empty.
        store = build_state_store(db_url, auto_migrate=False)
        try:
            seen: List[List[ProductMetrics]] = []
            assert store.all_stores_reported_day(["S1"], 9) is False
            assert store.coordinate_once(9, ["S1"], _record_coord(9, seen)) is None
            assert seen == []
        finally:
            store.close()
    finally:
        engine.dispose()

    # Downgrade drops only store_metrics_by_day and preserves store_metrics untouched.
    command.downgrade(cfg, "0003_transfer_dispatch_accounting")
    engine = create_engine(db_url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "store_metrics_by_day" not in tables
        assert "store_metrics" in tables
        with engine.connect() as conn:
            latest_row = conn.execute(
                text("SELECT store_id, sim_day FROM store_metrics")
            ).all()
        assert latest_row == [("S1", 9)]
    finally:
        engine.dispose()


def test_concurrent_same_day_exact_coordination_runs_once(tmp_path: Path) -> None:
    store = build_state_store(_sqlite_url(tmp_path / "race_exact.db"), auto_migrate=True)
    try:
        for sid in EXPECTED:
            store.record_metrics(sid, _make_metrics(sid, 40), sim_day=1)

        call_count = 0
        lock = threading.Lock()
        workers = 6
        barrier = threading.Barrier(workers, timeout=10)

        def _coord(metrics: List[ProductMetrics]) -> CoordinationResult:
            nonlocal call_count
            with lock:
                call_count += 1
            assert sorted(m.store_id for m in metrics) == EXPECTED
            return CoordinationResult(sim_day=1, metrics=metrics)

        def _attempt(_idx: int):
            try:
                barrier.wait()
            except threading.BrokenBarrierError as exc:
                raise AssertionError("barrier timed out or broke") from exc
            return store.coordinate_once(1, EXPECTED, _coord)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_attempt, range(workers)))

        assert call_count == 1
        assert all(r is not None and r.sim_day == 1 for r in results)
    finally:
        store.close()


def test_post_state_route_blocks_mixed_days_until_all_match(
    client: TestClient,
    make_state_payload,
) -> None:
    # S1 and S2 report day 1, S3 skips to day 2 -> neither day 1 nor day 2 coordinates.
    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=1)).status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload("S2", sim_day=1)).status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload("S3", sim_day=2)).status_code == 200
    assert client.get("/api/v1/recommendations").json() == []

    # Delayed S3 day 1 completes day 1 coordination.
    assert client.post("/api/v1/state", json=make_state_payload("S3", sim_day=1)).status_code == 200
    import cloud_service.main as cloud_main

    assert cloud_main.state.last_coordinated_day == 1
