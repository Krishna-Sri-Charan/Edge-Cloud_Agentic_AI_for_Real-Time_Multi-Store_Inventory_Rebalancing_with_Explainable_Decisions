"""Phase 8 tests for the human approval workflow (D4)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import inspect, text

import cloud_service.main as cloud_main
from cloud_service.db import create_db_engine
from cloud_service.state_store import InMemoryStateStore, build_state_store
from common.config import ROOT_DIR, AppConfig
from common.schemas import (
    CoordinationResult,
    ProductState,
    TransferRecommendation,
    TransferStatus,
)
from edge_service.main import EdgeNode

ADMIN_KEY = "phase8-test-admin-key"


def _sqlite_url(path: Path) -> str:
    return f"sqlite:///{path.as_posix()}"


def _make_transfer(
    tid: str,
    *,
    sim_day: int = 1,
    from_store: str = "S3",
    to_store: str = "S1",
    qty: int = 20,
    status: TransferStatus = TransferStatus.PROPOSED,
    expires_after_day: int | None = 3,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        created_at=datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
        sim_day=sim_day,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id="P01",
        quantity=qty,
        expected_benefit=500.0,
        transfer_cost=160.0,
        net_benefit=340.0,
        headline=f"Move {qty} P01 {from_store}->{to_store}",
        explanation=["Shortage cover justification"],
        status=status,
        expires_after_day=expires_after_day,
    )


def _post_imbalance_all_stores(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    sim_day: int = 1,
) -> dict:
    s1_products = [
        ProductState(
            product_id=p.id,
            on_hand=3 if p.id == "P01" else 60,
            recent_sales=[20.0] * 28,
            censored_days=[False] * 28,
        )
        for p in cfg.products
    ]
    s2_products = [
        ProductState(
            product_id=p.id,
            on_hand=80,
            recent_sales=[10.0] * 28,
            censored_days=[False] * 28,
        )
        for p in cfg.products
    ]
    s3_products = [
        ProductState(
            product_id=p.id,
            on_hand=900 if p.id == "P01" else 80,
            recent_sales=[20.0] * 28 if p.id == "P01" else [10.0] * 28,
            censored_days=[False] * 28,
        )
        for p in cfg.products
    ]
    r1 = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=sim_day, products=s1_products))
    r2 = client.post("/api/v1/state", json=make_state_payload("S2", sim_day=sim_day, products=s2_products))
    r3 = client.post("/api/v1/state", json=make_state_payload("S3", sim_day=sim_day, products=s3_products))
    assert r1.status_code == r2.status_code == r3.status_code == 200
    return r3.json()


def test_require_approval_false_delivers_immediately(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cloud_main.cfg.policy, "require_approval", False)
    s3_resp = _post_imbalance_all_stores(client, cfg, make_state_payload, sim_day=1)
    assert len(s3_resp["transfers_out"]) >= 1
    assert s3_resp["transfers_out"][0]["status"] == "APPROVED"


def test_proposed_not_delivered_until_approved_then_reaches_both_stores_once(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setattr(cloud_main.cfg.policy, "require_approval", True)
    monkeypatch.setattr(cloud_main.cfg.policy, "approval_expiry_days", 2)
    admin_hdr = {"X-API-Key": ADMIN_KEY}

    # Coordination creates PROPOSED transfers; S3 must NOT receive them yet.
    s3_resp = _post_imbalance_all_stores(client, cfg, make_state_payload, sim_day=1)
    assert s3_resp["transfers_out"] == []
    assert s3_resp["transfers_in"] == []

    # S1 polling again must also receive nothing while PROPOSED.
    s1_poll = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=1))
    assert s1_poll.status_code == 200
    assert s1_poll.json()["transfers_in"] == []

    # Snapshot exposes pending_transfers with expiry = 1 + 2 = 3.
    snap = client.get("/api/v1/snapshot", headers=admin_hdr).json()
    assert len(snap["pending_transfers"]) >= 1
    t = snap["pending_transfers"][0]
    tid = t["transfer_id"]
    assert t["status"] == "PROPOSED"
    assert t["expires_after_day"] == 3

    # Receiver cannot mark PROPOSED transfer RECEIVED.
    bad_recv = client.post(f"/api/v1/transfers/{tid}/received")
    assert bad_recv.status_code == 409

    # Approve it as admin.
    ok = client.post(
        f"/api/v1/transfers/{tid}/approve",
        json={"approver": "alice", "note": "Verified donor stock"},
        headers=admin_hdr,
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["status"] == "APPROVED"
    assert body["decided_by"] == "alice"
    assert body["decision_note"] == "Verified donor stock"
    assert body["decided_at"] is not None

    # Double-approve must return 409.
    dup = client.post(
        f"/api/v1/transfers/{tid}/approve",
        json={"approver": "bob"},
        headers=admin_hdr,
    )
    assert dup.status_code == 409

    # Reject after approve must return 409.
    rej_after = client.post(
        f"/api/v1/transfers/{tid}/reject",
        json={"approver": "bob"},
        headers=admin_hdr,
    )
    assert rej_after.status_code == 409

    # Donor (S3) receives APPROVED transfer without premature DISPATCHED transition.
    donor_id = t["from_store_id"]
    recv_id = t["to_store_id"]
    qty = t["quantity"]
    first_poll = client.post("/api/v1/state", json=make_state_payload(donor_id, sim_day=1)).json()
    assert [x["transfer_id"] for x in first_poll["transfers_out"]] == [tid]
    assert first_poll["transfers_out"][0]["status"] == "APPROVED"
    donor_meta = first_poll["pending_deliveries"][0]
    assert donor_meta["transfer_id"] == tid
    assert donor_meta["stage"] == "DONOR_OUT"

    # Unacknowledged poll still returns the same donor delivery (safe redelivery).
    donor_retry = client.post("/api/v1/state", json=make_state_payload(donor_id, sim_day=1)).json()
    assert [x["transfer_id"] for x in donor_retry["transfers_out"]] == [tid]
    ack_d = client.post(
        f"/api/v1/transfers/{tid}/ack",
        json={"store_id": donor_id, "stage": "DONOR_OUT", "delivery_id": donor_meta["delivery_id"]},
    )
    assert ack_d.status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload(donor_id, sim_day=1)).json()["transfers_out"] == []

    # Receiver (S1) must NOT see the transfer before donor confirms dispatch.
    early_recv_poll = client.post("/api/v1/state", json=make_state_payload(recv_id, sim_day=1)).json()
    assert early_recv_poll["transfers_in"] == []

    # Donor confirms dispatch -> now receiver sees it with authoritative shipped_qty until acked.
    disp = client.post(
        f"/api/v1/transfers/{tid}/dispatched",
        json={"shipped_qty": qty},
    )
    assert disp.status_code == 200
    assert disp.json()["status"] == "DISPATCHED"
    assert disp.json()["shipped_qty"] == qty

    second_poll = client.post("/api/v1/state", json=make_state_payload(recv_id, sim_day=1)).json()
    assert [x["transfer_id"] for x in second_poll["transfers_in"]] == [tid]
    assert second_poll["transfers_in"][0]["shipped_qty"] == qty
    recv_meta = second_poll["pending_deliveries"][0]
    assert recv_meta["stage"] == "RECEIVER_IN"

    # Ack receiver delivery -> neither store gets it again.
    ack_r = client.post(
        f"/api/v1/transfers/{tid}/ack",
        json={"store_id": recv_id, "stage": "RECEIVER_IN", "delivery_id": recv_meta["delivery_id"]},
    )
    assert ack_r.status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload(donor_id, sim_day=1)).json()["transfers_out"] == []
    assert client.post("/api/v1/state", json=make_state_payload(recv_id, sim_day=1)).json()["transfers_in"] == []

    # Now receiver can mark RECEIVED with received_qty (and repeat idempotently).
    assert client.post(f"/api/v1/transfers/{tid}/received", json={"received_qty": qty}).status_code == 200
    assert client.post(f"/api/v1/transfers/{tid}/received", json={"received_qty": qty}).status_code == 200


def test_reject_and_expiry_prevent_delivery_and_update_kpis(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    admin_hdr = {"X-API-Key": ADMIN_KEY}

    t_rej = _make_transfer("T-REJ", sim_day=1, expires_after_day=5)
    t_exp = _make_transfer("T-EXP", sim_day=1, expires_after_day=2)
    t_app = _make_transfer("T-APP", sim_day=1, expires_after_day=5)
    cloud_main.state.register_result(CoordinationResult(sim_day=1, transfers=[t_rej, t_exp, t_app]))
    cloud_main.state.sim_day = 1

    # Reject T-REJ with note.
    rej = client.post(
        "/api/v1/transfers/T-REJ/reject",
        json={"approver": "carol", "note": "Supplier truck already en route"},
        headers=admin_hdr,
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "REJECTED"
    assert rej.json()["decision_note"] == "Supplier truck already en route"

    # Approve T-APP.
    app_ok = client.post(
        "/api/v1/transfers/T-APP/approve",
        json={"approver": "carol"},
        headers=admin_hdr,
    )
    assert app_ok.status_code == 200

    # Advance sim_day past T-EXP's expiry (2 < 3) and try to approve T-EXP -> 409 + EXPIRED.
    cloud_main.state.sim_day = 3
    exp_resp = client.post(
        "/api/v1/transfers/T-EXP/approve",
        json={"approver": "carol"},
        headers=admin_hdr,
    )
    assert exp_resp.status_code == 409
    assert cloud_main.state.get_transfer("T-EXP").status == TransferStatus.EXPIRED

    # Only T-APP reaches S3 (donor), then S1 (receiver) only after donor confirms dispatch.
    assert [t.transfer_id for t in cloud_main.state.pop_transfers_for("S3")] == ["T-APP"]
    assert cloud_main.state.pop_transfers_for("S1") == []
    d_out, _ = cloud_main.state.record_dispatch("T-APP", 20)
    assert d_out == "ok"
    assert [t.transfer_id for t in cloud_main.state.pop_transfers_for("S1")] == ["T-APP"]

    # Query filter ?status=REJECTED works.
    filtered = client.get("/api/v1/transfers?status=REJECTED", headers=admin_hdr)
    assert filtered.status_code == 200
    assert [t["transfer_id"] for t in filtered.json()] == ["T-REJ"]

    # KPIs (Decision A4): units_transferred counts ONLY approved/executed (20, not 60).
    kpis = cloud_main.state.kpis()
    assert kpis["transfers_recommended"] == 3.0
    assert kpis["transfers_approved"] == 1.0
    assert kpis["transfers_rejected"] == 1.0
    assert kpis["transfers_expired"] == 1.0
    assert kpis["transfers_proposed"] == 0.0
    assert kpis["units_transferred"] == 20.0
    assert kpis["approval_rate"] == 50.0


def test_approve_validation_and_unset_admin_key_fails_closed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    cloud_main.state.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer("T-1")]))
    resp_503 = client.post("/api/v1/transfers/T-1/approve", json={"approver": "alice"})
    assert resp_503.status_code == 503

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    hdr = {"X-API-Key": ADMIN_KEY}
    assert client.post("/api/v1/transfers/T-1/approve", json={"approver": "   "}, headers=hdr).status_code == 422
    assert (
        client.post(
            "/api/v1/transfers/T-1/approve",
            json={"approver": "alice", "note": "x" * 501},
            headers=hdr,
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/transfers/UNKNOWN/approve",
            json={"approver": "alice"},
            headers=hdr,
        ).status_code
        == 404
    )


def test_concurrent_double_approval_allows_only_one_winner(tmp_path: Path) -> None:
    for backend in ("memory", "sqlite"):
        if backend == "memory":
            store = InMemoryStateStore()
        else:
            store = build_state_store(_sqlite_url(tmp_path / "race.db"), auto_migrate=True)
        try:
            store.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer("T-RACE")]))

            def _try_approve(user: str) -> str:
                outcome, _ = store.record_decision(
                    "T-RACE",
                    TransferStatus.APPROVED,
                    approver=user,
                    current_sim_day=1,
                )
                return outcome

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(_try_approve, ["alice", "bob"]))

            assert sorted(outcomes) == ["invalid_state", "ok"]
            final = store.get_transfer("T-RACE")
            assert final is not None
            assert final.status == TransferStatus.APPROVED
            assert final.decided_by in {"alice", "bob"}
        finally:
            store.close()


def test_sqlite_approval_persistence_two_store_delivery_and_alembic_roundtrip(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "approval.db"
    url = _sqlite_url(db_path)

    # Upgrade to 0001, insert a legacy PENDING row, upgrade to 0002 -> migrates to APPROVED.
    cfg_ini = Config(str(ROOT_DIR / "alembic.ini"))
    cfg_ini.set_main_option("script_location", str(ROOT_DIR / "alembic"))
    cfg_ini.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    cfg_ini.attributes["database_url"] = url
    command.upgrade(cfg_ini, "0001_initial_cloud_state")

    import json

    legacy_payload = json.loads(_make_transfer("LEGACY-1", status=TransferStatus.APPROVED).model_dump_json())
    legacy_payload["status"] = "PENDING"

    engine = create_db_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO transfers ("
                "transfer_id, sim_day, created_at, from_store_id, to_store_id, "
                "product_id, quantity, status, payload"
                ") VALUES ('LEGACY-1', 1, '2025-07-01T12:00:00+00:00', 'S3', 'S1', 'P01', 10, 'PENDING', :payload)"
            ),
            {"payload": json.dumps(legacy_payload)},
        )
    engine.dispose()

    command.upgrade(cfg_ini, "head")
    engine = create_db_engine(url)
    cols = {c["name"] for c in inspect(engine).get_columns("transfers")}
    assert {"decided_by", "decided_at", "decision_note", "expires_after_day"}.issubset(cols)
    with engine.connect() as conn:
        status_val = conn.execute(
            text("SELECT status FROM transfers WHERE transfer_id = 'LEGACY-1'")
        ).scalar_one()
        assert status_val == "APPROVED"
        # Confirm serialized JSON payload still contains legacy PENDING (reproduces real upgrade).
        raw_payload = json.loads(
            conn.execute(
                text("SELECT payload FROM transfers WHERE transfer_id = 'LEGACY-1'")
            ).scalar_one()
        )
        assert raw_payload["status"] == "PENDING"
    engine.dispose()

    # Exercise full SqlStateStore persistence across restart (including legacy hydration).
    store = build_state_store(url, auto_migrate=False)
    legacy_hydrated = store.get_transfer("LEGACY-1")
    assert legacy_hydrated is not None
    assert legacy_hydrated.status == TransferStatus.APPROVED
    store.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                _make_transfer("P-KEEP", sim_day=2, expires_after_day=5),
                _make_transfer("P-EXPIRE", sim_day=2, expires_after_day=2),
            ],
        )
    )
    legacy_pending = store.pending_deliveries_for("S3")
    assert legacy_pending[0][0].transfer_id == "LEGACY-1"
    assert store.acknowledge_delivery("LEGACY-1", "S3", legacy_pending[0][1], legacy_pending[0][2])[0] == "ok"
    outcome, rec = store.record_decision(
        "P-KEEP",
        TransferStatus.APPROVED,
        approver="dana",
        note="Looks solid",
        current_sim_day=2,
    )
    assert outcome == "ok" and rec is not None
    assert store.expire_stale_transfers(current_sim_day=3) == 1
    store.close()

    restarted = build_state_store(url, auto_migrate=False)
    try:
        kept = restarted.get_transfer("P-KEEP")
        expired = restarted.get_transfer("P-EXPIRE")
        assert kept is not None and kept.status == TransferStatus.APPROVED
        assert kept.decided_by == "dana"
        assert kept.decision_note == "Looks solid"
        assert kept.decided_at is not None
        assert expired is not None and expired.status == TransferStatus.EXPIRED

        # Approved transfer reaches donor first; receiver sees it only after dispatch confirmation.
        donor_pending = restarted.pending_deliveries_for("S3")
        assert [(t.transfer_id, st.value) for t, st, _ in donor_pending] == [("P-KEEP", "DONOR_OUT")]
        assert restarted.acknowledge_delivery("P-KEEP", "S3", donor_pending[0][1], donor_pending[0][2])[0] == "ok"
        assert restarted.pop_transfers_for("S1") == []
        assert restarted.record_dispatch("P-KEEP", 20)[0] == "ok"
        recv_pending = restarted.pending_deliveries_for("S1")
        assert [(t.transfer_id, st.value) for t, st, _ in recv_pending] == [("P-KEEP", "RECEIVER_IN")]
        assert restarted.acknowledge_delivery("P-KEEP", "S1", recv_pending[0][1], recv_pending[0][2])[0] == "ok"
        assert restarted.pop_transfers_for("S3") == []
        assert restarted.pop_transfers_for("S1") == []
    finally:
        restarted.close()

    # F-06: Downgrade past 0003 MUST refuse because P-KEEP has recorded dispatch accounting.
    with pytest.raises(RuntimeError, match="Refusing to downgrade migration 0003"):
        command.downgrade(cfg_ini, "0001_initial_cloud_state")
    engine = create_db_engine(url)
    try:
        with engine.connect() as conn:
            row = conn.execute(
                text("SELECT status, shipped_qty FROM transfers WHERE transfer_id = 'P-KEEP'")
            ).one()
            assert row == ("DISPATCHED", 20)
    finally:
        engine.dispose()


def test_edge_defensive_guard_skips_unapproved_transfers() -> None:
    with EdgeNode("S3", cloud_url="http://fake-cloud", persist=False) as node:
        p01_before = node.inventory.products["P01"].on_hand
        node.apply_transfers(
            {
                "transfers_out": [
                    {
                        "transfer_id": "T-PROP",
                        "product_id": "P01",
                        "quantity": 10,
                        "to_store_id": "S1",
                        "status": "PROPOSED",
                    },
                    {
                        "transfer_id": "T-REJ",
                        "product_id": "P01",
                        "quantity": 10,
                        "to_store_id": "S1",
                        "status": "REJECTED",
                    },
                    {
                        "transfer_id": "T-EXP",
                        "product_id": "P01",
                        "quantity": 10,
                        "to_store_id": "S1",
                        "status": "EXPIRED",
                    },
                ],
                "transfers_in": [
                    {
                        "transfer_id": "T-IN-PROP",
                        "product_id": "P02",
                        "quantity": 15,
                        "from_store_id": "S2",
                        "status": "PROPOSED",
                    }
                ],
            }
        )
        assert node.transfers_out == 0
        assert node.transfers_in == 0
        assert node.inventory.products["P01"].on_hand == p01_before
        assert node.inventory.in_transit("P02") == 0


@pytest.mark.skipif(
    not __import__("os").getenv("TEST_POSTGRES_URL"),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL approval verification deferred",
)
def test_postgres_approval_workflow_roundtrip() -> None:
    """Verify atomic PostgreSQL approval locking across independent connections/transactions."""
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from cloud_service.db import run_migrations

    url = os.environ["TEST_POSTGRES_URL"]
    run_migrations(url)

    # Two independent engines/pools so FOR UPDATE runs across distinct DB connections/txs.
    store_a = build_state_store(url, auto_migrate=False)
    store_b = build_state_store(url, auto_migrate=False)
    try:
        store_a.reset()
        store_a.register_result(
            CoordinationResult(
                sim_day=1,
                transfers=[
                    _make_transfer("PG-APP-1", status=TransferStatus.PROPOSED, expires_after_day=3),
                    _make_transfer("PG-REJ-1", status=TransferStatus.PROPOSED, expires_after_day=3),
                    _make_transfer("PG-EXP-1", status=TransferStatus.PROPOSED, expires_after_day=1),
                ],
            )
        )

        # Unapproved transfers must never be delivered.
        assert store_a.pop_transfers_for("S3") == []
        assert store_a.pop_transfers_for("S1") == []

        # Concurrent double-approval across independent connections: exactly one winner.
        barrier = threading.Barrier(2, timeout=10)

        def _approve(target_store, approver: str):
            try:
                barrier.wait()
            except threading.BrokenBarrierError as exc:
                raise AssertionError("Concurrent approval barrier timed out or broke") from exc
            return target_store.record_decision(
                "PG-APP-1",
                TransferStatus.APPROVED,
                approver=approver,
                note=f"decision by {approver}",
                current_sim_day=1,
            )[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_a = pool.submit(_approve, store_a, "alice")
            f_b = pool.submit(_approve, store_b, "bob")
            outcomes = sorted([f_a.result(timeout=30), f_b.result(timeout=30)])
        assert outcomes == ["invalid_state", "ok"]

        # Reject and expire paths prevent delivery.
        rej_outcome, rej_rec = store_b.record_decision(
            "PG-REJ-1",
            TransferStatus.REJECTED,
            approver="carol",
            note="Supplier en route",
            current_sim_day=1,
        )
        assert rej_outcome == "ok" and rej_rec is not None and rej_rec.status == TransferStatus.REJECTED
        assert store_a.expire_stale_transfers(current_sim_day=2) == 1
        expired = store_b.get_transfer("PG-EXP-1")
        assert expired is not None and expired.status == TransferStatus.EXPIRED

        # Approved transfer reaches donor first, then receiver only after dispatch confirmation.
        donor_pending = store_b.pending_deliveries_for("S3")
        assert [t.transfer_id for t, _, _ in donor_pending] == ["PG-APP-1"]
        assert store_b.acknowledge_delivery("PG-APP-1", "S3", donor_pending[0][1], donor_pending[0][2])[0] == "ok"
        assert store_a.pop_transfers_for("S1") == []
        assert store_a.record_dispatch("PG-APP-1", 20)[0] == "ok"
        recv_pending = store_a.pending_deliveries_for("S1")
        assert [t.transfer_id for t, _, _ in recv_pending] == ["PG-APP-1"]
        assert store_a.acknowledge_delivery("PG-APP-1", "S1", recv_pending[0][1], recv_pending[0][2])[0] == "ok"
        assert store_a.pop_transfers_for("S3") == []
        assert store_b.pop_transfers_for("S1") == []
    finally:
        store_a.reset()
        store_a.close()
        store_b.close()
