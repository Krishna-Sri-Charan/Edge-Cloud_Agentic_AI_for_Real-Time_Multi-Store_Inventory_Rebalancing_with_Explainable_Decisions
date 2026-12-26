"""Focused Phase 13B-6.1 tests for durable delivery offers and proven late acknowledgements."""

from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, select, text, update
from sqlalchemy.exc import IntegrityError

import cloud_service.main as cloud_main
from cloud_service.db import create_db_engine, delivery_offers, transfers
from cloud_service.state_store import (
    InMemoryStateStore,
    SqlStateStore,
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

S1_KEY = "s1-offer-key"
S2_KEY = "s2-offer-key"
S3_KEY = "s3-offer-key"
ADMIN_KEY = "admin-offer-key"


def _postgres_url_configured() -> bool:
    return bool((os.getenv("TEST_POSTGRES_URL") or "").strip())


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
    qty: int = 25,
    status: TransferStatus = TransferStatus.APPROVED,
    shipped_qty: int | None = None,
    dispatched_at: datetime | None = None,
    received_qty: int | None = None,
    received_at: datetime | None = None,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        sim_day=1,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id="P01",
        quantity=qty,
        status=status,
        shipped_qty=shipped_qty,
        dispatched_at=dispatched_at,
        received_qty=received_qty,
        received_at=received_at,
    )


def _offer_record(
    store: StateStoreProtocol, transfer_id: str, store_id: str, stage: DeliveryStage
) -> tuple[str, str] | None:
    if isinstance(store, InMemoryStateStore):
        found = store.delivery_offers.get((transfer_id, store_id, stage.value))
        return (found[0], found[1].isoformat()) if found else None
    assert isinstance(store, SqlStateStore)
    with store._engine.connect() as conn:
        row = conn.execute(
            select(delivery_offers.c.delivery_id, delivery_offers.c.offered_at).where(
                (delivery_offers.c.transfer_id == transfer_id)
                & (delivery_offers.c.store_id == store_id)
                & (delivery_offers.c.stage == stage.value)
            )
        ).first()
    return (str(row[0]), str(row[1])) if row else None


def _all_offers_count(store: StateStoreProtocol) -> int:
    if isinstance(store, InMemoryStateStore):
        return len(store.delivery_offers)
    assert isinstance(store, SqlStateStore)
    with store._engine.connect() as conn:
        return int(conn.execute(select(text("COUNT(*) FROM delivery_offers"))).scalar_one())


@pytest.fixture(params=["memory", "sqlite"])
def store_pair(request, tmp_path: Path) -> Iterator[StateStoreProtocol]:
    if request.param == "memory":
        store: StateStoreProtocol = InMemoryStateStore()
    else:
        store = build_state_store(_sqlite_url(tmp_path / "offers.db"), auto_migrate=True)
    try:
        yield store
    finally:
        store.close()


def test_offer_insertion_idempotency_ineligible_and_wrong_recipient(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("OK-APP", status=TransferStatus.APPROVED),
                _make_transfer("INEL-PROP", status=TransferStatus.PROPOSED),
                _make_transfer("INEL-REJ", status=TransferStatus.REJECTED),
                _make_transfer("INEL-EXP", status=TransferStatus.EXPIRED),
                _make_transfer("INEL-CANC", status=TransferStatus.CANCELLED, shipped_qty=0, dispatched_at=now),
                _make_transfer("INEL-LEG", status=TransferStatus.DISPATCHED, shipped_qty=None),
                _make_transfer("INEL-RECV", status=TransferStatus.RECEIVED, shipped_qty=10, dispatched_at=now, received_qty=10, received_at=now),
            ],
        )
    )

    # Wrong recipients polling create zero offers.
    assert store.issue_deliveries_for("S1") == []
    assert store.issue_deliveries_for("S2") == []
    assert _all_offers_count(store) == 0

    # Read-only pending_deliveries_for does NOT insert any offer.
    pending_ro = store.pending_deliveries_for("S3")
    assert [t.transfer_id for t, _, _ in pending_ro] == ["OK-APP"]
    assert _all_offers_count(store) == 0

    # First issue_deliveries_for records offer for ONLY eligible OK-APP.
    first = store.issue_deliveries_for("S3")
    assert [(t.transfer_id, st) for t, st, _ in first] == [("OK-APP", DeliveryStage.DONOR_OUT)]
    assert _all_offers_count(store) == 1
    did = make_delivery_id("OK-APP", "S3", DeliveryStage.DONOR_OUT)
    offer1 = _offer_record(store, "OK-APP", "S3", DeliveryStage.DONOR_OUT)
    assert offer1 is not None and offer1[0] == did

    # Repeated poll preserves original offered_at and delivery_id, and does NOT hide delivery.
    second = store.issue_deliveries_for("S3")
    assert [(t.transfer_id, st, d) for t, st, d in second] == [
        ("OK-APP", DeliveryStage.DONOR_OUT, did)
    ]
    offer2 = _offer_record(store, "OK-APP", "S3", DeliveryStage.DONOR_OUT)
    assert offer2 == offer1

    # Reset clears offers cleanly.
    store.reset()
    assert _all_offers_count(store) == 0


def test_late_ack_with_offer_and_rejection_without_offer_parity(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("D-DISP-OFFER", qty=20),
                _make_transfer("D-CANC-OFFER", qty=20),
            ],
        )
    )
    store.issue_deliveries_for("S3")
    # Add unoffered transfers AFTER the donor poll.
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("D-NO-OFFER", qty=20),
                _make_transfer("R-OFFER", qty=20),
                _make_transfer("R-NO-OFFER", qty=20),
            ],
        )
    )

    # Advance all donor transfers.
    assert store.record_dispatch("D-DISP-OFFER", 15)[0] == "ok"
    assert store.record_dispatch("D-CANC-OFFER", 0)[0] == "ok"
    assert store.record_dispatch("D-NO-OFFER", 12)[0] == "ok"
    assert store.record_dispatch("R-OFFER", 18)[0] == "ok"

    # Offer RECEIVER_IN for R-OFFER only.
    recv_issued = store.issue_deliveries_for("S1")
    assert sorted(t.transfer_id for t, st, _ in recv_issued if st == DeliveryStage.RECEIVER_IN) == [
        "D-DISP-OFFER",
        "D-NO-OFFER",
        "R-OFFER",
    ]
    # Add R-NO-OFFER dispatch + receipt WITHOUT ever offering RECEIVER_IN to S1.
    assert store.record_dispatch("R-NO-OFFER", 14)[0] == "ok"
    assert store.record_receipt("R-OFFER", 18)[0] == "ok"
    assert store.record_receipt("R-NO-OFFER", 14)[0] == "ok"

    # 1. DONOR_OUT late ack succeeds for offered APPROVED -> DISPATCHED.
    dd_did = make_delivery_id("D-DISP-OFFER", "S3", DeliveryStage.DONOR_OUT)
    out_dd, ack_dd = store.acknowledge_delivery("D-DISP-OFFER", "S3", DeliveryStage.DONOR_OUT, dd_did)
    assert out_dd == "ok" and ack_dd is not None
    # Replay preserves original acknowledged_at.
    out_dd2, ack_dd2 = store.acknowledge_delivery("D-DISP-OFFER", "S3", DeliveryStage.DONOR_OUT, dd_did)
    assert out_dd2 == "ok" and ack_dd2 is not None and ack_dd2.acknowledged_at == ack_dd.acknowledged_at

    # 2. DONOR_OUT late ack succeeds for offered APPROVED -> CANCELLED.
    dc_did = make_delivery_id("D-CANC-OFFER", "S3", DeliveryStage.DONOR_OUT)
    out_dc, ack_dc = store.acknowledge_delivery("D-CANC-OFFER", "S3", DeliveryStage.DONOR_OUT, dc_did)
    assert out_dc == "ok" and ack_dc is not None

    # 3. RECEIVER_IN late ack succeeds for offered DISPATCHED -> RECEIVED.
    ro_did = make_delivery_id("R-OFFER", "S1", DeliveryStage.RECEIVER_IN)
    out_ro, ack_ro = store.acknowledge_delivery("R-OFFER", "S1", DeliveryStage.RECEIVER_IN, ro_did)
    assert out_ro == "ok" and ack_ro is not None
    out_ro2, ack_ro2 = store.acknowledge_delivery("R-OFFER", "S1", DeliveryStage.RECEIVER_IN, ro_did)
    assert out_ro2 == "ok" and ack_ro2 is not None and ack_ro2.acknowledged_at == ack_ro.acknowledged_at

    # 4. Late ack WITHOUT offer is rejected (both DONOR_OUT and RECEIVER_IN).
    assert store.acknowledge_delivery(
        "D-NO-OFFER", "S3", DeliveryStage.DONOR_OUT, make_delivery_id("D-NO-OFFER", "S3", DeliveryStage.DONOR_OUT)
    )[0] == "invalid_state"
    assert store.acknowledge_delivery(
        "R-NO-OFFER", "S1", DeliveryStage.RECEIVER_IN, make_delivery_id("R-NO-OFFER", "S1", DeliveryStage.RECEIVER_IN)
    )[0] == "invalid_state"

    # 5. Wrong store, wrong stage, wrong delivery_id, unknown transfer remain rejected after transition.
    assert store.acknowledge_delivery("D-DISP-OFFER", "S1", DeliveryStage.DONOR_OUT, make_delivery_id("D-DISP-OFFER", "S1", DeliveryStage.DONOR_OUT))[0] == "unauthorized"
    assert store.acknowledge_delivery("D-DISP-OFFER", "S3", DeliveryStage.RECEIVER_IN, make_delivery_id("D-DISP-OFFER", "S3", DeliveryStage.RECEIVER_IN))[0] == "unauthorized"
    assert store.acknowledge_delivery("D-DISP-OFFER", "S3", DeliveryStage.DONOR_OUT, "wrong-did")[0] == "conflict"
    assert store.acknowledge_delivery("NO-SUCH", "S3", DeliveryStage.DONOR_OUT, make_delivery_id("NO-SUCH", "S3", DeliveryStage.DONOR_OUT))[0] == "not_found"
    assert store.acknowledge_delivery("R-OFFER", "S3", DeliveryStage.RECEIVER_IN, make_delivery_id("R-OFFER", "S3", DeliveryStage.RECEIVER_IN))[0] == "unauthorized"
    assert store.acknowledge_delivery("R-OFFER", "S1", DeliveryStage.DONOR_OUT, make_delivery_id("R-OFFER", "S1", DeliveryStage.DONOR_OUT))[0] == "unauthorized"
    assert store.acknowledge_delivery("R-OFFER", "S1", DeliveryStage.RECEIVER_IN, "wrong-did")[0] == "conflict"


def test_http_post_state_records_offer_and_allows_late_ack(
    client: TestClient,
    make_state_payload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)

    cloud_main.state.register_result(
        CoordinationResult(sim_day=1, transfers=[_make_transfer("HTTP-LATE", qty=20)])
    )
    # Donor polls via POST /api/v1/state -> records DONOR_OUT offer.
    s3_poll = client.post(
        "/api/v1/state",
        json=make_state_payload("S3", sim_day=1),
        headers={"X-API-Key": S3_KEY},
    )
    assert s3_poll.status_code == 200
    donor_did = s3_poll.json()["pending_deliveries"][0]["delivery_id"]

    # Donor dispatch advances transfer BEFORE /ack arrives.
    disp = client.post(
        "/api/v1/transfers/HTTP-LATE/dispatched",
        json={"shipped_qty": 16},
        headers={"X-API-Key": S3_KEY},
    )
    assert disp.status_code == 200

    # Late DONOR_OUT ack succeeds with HTTP 200 and preserves timestamp on replay.
    ack1 = client.post(
        "/api/v1/transfers/HTTP-LATE/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers={"X-API-Key": S3_KEY},
    )
    assert ack1.status_code == 200
    ack2 = client.post(
        "/api/v1/transfers/HTTP-LATE/ack",
        json={"store_id": "S3", "stage": "DONOR_OUT", "delivery_id": donor_did},
        headers={"X-API-Key": S3_KEY},
    )
    assert ack2.status_code == 200
    assert ack2.json()["acknowledged_at"] == ack1.json()["acknowledged_at"]

    # Receiver polls -> records RECEIVER_IN offer -> receives -> late RECEIVER_IN ack succeeds.
    s1_poll = client.post(
        "/api/v1/state",
        json=make_state_payload("S1", sim_day=1),
        headers={"X-API-Key": S1_KEY},
    )
    assert s1_poll.status_code == 200
    recv_did = s1_poll.json()["pending_deliveries"][0]["delivery_id"]
    recv = client.post(
        "/api/v1/transfers/HTTP-LATE/received",
        json={"received_qty": 16},
        headers={"X-API-Key": S1_KEY},
    )
    assert recv.status_code == 200
    r_ack = client.post(
        "/api/v1/transfers/HTTP-LATE/ack",
        json={"store_id": "S1", "stage": "RECEIVER_IN", "delivery_id": recv_did},
        headers={"X-API-Key": S1_KEY},
    )
    assert r_ack.status_code == 200


def test_concurrent_issue_and_status_transition_preserves_offer_invariant(tmp_path: Path) -> None:
    """Thread-serialized SQLite invariant test (not PostgreSQL row-lock contention)."""
    store = build_state_store(_sqlite_url(tmp_path / "race_offer.db"), auto_migrate=True)
    try:
        for i in range(10):
            tid = f"RACE-OFF-{i}"
            store.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer(tid, qty=10)]))
            barrier = threading.Barrier(2, timeout=10)

            def _issue():
                barrier.wait()
                return store.issue_deliveries_for("S3")

            def _dispatch():
                barrier.wait()
                return store.record_dispatch(tid, 10)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_iss = pool.submit(_issue)
                f_disp = pool.submit(_dispatch)
                issued = f_iss.result(timeout=15)
                disp_out, _ = f_disp.result(timeout=15)

            assert disp_out == "ok"
            issued_ids = {t.transfer_id for t, _, _ in issued}
            offer = _offer_record(store, tid, "S3", DeliveryStage.DONOR_OUT)
            did = make_delivery_id(tid, "S3", DeliveryStage.DONOR_OUT)
            ack_out, _ = store.acknowledge_delivery(tid, "S3", DeliveryStage.DONOR_OUT, did)

            if tid in issued_ids:
                # If issued while APPROVED, offer MUST exist and late ack MUST succeed.
                assert offer is not None and offer[0] == did
                assert ack_out == "ok"
            else:
                # If dispatch committed first, NO stale offer may exist and late ack MUST fail.
                assert offer is None
                assert ack_out == "invalid_state"
    finally:
        store.close()


def test_migration_0006_upgrade_downgrade_and_no_legacy_backfill(tmp_path: Path) -> None:
    db_url = _sqlite_url(tmp_path / "mig_0006.db")
    cfg = _alembic_config(db_url)

    # Upgrade to 0005 and insert a transfer with legacy delivery_log entry.
    command.upgrade(cfg, "0005_delivery_acknowledgements")
    engine = create_engine(db_url, future=True)
    payload = _make_transfer("LEG-OFF", qty=20).model_dump_json()
    payload_2 = _make_transfer("LEG-OFF-2", qty=20).model_dump_json()
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO transfers (
                    transfer_id, sim_day, created_at, from_store_id, to_store_id,
                    product_id, quantity, status, payload
                ) VALUES (
                    'LEG-OFF', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                    'P01', 20, 'APPROVED', :payload
                ), (
                    'LEG-OFF-2', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                    'P01', 20, 'APPROVED', :payload_2
                )
                """
            ),
            {"payload": payload, "payload_2": payload_2},
        )
        conn.execute(
            text(
                """
                INSERT INTO delivery_log (transfer_id, store_id, delivered_at)
                VALUES ('LEG-OFF', 'S3', '2026-12-25T00:01:00+00:00')
                """
            )
        )
    engine.dispose()

    # Upgrade to 0006 head: delivery_offers created cleanly, zero backfill from delivery_log.
    command.upgrade(cfg, "head")
    engine = create_engine(db_url, future=True)

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn, _record) -> None:
        cur = dbapi_conn.cursor()
        try:
            cur.execute("PRAGMA foreign_keys = ON")
        finally:
            cur.close()

    try:
        insp = inspect(engine)
        assert "delivery_offers" in insp.get_table_names()
        assert insp.get_pk_constraint("delivery_offers")["constrained_columns"] == [
            "transfer_id",
            "store_id",
            "stage",
        ]
        check_names = {c.get("name") for c in insp.get_check_constraints("delivery_offers")}
        assert "ck_delivery_offers_stage" in check_names
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_offers")).scalar_one() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_log")).scalar_one() == 1

        # Verify UNIQUE(delivery_id), CHECK(stage), and FK ON DELETE CASCADE.
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                    VALUES ('LEG-OFF', 'S3', 'DONOR_OUT', 'SHARED-DID', '2026-12-25T00:02:00+00:00')
                    """
                )
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                        VALUES ('LEG-OFF-2', 'S3', 'DONOR_OUT', 'SHARED-DID', '2026-12-25T00:02:00+00:00')
                        """
                    )
                )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                        VALUES ('LEG-OFF-2', 'S3', 'INVALID_STAGE', 'BAD-STAGE-DID', '2026-12-25T00:02:00+00:00')
                        """
                    )
                )
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM transfers WHERE transfer_id = 'LEG-OFF'"))
            remaining_offers = conn.execute(
                text("SELECT COUNT(*) FROM delivery_offers WHERE transfer_id = 'LEG-OFF'")
            ).scalar_one()
        assert remaining_offers == 0
        # Re-insert parent transfer and legacy delivery_log row for downgrade preservation check.
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO transfers (
                        transfer_id, sim_day, created_at, from_store_id, to_store_id,
                        product_id, quantity, status, payload
                    ) VALUES (
                        'LEG-OFF', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                        'P01', 20, 'APPROVED', :payload
                    )
                    """
                ),
                {"payload": payload},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO delivery_log (transfer_id, store_id, delivered_at)
                    VALUES ('LEG-OFF', 'S3', '2026-12-25T00:01:00+00:00')
                    """
                )
            )
            conn.execute(
                text(
                    """
                    INSERT INTO delivery_acknowledgements (transfer_id, store_id, stage, delivery_id, acknowledged_at)
                    VALUES ('LEG-OFF', 'S3', 'DONOR_OUT', 'LEG-OFF:S3:DONOR_OUT', '2026-12-25T00:03:00+00:00')
                    """
                )
            )
    finally:
        engine.dispose()

    # Downgrade drops only delivery_offers and preserves transfers, delivery_log, delivery_acknowledgements.
    command.downgrade(cfg, "0005_delivery_acknowledgements")
    engine = create_engine(db_url, future=True)
    try:
        tables = set(inspect(engine).get_table_names())
        assert "delivery_offers" not in tables
        assert {"transfers", "delivery_log", "delivery_acknowledgements"}.issubset(tables)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM transfers")).scalar_one() == 2
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_log")).scalar_one() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM delivery_acknowledgements")).scalar_one() == 1
    finally:
        engine.dispose()


def test_late_ack_rejects_corrupted_or_incomplete_accounting_fields(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    ts = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    cases = [
        ("C-DISP-ZERO", "S3", DeliveryStage.DONOR_OUT, TransferStatus.DISPATCHED, 0, ts, None, None),
        ("C-DISP-NULL-QTY", "S3", DeliveryStage.DONOR_OUT, TransferStatus.DISPATCHED, None, ts, None, None),
        ("C-DISP-NULL-TS", "S3", DeliveryStage.DONOR_OUT, TransferStatus.DISPATCHED, 10, None, None, None),
        ("C-CANC-NONZERO", "S3", DeliveryStage.DONOR_OUT, TransferStatus.CANCELLED, 5, ts, None, None),
        ("C-CANC-NULL-TS", "S3", DeliveryStage.DONOR_OUT, TransferStatus.CANCELLED, 0, None, None, None),
        ("C-RECV-NULL-RTS", "S1", DeliveryStage.RECEIVER_IN, TransferStatus.RECEIVED, 10, ts, 10, None),
        ("C-RECV-NULL-RQTY", "S1", DeliveryStage.RECEIVER_IN, TransferStatus.RECEIVED, 10, ts, None, ts),
        ("C-RECV-NULL-DTS", "S1", DeliveryStage.RECEIVER_IN, TransferStatus.RECEIVED, 10, None, 10, ts),
        ("C-DONOR-RECEIVED", "S3", DeliveryStage.DONOR_OUT, TransferStatus.RECEIVED, 10, ts, 10, ts),
    ]

    # Seed as eligible first so genuine offer rows are recorded via issue_deliveries_for().
    for tid, _sid, stage, _st, _sq, _dt, _rq, _rt in cases:
        if stage == DeliveryStage.DONOR_OUT:
            store.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer(tid, status=TransferStatus.APPROVED)]))
        else:
            store.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer(tid, status=TransferStatus.DISPATCHED, shipped_qty=10, dispatched_at=ts)]))
    store.issue_deliveries_for("S3")
    store.issue_deliveries_for("S1")

    # Corrupt/advance each transfer directly to the exact test state while preserving its offer row.
    # On SQLite (post-0007), invalid accounting states must fail at the database CHECK layer;
    # on InMemoryStateStore (and valid C-DONOR-RECEIVED), app-level eligibility must return invalid_state.
    for tid, sid, stage, target_status, sq, dt, rq, rt in cases:
        did = make_delivery_id(tid, sid, stage)
        if isinstance(store, InMemoryStateStore):
            rec = store.transfer_log[tid]
            rec.status = target_status
            rec.shipped_qty = sq
            rec.dispatched_at = dt
            rec.received_qty = rq
            rec.received_at = rt
        else:
            assert isinstance(store, SqlStateStore)
            rec = store.get_transfer(tid)
            assert rec is not None
            rec.status = target_status
            rec.shipped_qty = sq
            rec.dispatched_at = dt
            rec.received_qty = rq
            rec.received_at = rt
            if tid == "C-DONOR-RECEIVED":
                with store._engine.begin() as conn:
                    conn.execute(
                        update(transfers)
                        .where(transfers.c.transfer_id == tid)
                        .values(
                            status=target_status.value,
                            shipped_qty=sq,
                            dispatched_at=dt.isoformat() if dt else None,
                            received_qty=rq,
                            received_at=rt.isoformat() if rt else None,
                            payload=rec.model_dump_json(),
                        )
                    )
            else:
                with pytest.raises(IntegrityError):
                    with store._engine.begin() as conn:
                        conn.execute(
                            update(transfers)
                            .where(transfers.c.transfer_id == tid)
                            .values(
                                status=target_status.value,
                                shipped_qty=sq,
                                dispatched_at=dt.isoformat() if dt else None,
                                received_qty=rq,
                                received_at=rt.isoformat() if rt else None,
                                payload=rec.model_dump_json(),
                            )
                        )
                continue

        offer = _offer_record(store, tid, sid, stage)
        assert offer is not None and offer[0] == did, f"missing matching offer for {tid}"
        outcome, ack = store.acknowledge_delivery(tid, sid, stage, did)
        assert outcome == "invalid_state", f"expected invalid_state for {tid}, got {outcome}"
        assert ack is None


def test_http_post_state_combined_donor_receiver_offer_consistency(
    client: TestClient,
    make_state_payload,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)

    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("COMB-OUT", from_store="S3", to_store="S1", qty=12, status=TransferStatus.APPROVED),
                _make_transfer("COMB-IN", from_store="S2", to_store="S3", qty=20, status=TransferStatus.DISPATCHED, shipped_qty=14, dispatched_at=now),
                _make_transfer("COMB-PROP", from_store="S3", to_store="S1", qty=10, status=TransferStatus.PROPOSED),
                _make_transfer("COMB-CANC", from_store="S3", to_store="S1", qty=10, status=TransferStatus.CANCELLED, shipped_qty=0, dispatched_at=now),
                _make_transfer("COMB-LEG", from_store="S2", to_store="S3", qty=10, status=TransferStatus.DISPATCHED, shipped_qty=None),
                _make_transfer("COMB-OTHER", from_store="S2", to_store="S1", qty=10, status=TransferStatus.APPROVED),
            ],
        )
    )

    resp1 = client.post(
        "/api/v1/state",
        json=make_state_payload("S3", sim_day=1),
        headers={"X-API-Key": S3_KEY},
    )
    assert resp1.status_code == 200
    body1 = resp1.json()
    assert [t["transfer_id"] for t in body1["transfers_out"]] == ["COMB-OUT"]
    assert [t["transfer_id"] for t in body1["transfers_in"]] == ["COMB-IN"]
    assert body1["transfers_in"][0]["shipped_qty"] == 14

    expected_meta = [
        ("COMB-OUT", "DONOR_OUT", make_delivery_id("COMB-OUT", "S3", DeliveryStage.DONOR_OUT)),
        ("COMB-IN", "RECEIVER_IN", make_delivery_id("COMB-IN", "S3", DeliveryStage.RECEIVER_IN)),
    ]
    assert [
        (d["transfer_id"], d["stage"], d["delivery_id"]) for d in body1["pending_deliveries"]
    ] == expected_meta
    assert _all_offers_count(cloud_main.state) == 2
    offer_out_1 = _offer_record(cloud_main.state, "COMB-OUT", "S3", DeliveryStage.DONOR_OUT)
    offer_in_1 = _offer_record(cloud_main.state, "COMB-IN", "S3", DeliveryStage.RECEIVER_IN)
    assert offer_out_1 is not None and offer_out_1[0] == expected_meta[0][2]
    assert offer_in_1 is not None and offer_in_1[0] == expected_meta[1][2]

    # Repeated polling is non-consuming and preserves exact delivery_id and offered_at.
    resp2 = client.post(
        "/api/v1/state",
        json=make_state_payload("S3", sim_day=1),
        headers={"X-API-Key": S3_KEY},
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["pending_deliveries"] == body1["pending_deliveries"]
    assert _offer_record(cloud_main.state, "COMB-OUT", "S3", DeliveryStage.DONOR_OUT) == offer_out_1
    assert _offer_record(cloud_main.state, "COMB-IN", "S3", DeliveryStage.RECEIVER_IN) == offer_in_1
    assert _all_offers_count(cloud_main.state) == 2


def test_concurrent_issue_and_receipt_transition_preserves_offer_invariant(tmp_path: Path) -> None:
    """Thread-serialized SQLite invariant test (not PostgreSQL row-lock contention)."""
    store = build_state_store(_sqlite_url(tmp_path / "race_recv_offer.db"), auto_migrate=True)
    ts = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    try:
        for i in range(10):
            tid = f"RACE-ROFF-{i}"
            store.register_result(
                CoordinationResult(
                    sim_day=1,
                    transfers=[
                        _make_transfer(
                            tid,
                            qty=10,
                            status=TransferStatus.DISPATCHED,
                            shipped_qty=10,
                            dispatched_at=ts,
                        )
                    ],
                )
            )
            barrier = threading.Barrier(2, timeout=10)

            def _issue():
                barrier.wait()
                return store.issue_deliveries_for("S1")

            def _receive():
                barrier.wait()
                return store.record_receipt(tid, 10)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_iss = pool.submit(_issue)
                f_recv = pool.submit(_receive)
                issued = f_iss.result(timeout=15)
                recv_out, _ = f_recv.result(timeout=15)

            assert recv_out == "ok"
            issued_ids = {t.transfer_id for t, _, _ in issued}
            offer = _offer_record(store, tid, "S1", DeliveryStage.RECEIVER_IN)
            did = make_delivery_id(tid, "S1", DeliveryStage.RECEIVER_IN)
            ack_out, _ = store.acknowledge_delivery(tid, "S1", DeliveryStage.RECEIVER_IN, did)

            if tid in issued_ids:
                assert offer is not None and offer[0] == did
                assert ack_out == "ok"
            else:
                assert offer is None
                assert ack_out == "invalid_state"
    finally:
        store.close()


@pytest.mark.skipif(
    not _postgres_url_configured(),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL 16 verification deferred",
)
def test_postgres_migration_0006_roundtrip() -> None:
    url = os.environ["TEST_POSTGRES_URL"].strip()
    cfg = _alembic_config(url)
    command.upgrade(cfg, "head")
    engine = create_db_engine(url)
    payload_1 = _make_transfer("PG-M06-1", qty=10).model_dump_json()
    payload_2 = _make_transfer("PG-M06-2", qty=10).model_dump_json()
    try:
        insp = inspect(engine)
        assert "delivery_offers" in insp.get_table_names()
        assert insp.get_pk_constraint("delivery_offers")["constrained_columns"] == [
            "transfer_id",
            "store_id",
            "stage",
        ]
        check_names = {c.get("name") for c in insp.get_check_constraints("delivery_offers")}
        assert "ck_delivery_offers_stage" in check_names

        # Verify UNIQUE(delivery_id), CHECK(stage), and FK ON DELETE CASCADE on PostgreSQL.
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    INSERT INTO transfers (
                        transfer_id, sim_day, created_at, from_store_id, to_store_id,
                        product_id, quantity, status, payload
                    ) VALUES (
                        'PG-M06-1', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                        'P01', 10, 'APPROVED', :p1
                    ), (
                        'PG-M06-2', 1, '2026-12-25T00:00:00+00:00', 'S3', 'S1',
                        'P01', 10, 'APPROVED', :p2
                    )
                    ON CONFLICT (transfer_id) DO NOTHING
                    """
                ),
                {"p1": payload_1, "p2": payload_2},
            )
            conn.execute(
                text(
                    """
                    INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                    VALUES ('PG-M06-1', 'S3', 'DONOR_OUT', 'PG-SHARED-DID', '2026-12-25T00:02:00+00:00')
                    ON CONFLICT (transfer_id, store_id, stage) DO NOTHING
                    """
                )
            )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                        VALUES ('PG-M06-2', 'S3', 'DONOR_OUT', 'PG-SHARED-DID', '2026-12-25T00:02:00+00:00')
                        """
                    )
                )
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(
                    text(
                        """
                        INSERT INTO delivery_offers (transfer_id, store_id, stage, delivery_id, offered_at)
                        VALUES ('PG-M06-2', 'S3', 'INVALID_STAGE', 'PG-BAD-STAGE-DID', '2026-12-25T00:02:00+00:00')
                        """
                    )
                )
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM transfers WHERE transfer_id = 'PG-M06-1'"))
            remaining = conn.execute(
                text("SELECT COUNT(*) FROM delivery_offers WHERE transfer_id = 'PG-M06-1'")
            ).scalar_one()
            conn.execute(text("DELETE FROM transfers WHERE transfer_id = 'PG-M06-2'"))
        assert remaining == 0
    finally:
        engine.dispose()

    command.downgrade(cfg, "0005_delivery_acknowledgements")
    engine = create_db_engine(url)
    try:
        assert "delivery_offers" not in inspect(engine).get_table_names()
    finally:
        engine.dispose()

    command.upgrade(cfg, "head")


@pytest.mark.skipif(
    not _postgres_url_configured(),
    reason="TEST_POSTGRES_URL not set; live PostgreSQL 16 contention verification deferred",
)
def test_postgres_concurrent_issue_transitions_and_ack() -> None:
    """
    Multi-connection PostgreSQL contention coverage across two independent engine pools.

    Branch 3 tests general concurrent contention between ``issue_deliveries_for()`` and
    ``acknowledge_delivery()``; it does not deterministically force PostgreSQL's
    EvalPlanQual subquery timing.
    """
    from cloud_service.db import run_migrations

    url = os.environ["TEST_POSTGRES_URL"].strip()
    run_migrations(url)
    store_a = build_state_store(url, auto_migrate=False)
    store_b = build_state_store(url, auto_migrate=False)
    ts = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    try:
        store_a.reset()
        # 1. issue_deliveries_for vs record_dispatch
        store_a.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer("PG-RD", qty=10)]))
        b1 = threading.Barrier(2, timeout=10)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_iss = pool.submit(lambda: (b1.wait(), store_a.issue_deliveries_for("S3"))[1])
            f_disp = pool.submit(lambda: (b1.wait(), store_b.record_dispatch("PG-RD", 10))[1])
            issued_d = f_iss.result(timeout=30)
            disp_out, _ = f_disp.result(timeout=30)
        assert disp_out == "ok"
        did_d = make_delivery_id("PG-RD", "S3", DeliveryStage.DONOR_OUT)
        offer_d = _offer_record(store_b, "PG-RD", "S3", DeliveryStage.DONOR_OUT)
        ack_d_out, _ = store_b.acknowledge_delivery("PG-RD", "S3", DeliveryStage.DONOR_OUT, did_d)
        if "PG-RD" in {t.transfer_id for t, _, _ in issued_d}:
            assert offer_d is not None and ack_d_out == "ok"
        else:
            assert offer_d is None and ack_d_out == "invalid_state"

        # 2. issue_deliveries_for vs record_receipt
        store_a.register_result(
            CoordinationResult(
                sim_day=1,
                transfers=[_make_transfer("PG-RR", qty=10, status=TransferStatus.DISPATCHED, shipped_qty=10, dispatched_at=ts)],
            )
        )
        b2 = threading.Barrier(2, timeout=10)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_iss = pool.submit(lambda: (b2.wait(), store_a.issue_deliveries_for("S1"))[1])
            f_recv = pool.submit(lambda: (b2.wait(), store_b.record_receipt("PG-RR", 10))[1])
            issued_r = f_iss.result(timeout=30)
            recv_out, _ = f_recv.result(timeout=30)
        assert recv_out == "ok"
        did_r = make_delivery_id("PG-RR", "S1", DeliveryStage.RECEIVER_IN)
        offer_r = _offer_record(store_b, "PG-RR", "S1", DeliveryStage.RECEIVER_IN)
        ack_r_out, _ = store_b.acknowledge_delivery("PG-RR", "S1", DeliveryStage.RECEIVER_IN, did_r)
        if "PG-RR" in {t.transfer_id for t, _, _ in issued_r}:
            assert offer_r is not None and ack_r_out == "ok"
        else:
            assert offer_r is None and ack_r_out == "invalid_state"

        # 3. issue_deliveries_for vs acknowledge_delivery (general concurrent contention)
        store_a.register_result(CoordinationResult(sim_day=1, transfers=[_make_transfer("PG-RA", qty=10)]))
        did_a = make_delivery_id("PG-RA", "S3", DeliveryStage.DONOR_OUT)
        b3 = threading.Barrier(2, timeout=10)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_iss = pool.submit(lambda: (b3.wait(), store_a.issue_deliveries_for("S3"))[1])
            f_ack = pool.submit(lambda: (b3.wait(), store_b.acknowledge_delivery("PG-RA", "S3", DeliveryStage.DONOR_OUT, did_a))[1])
            issued_a = f_iss.result(timeout=30)
            ack_out, ack_resp = f_ack.result(timeout=30)
        assert ack_out == "ok" and ack_resp is not None
        issued_a_ids = {t.transfer_id for t, _, _ in issued_a}
        assert issued_a_ids.issubset({"PG-RA"})
        offer_a = _offer_record(store_b, "PG-RA", "S3", DeliveryStage.DONOR_OUT)
        if "PG-RA" in issued_a_ids:
            assert offer_a is not None and offer_a[0] == did_a
        else:
            assert offer_a is None
        assert store_a.pending_deliveries_for("S3") == []
        replay_out, replay_resp = store_b.acknowledge_delivery("PG-RA", "S3", DeliveryStage.DONOR_OUT, did_a)
        assert replay_out == "ok" and replay_resp is not None
        assert replay_resp.acknowledged_at == ack_resp.acknowledged_at
    finally:
        store_a.reset()
        store_a.close()
        store_b.close()
