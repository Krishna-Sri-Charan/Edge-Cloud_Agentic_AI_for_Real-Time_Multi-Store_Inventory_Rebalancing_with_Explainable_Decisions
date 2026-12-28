"""Phase 19 Stage 2 tests: store-scoped read-only snapshot API, auth, isolation, and parity."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
import common.config as common_config
from cloud_service.db import create_db_engine, run_migrations
from cloud_service.state_store import InMemoryStateStore, SqlStateStore
from common.schemas import (
    Alert,
    CoordinationResult,
    DeliveryStage,
    ProductMetrics,
    StockStatus,
    TransferRecommendation,
    TransferStatus,
    make_delivery_id,
)

S1_KEY = "s1-snap-key-0123456789abcdef"
S2_KEY = "s2-snap-key-fedcba9876543210"
S3_KEY = "s3-snap-key-1111222233334444"
ADMIN_KEY = "admin-snap-key-9999888877776666"
LEGACY_KEY = "legacy-snap-key-aaaaaaaa"
ALL_SECRETS = (S1_KEY, S2_KEY, S3_KEY, ADMIN_KEY, LEGACY_KEY)


def _configure_keys(monkeypatch: pytest.MonkeyPatch, env: str = "development") -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("API_KEY", "")


def _make_transfer(
    transfer_id: str,
    from_store_id: str,
    to_store_id: str,
    *,
    sim_day: int = 1,
    product_id: str = "P01",
    quantity: int = 50,
    status: TransferStatus = TransferStatus.APPROVED,
) -> TransferRecommendation:
    names = {
        "S1": "Kondapur City Centre",
        "S2": "Gachibowli Express",
        "S3": "Miyapur Suburban",
    }
    return TransferRecommendation(
        transfer_id=transfer_id,
        sim_day=sim_day,
        from_store_id=from_store_id,
        from_store_name=names.get(from_store_id, from_store_id),
        to_store_id=to_store_id,
        to_store_name=names.get(to_store_id, to_store_id),
        product_id=product_id,
        product_name="Toned Milk 1L",
        quantity=quantity,
        status=status,
    )


def _make_metrics(store_id: str, product_id: str, status: StockStatus, on_hand: int) -> ProductMetrics:
    return ProductMetrics(
        store_id=store_id,
        store_name=store_id,
        product_id=product_id,
        product_name=f"Product {product_id}",
        on_hand=on_hand,
        in_transit=5,
        available=on_hand + 5,
        days_of_cover=2.0 if status == StockStatus.SHORTAGE else 12.0,
        status=status,
    )


def _seed_store_state_and_transfers(
    store,
    make_state_payload: Callable[..., dict],
) -> None:
    """Seed S1, S2, S3 state, metrics, alerts, transfers covering every recon status, and offers/acks."""
    for sid in ("S1", "S2", "S3"):
        store.record_state(
            cloud_main.StoreStateUpdate.model_validate(make_state_payload(sid, sim_day=3))
        )
    store.record_metrics(
        "S1",
        [
            _make_metrics("S1", "P01", StockStatus.SHORTAGE, 10),
            _make_metrics("S1", "P02", StockStatus.LOW, 25),
        ],
        sim_day=3,
    )
    store.record_metrics(
        "S2",
        [_make_metrics("S2", "P01", StockStatus.HEALTHY, 60)],
        sim_day=3,
    )
    store.record_metrics(
        "S3",
        [_make_metrics("S3", "P01", StockStatus.EXCESS, 140)],
        sim_day=3,
    )

    txs = [
        _make_transfer("TX-EXACT", "S3", "S1", sim_day=1, quantity=80, status=TransferStatus.APPROVED),
        _make_transfer("TX-SHORT", "S3", "S1", sim_day=1, quantity=80, status=TransferStatus.APPROVED),
        _make_transfer("TX-OVER", "S3", "S1", sim_day=2, quantity=40, status=TransferStatus.APPROVED),
        _make_transfer("TX-CANCEL", "S1", "S2", sim_day=2, quantity=30, status=TransferStatus.APPROVED),
        _make_transfer("TX-INTRANSIT", "S1", "S3", sim_day=2, quantity=50, status=TransferStatus.APPROVED),
        _make_transfer("TX-AWAIT", "S1", "S2", sim_day=3, quantity=20, status=TransferStatus.APPROVED),
        _make_transfer("TX-PROPOSED", "S3", "S1", sim_day=3, quantity=15, status=TransferStatus.PROPOSED),
        _make_transfer("TX-REJECTED", "S1", "S2", sim_day=3, quantity=12, status=TransferStatus.REJECTED),
        _make_transfer("TX-EXPIRED", "S2", "S1", sim_day=1, quantity=18, status=TransferStatus.EXPIRED),
        _make_transfer("TX-LEGACY-DISP", "S3", "S1", sim_day=1, quantity=25, status=TransferStatus.DISPATCHED),
        _make_transfer("TX-LEGACY-RECV", "S3", "S1", sim_day=1, quantity=22, status=TransferStatus.RECEIVED),
        _make_transfer("TX-S2-S3-PRIV", "S2", "S3", sim_day=3, quantity=35, status=TransferStatus.APPROVED),
    ]
    alerts = [
        Alert(level="CRITICAL", kind="SHORTAGE", store_id="S1", product_id="P01", message="S1 low"),
        Alert(level="INFO", kind="OVERSTOCK", store_id="S2", product_id="P01", message="S2 excess"),
        Alert(level="INFO", kind="OVERSTOCK", store_id="S3", product_id="P01", message="S3 excess"),
    ]
    store.register_result(CoordinationResult(sim_day=3, transfers=txs, alerts=alerts))

    # Issue donor offer for S1 and S2 BEFORE dispatch transitions so delivery_states are populated.
    store.issue_deliveries_for("S1")
    store.issue_deliveries_for("S2")

    # Apply lifecycle transitions across transfers.
    store.record_dispatch("TX-EXACT", 80)
    store.record_receipt("TX-EXACT", 80)
    store.record_dispatch("TX-SHORT", 70)
    store.record_receipt("TX-SHORT", 60)
    store.record_dispatch("TX-OVER", 40)
    store.record_receipt("TX-OVER", 45)
    store.record_dispatch("TX-CANCEL", 0)
    store.record_dispatch("TX-INTRANSIT", 35)

    # Acknowledge one offer for S1 (TX-AWAIT) and leave TX-CANCEL/TX-INTRANSIT unacked.
    did_await = make_delivery_id("TX-AWAIT", "S1", DeliveryStage.DONOR_OUT)
    store.acknowledge_delivery("TX-AWAIT", "S1", DeliveryStage.DONOR_OUT, did_await)
    # Issue receiver offers for S1 on TX-INTRANSIT? (TX-INTRANSIT is S1->S3, so issue for S3.)
    store.issue_deliveries_for("S3")


# --------------------------------------------------------------------------- #
# 1. Fail-closed auth & cross-store isolation
# --------------------------------------------------------------------------- #
def test_store_snapshot_fails_closed_when_no_store_keys_configured(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    for sid in ("S1", "S2", "S3"):
        monkeypatch.delenv(f"STORE_KEY_{sid}", raising=False)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)

    for env_name in ("development", "production"):
        monkeypatch.setenv("ENVIRONMENT", env_name)
        resp = client.get("/api/v1/stores/S1/snapshot")
        assert resp.status_code == 503
        assert ADMIN_KEY not in resp.text


def test_store_snapshot_auth_rejects_wrong_admin_legacy_cross_store_and_unknown(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _configure_keys(monkeypatch)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)
    caplog.set_level(logging.DEBUG)
    _seed_store_state_and_transfers(cloud_main.state, make_state_payload)

    cases = [
        ("S1", None, 401),
        ("S1", "", 401),
        ("S1", "wrong-key", 401),
        ("S1", ADMIN_KEY, 401),
        ("S1", LEGACY_KEY, 401),
        ("S1", S2_KEY, 401),
        ("S1", S3_KEY, 401),
        ("S2", S1_KEY, 401),
        ("S3", S1_KEY, 401),
        ("S99", S1_KEY, 401),
        ("S1", S1_KEY, 200),
        ("S2", S2_KEY, 200),
        ("S3", S3_KEY, 200),
    ]
    for path_store, key, expected in cases:
        headers = {"X-API-Key": key} if key is not None else {}
        resp = client.get(f"/api/v1/stores/{path_store}/snapshot", headers=headers)
        assert resp.status_code == expected, f"{path_store} expected {expected}, got {resp.status_code}: {resp.text}"
        for secret in ALL_SECRETS:
            assert secret not in resp.text

    # Even if an unconfigured store key exists in env, unknown store_id is rejected (404 after auth).
    monkeypatch.setenv("STORE_KEY_S99", "s99-key-test-value-1234")
    resp_unknown = client.get("/api/v1/stores/S99/snapshot", headers={"X-API-Key": "s99-key-test-value-1234"})
    assert resp_unknown.status_code == 404
    assert "s99-key-test-value-1234" not in resp_unknown.text

    for secret in ALL_SECRETS:
        assert secret not in caplog.text


def test_store_snapshot_partial_store_key_config_returns_401_not_403(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.delenv("STORE_KEY_S2", raising=False)
    monkeypatch.delenv("STORE_KEY_S3", raising=False)

    assert client.get("/api/v1/stores/S1/snapshot", headers={"X-API-Key": S1_KEY}).status_code == 200
    assert client.get("/api/v1/stores/S2/snapshot", headers={"X-API-Key": S1_KEY}).status_code == 401
    assert client.get("/api/v1/stores/S2/snapshot").status_code == 401


# --------------------------------------------------------------------------- #
# 2. Strict data isolation, derived reconciliation, KPIs & read-only check
# --------------------------------------------------------------------------- #
def test_store_snapshot_isolation_reconciliation_kpis_and_read_only(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    _seed_store_state_and_transfers(cloud_main.state, make_state_payload)

    sim_day_before = cloud_main.state.sim_day
    coord_day_before = cloud_main.state.last_coordinated_day
    lost_before = cloud_main.state.total_units_lost
    offers_before = dict(cloud_main.state.delivery_offers)
    acks_before = dict(cloud_main.state.delivery_acks)

    resp = client.get("/api/v1/stores/S1/snapshot", headers={"X-API-Key": S1_KEY})
    assert resp.status_code == 200
    body = resp.json()

    assert body["store_id"] == "S1"
    assert body["store_name"] == "Kondapur City Centre"
    assert body["sim_day"] == 3
    assert body["store_sim_day"] == 3
    assert body["status"] == "OK"
    assert body["currency"] == "INR"

    # Metrics and alerts strictly belong to S1.
    assert body["metrics"] and all(m["store_id"] == "S1" for m in body["metrics"])
    assert body["alerts"] and all(a["store_id"] == "S1" for a in body["alerts"])

    # Transfer isolation: S1 never sees S2->S3 private transfer.
    out_ids = {t["transfer_id"] for t in body["outgoing_transfers"]}
    in_ids = {t["transfer_id"] for t in body["incoming_transfers"]}
    assert all(t["from_store_id"] == "S1" for t in body["outgoing_transfers"])
    assert all(t["to_store_id"] == "S1" for t in body["incoming_transfers"])
    assert "TX-S2-S3-PRIV" not in (out_ids | in_ids)
    assert out_ids == {"TX-CANCEL", "TX-INTRANSIT", "TX-AWAIT", "TX-REJECTED"}
    assert in_ids == {
        "TX-EXACT",
        "TX-SHORT",
        "TX-OVER",
        "TX-PROPOSED",
        "TX-EXPIRED",
        "TX-LEGACY-DISP",
        "TX-LEGACY-RECV",
    }

    # Delivery states strictly belong to S1.
    delivery_keys = {(d["transfer_id"], d["stage"]) for d in body["delivery_states"]}
    assert delivery_keys == {
        ("TX-AWAIT", "DONOR_OUT"),
        ("TX-CANCEL", "DONOR_OUT"),
        ("TX-INTRANSIT", "DONOR_OUT"),
    }
    by_delivery = {(d["transfer_id"], d["stage"]): d for d in body["delivery_states"]}
    assert by_delivery[("TX-AWAIT", "DONOR_OUT")]["acknowledged_at"] is not None
    assert by_delivery[("TX-INTRANSIT", "DONOR_OUT")]["acknowledged_at"] is None
    assert all(":S1:" in d["delivery_id"] for d in body["delivery_states"])

    # Reconciliation entries match exact derived math for every transfer status.
    recon = {r["transfer_id"]: r for r in body["reconciliation"]}
    assert recon["TX-EXACT"]["reconciliation_status"] == "EXACT"
    assert recon["TX-EXACT"]["discrepancy_qty"] == 0
    assert recon["TX-EXACT"]["reconciliation_discrepancy"] is False
    assert recon["TX-EXACT"]["shortfall_qty"] == 0

    assert recon["TX-SHORT"]["reconciliation_status"] == "SHORT"
    assert recon["TX-SHORT"]["shortfall_qty"] == 10
    assert recon["TX-SHORT"]["discrepancy_qty"] == -10
    assert recon["TX-SHORT"]["reconciliation_discrepancy"] is True

    assert recon["TX-OVER"]["reconciliation_status"] == "OVER"
    assert recon["TX-OVER"]["discrepancy_qty"] == 5
    assert recon["TX-OVER"]["reconciliation_discrepancy"] is True

    assert recon["TX-CANCEL"]["reconciliation_status"] == "CANCELLED"
    assert recon["TX-CANCEL"]["shortfall_qty"] == 30
    assert recon["TX-CANCEL"]["discrepancy_qty"] is None

    assert recon["TX-INTRANSIT"]["reconciliation_status"] == "IN_TRANSIT"
    assert recon["TX-INTRANSIT"]["shortfall_qty"] == 15

    assert recon["TX-AWAIT"]["reconciliation_status"] == "AWAITING_DISPATCH"
    assert recon["TX-PROPOSED"]["reconciliation_status"] == "PROPOSED"
    assert recon["TX-REJECTED"]["reconciliation_status"] == "REJECTED"
    assert recon["TX-EXPIRED"]["reconciliation_status"] == "EXPIRED"
    assert recon["TX-LEGACY-DISP"]["reconciliation_status"] == "LEGACY"
    assert recon["TX-LEGACY-RECV"]["reconciliation_status"] == "LEGACY"

    # Store KPI math.
    kpis = body["kpis"]
    assert kpis["total_units_on_hand"] == 35.0
    assert kpis["total_units_in_transit"] == 10.0
    assert kpis["shortage_lines"] == 1.0
    assert kpis["low_lines"] == 1.0
    assert kpis["excess_lines"] == 0.0
    assert kpis["pending_outgoing_dispatch"] == 1.0
    assert kpis["pending_incoming_receipt"] == 0.0
    assert kpis["cancelled_outgoing_count"] == 1.0
    assert kpis["units_shipped_out"] == 35.0
    assert kpis["units_received_in"] == 185.0
    assert kpis["dispatch_shortfall_units"] == 45.0  # TX-CANCEL (30) + TX-INTRANSIT (15)
    assert kpis["receipt_discrepancy_units"] == 15.0  # abs(-10) + abs(+5)
    assert kpis["discrepancy_transfers_count"] == 2.0
    assert kpis["pending_delivery_acks_count"] == 2.0  # TX-CANCEL + TX-INTRANSIT unacked

    # Strictly read-only: zero state mutations or new delivery offers.
    assert cloud_main.state.sim_day == sim_day_before
    assert cloud_main.state.last_coordinated_day == coord_day_before
    assert cloud_main.state.total_units_lost == lost_before
    assert cloud_main.state.delivery_offers == offers_before
    assert cloud_main.state.delivery_acks == acks_before


def test_store_snapshot_missing_and_stale_health_and_limit_bounds(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)

    # Store that has never reported -> MISSING with empty collections.
    resp_missing = client.get("/api/v1/stores/S2/snapshot", headers={"X-API-Key": S2_KEY})
    assert resp_missing.status_code == 200
    body_missing = resp_missing.json()
    assert body_missing["status"] == "MISSING"
    assert body_missing["last_seen_at"] is None
    assert body_missing["metrics"] == []

    # Invalid limit query params rejected with 422.
    assert client.get("/api/v1/stores/S1/snapshot?limit=0", headers={"X-API-Key": S1_KEY}).status_code == 422
    assert client.get("/api/v1/stores/S1/snapshot?limit=501", headers={"X-API-Key": S1_KEY}).status_code == 422

    # Stale heartbeat -> STALE.
    cloud_main.state.record_state(
        cloud_main.StoreStateUpdate.model_validate(make_state_payload("S1", sim_day=1))
    )
    cloud_main.state.last_seen_at["S1"] = datetime.now(timezone.utc) - timedelta(seconds=600)
    resp_stale = client.get("/api/v1/stores/S1/snapshot", headers={"X-API-Key": S1_KEY})
    assert resp_stale.status_code == 200
    assert resp_stale.json()["status"] == "STALE"


def test_store_snapshot_limit_applies_independently_per_direction(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    transfers = [_make_transfer("TX-OLD-IN", "S3", "S1", sim_day=1, quantity=10)]
    transfers.extend(
        _make_transfer(f"TX-OUT-{i}", "S1", "S2", sim_day=2, quantity=10)
        for i in range(5)
    )
    cloud_main.state.register_result(CoordinationResult(sim_day=2, transfers=transfers))

    resp = client.get("/api/v1/stores/S1/snapshot?limit=2", headers={"X-API-Key": S1_KEY})
    assert resp.status_code == 200
    body = resp.json()
    assert [t["transfer_id"] for t in body["outgoing_transfers"]] == ["TX-OUT-4", "TX-OUT-3"]
    assert [t["transfer_id"] for t in body["incoming_transfers"]] == ["TX-OLD-IN"]


# --------------------------------------------------------------------------- #
# 3. Storage parity: InMemoryStateStore vs SqlStateStore (SQLite)
# --------------------------------------------------------------------------- #
def test_store_scoped_reads_inmemory_sql_parity(
    tmp_path: Path,
    make_state_payload: Callable[..., dict],
) -> None:
    mem = InMemoryStateStore()
    db_url = f"sqlite:///{(tmp_path / 'parity_store_snapshot.db').as_posix()}"
    run_migrations(db_url)
    sql = SqlStateStore(create_db_engine(db_url))
    try:
        for backend in (mem, sql):
            _seed_store_state_and_transfers(backend, make_state_payload)

        for sid in ("S1", "S2", "S3"):
            assert mem.metrics_for_store(sid) == sql.metrics_for_store(sid)
            assert mem.alerts_for_store(sid) == sql.alerts_for_store(sid)
            for direction in (None, "OUT", "IN"):
                mem_ids = [t.transfer_id for t in mem.transfers_for_store(sid, direction=direction, limit=50)]
                sql_ids = [t.transfer_id for t in sql.transfers_for_store(sid, direction=direction, limit=50)]
                assert mem_ids == sql_ids, f"{sid} direction={direction}: {mem_ids} != {sql_ids}"
            assert mem.transfers_for_store(sid, limit=0) == []
            assert sql.transfers_for_store(sid, limit=0) == []

            mem_deliv = [(d.transfer_id, d.stage, d.delivery_id, d.offered_at is not None, d.acknowledged_at is not None) for d in mem.delivery_states_for_store(sid)]
            sql_deliv = [(d.transfer_id, d.stage, d.delivery_id, d.offered_at is not None, d.acknowledged_at is not None) for d in sql.delivery_states_for_store(sid)]
            assert mem_deliv == sql_deliv, f"{sid} delivery parity mismatch"
            assert mem.store_transfer_kpis(sid) == sql.store_transfer_kpis(sid), f"{sid} KPI parity mismatch"
    finally:
        sql.close()


def test_store_snapshot_kpis_complete_across_more_than_50_transfers_and_limit_independent(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    mem = InMemoryStateStore()
    db_url = f"sqlite:///{(tmp_path / 'kpi_over_50.db').as_posix()}"
    run_migrations(db_url)
    sql = SqlStateStore(create_db_engine(db_url))

    try:
        # Build 55 outgoing + 55 incoming transfers for S1, plus private S2->S3 transfers.
        txs = []
        for i in range(55):
            txs.append(_make_transfer(f"TX-O-{i:02d}", "S1", "S2", sim_day=1, quantity=20, status=TransferStatus.APPROVED))
            txs.append(_make_transfer(f"TX-I-{i:02d}", "S3", "S1", sim_day=1, quantity=30, status=TransferStatus.APPROVED))
        txs.append(_make_transfer("TX-PRIV-1", "S2", "S3", sim_day=1, quantity=40, status=TransferStatus.APPROVED))
        txs.append(_make_transfer("TX-PRIV-2", "S2", "S3", sim_day=1, quantity=50, status=TransferStatus.APPROVED))

        for backend in (mem, sql, cloud_main.state):
            backend_txs = [t.model_copy(deep=True) for t in txs]
            backend.register_result(CoordinationResult(sim_day=1, transfers=backend_txs))
            backend.issue_deliveries_for("S1")

            # Outgoing mix: 10 cancelled (0), 20 partial shipped (15/20 -> shortfall 5 each), 25 left APPROVED.
            for i in range(10):
                backend.record_dispatch(f"TX-O-{i:02d}", 0)
            for i in range(10, 30):
                backend.record_dispatch(f"TX-O-{i:02d}", 15)
            # Deliver + receive one outgoing transfer with discrepancy (15 shipped, 12 received -> count +1 only).
            backend.record_receipt("TX-O-10", 12)

            # Incoming mix: 40 dispatched (25/30), 20 exact received (25), 10 short received (20), 5 over received (28),
            # 5 left DISPATCHED (pending receipt), 15 left APPROVED.
            for i in range(40):
                backend.record_dispatch(f"TX-I-{i:02d}", 25)
            for i in range(20):
                backend.record_receipt(f"TX-I-{i:02d}", 25)
            for i in range(20, 30):
                backend.record_receipt(f"TX-I-{i:02d}", 20)
            for i in range(30, 35):
                backend.record_receipt(f"TX-I-{i:02d}", 28)

            # Private S2->S3 activity must never leak into S1 KPIs.
            backend.record_dispatch("TX-PRIV-1", 30)
            backend.record_receipt("TX-PRIV-1", 10)
            backend.record_dispatch("TX-PRIV-2", 0)

        expected_s1 = {
            "pending_outgoing_dispatch": 25.0,
            "pending_incoming_receipt": 5.0,
            "cancelled_outgoing_count": 10.0,
            "units_shipped_out": float(20 * 15),           # 300
            "units_received_in": float(20 * 25 + 10 * 20 + 5 * 28),  # 840
            "dispatch_shortfall_units": float(10 * 20 + 20 * 5),     # 300
            "receipt_discrepancy_units": float(10 * 5 + 5 * 3),      # 65
            "discrepancy_transfers_count": float(1 + 10 + 5),        # 16 (TX-O-10 + 10 short IN + 5 over IN)
            "pending_delivery_acks_count": 55.0,                     # all 55 S1 donor offers unacked
        }

        assert mem.store_transfer_kpis("S1") == expected_s1
        assert sql.store_transfer_kpis("S1") == expected_s1
        assert mem.store_transfer_kpis("S2") == sql.store_transfer_kpis("S2")
        assert mem.store_transfer_kpis("S3") == sql.store_transfer_kpis("S3")

        # Empty store returns all zeros.
        empty_mem = InMemoryStateStore()
        assert all(v == 0.0 for v in empty_mem.store_transfer_kpis("S1").values())

        # HTTP endpoint KPIs stay identical across limit=1, 10, 50, 100 while lists remain independently bounded.
        for lim in (1, 10, 50, 100):
            resp = client.get(f"/api/v1/stores/S1/snapshot?limit={lim}", headers={"X-API-Key": S1_KEY})
            assert resp.status_code == 200
            body = resp.json()
            assert len(body["outgoing_transfers"]) == min(lim, 55)
            assert len(body["incoming_transfers"]) == min(lim, 55)
            for k, expected_val in expected_s1.items():
                assert body["kpis"][k] == expected_val, f"limit={lim} kpi={k}: {body['kpis'][k]} != {expected_val}"
    finally:
        sql.close()


def test_delivery_states_ignores_mismatched_ack_delivery_id_parity(tmp_path: Path) -> None:
    mem = InMemoryStateStore()
    db_url = f"sqlite:///{(tmp_path / 'ack_mismatch.db').as_posix()}"
    run_migrations(db_url)
    engine = create_db_engine(db_url)
    sql = SqlStateStore(engine)
    try:
        from cloud_service.db import delivery_acknowledgements, delivery_offers

        tx = _make_transfer("TX-MISMATCH", "S1", "S2", sim_day=1, quantity=10, status=TransferStatus.APPROVED)
        now_iso = datetime(2025, 7, 5, 10, 0, tzinfo=timezone.utc).isoformat()
        mem.register_result(CoordinationResult(sim_day=1, transfers=[tx]))
        mem.issue_deliveries_for("S1")
        # Inject mismatched ack delivery_id directly to verify defensive parity.
        mem.delivery_acks[("TX-MISMATCH", "S1", DeliveryStage.DONOR_OUT.value)] = (
            "TX-MISMATCH:S1:WRONG",
            datetime(2025, 7, 5, 11, 0, tzinfo=timezone.utc),
        )

        sql.register_result(CoordinationResult(sim_day=1, transfers=[tx]))
        with engine.begin() as conn:
            conn.execute(
                delivery_offers.insert().values(
                    transfer_id="TX-MISMATCH",
                    store_id="S1",
                    stage=DeliveryStage.DONOR_OUT.value,
                    delivery_id=make_delivery_id("TX-MISMATCH", "S1", DeliveryStage.DONOR_OUT),
                    offered_at=now_iso,
                )
            )
            conn.execute(
                delivery_acknowledgements.insert().values(
                    transfer_id="TX-MISMATCH",
                    store_id="S1",
                    stage=DeliveryStage.DONOR_OUT.value,
                    delivery_id="TX-MISMATCH:S1:WRONG",
                    acknowledged_at=now_iso,
                )
            )

        for backend in (mem, sql):
            states = backend.delivery_states_for_store("S1")
            assert len(states) == 1
            assert states[0].delivery_id == make_delivery_id("TX-MISMATCH", "S1", DeliveryStage.DONOR_OUT)
            assert states[0].acknowledged_at is None
            assert backend.store_transfer_kpis("S1")["pending_delivery_acks_count"] == 1.0
    finally:
        sql.close()
