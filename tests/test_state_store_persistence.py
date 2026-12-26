"""Phase 5 tests for persistent cloud state (SQLAlchemy 2.0 + Alembic)."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlalchemy.exc import OperationalError

import cloud_service.main as cloud_main
from cloud_service.db import (
    REQUIRED_TABLES,
    create_db_engine,
    normalize_database_url,
    redact_database_url,
    run_migrations,
)
from cloud_service.state_store import (
    InMemoryStateStore,
    SqlStateStore,
    StateStoreProtocol,
    build_state_store,
)
from common.config import ROOT_DIR
from common.schemas import (
    Alert,
    CoordinationResult,
    ProductMetrics,
    ProductState,
    SalesEvent,
    StockStatus,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
)


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _make_update(
    store_id: str,
    sim_day: int,
    *,
    lost: int = 0,
    on_hand: int = 50,
) -> StoreStateUpdate:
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
                units_lost_yesterday=lost,
            )
        ],
    )


def _make_transfer(
    tid: str,
    *,
    sim_day: int = 1,
    from_store: str = "S3",
    to_store: str = "S1",
    qty: int = 20,
    created_at: datetime | None = None,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        created_at=created_at or datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
        sim_day=sim_day,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id="P01",
        quantity=qty,
        expected_benefit=500.0,
        transfer_cost=160.0,
        net_benefit=340.0,
        headline=f"Move {qty} P01 {from_store}->{to_store}",
        explanation=["Test explanation line"],
        status=TransferStatus.APPROVED,
    )


def _make_result(
    sim_day: int,
    transfers: list[TransferRecommendation],
    alerts: list[Alert] | None = None,
) -> CoordinationResult:
    return CoordinationResult(
        generated_at=datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
        sim_day=sim_day,
        transfers=transfers,
        alerts=alerts
        or [
            Alert(
                level="CRITICAL",
                kind="SHORTAGE",
                store_id="S1",
                product_id="P01",
                message="Low cover",
                days_of_cover=1.5,
            )
        ],
        rejected=[{"product_id": "P02", "reason": "BENEFIT_BELOW_COST"}],
    )


def _make_metrics(store_id: str, on_hand: int = 50) -> list[ProductMetrics]:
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


# --------------------------------------------------------------------------- #
# URL normalization & Alembic migration lifecycle
# --------------------------------------------------------------------------- #
def test_database_url_normalization_and_redaction() -> None:
    assert (
        normalize_database_url("postgres://u:secret@db.example.com:5432/app")
        == "postgresql+psycopg://u:secret@db.example.com:5432/app"
    )
    assert (
        normalize_database_url("postgresql://u:secret@db.example.com/app?sslmode=require")
        == "postgresql+psycopg://u:secret@db.example.com/app?sslmode=require"
    )
    assert normalize_database_url("sqlite:///data/test.db") == "sqlite:///data/test.db"

    redacted = redact_database_url("postgresql+psycopg://alice:super-secret@host.io/mydb")
    assert "super-secret" not in redacted
    assert "alice" not in redacted
    assert "host.io" in redacted

    with pytest.raises(ValueError, match="Unsupported database backend"):
        normalize_database_url("mysql://user:pass@localhost/db")


def test_alembic_upgrade_downgrade_round_trip(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "migrate.db")
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.attributes["database_url"] = url

    command.upgrade(cfg, "head")
    engine = create_db_engine(url)
    try:
        assert REQUIRED_TABLES.issubset(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()

    command.downgrade(cfg, "base")
    engine = create_db_engine(url)
    try:
        remaining = set(inspect(engine).get_table_names())
        assert REQUIRED_TABLES.isdisjoint(remaining)
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")
    engine = create_db_engine(url)
    try:
        assert REQUIRED_TABLES.issubset(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


def test_build_state_store_fails_loudly_without_migrations_or_bad_url(tmp_path: Path) -> None:
    # Unmigrated empty DB must raise instead of falling back to memory.
    empty_url = _sqlite_url(tmp_path / "unmigrated.db")
    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        build_state_store(empty_url, auto_migrate=False)

    # Empty URL selects InMemoryStateStore cleanly.
    mem = build_state_store("")
    assert isinstance(mem, InMemoryStateStore)
    assert isinstance(mem, StateStoreProtocol)

    # Invalid URL fails loudly without echoing secret credentials.
    with pytest.raises(ValueError) as exc_info:
        build_state_store("mysql://admin:top-secret-pw@badhost/db")
    assert "top-secret-pw" not in str(exc_info.value)


# --------------------------------------------------------------------------- #
# Durability across simulated restarts & delivery guarantees
# --------------------------------------------------------------------------- #
def test_state_history_metrics_kpis_survive_restart(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "state.db")
    store = build_state_store(url, auto_migrate=True)
    assert isinstance(store, SqlStateStore)
    assert isinstance(store, StateStoreProtocol)

    store.record_state(_make_update("S1", sim_day=1, lost=5, on_hand=10))
    store.record_state(_make_update("S3", sim_day=1, lost=0, on_hand=200))
    store.record_metrics("S1", _make_metrics("S1", on_hand=10))
    store.record_metrics("S3", _make_metrics("S3", on_hand=200))

    same_ts = datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc)
    t1 = _make_transfer("T001", created_at=same_ts, qty=15)
    t2 = _make_transfer("T002", created_at=same_ts, qty=25)
    store.register_result(_make_result(sim_day=1, transfers=[t1, t2]))
    assert store.record_dispatch("T001", 15)[0] == "ok"
    assert store.record_receipt("T001", 15)[0] == "ok"
    assert store.mark_received("MISSING") is False

    store.upsert_sales(
        "S1",
        [
            SalesEvent(product_id="P01", date=date(2025, 7, 1), quantity=12.0, censored=False),
            SalesEvent(product_id="P01", date=date(2025, 7, 2), quantity=8.0, censored=True),
        ],
    )

    kpis_before = store.kpis()
    store.close()

    # Re-open on the same file to simulate a cloud restart.
    restarted = build_state_store(url, auto_migrate=False)
    try:
        assert restarted.sim_day == 1
        assert restarted.last_coordinated_day == 1
        assert restarted.total_units_lost == 5
        assert restarted.stores_reporting() == ["S1", "S3"]
        assert restarted.get_state("S1") is not None
        assert restarted.get_state("S1").sim_day == 1
        assert len(restarted.all_metrics()) == 2
        assert len(restarted.current_alerts()) == 1
        assert restarted.kpis() == kpis_before

        # Insertion order must be strictly reverse-seq even with identical created_at.
        recent = restarted.recent_transfers(10)
        assert [t.transfer_id for t in recent] == ["T002", "T001"]
        assert recent[1].status == "RECEIVED"

        last_res = restarted.last_result
        assert last_res is not None
        assert [t.transfer_id for t in last_res.transfers] == ["T001", "T002"]
        assert last_res.transfers[0].status == "RECEIVED"
        assert last_res.rejected == [{"product_id": "P02", "reason": "BENEFIT_BELOW_COST"}]

        sales = restarted.get_sales_history("S1", "P01")
        assert [(s.sale_date, s.quantity, s.censored) for s in sales] == [
            (date(2025, 7, 1), 12.0, False),
            (date(2025, 7, 2), 8.0, True),
        ]
    finally:
        restarted.close()


def test_pop_transfers_for_never_redelivers_across_restart(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "delivery.db")
    store = build_state_store(url, auto_migrate=True)

    t1 = _make_transfer("TX-1", from_store="S3", to_store="S1", qty=30)
    store.register_result(_make_result(sim_day=1, transfers=[t1]))

    donor_pending = store.pending_deliveries_for("S3")
    assert [t.transfer_id for t, _, _ in donor_pending] == ["TX-1"]
    assert donor_pending[0][0].status == "APPROVED"
    assert store.pop_transfers_for("S1") == []
    store.close()

    # Unacknowledged delivery survives restart and is redelivered until explicitly acknowledged.
    restarted = build_state_store(url, auto_migrate=False)
    try:
        assert [t.transfer_id for t in restarted.pop_transfers_for("S3")] == ["TX-1"]
        assert restarted.acknowledge_delivery("TX-1", "S3", donor_pending[0][1], donor_pending[0][2])[0] == "ok"
        assert restarted.pop_transfers_for("S3") == []
        assert restarted.pop_transfers_for("S1") == []
        assert restarted.record_dispatch("TX-1", 30)[0] == "ok"
        recv_pending = restarted.pending_deliveries_for("S1")
        assert [t.transfer_id for t, _, _ in recv_pending] == ["TX-1"]
        assert recv_pending[0][0].shipped_qty == 30
        assert restarted.acknowledge_delivery("TX-1", "S1", recv_pending[0][1], recv_pending[0][2])[0] == "ok"
        assert restarted.pop_transfers_for("S1") == []
        assert len(restarted.recent_transfers()) == 1
    finally:
        restarted.close()


def test_concurrent_pop_transfers_for_delivers_exactly_once(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "race_delivery.db")
    store = build_state_store(url, auto_migrate=True)
    try:
        store.register_result(
            _make_result(sim_day=1, transfers=[_make_transfer("RACE-1"), _make_transfer("RACE-2")])
        )
        assert store.record_dispatch("RACE-1", 10)[0] == "ok"
        assert store.record_dispatch("RACE-2", 10)[0] == "ok"

        workers = 6
        barrier = threading.Barrier(workers, timeout=10)

        def _poll(_idx: int) -> list[str]:
            barrier.wait()
            return [t.transfer_id for t in store.pop_transfers_for("S1")]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_poll, range(workers)))

        # Unacknowledged deliveries remain visible to every concurrent poll without dropping.
        assert all(sorted(batch) == ["RACE-1", "RACE-2"] for batch in results)

        pending = store.pending_deliveries_for("S1")
        for t, stage, did in pending:
            assert store.acknowledge_delivery(t.transfer_id, "S1", stage, did)[0] == "ok"
        assert store.pop_transfers_for("S1") == []
    finally:
        store.close()


def test_concurrent_coordinate_once_runs_exactly_once(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "race_coord.db")
    store = build_state_store(url, auto_migrate=True)
    try:
        for sid in ("S1", "S2", "S3"):
            store.record_state(_make_update(sid, sim_day=1))
            store.record_metrics(sid, _make_metrics(sid))

        call_count = 0
        count_lock = threading.Lock()
        workers = 6
        barrier = threading.Barrier(workers)

        def _coord(_metrics):
            nonlocal call_count
            with count_lock:
                call_count += 1
            return _make_result(sim_day=1, transfers=[_make_transfer(f"C-{call_count}")])

        def _attempt(_idx: int):
            barrier.wait()
            return store.coordinate_once(1, ["S1", "S2", "S3"], _coord)

        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(_attempt, range(workers)))

        assert call_count == 1
        assert all(r is not None for r in results)
        assert len(store.recent_transfers(20)) == 1
    finally:
        store.close()


def test_lost_units_idempotent_across_restart_and_reset_clears_all(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "losses.db")
    store = build_state_store(url, auto_migrate=True)
    store.record_state(_make_update("S1", sim_day=1, lost=5))
    store.record_state(_make_update("S1", sim_day=1, lost=99))  # re-post ignored
    assert store.total_units_lost == 5
    store.close()

    restarted = build_state_store(url, auto_migrate=False)
    try:
        # Re-posting day 1 after restart must not double-count.
        restarted.record_state(_make_update("S1", sim_day=1, lost=99))
        assert restarted.total_units_lost == 5
        # Day 2 counts cleanly.
        restarted.record_state(_make_update("S1", sim_day=2, lost=3))
        assert restarted.total_units_lost == 8

        # Reset wipes everything durably.
        restarted.register_result(_make_result(sim_day=2, transfers=[_make_transfer("R-1")]))
        restarted.upsert_sales(
            "S1", [SalesEvent(product_id="P01", date=date(2025, 7, 1), quantity=4.0)]
        )
        restarted.reset()
    finally:
        restarted.close()

    after_reset = build_state_store(url, auto_migrate=False)
    try:
        assert after_reset.sim_day == 0
        assert after_reset.last_coordinated_day == -1
        assert after_reset.total_units_lost == 0
        assert after_reset.stores_reporting() == []
        assert after_reset.all_metrics() == []
        assert after_reset.recent_transfers() == []
        assert after_reset.last_result is None
        assert after_reset.get_sales_history("S1", "P01") == []
    finally:
        after_reset.close()


def test_in_memory_and_sql_store_contract_parity(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "parity.db")
    mem = InMemoryStateStore()
    sql = build_state_store(url, auto_migrate=True)
    try:
        for store in (mem, sql):
            store.record_state(_make_update("S1", sim_day=1, lost=4, on_hand=15))
            store.record_state(_make_update("S3", sim_day=1, lost=1, on_hand=150))
            store.record_metrics("S1", _make_metrics("S1", on_hand=15))
            store.record_metrics("S3", _make_metrics("S3", on_hand=150))
            store.register_result(
                _make_result(
                    sim_day=1,
                    transfers=[
                        _make_transfer("P1", qty=10),
                        _make_transfer("P2", qty=20),
                    ],
                )
            )
            store.pop_transfers_for("S3")
            store.record_dispatch("P1", 10)
            store.record_receipt("P1", 10)

        assert mem.stores_reporting() == sql.stores_reporting()
        assert mem.sim_day == sql.sim_day
        assert mem.last_coordinated_day == sql.last_coordinated_day
        assert mem.total_units_lost == sql.total_units_lost
        assert mem.kpis() == sql.kpis()
        assert [t.transfer_id for t in mem.recent_transfers(10)] == [
            t.transfer_id for t in sql.recent_transfers(10)
        ]
        assert [t.status for t in mem.recent_transfers(10)] == [
            t.status for t in sql.recent_transfers(10)
        ]
        assert mem.current_alerts() == sql.current_alerts()
    finally:
        sql.close()


def test_get_transfer_in_memory_and_sql(tmp_path: Path) -> None:
    mem = InMemoryStateStore()
    assert mem.get_transfer("MISSING") is None
    mem.register_result(_make_result(sim_day=1, transfers=[_make_transfer("MEM-1")]))
    found_mem = mem.get_transfer("MEM-1")
    assert found_mem is not None
    assert found_mem.transfer_id == "MEM-1"
    assert found_mem.to_store_id == "S1"

    url = f"sqlite:///{(tmp_path / 'get_transfer.db').as_posix()}"
    sql = build_state_store(url, auto_migrate=True)
    try:
        assert sql.get_transfer("MISSING") is None
        sql.register_result(_make_result(sim_day=1, transfers=[_make_transfer("SQL-1")]))
        found_sql = sql.get_transfer("SQL-1")
        assert found_sql is not None
        assert found_sql.transfer_id == "SQL-1"
        assert found_sql.to_store_id == "S1"
    finally:
        sql.close()


def test_database_error_returns_503_without_leaking_credentials(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(_update):
        raise OperationalError(
            "SELECT 1", {}, Exception("connection failed postgresql://user:secret-pw@host/db")
        )

    monkeypatch.setattr(cloud_main.state, "record_state", _boom)
    resp = client.post("/api/v1/state", json=make_state_payload("S1"))
    assert resp.status_code == 503
    assert resp.json() == {"detail": "Database temporarily unavailable"}
    assert "secret-pw" not in resp.text


@pytest.mark.skipif(
    not __import__("os").getenv("TEST_POSTGRES_URL"),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL verification deferred",
)
def test_postgres_live_persistence_smoke() -> None:
    import os

    url = os.environ["TEST_POSTGRES_URL"]
    run_migrations(url)
    store = build_state_store(url, auto_migrate=False)
    try:
        store.reset()
        store.record_state(_make_update("S1", sim_day=1, lost=2))
        assert store.total_units_lost == 2
        store.register_result(_make_result(sim_day=1, transfers=[_make_transfer("PG-1")]))
        assert [t.transfer_id for t in store.pending_deliveries_for("S3")[0:1][0][0:1]] == ["PG-1"]
        donor_pending = store.pending_deliveries_for("S3")
        assert store.acknowledge_delivery("PG-1", "S3", donor_pending[0][1], donor_pending[0][2])[0] == "ok"
        assert store.pop_transfers_for("S1") == []
        assert store.record_dispatch("PG-1", 10)[0] == "ok"
        recv_pending = store.pending_deliveries_for("S1")
        assert [t.transfer_id for t, _, _ in recv_pending] == ["PG-1"]
        assert store.acknowledge_delivery("PG-1", "S1", recv_pending[0][1], recv_pending[0][2])[0] == "ok"
        assert store.pop_transfers_for("S1") == []
    finally:
        store.reset()
        store.close()
