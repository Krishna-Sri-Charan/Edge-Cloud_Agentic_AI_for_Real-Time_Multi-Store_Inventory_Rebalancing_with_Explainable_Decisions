"""Focused tests for Phase 13B-2 cloud two-phase transfer state machine & auth."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
import threading
from typing import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import IntegrityError

import cloud_service.main as cloud_main
from cloud_service.state_store import (
    InMemoryStateStore,
    StateStoreProtocol,
    build_state_store,
)
from common.schemas import CoordinationResult, TransferRecommendation, TransferStatus

S1_KEY = "s1-test-key"
S2_KEY = "s2-test-key"
S3_KEY = "s3-test-key"
ADMIN_KEY = "admin-test-key"


def _make_transfer(
    transfer_id: str,
    *,
    from_store: str = "S3",
    to_store: str = "S1",
    qty: int = 50,
    status: TransferStatus = TransferStatus.APPROVED,
    shipped_qty: int | None = None,
    dispatched_at: datetime | None = None,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=transfer_id,
        sim_day=2,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id="P01",
        quantity=qty,
        status=status,
        shipped_qty=shipped_qty,
        dispatched_at=dispatched_at,
    )


def _configure_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)


def _make_store(kind: str, tmp_path: Path) -> StateStoreProtocol:
    if kind == "memory":
        return InMemoryStateStore()
    return build_state_store(
        f"sqlite:///{(tmp_path / 'cloud_13b2.db').resolve().as_posix()}",
        auto_migrate=True,
    )


@pytest.fixture(params=["memory", "sqlite"])
def store_pair(request, tmp_path: Path) -> Iterator[StateStoreProtocol]:
    store = _make_store(request.param, tmp_path)
    try:
        yield store
    finally:
        store.close()


def test_two_phase_delivery_positive_zero_and_legacy_fail_closed(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    store.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                _make_transfer("TX-POS", qty=50, status=TransferStatus.APPROVED),
                _make_transfer("TX-ZERO", qty=40, status=TransferStatus.APPROVED),
                _make_transfer("TX-PROP", qty=20, status=TransferStatus.PROPOSED),
                _make_transfer("TX-REJ", qty=20, status=TransferStatus.REJECTED),
                _make_transfer("TX-EXP", qty=20, status=TransferStatus.EXPIRED),
                _make_transfer("TX-CANC", qty=20, status=TransferStatus.CANCELLED, shipped_qty=0, dispatched_at=now),
                # Legacy DISPATCHED transfer with shipped_qty=None must fail closed.
                _make_transfer("TX-LEGACY", qty=30, status=TransferStatus.DISPATCHED, shipped_qty=None),
            ],
        )
    )

    # Receiver (S1) sees NOTHING before donor confirms dispatch (legacy NULL excluded).
    assert store.pop_transfers_for("S1") == []

    # Donor (S3) receives only APPROVED transfers; status stays APPROVED (not DISPATCHED).
    donor_pending = store.pending_deliveries_for("S3")
    assert [t.transfer_id for t, _, _ in donor_pending] == ["TX-POS", "TX-ZERO"]
    assert all(t.status == TransferStatus.APPROVED for t, _, _ in donor_pending)
    assert store.get_transfer("TX-POS").status == TransferStatus.APPROVED  # type: ignore[union-attr]
    # Repeated donor poll redelivers until explicitly acknowledged.
    assert [t.transfer_id for t in store.pop_transfers_for("S3")] == ["TX-POS", "TX-ZERO"]
    for t, stage, did in donor_pending:
        assert store.acknowledge_delivery(t.transfer_id, "S3", stage, did)[0] == "ok"
    assert store.pop_transfers_for("S3") == []
    # Receiver still sees nothing until dispatch confirmation.
    assert store.pop_transfers_for("S1") == []

    # Positive partial dispatch -> DISPATCHED, delivered only to receiver with shipped_qty.
    outcome, pos = store.record_dispatch("TX-POS", 30)
    assert outcome == "ok" and pos is not None
    assert pos.status == TransferStatus.DISPATCHED
    assert pos.shipped_qty == 30
    assert pos.dispatched_at is not None

    # Zero dispatch -> CANCELLED, never delivered to receiver.
    outcome_z, zero = store.record_dispatch("TX-ZERO", 0)
    assert outcome_z == "ok" and zero is not None
    assert zero.status == TransferStatus.CANCELLED
    assert zero.shipped_qty == 0
    assert zero.dispatched_at is not None

    # Receiver sees ONLY TX-POS with authoritative shipped_qty=30 (never TX-ZERO or TX-LEGACY).
    recv_pending = store.pending_deliveries_for("S1")
    assert [t.transfer_id for t, _, _ in recv_pending] == ["TX-POS"]
    assert recv_pending[0][0].shipped_qty == 30
    assert store.acknowledge_delivery("TX-POS", "S1", recv_pending[0][1], recv_pending[0][2])[0] == "ok"
    assert store.pop_transfers_for("S1") == []
    assert store.pop_transfers_for("S3") == []


def test_dispatch_and_receipt_idempotency_conflicts_and_parity(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    store.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                _make_transfer("TX-1", qty=50, status=TransferStatus.APPROVED),
                _make_transfer("TX-LEGACY", qty=30, status=TransferStatus.DISPATCHED, shipped_qty=None),
                _make_transfer("TX-PROP", qty=10, status=TransferStatus.PROPOSED),
            ],
        )
    )

    # Receipt before dispatch rejected.
    assert store.record_receipt("TX-1", 10)[0] == "invalid_state"
    # Dispatch on PROPOSED rejected.
    assert store.record_dispatch("TX-PROP", 5)[0] == "invalid_state"
    # Dispatch exceeding recommended rejected.
    assert store.record_dispatch("TX-1", 51)[0] == "exceeds_recommended"
    # Dispatch on legacy NULL shipped_qty rejected.
    assert store.record_dispatch("TX-LEGACY", 30)[0] == "invalid_state"

    # Valid dispatch + exact replay preserves original timestamp.
    out1, first = store.record_dispatch("TX-1", 30)
    assert out1 == "ok" and first is not None
    orig_disp_ts = first.dispatched_at
    out2, replay = store.record_dispatch("TX-1", 30)
    assert out2 == "ok" and replay is not None
    assert replay.dispatched_at == orig_disp_ts

    # Conflicting dispatch replay rejected.
    assert store.record_dispatch("TX-1", 25)[0] == "conflict"

    # Receipt rules for new transfer with shipped_qty=30 (including over-receipt).
    assert store.record_receipt("TX-1", None)[0] == "missing_received_qty"
    assert store.record_receipt("TX-1", -1)[0] == "invalid_received_qty"
    r_out, r_rec = store.record_receipt("TX-1", 35)
    assert r_out == "ok" and r_rec is not None
    assert r_rec.status == TransferStatus.RECEIVED
    assert r_rec.received_qty == 35
    orig_recv_ts = r_rec.received_at

    # Exact over-receipt replay preserves original timestamp; conflicting replay returns conflict.
    r_out2, r_rep = store.record_receipt("TX-1", 35)
    assert r_out2 == "ok" and r_rep is not None
    assert r_rep.received_at == orig_recv_ts
    assert store.record_receipt("TX-1", 30)[0] == "conflict"

    # Zero-shipped DISPATCHED transfer cannot be persisted in SQL (CHECK) or received in memory.
    bad_zero_disp = CoordinationResult(
        sim_day=2,
        transfers=[
            _make_transfer("TX-ZERO-DISP", qty=20, status=TransferStatus.DISPATCHED, shipped_qty=0)
        ],
    )
    if isinstance(store, InMemoryStateStore):
        store.register_result(bad_zero_disp)
        assert store.record_receipt("TX-ZERO-DISP", 0)[0] == "invalid_state"
    else:
        with pytest.raises(IntegrityError):
            store.register_result(bad_zero_disp)

    # Legacy empty-body receipt succeeds without inventing received_qty.
    leg_out, leg_rec = store.record_receipt("TX-LEGACY", None)
    assert leg_out == "ok" and leg_rec is not None
    assert leg_rec.status == TransferStatus.RECEIVED
    assert leg_rec.received_qty is None
    assert store.record_receipt("TX-LEGACY", None)[0] == "ok"
    assert store.record_receipt("TX-LEGACY", 30)[0] == "conflict"


def test_concurrent_duplicate_dispatch_persists_one_outcome(tmp_path: Path) -> None:
    store = build_state_store(
        f"sqlite:///{(tmp_path / 'race_dispatch.db').resolve().as_posix()}",
        auto_migrate=True,
    )
    try:
        store.register_result(
            CoordinationResult(sim_day=2, transfers=[_make_transfer("RACE-D", qty=40)])
        )
        barrier = threading.Barrier(6, timeout=10)

        def _dispatch(qty: int) -> tuple[str, str | None]:
            barrier.wait()
            out, rec = store.record_dispatch("RACE-D", qty)
            return out, (rec.dispatched_at.isoformat() if rec and rec.dispatched_at else None)

        with ThreadPoolExecutor(max_workers=6) as pool:
            same_results = list(pool.map(_dispatch, [25] * 6))
        assert all(out == "ok" for out, _ in same_results)
        assert len({ts for _, ts in same_results}) == 1

        store.register_result(
            CoordinationResult(sim_day=2, transfers=[_make_transfer("RACE-C", qty=40)])
        )
        barrier2 = threading.Barrier(2, timeout=10)

        def _conflict(qty: int) -> str:
            barrier2.wait()
            return store.record_dispatch("RACE-C", qty)[0]

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = sorted(pool.map(_conflict, [20, 30]))
        assert outcomes == ["conflict", "ok"]
    finally:
        store.close()


def test_dispatch_and_receipt_http_auth_validation_and_discrepancy(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_keys(monkeypatch)
    now = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                _make_transfer("H-POS", qty=50, status=TransferStatus.APPROVED),
                _make_transfer("H-ZERO", qty=40, status=TransferStatus.APPROVED),
                _make_transfer("H-PROP", qty=20, status=TransferStatus.PROPOSED),
                _make_transfer("H-REJ", qty=20, status=TransferStatus.REJECTED),
                _make_transfer("H-EXP", qty=20, status=TransferStatus.EXPIRED),
                _make_transfer("H-CANC", qty=20, status=TransferStatus.CANCELLED, shipped_qty=0, dispatched_at=now),
                _make_transfer("H-LEG", qty=30, status=TransferStatus.DISPATCHED, shipped_qty=None),
            ],
        )
    )
    s3_hdr = {"X-API-Key": S3_KEY}
    s2_hdr = {"X-API-Key": S2_KEY}
    s1_hdr = {"X-API-Key": S1_KEY}
    admin_hdr = {"X-API-Key": ADMIN_KEY}

    # Pre-validation auth blocks malformed JSON without valid store key (401, not 422).
    bad_json_resp = client.post(
        "/api/v1/transfers/H-POS/dispatched",
        content=b"{not-json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json_resp.status_code == 401
    bad_json_admin = client.post(
        "/api/v1/transfers/H-POS/dispatched",
        content=b"{not-json",
        headers={"Content-Type": "application/json", **admin_hdr},
    )
    assert bad_json_admin.status_code == 401

    # Missing/wrong/other-store/admin credentials rejected with 401; unknown transfer -> 404.
    assert client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 10}).status_code == 401
    assert client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 10}, headers=s1_hdr).status_code == 401
    assert client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 10}, headers=s2_hdr).status_code == 401
    assert client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 10}, headers=admin_hdr).status_code == 401
    assert client.post("/api/v1/transfers/NO-SUCH/dispatched", json={"shipped_qty": 10}, headers=s3_hdr).status_code == 404

    # Invalid states rejected with 409.
    for tid in ("H-PROP", "H-REJ", "H-EXP", "H-CANC", "H-LEG"):
        assert client.post(f"/api/v1/transfers/{tid}/dispatched", json={"shipped_qty": 5}, headers=s3_hdr).status_code == 409

    # Negative, non-integer (float/bool/str), and over-recommended rejected with 422.
    for bad_qty in (-1, 10.5, True, "10", 51):
        resp = client.post(
            "/api/v1/transfers/H-POS/dispatched",
            json={"shipped_qty": bad_qty},
            headers=s3_hdr,
        )
        assert resp.status_code == 422, f"expected 422 for shipped_qty={bad_qty!r}, got {resp.status_code}"

    # Valid partial dispatch -> DISPATCHED, idempotent replay, conflict -> 409.
    d1 = client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 30}, headers=s3_hdr)
    assert d1.status_code == 200
    d1_body = d1.json()
    assert d1_body["status"] == "DISPATCHED"
    assert d1_body["shipped_qty"] == 30
    d2 = client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 30}, headers=s3_hdr)
    assert d2.status_code == 200
    assert d2.json()["dispatched_at"] == d1_body["dispatched_at"]
    assert client.post("/api/v1/transfers/H-POS/dispatched", json={"shipped_qty": 29}, headers=s3_hdr).status_code == 409

    # Zero dispatch -> CANCELLED.
    dz = client.post("/api/v1/transfers/H-ZERO/dispatched", json={"shipped_qty": 0}, headers=s3_hdr)
    assert dz.status_code == 200
    assert dz.json()["status"] == "CANCELLED"
    assert dz.json()["shipped_qty"] == 0

    # Receipt requires received_qty on new transfer; exact/short/over receipts reconcile explicitly.
    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                _make_transfer("H-EXACT", qty=30, status=TransferStatus.APPROVED),
                _make_transfer("H-SHORT", qty=30, status=TransferStatus.APPROVED),
                _make_transfer("H-ZERO-DISP", qty=20, status=TransferStatus.DISPATCHED, shipped_qty=0),
            ],
        )
    )
    assert client.post("/api/v1/transfers/H-EXACT/dispatched", json={"shipped_qty": 30}, headers=s3_hdr).status_code == 200
    assert client.post("/api/v1/transfers/H-SHORT/dispatched", json={"shipped_qty": 30}, headers=s3_hdr).status_code == 200

    # Zero-shipped transfer cannot be received (409).
    assert client.post("/api/v1/transfers/H-ZERO-DISP/received", json={"received_qty": 0}, headers=s1_hdr).status_code == 409

    # Exact receipt: shipped 30, received 30 -> discrepancy 0, flag False.
    r_exact = client.post("/api/v1/transfers/H-EXACT/received", json={"received_qty": 30}, headers=s1_hdr)
    assert r_exact.status_code == 200
    assert r_exact.json()["reconciliation_discrepancy"] is False
    assert r_exact.json()["discrepancy_qty"] == 0

    # Short receipt: shipped 30, received 25 -> discrepancy -5, flag True.
    r_short = client.post("/api/v1/transfers/H-SHORT/received", json={"received_qty": 25}, headers=s1_hdr)
    assert r_short.status_code == 200
    assert r_short.json()["reconciliation_discrepancy"] is True
    assert r_short.json()["discrepancy_qty"] == -5

    # Missing received_qty -> 422; over-receipt (shipped 30, received 35) -> 200, discrepancy +5.
    assert client.post("/api/v1/transfers/H-POS/received", headers=s1_hdr).status_code == 422
    r_over = client.post("/api/v1/transfers/H-POS/received", json={"received_qty": 35}, headers=s1_hdr)
    assert r_over.status_code == 200
    r_body = r_over.json()
    assert r_body["status"] == "RECEIVED"
    assert r_body["shipped_qty"] == 30
    assert r_body["received_qty"] == 35
    assert r_body["reconciliation_discrepancy"] is True
    assert r_body["discrepancy_qty"] == 5
    # Exact over-receipt replay preserves original timestamp; conflict -> 409.
    r_rep = client.post("/api/v1/transfers/H-POS/received", json={"received_qty": 35}, headers=s1_hdr)
    assert r_rep.status_code == 200
    assert r_rep.json()["received_at"] == r_body["received_at"]
    assert client.post("/api/v1/transfers/H-POS/received", json={"received_qty": 30}, headers=s1_hdr).status_code == 409

    # Legacy empty-body receipt succeeds with null received_qty (never fabricated).
    r_leg = client.post("/api/v1/transfers/H-LEG/received", headers=s1_hdr)
    assert r_leg.status_code == 200
    assert r_leg.json()["status"] == "RECEIVED"
    assert r_leg.json()["shipped_qty"] is None
    assert r_leg.json()["received_qty"] is None
    assert r_leg.json()["reconciliation_discrepancy"] is False


def test_accounting_kpis_and_legacy_semantics_parity(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    store.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("K-APP", qty=40, status=TransferStatus.APPROVED),
                _make_transfer("K-PART", qty=50, status=TransferStatus.APPROVED),
                _make_transfer("K-CANC", qty=30, status=TransferStatus.APPROVED),
                _make_transfer("K-OVER", qty=20, status=TransferStatus.APPROVED),
                _make_transfer("K-LEG", qty=25, status=TransferStatus.DISPATCHED, shipped_qty=None),
                _make_transfer("K-PROP", qty=15, status=TransferStatus.PROPOSED),
            ],
        )
    )
    # Issue offers for S3 (creates 4 DONOR_OUT offers); ack only K-PART.
    donor_issued = store.issue_deliveries_for("S3")
    assert len(donor_issued) == 4
    part_did = next(did for t, _st, did in donor_issued if t.transfer_id == "K-PART")
    assert store.acknowledge_delivery("K-PART", "S3", "DONOR_OUT", part_did)[0] == "ok"

    # K-PART: rec 50, shipped 30, received 25 (shortfall 20, abs discrepancy 5).
    # K-CANC: rec 30, shipped 0 -> CANCELLED (shortfall 30).
    # K-OVER: rec 20, shipped 20, received 27 (shortfall 0, abs discrepancy 7).
    # K-APP remains APPROVED (NOT counted in shortfall).
    # K-LEG remains legacy NULL (NOT inferred into shipped/received/shortfall/discrepancy).
    assert store.record_dispatch("K-PART", 30)[0] == "ok"
    assert store.record_receipt("K-PART", 25)[0] == "ok"
    assert store.record_dispatch("K-CANC", 0)[0] == "ok"
    assert store.record_dispatch("K-OVER", 20)[0] == "ok"
    assert store.record_receipt("K-OVER", 27)[0] == "ok"

    kpis = store.kpis()
    # Legacy KPI keys retain original semantics (sum of recommended qty over executed statuses).
    assert kpis["transfers_recommended"] == 6.0
    assert kpis["units_transferred"] == 135.0  # 40 + 50 + 20 + 25 (excludes CANCELLED and PROPOSED)
    assert kpis["transfers_proposed"] == 1.0
    assert kpis["transfers_approved"] == 4.0

    # New Phase 13C-2 physical-accounting KPI keys.
    assert kpis["transfers_cancelled"] == 1.0
    assert kpis["units_shipped"] == 50.0  # 30 + 0 + 20
    assert kpis["units_received"] == 52.0  # 25 + 27
    assert kpis["dispatch_shortfall_units"] == 50.0  # (50-30) + (30-0) + (20-20)
    assert kpis["receipt_discrepancy_units"] == 12.0  # |25-30| + |27-20|
    assert kpis["pending_delivery_acks_count"] == 3.0  # K-APP, K-CANC, K-OVER offers unacked


def test_duplicate_transfer_id_does_not_overwrite_parity(
    store_pair: StateStoreProtocol,
) -> None:
    store = store_pair
    first = _make_transfer("DUP-ID", qty=20, status=TransferStatus.APPROVED)
    duplicate = _make_transfer("DUP-ID", qty=99, status=TransferStatus.REJECTED)
    store.register_result(CoordinationResult(sim_day=1, transfers=[first]))
    store.register_result(CoordinationResult(sim_day=2, transfers=[duplicate]))

    loaded = store.get_transfer("DUP-ID")
    assert loaded is not None
    assert loaded.quantity == 20
    assert loaded.status == TransferStatus.APPROVED


def test_legacy_record_receipt_checks_rowcount_on_stale_update(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = build_state_store(
        f"sqlite:///{(tmp_path / 'legacy_cas.db').resolve().as_posix()}",
        auto_migrate=True,
    )
    try:
        store.register_result(
            CoordinationResult(
                sim_day=1,
                transfers=[_make_transfer("LEG-CAS", qty=20, status=TransferStatus.DISPATCHED, shipped_qty=None)],
            )
        )
        from sqlalchemy.engine import Connection

        orig_conn_exec = Connection.execute
        injected = {"done": False}

        def _exec(self, statement, *args, **kwargs):
            if (
                not injected["done"]
                and str(statement).lstrip().upper().startswith("UPDATE TRANSFERS")
            ):
                injected["done"] = True
                # Simulate stale/lost CAS update returning rowcount == 0 without mutating the row.
                class _ZeroRowResult:
                    rowcount = 0

                return _ZeroRowResult()
            return orig_conn_exec(self, statement, *args, **kwargs)

        monkeypatch.setattr(Connection, "execute", _exec)
        outcome, _rec = store.record_receipt("LEG-CAS", received_qty=None)
        assert injected["done"] is True
        assert outcome == "conflict"
    finally:
        store.close()
