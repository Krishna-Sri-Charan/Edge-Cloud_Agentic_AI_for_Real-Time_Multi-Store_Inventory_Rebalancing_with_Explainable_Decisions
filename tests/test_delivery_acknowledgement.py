"""Focused Phase 13B-6 tests for durable delivery acknowledgement & safe redelivery."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Iterator, List

import pytest
import requests
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

import cloud_service.main as cloud_main
from cloud_service.state_store import (
    InMemoryStateStore,
    StateStoreProtocol,
    build_state_store,
)
from common.config import ROOT_DIR
from common.schemas import (
    CoordinationResult,
    DeliveryStage,
    TransferRecommendation,
    TransferStatus,
    make_delivery_id,
)
from edge_service.main import EdgeNode

S1_KEY = "s1-ack-key"
S2_KEY = "s2-ack-key"
S3_KEY = "s3-ack-key"
ADMIN_KEY = "admin-ack-key"


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.resolve().as_posix()}"


def _alembic_config(db_url: str) -> Config:
    cfg = Config(str(ROOT_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg.set_main_option("sqlalchemy.url", db_url.replace("%", "%%"))
    cfg.attributes["database_url"] = db_url
    return cfg


def _make_transfer(
    tid: str,
    *,
    from_store: str = "S3",
    to_store: str = "S1",
    product_id: str = "P01",
    qty: int = 20,
    status: TransferStatus = TransferStatus.APPROVED,
    shipped_qty: int | None = None,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        sim_day=1,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id=product_id,
        quantity=qty,
        status=status,
        shipped_qty=shipped_qty,
    )


def _configure_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)


@pytest.fixture(params=["memory", "sqlite"])
def store_pair(request, tmp_path: Path) -> Iterator[StateStoreProtocol]:
    if request.param == "memory":
        store: StateStoreProtocol = InMemoryStateStore()
    else:
        store = build_state_store(
            _sqlite_url(tmp_path / "ack_store.db"),
            auto_migrate=True,
        )
    try:
        yield store
    finally:
        store.close()


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = {"X-Request-ID": "req-ack-test"}
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> dict:
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.headers: dict[str, str] = {}
        self.calls: List[dict] = []

    def request(self, method, url, data=None, json=None, headers=None, timeout=None):
        self.calls.append({"method": method, "url": url, "json": json})
        return self._handler(method, url, data, json, timeout)

    def close(self) -> None:
        return None


def test_polling_redelivers_until_acked_and_idempotency_parity(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("TX-1", qty=30, status=TransferStatus.APPROVED),
                _make_transfer("TX-LEG", qty=15, status=TransferStatus.DISPATCHED, shipped_qty=None),
            ],
        )
    )

    # 1 & 2. Repeated polling does not consume delivery; legacy NULL fails closed.
    p1 = store.pending_deliveries_for("S3")
    p2 = store.pending_deliveries_for("S3")
    assert [(t.transfer_id, st, did) for t, st, did in p1] == [
        ("TX-1", DeliveryStage.DONOR_OUT, make_delivery_id("TX-1", "S3", DeliveryStage.DONOR_OUT))
    ]
    assert [(t.transfer_id, st, did) for t, st, did in p2] == [
        ("TX-1", DeliveryStage.DONOR_OUT, make_delivery_id("TX-1", "S3", DeliveryStage.DONOR_OUT))
    ]
    assert store.pending_deliveries_for("S1") == []

    donor_did = p1[0][2]
    # 5, 6, 7. Wrong store, unknown transfer, wrong stage, conflicting delivery_id all fail safely.
    assert store.acknowledge_delivery("MISSING", "S3", DeliveryStage.DONOR_OUT, make_delivery_id("MISSING", "S3", DeliveryStage.DONOR_OUT))[0] == "not_found"
    assert store.acknowledge_delivery("TX-1", "S1", DeliveryStage.DONOR_OUT, make_delivery_id("TX-1", "S1", DeliveryStage.DONOR_OUT))[0] == "unauthorized"
    assert store.acknowledge_delivery("TX-1", "S2", DeliveryStage.DONOR_OUT, make_delivery_id("TX-1", "S2", DeliveryStage.DONOR_OUT))[0] == "unauthorized"
    assert store.acknowledge_delivery("TX-1", "S1", DeliveryStage.RECEIVER_IN, make_delivery_id("TX-1", "S1", DeliveryStage.RECEIVER_IN))[0] == "invalid_state"
    assert store.acknowledge_delivery("TX-1", "S3", DeliveryStage.RECEIVER_IN, make_delivery_id("TX-1", "S3", DeliveryStage.RECEIVER_IN))[0] == "unauthorized"
    assert store.acknowledge_delivery("TX-1", "S3", DeliveryStage.DONOR_OUT, "wrong-delivery-id")[0] == "conflict"
    assert store.acknowledge_delivery("TX-LEG", "S1", DeliveryStage.RECEIVER_IN, make_delivery_id("TX-LEG", "S1", DeliveryStage.RECEIVER_IN))[0] == "invalid_state"

    # 3. Successful ack removes delivery from pending results.
    out1, ack1 = store.acknowledge_delivery("TX-1", "S3", DeliveryStage.DONOR_OUT, donor_did)
    assert out1 == "ok" and ack1 is not None
    assert store.pending_deliveries_for("S3") == []

    # 4. Repeated identical ack is idempotent and preserves original acknowledged_at.
    out2, ack2 = store.acknowledge_delivery("TX-1", "S3", DeliveryStage.DONOR_OUT, donor_did)
    assert out2 == "ok" and ack2 is not None
    assert ack2.acknowledged_at == ack1.acknowledged_at

    # Donor dispatches -> receiver stage becomes pending independently.
    assert store.record_dispatch("TX-1", 18)[0] == "ok"
    # Even after status moved to DISPATCHED, donor ack replay stays idempotent.
    out3, ack3 = store.acknowledge_delivery("TX-1", "S3", DeliveryStage.DONOR_OUT, donor_did)
    assert out3 == "ok" and ack3 is not None
    assert ack3.acknowledged_at == ack1.acknowledged_at

    recv_pending = store.pending_deliveries_for("S1")
    assert [(t.transfer_id, st, t.shipped_qty) for t, st, _ in recv_pending] == [
        ("TX-1", DeliveryStage.RECEIVER_IN, 18)
    ]
    recv_did = recv_pending[0][2]
    assert store.acknowledge_delivery("TX-1", "S3", DeliveryStage.RECEIVER_IN, make_delivery_id("TX-1", "S3", DeliveryStage.RECEIVER_IN))[0] == "unauthorized"
    assert store.acknowledge_delivery("TX-1", "S1", DeliveryStage.DONOR_OUT, make_delivery_id("TX-1", "S1", DeliveryStage.DONOR_OUT))[0] == "unauthorized"

    r_out, r_ack = store.acknowledge_delivery("TX-1", "S1", DeliveryStage.RECEIVER_IN, recv_did)
    assert r_out == "ok" and r_ack is not None
    assert store.pending_deliveries_for("S1") == []

    # Reset clears acks cleanly.
    store.reset()
    assert store.pending_deliveries_for("S3") == []


def test_http_delivery_ack_auth_validation_and_idempotency(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    cloud_main.state.register_result(
        CoordinationResult(sim_day=1, transfers=[_make_transfer("H-ACK", qty=25)])
    )
    donor_did = make_delivery_id("H-ACK", "S3", DeliveryStage.DONOR_OUT)
    s1_hdr = {"X-API-Key": S1_KEY}
    s2_hdr = {"X-API-Key": S2_KEY}
    s3_hdr = {"X-API-Key": S3_KEY}
    admin_hdr = {"X-API-Key": ADMIN_KEY}

    # Pre-validation rejects malformed JSON without valid store key (401, not 422).
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        content=b"{bad-json",
        headers={"Content-Type": "application/json"},
    ).status_code == 401
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        content=b"{bad-json",
        headers={"Content-Type": "application/json", **admin_hdr},
    ).status_code == 401

    # Wrong store, admin key, mismatched store_id vs key -> 401; unknown transfer -> 404; conflict -> 409.
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers=s1_hdr,
    ).status_code == 401
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S1", "stage": "DONOR_OUT", "delivery_id": make_delivery_id("H-ACK", "S1", "DONOR_OUT")},
        headers=s1_hdr,
    ).status_code == 401
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S2", "stage": "DONOR_OUT", "delivery_id": make_delivery_id("H-ACK", "S2", "DONOR_OUT")},
        headers=s2_hdr,
    ).status_code == 401
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers=admin_hdr,
    ).status_code == 401
    assert client.post(
        "/api/v1/transfers/NOPE/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": make_delivery_id("NOPE", "S3", "DONOR_OUT")},
        headers=s3_hdr,
    ).status_code == 404
    assert client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": "bad-id"},
        headers=s3_hdr,
    ).status_code == 409

    # Valid ack succeeds; replay preserves acknowledged_at.
    r1 = client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers=s3_hdr,
    )
    assert r1.status_code == 200
    ts1 = r1.json()["acknowledged_at"]
    r2 = client.post(
        "/api/v1/transfers/H-ACK/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers=s3_hdr,
    )
    assert r2.status_code == 200
    assert r2.json()["acknowledged_at"] == ts1


def test_cloud_restart_preserves_pending_and_acknowledged_state(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "restart_ack.db")
    store = build_state_store(db_url, auto_migrate=True)
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("PEND-1", qty=10),
                _make_transfer("ACKED-1", qty=15),
            ],
        )
    )
    acked_did = make_delivery_id("ACKED-1", "S3", DeliveryStage.DONOR_OUT)
    out, ack1 = store.acknowledge_delivery("ACKED-1", "S3", DeliveryStage.DONOR_OUT, acked_did)
    assert out == "ok" and ack1 is not None
    store.close()

    restarted = build_state_store(db_url, auto_migrate=False)
    try:
        pending = restarted.pending_deliveries_for("S3")
        assert [t.transfer_id for t, _, _ in pending] == ["PEND-1"]
        out2, ack2 = restarted.acknowledge_delivery("ACKED-1", "S3", DeliveryStage.DONOR_OUT, acked_did)
        assert out2 == "ok" and ack2 is not None
        assert ack2.acknowledged_at == ack1.acknowledged_at
    finally:
        restarted.close()


def test_migration_0005_does_not_backfill_legacy_delivery_log(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "mig_0005.db")
    cfg = _alembic_config(db_url)

    # Upgrade to 0004 and insert a pre-13B-6 delivery_log entry for an APPROVED transfer.
    command.upgrade(cfg, "0004_store_metrics_by_day")
    engine = create_engine(db_url, future=True)
    legacy_payload = _make_transfer("LEG-DLV", qty=25).model_dump_json()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO transfers (
                    transfer_id, sim_day, created_at, from_store_id, to_store_id,
                    product_id, quantity, status, payload
                ) VALUES (
                    'LEG-DLV', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                    'P01', 25, 'APPROVED', :payload
                )
                """
            ),
            {"payload": legacy_payload},
        )
        conn.execute(
            text(
                """
                INSERT INTO delivery_log (transfer_id, store_id, delivered_at)
                VALUES ('LEG-DLV', 'S3', '2026-12-25T00:01:00+00:00')
                """
            )
        )
    engine.dispose()

    # Upgrade to 0005 head: legacy delivery_log row is NOT fabricated into delivery_acknowledgements.
    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)
    try:
        assert "delivery_acknowledgements" in inspect(engine).get_table_names()
        with engine.connect() as conn:
            ack_count = conn.execute(text("SELECT COUNT(*) FROM delivery_acknowledgements")).scalar_one()
            leg_count = conn.execute(text("SELECT COUNT(*) FROM delivery_log")).scalar_one()
        assert ack_count == 0
        assert leg_count == 1

        store = build_state_store(db_url, auto_migrate=False)
        try:
            # Because legacy delivery_log is NOT treated as acknowledged, LEG-DLV remains deliverable.
            pending = store.pending_deliveries_for("S3")
            assert [t.transfer_id for t, _, _ in pending] == ["LEG-DLV"]
        finally:
            store.close()
    finally:
        engine.dispose()

    # Downgrade removes only delivery_acknowledgements and preserves transfers + legacy delivery_log.
    command.downgrade(cfg, "0004_store_metrics_by_day")
    engine = create_engine(db_url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "delivery_acknowledgements" not in tables
        assert "delivery_log" in tables
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM transfers")).scalar_one() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_log")).scalar_one() == 1
    finally:
        engine.dispose()


def test_edge_ack_failure_and_restart_retries_ack_without_duplicate_movement(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("E-OUT", from_store="S3", to_store="S1", product_id="P01", qty=10),
                _make_transfer("E-IN", from_store="S2", to_store="S3", product_id="P02", qty=20, status=TransferStatus.DISPATCHED, shipped_qty=14),
            ],
        )
    )
    donor_did = make_delivery_id("E-OUT", "S3", DeliveryStage.DONOR_OUT)
    recv_did = make_delivery_id("E-IN", "S3", DeliveryStage.RECEIVER_IN)
    response_payload = {
        "transfers_out": [
            {"transfer_id": "E-OUT", "product_id": "P01", "quantity": 10, "to_store_id": "S1", "status": "APPROVED"}
        ],
        "transfers_in": [
            {"transfer_id": "E-IN", "product_id": "P02", "quantity": 20, "shipped_qty": 14, "status": "DISPATCHED", "from_store_id": "S2"}
        ],
        "pending_deliveries": [
            {"transfer_id": "E-OUT", "stage": "DONOR_OUT", "delivery_id": donor_did},
            {"transfer_id": "E-IN", "stage": "RECEIVER_IN", "delivery_id": recv_did},
        ],
    }

    fail_acks = {"flag": True}

    def handler(method, url, data, json_body, timeout):
        path = url.replace("http://test-cloud", "")
        if path.endswith("/ack") and fail_acks["flag"]:
            raise requests.ConnectionError("ack response lost")
        r = client.request(method, path, json=json_body, headers={"X-API-Key": S3_KEY})
        return _FakeResponse(r.status_code, r.text)

    db = tmp_path / "edge_S3_ack.db"
    # Run 1: local application commits durably, but /ack fails -> cloud still keeps both pending.
    with EdgeNode(
        "S3",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
    ) as node1:
        p01_start = node1.inventory.products["P01"].on_hand
        node1.apply_transfers(response_payload)
        assert node1.inventory.products["P01"].on_hand == p01_start - 10
        assert node1.inventory.in_transit("P02") == 14
        assert node1.transfers_out == 1
        assert node1.transfers_in == 1
        assert len(cloud_main.state.pending_deliveries_for("S3")) == 2

    # Run 2 (simulated crash/restart): cloud redelivers both -> NO duplicate stock/counter/outbox, /ack succeeds.
    fail_acks["flag"] = False
    with EdgeNode(
        "S3",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
    ) as node2:
        node2.apply_transfers(response_payload)
        assert node2.inventory.products["P01"].on_hand == p01_start - 10
        assert node2.inventory.in_transit("P02") == 14
        assert node2.transfers_out == 1
        assert node2.transfers_in == 1
        assert len(node2.ledger.pending_outbox()) == 1  # single DISPATCH_CONFIRM only
        assert cloud_main.state.pending_deliveries_for("S3") == []


def test_concurrent_polling_and_ack_never_loses_or_corrupts(tmp_path: Path) -> None:
    store = build_state_store(_sqlite_url(tmp_path / "race_ack.db"), auto_migrate=True)
    try:
        store.register_result(
            CoordinationResult(
                sim_day=1,
                transfers=[_make_transfer("RACE-ACK", qty=20)],
            )
        )
        did = make_delivery_id("RACE-ACK", "S3", DeliveryStage.DONOR_OUT)
        barrier = threading.Barrier(6, timeout=10)

        def _worker(idx: int):
            barrier.wait()
            if idx % 2 == 0:
                return ("ack", store.acknowledge_delivery("RACE-ACK", "S3", DeliveryStage.DONOR_OUT, did))
            return ("poll", [t.transfer_id for t in store.pop_transfers_for("S3")])

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_worker, range(6)))

        acks = [res for kind, res in results if kind == "ack"]
        assert all(outcome == "ok" and ack is not None for outcome, ack in acks)
        assert len({ack.acknowledged_at for _outcome, ack in acks if ack is not None}) == 1
        # After all acks committed, pending list is empty.
        assert store.pop_transfers_for("S3") == []
    finally:
        store.close()
