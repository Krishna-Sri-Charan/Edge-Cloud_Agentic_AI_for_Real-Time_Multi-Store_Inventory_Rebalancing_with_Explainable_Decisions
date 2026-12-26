"""Focused Phase 13B-3 tests for edge dispatch/receipt integration & outbox atomicity."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

import pytest
import requests
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
from common.schemas import CoordinationResult, TransferRecommendation, TransferStatus
from edge_service.ledger_store import EdgeLedgerStore, OutboxItem
from edge_service.main import EdgeNode


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = {"X-Request-ID": "req-test"}
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self) -> dict:
        if isinstance(self._body, str):
            return json.loads(self._body)
        return self._body


class _FakeSession:
    def __init__(self, handler) -> None:
        self._handler = handler
        self.headers: Dict[str, str] = {}
        self.calls: List[dict] = []

    def request(self, method, url, data=None, json=None, headers=None, timeout=None):
        self.calls.append(
            {"method": method, "url": url, "data": data, "json": json, "headers": headers}
        )
        return self._handler(method, url, data, json, timeout)

    def close(self) -> None:
        return None


def _state_ok(_method, url, data, _json_body, _timeout):
    if url.endswith("/api/v1/state"):
        return _FakeResponse(
            200,
            {"metrics": [], "transfers_out": [], "transfers_in": []},
        )
    return _FakeResponse(404, {"detail": "unexpected"})


def _make_transfer(
    tid: str,
    *,
    from_store: str = "S3",
    to_store: str = "S1",
    product_id: str = "P01",
    qty: int = 50,
    status: TransferStatus = TransferStatus.APPROVED,
) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        sim_day=1,
        from_store_id=from_store,
        to_store_id=to_store,
        product_id=product_id,
        quantity=qty,
        status=status,
    )


def test_donor_full_partial_and_zero_dispatch_counters_and_cloud_cancel(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S3", "s3-secret")
    monkeypatch.setenv("STORE_KEY_S1", "s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "s2-secret")
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")

    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("T-FULL", product_id="P01", qty=10),
                _make_transfer("T-PART", product_id="P02", qty=20),
                _make_transfer("T-ZERO", product_id="P03", qty=15),
            ],
        )
    )

    def bridge_handler(method, url, data, json_body, timeout):
        path = url.replace("http://test-cloud", "")
        hdrs = {"X-API-Key": "s3-secret"}
        if json_body is not None:
            r = client.request(method, path, json=json_body, headers=hdrs)
        else:
            r = client.request(method, path, content=data, headers=hdrs)
        return _FakeResponse(r.status_code, r.text)

    db = tmp_path / "edge_S3.db"
    with EdgeNode(
        "S3",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(bridge_handler),
        sleep_fn=lambda _s: None,
    ) as donor:
        # Set exact local stock: P01 full (10), P02 partial (7), P03 zero (0).
        donor.inventory.products["P01"].on_hand = 25
        donor.inventory.products["P02"].on_hand = 7
        donor.inventory.products["P03"].on_hand = 0

        donor.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "T-FULL", "product_id": "P01", "quantity": 10, "to_store_id": "S1", "status": "APPROVED"},
                    {"transfer_id": "T-PART", "product_id": "P02", "quantity": 20, "to_store_id": "S1", "status": "APPROVED"},
                    {"transfer_id": "T-ZERO", "product_id": "P03", "quantity": 15, "to_store_id": "S1", "status": "APPROVED"},
                ],
                "transfers_in": [],
            }
        )
        # Physical stock decremented accurately; zero shipment does NOT increment transfers_out.
        assert donor.inventory.products["P01"].on_hand == 15
        assert donor.inventory.products["P02"].on_hand == 0
        assert donor.inventory.products["P03"].on_hand == 0
        assert donor.transfers_out == 2
        assert donor.units_out == 17

        # All 3 confirmations are durably queued in outbox before flushing.
        queued = donor.ledger.pending_outbox()
        assert [(r.kind, r.payload) for r in queued] == [
            ("DISPATCH_CONFIRM", {"transfer_id": "T-FULL", "shipped_qty": 10}),
            ("DISPATCH_CONFIRM", {"transfer_id": "T-PART", "shipped_qty": 7}),
            ("DISPATCH_CONFIRM", {"transfer_id": "T-ZERO", "shipped_qty": 0}),
        ]

        assert donor.flush_outbox() == 3
        assert donor.ledger.pending_outbox() == []

    # Cloud reflects DISPATCHED(10), DISPATCHED(7), CANCELLED(0).
    t_full = cloud_main.state.get_transfer("T-FULL")
    t_part = cloud_main.state.get_transfer("T-PART")
    t_zero = cloud_main.state.get_transfer("T-ZERO")
    assert t_full is not None and t_full.status == TransferStatus.DISPATCHED and t_full.shipped_qty == 10
    assert t_part is not None and t_part.status == TransferStatus.DISPATCHED and t_part.shipped_qty == 7
    assert t_zero is not None and t_zero.status == TransferStatus.CANCELLED and t_zero.shipped_qty == 0

    # Receiver gets ONLY T-FULL(10) and T-PART(7), NEVER T-ZERO.
    recv_batch = cloud_main.state.pop_transfers_for("S1")
    assert [(t.transfer_id, t.shipped_qty) for t in recv_batch] == [("T-FULL", 10), ("T-PART", 7)]


def test_donor_dispatch_and_outbox_commit_atomically_or_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "edge_S3_atomic.db"
    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_state_ok),
        sleep_fn=lambda _s: None,
    ) as node:
        p01_before = node.inventory.products["P01"].on_hand

        def boom(_tx, _items, _now):
            raise RuntimeError("injected outbox failure")

        monkeypatch.setattr(EdgeLedgerStore, "_insert_outbox_items", staticmethod(boom))
        with pytest.raises(RuntimeError, match="injected outbox failure"):
            node.apply_transfers(
                {
                    "transfers_out": [
                        {"transfer_id": "T-ROLL", "product_id": "P01", "quantity": 10, "to_store_id": "S1", "status": "APPROVED"}
                    ],
                    "transfers_in": [],
                }
            )

        # Both in-memory and SQLite rolled back completely.
        assert node.inventory.products["P01"].on_hand == p01_before
        assert node.transfers_out == 0
        assert node.units_out == 0
        assert not node.ledger.has_applied_transfer("T-ROLL")
        assert node.ledger.pending_outbox() == []

    verify = sqlite3.connect(str(db))
    try:
        assert verify.execute("SELECT COUNT(*) FROM applied_transfers").fetchone()[0] == 0
        assert verify.execute("SELECT COUNT(*) FROM outbox_events").fetchone()[0] == 0
    finally:
        verify.close()


def test_dispatch_confirm_retry_restart_recovery_and_invalid_ack_retained(
    tmp_path: Path,
) -> None:
    db = tmp_path / "edge_S3_retry.db"
    mode = {"behavior": "down"}
    dispatch_calls: List[dict] = []
    now_box = {"now": datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)}

    def handler(method, url, data, json_body, timeout):
        if "/dispatched" in url:
            dispatch_calls.append(json_body)
            if mode["behavior"] == "down":
                raise requests.ConnectionError("cloud unreachable")
            if mode["behavior"] == "bad_ack":
                # Mismatched shipped_qty must NOT be silently dropped.
                return _FakeResponse(
                    200,
                    {"transfer_id": "T-R1", "status": "DISPATCHED", "shipped_qty": 99, "dispatched_at": "2026-12-25T00:00:00Z"},
                )
            if mode["behavior"] == "conflict":
                return _FakeResponse(409, {"detail": "conflicting shipped_qty"})
            return _FakeResponse(
                200,
                {"transfer_id": "T-R1", "status": "DISPATCHED", "shipped_qty": 12, "dispatched_at": "2026-12-25T00:00:00Z"},
            )
        return _FakeResponse(200, {"metrics": [], "transfers_out": [], "transfers_in": []})

    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node1:
        p01_before = node1.inventory.products["P01"].on_hand
        node1.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "T-R1", "product_id": "P01", "quantity": 12, "to_store_id": "S1", "status": "APPROVED"}
                ],
                "transfers_in": [],
            }
        )
        # Transient outage keeps event in outbox and schedules future retry without re-dispatching.
        assert node1.flush_outbox() == 0
        assert node1.ledger.pending_outbox(now=now_box["now"]) == []
        assert len(node1.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=31))) == 1
        assert node1.inventory.products["P01"].on_hand == p01_before - 12

    # Process restart: duplicate transfer payload does NOT decrement twice; bad ack & 409 keep event.
    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node2:
        node2.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "T-R1", "product_id": "P01", "quantity": 12, "to_store_id": "S1", "status": "APPROVED"}
                ],
                "transfers_in": [],
            }
        )
        assert node2.inventory.products["P01"].on_hand == p01_before - 12
        assert node2.transfers_out == 1

        now_box["now"] += timedelta(seconds=31)
        assert len(node2.ledger.pending_outbox(now=now_box["now"])) == 1

        mode["behavior"] = "bad_ack"
        assert node2.flush_outbox() == 0
        later = node2.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=61))
        assert len(later) == 1
        assert "invalid dispatch" in later[0].last_error
        assert later[0].failure_class == "invalid_ack"

        now_box["now"] += timedelta(seconds=61)
        mode["behavior"] = "conflict"
        assert node2.flush_outbox() == 0
        after_conflict = node2.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=121))
        assert len(after_conflict) == 1
        assert after_conflict[0].failure_class == "http_conflict_retryable"

        now_box["now"] += timedelta(seconds=121)
        mode["behavior"] = "ok"
        assert node2.flush_outbox() == 1
        assert node2.ledger.pending_outbox(now=now_box["now"] + timedelta(hours=1)) == []
        assert all(c == {"shipped_qty": 12} for c in dispatch_calls)


def test_receiver_authoritative_shipped_qty_guards_and_idempotency(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_recv.db"
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_state_ok),
        sleep_fn=lambda _s: None,
    ) as node:
        node.apply_transfers(
            {
                "transfers_out": [],
                "transfers_in": [
                    # Must be skipped: not DISPATCHED, missing shipped_qty, zero, bool, CANCELLED.
                    {"transfer_id": "SKIP-APP", "product_id": "P01", "quantity": 20, "shipped_qty": 20, "status": "APPROVED", "from_store_id": "S3"},
                    {"transfer_id": "SKIP-NONE", "product_id": "P01", "quantity": 20, "shipped_qty": None, "status": "DISPATCHED", "from_store_id": "S3"},
                    {"transfer_id": "SKIP-ZERO", "product_id": "P01", "quantity": 20, "shipped_qty": 0, "status": "DISPATCHED", "from_store_id": "S3"},
                    {"transfer_id": "SKIP-BOOL", "product_id": "P01", "quantity": 20, "shipped_qty": True, "status": "DISPATCHED", "from_store_id": "S3"},
                    {"transfer_id": "SKIP-CANC", "product_id": "P01", "quantity": 20, "shipped_qty": 0, "status": "CANCELLED", "from_store_id": "S3"},
                    # Must be scheduled with authoritative shipped_qty=14 (NOT recommended quantity=50).
                    {"transfer_id": "OK-PART", "product_id": "P02", "quantity": 50, "shipped_qty": 14, "status": "DISPATCHED", "from_store_id": "S3"},
                ],
            }
        )
        assert node.inventory.in_transit("P01") == 0
        assert node.inventory.in_transit("P02") == 14
        assert node.transfers_in == 1
        assert node.units_in == 14

    # Restart + replay schedules nothing extra.
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_state_ok),
        sleep_fn=lambda _s: None,
    ) as reopened:
        reopened.apply_transfers(
            {
                "transfers_out": [],
                "transfers_in": [
                    {"transfer_id": "OK-PART", "product_id": "P02", "quantity": 50, "shipped_qty": 14, "status": "DISPATCHED", "from_store_id": "S3"}
                ],
            }
        )
        assert reopened.inventory.in_transit("P02") == 14
        assert reopened.transfers_in == 1
        assert reopened.units_in == 14


def test_receiver_submits_actual_received_qty_and_reconciles_exact_short_over(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S3", "s3-secret")
    monkeypatch.setenv("STORE_KEY_S1", "s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "s2-secret")
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")

    cloud_main.state.register_result(
        CoordinationResult(
            sim_day=1,
            transfers=[
                _make_transfer("R-EXACT", product_id="P01", qty=30),
                _make_transfer("R-SHORT", product_id="P02", qty=30),
                _make_transfer("R-OVER", product_id="P03", qty=30),
            ],
        )
    )
    for tid in ("R-EXACT", "R-SHORT", "R-OVER"):
        assert cloud_main.state.record_dispatch(tid, 30)[0] == "ok"

    receipt_bodies: Dict[str, dict] = {}

    def recv_handler(method, url, data, json_body, timeout):
        path = url.replace("http://test-cloud", "")
        if "/received" in path:
            receipt_bodies[path] = json_body
            r = client.request(method, path, json=json_body, headers={"X-API-Key": "s1-secret"})
            return _FakeResponse(r.status_code, r.text)
        return _FakeResponse(200, {"metrics": [], "transfers_out": [], "transfers_in": []})

    db = tmp_path / "edge_S1_recv_qty.db"
    with EdgeNode(
        "S1",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(recv_handler),
        sleep_fn=lambda _s: None,
    ) as node:
        p01_start = node.inventory.products["P01"].on_hand
        # Schedule exact (30), short (25), and over (35) physical arrivals due on day 1.
        node.inventory.schedule("P01", 30, 1, "transfer", "R-EXACT")
        node.inventory.schedule("P02", 25, 1, "transfer", "R-SHORT")
        node.inventory.schedule("P03", 35, 1, "transfer", "R-OVER")
        node.ledger.save_tick_state(node.inventory.export_snapshot(), node._counters())

        node.tick()
        assert node.ledger.pending_outbox() == []
        assert receipt_bodies["/api/v1/transfers/R-EXACT/received"] == {"received_qty": 30}
        assert receipt_bodies["/api/v1/transfers/R-SHORT/received"] == {"received_qty": 25}
        assert receipt_bodies["/api/v1/transfers/R-OVER/received"] == {"received_qty": 35}

        # Re-enqueuing the same receipt dedupe_key does not double-credit inventory.
        p01_after = node.inventory.products["P01"].on_hand
        assert p01_after <= p01_start + 30
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("receipt:R-EXACT", "RECEIPT_CONFIRM", {"transfer_id": "R-EXACT", "received_qty": 30}, 1)],
                "2026-12-25T00:00:00Z",
            )
        assert node.flush_outbox() == 1
        assert node.inventory.products["P01"].on_hand == p01_after

    assert cloud_main.state.get_transfer("R-EXACT").received_qty == 30  # type: ignore[union-attr]
    assert cloud_main.state.get_transfer("R-SHORT").received_qty == 25  # type: ignore[union-attr]
    assert cloud_main.state.get_transfer("R-OVER").received_qty == 35  # type: ignore[union-attr]


def test_strict_donor_status_and_ack_validation_and_404_retention(tmp_path: Path) -> None:
    db = tmp_path / "edge_S3_strict.db"
    responses: List[_FakeResponse | Exception] = []
    now_box = {"now": datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)}

    def handler(_method, _url, _data, _json_body, _timeout):
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node:
        p01_before = node.inventory.products["P01"].on_hand
        # Missing, empty, None, and non-APPROVED donor statuses must all be rejected.
        node.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "BAD-MISSING", "product_id": "P01", "quantity": 5, "to_store_id": "S1"},
                    {"transfer_id": "BAD-EMPTY", "product_id": "P01", "quantity": 5, "to_store_id": "S1", "status": ""},
                    {"transfer_id": "BAD-NONE", "product_id": "P01", "quantity": 5, "to_store_id": "S1", "status": None},
                    {"transfer_id": "BAD-DISP", "product_id": "P01", "quantity": 5, "to_store_id": "S1", "status": "DISPATCHED"},
                    {"transfer_id": "BAD-CANC", "product_id": "P01", "quantity": 5, "to_store_id": "S1", "status": "CANCELLED"},
                ],
                "transfers_in": [],
            }
        )
        assert node.inventory.products["P01"].on_hand == p01_before
        assert node.transfers_out == 0
        assert node.ledger.pending_outbox() == []

        # Enqueue one DISPATCH_CONFIRM and test malformed timestamp, wrong id, wrong status, 503, 429.
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("dispatch:T-D", "DISPATCH_CONFIRM", {"transfer_id": "T-D", "shipped_qty": 10}, 1)],
                "2026-12-25T00:00:00Z",
            )
        invalid_dispatch_acks = [
            _FakeResponse(200, {"transfer_id": "T-D", "status": "DISPATCHED", "shipped_qty": 10, "dispatched_at": "not-a-timestamp"}),
            _FakeResponse(200, {"transfer_id": "WRONG", "status": "DISPATCHED", "shipped_qty": 10, "dispatched_at": "2026-12-25T00:00:00Z"}),
            _FakeResponse(200, {"transfer_id": "T-D", "status": "CANCELLED", "shipped_qty": 10, "dispatched_at": "2026-12-25T00:00:00Z"}),
            _FakeResponse(503, {"detail": "unavailable"}),
            _FakeResponse(429, {"detail": "rate limited"}),
        ]
        for bad in invalid_dispatch_acks:
            # _request_with_retry retries 503/429 up to http_max_retries + 1 (4) times.
            if bad.status_code in (503, 429):
                responses.extend([bad] * (node.cfg.edge.http_max_retries + 1))
            else:
                responses.append(bad)
            assert node.flush_outbox() == 0
            now_box["now"] += timedelta(hours=1)
            assert len(node.ledger.pending_outbox(now=now_box["now"])) == 1

        # Clear dispatch item with a valid ack.
        responses.append(
            _FakeResponse(200, {"transfer_id": "T-D", "status": "DISPATCHED", "shipped_qty": 10, "dispatched_at": "2026-12-25T00:00:00Z"})
        )
        assert node.flush_outbox() == 1
        assert node.ledger.pending_outbox(now=now_box["now"]) == []

        # Quantity-bearing RECEIPT_CONFIRM rejects incomplete/bad discrepancy/bad timestamp and retains 404.
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("receipt:T-Q", "RECEIPT_CONFIRM", {"transfer_id": "T-Q", "received_qty": 25}, 1)],
                "2026-12-25T00:00:00Z",
            )
        invalid_receipt_acks = [
            _FakeResponse(200, {"status": "RECEIVED"}),  # incomplete
            _FakeResponse(200, {"transfer_id": "T-Q", "status": "RECEIVED", "shipped_qty": 30, "received_qty": 25, "received_at": "2026-12-25T00:00:00Z", "reconciliation_discrepancy": False, "discrepancy_qty": -5}),  # bad flag
            _FakeResponse(200, {"transfer_id": "T-Q", "status": "RECEIVED", "shipped_qty": 30, "received_qty": 25, "received_at": "2026-12-25T00:00:00Z", "reconciliation_discrepancy": True, "discrepancy_qty": 5}),  # bad diff
            _FakeResponse(200, {"transfer_id": "T-Q", "status": "RECEIVED", "shipped_qty": 30, "received_qty": 25, "received_at": "bad-ts", "reconciliation_discrepancy": True, "discrepancy_qty": -5}),  # bad timestamp
            _FakeResponse(404, {"detail": "not found"}),  # MUST be retained for quantity-bearing event
        ]
        for bad in invalid_receipt_acks:
            responses.append(bad)
            assert node.flush_outbox() == 0
            now_box["now"] += timedelta(hours=1)
            pending = node.ledger.pending_outbox(now=now_box["now"])
            assert len(pending) == 1
            assert pending[0].payload == {"transfer_id": "T-Q", "received_qty": 25}

        # Valid complete ReceiptResponse clears the outbox.
        responses.append(
            _FakeResponse(
                200,
                {
                    "transfer_id": "T-Q",
                    "status": "RECEIVED",
                    "shipped_qty": 30,
                    "received_qty": 25,
                    "received_at": "2026-12-25T00:01:00+00:00",
                    "reconciliation_discrepancy": True,
                    "discrepancy_qty": -5,
                },
            )
        )
        assert node.flush_outbox() == 1
        assert node.ledger.pending_outbox(now=now_box["now"]) == []

        # Legacy RECEIPT_CONFIRM (without received_qty) remains isolated and drops 404.
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("receipt:T-LEG", "RECEIPT_CONFIRM", {"transfer_id": "T-LEG"}, 1)],
                "2026-12-25T00:00:00Z",
            )
        responses.append(_FakeResponse(404, {"detail": "not found"}))
        assert node.flush_outbox() == 0
        assert node.ledger.pending_outbox(now=now_box["now"]) == []
        assert node.ledger.quarantined_outbox() == []


def test_receiver_rollback_and_lost_receipt_ack_retry(
    client: TestClient,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = tmp_path / "edge_S1_rb.db"
    monkeypatch.setenv("STORE_KEY_S3", "s3-secret")
    monkeypatch.setenv("STORE_KEY_S1", "s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "s2-secret")
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")

    # 1. Receiver DB failure rolls back shipment and counters completely.
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_state_ok),
        sleep_fn=lambda _s: None,
    ) as node:
        def boom(_tx, _snap, _counters, _now):
            raise RuntimeError("injected receiver failure")

        with monkeypatch.context() as mp:
            mp.setattr(EdgeLedgerStore, "_write_inventory_rows", staticmethod(boom))
            with pytest.raises(RuntimeError, match="injected receiver failure"):
                node.apply_transfers(
                    {
                        "transfers_out": [],
                        "transfers_in": [
                            {"transfer_id": "T-RB", "product_id": "P01", "quantity": 20, "shipped_qty": 15, "status": "DISPATCHED", "from_store_id": "S3"}
                        ],
                    }
                )
        assert node.inventory.in_transit("P01") == 0
        assert node.inventory.shipments == []
        assert node.transfers_in == 0
        assert node.units_in == 0
        assert not node.ledger.has_applied_transfer("T-RB")

    # 2. Lost receipt ack: cloud recorded receipt, edge retries idempotently, received_at unchanged, no double credit.
    cloud_main.state.register_result(
        CoordinationResult(sim_day=1, transfers=[_make_transfer("T-LOST-ACK", product_id="P01", qty=12)])
    )
    assert cloud_main.state.record_dispatch("T-LOST-ACK", 12)[0] == "ok"
    attempt = {"drops_left": 4, "first_ts": None, "calls": 0}

    def drop_first_ack(method, url, data, json_body, timeout):
        path = url.replace("http://test-cloud", "")
        if "/received" in path:
            attempt["calls"] += 1
            r = client.request(method, path, json=json_body, headers={"X-API-Key": "s1-secret"})
            if attempt["first_ts"] is None:
                attempt["first_ts"] = r.json()["received_at"]
            if attempt["drops_left"] > 0:
                attempt["drops_left"] -= 1
                raise requests.ConnectionError("response lost after server commit")
            return _FakeResponse(r.status_code, r.text)
        return _FakeResponse(200, {"metrics": [], "transfers_out": [], "transfers_in": []})

    db2 = tmp_path / "edge_S1_lost_ack.db"
    now_box = {"now": datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)}
    with EdgeNode(
        "S1",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=db2,
        http_session=_FakeSession(drop_first_ack),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node2:
        node2.inventory.schedule("P01", 12, 1, "transfer", "T-LOST-ACK")
        node2.ledger.save_tick_state(node2.inventory.export_snapshot(), node2._counters())
        node2.tick()
        # Exhausted retries with dropped acks: event is deferred (not eligible yet), cloud already persisted RECEIVED.
        assert node2.ledger.pending_outbox(now=now_box["now"]) == []
        assert len(node2.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=31))) == 1
        assert attempt["calls"] == node2.cfg.edge.http_max_retries + 1
        first_cloud = cloud_main.state.get_transfer("T-LOST-ACK")
        assert first_cloud is not None and first_cloud.status == TransferStatus.RECEIVED
        orig_ts = first_cloud.received_at
        assert orig_ts is not None
        assert attempt["first_ts"] is not None
        on_hand_after_arrival = node2.inventory.products["P01"].on_hand

        # Subsequent retry after backoff succeeds idempotently with unchanged received_at and unchanged on_hand.
        now_box["now"] += timedelta(seconds=31)
        assert node2.flush_outbox() == 1
        assert node2.ledger.pending_outbox(now=now_box["now"] + timedelta(hours=1)) == []
        second_cloud = cloud_main.state.get_transfer("T-LOST-ACK")
        assert second_cloud is not None and second_cloud.received_at == orig_ts
        assert node2.inventory.products["P01"].on_hand == on_hand_after_arrival


def test_invalid_donor_recommendation_quantities_rejected_without_mutation(
    tmp_path: Path,
) -> None:
    db = tmp_path / "edge_S3_invalid_qty.db"
    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_state_ok),
        sleep_fn=lambda _s: None,
    ) as node:
        p01_start = node.inventory.products["P01"].on_hand
        # Direct LocalInventory.dispatch rejects non-positive quantities before arithmetic.
        for bad_qty in (0, -1, -50, True):
            with pytest.raises(ValueError, match="positive integer"):
                node.inventory.dispatch("P01", bad_qty)  # type: ignore[arg-type]
        assert node.inventory.products["P01"].on_hand == p01_start

        # Edge apply_transfers skips negative, zero, and bool recommendation quantities.
        node.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "BAD-NEG", "product_id": "P01", "quantity": -10, "to_store_id": "S1", "status": "APPROVED"},
                    {"transfer_id": "BAD-ZERO", "product_id": "P01", "quantity": 0, "to_store_id": "S1", "status": "APPROVED"},
                    {"transfer_id": "BAD-BOOL", "product_id": "P01", "quantity": True, "to_store_id": "S1", "status": "APPROVED"},
                ],
                "transfers_in": [],
            }
        )
        assert node.inventory.products["P01"].on_hand == p01_start
        assert node.transfers_out == 0
        assert node.units_out == 0
        assert node.ledger.pending_outbox() == []


def test_malformed_receipt_outbox_event_fails_safely_without_blocking_later_event(
    tmp_path: Path,
) -> None:
    db = tmp_path / "edge_S1_malformed_receipt.db"

    def handler(_method, url, _data, _json_body, _timeout):
        if "/T-VALID/received" in url:
            return _FakeResponse(
                200,
                {
                    "transfer_id": "T-VALID",
                    "status": "RECEIVED",
                    "shipped_qty": 5,
                    "received_qty": 5,
                    "received_at": "2026-12-25T00:00:00Z",
                    "reconciliation_discrepancy": False,
                    "discrepancy_qty": 0,
                },
            )
        return _FakeResponse(404, {"detail": "unexpected"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
    ) as node:
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [
                    OutboxItem("receipt:bad-missing", "RECEIPT_CONFIRM", {}, 1),
                    OutboxItem("receipt:bad-blank", "RECEIPT_CONFIRM", {"transfer_id": "   "}, 1),
                    OutboxItem("receipt:bad-type", "RECEIPT_CONFIRM", {"transfer_id": 123}, 1),
                    OutboxItem("receipt:T-VALID", "RECEIPT_CONFIRM", {"transfer_id": "T-VALID", "received_qty": 5}, 1),
                ],
                "2026-12-25T00:00:00Z",
            )
        # Valid event is flushed even though earlier malformed events precede it.
        # Malformed events are quarantined immediately and excluded from pending_outbox().
        assert node.flush_outbox() == 1
        assert node.ledger.pending_outbox() == []
        quarantined = node.ledger.quarantined_outbox()
        assert [r.dedupe_key for r in quarantined] == [
            "receipt:bad-missing",
            "receipt:bad-blank",
            "receipt:bad-type",
        ]
        assert all(r.failure_class == "invalid_payload" for r in quarantined)
        assert all(r.quarantined_at is not None for r in quarantined)
        assert all("invalid RECEIPT_CONFIRM payload" in r.last_error for r in quarantined)


def test_non_persistent_donor_marks_applied_before_ack_and_retries_ack_safely() -> None:
    events: List[str] = []
    ack_calls = {"count": 0}
    node_ref: Dict[str, EdgeNode] = {}

    def handler(_method, url, _data, json_body, _timeout):
        if "/ack" in url:
            ack_calls["count"] += 1
            # Prove transfer was already recorded in _applied_transfer_ids before /ack.
            assert "NP-1" in node_ref["node"]._applied_transfer_ids
            events.append("ack")
            if ack_calls["count"] == 1:
                raise requests.ConnectionError("transient ack failure")
            return _FakeResponse(
                200,
                {
                    "transfer_id": "NP-1",
                    "store_id": "S3",
                    "stage": "DONOR_OUT",
                    "delivery_id": "NP-1:S3:DONOR_OUT",
                    "acknowledged_at": "2026-12-25T00:00:00Z",
                },
            )
        if "/dispatched" in url:
            events.append("dispatched")
            return _FakeResponse(
                200,
                {
                    "transfer_id": "NP-1",
                    "status": "DISPATCHED",
                    "shipped_qty": 8,
                    "dispatched_at": "2026-12-25T00:00:00Z",
                },
            )
        return _FakeResponse(200, {"metrics": [], "transfers_out": [], "transfers_in": []})

    payload = {
        "transfers_out": [
            {"transfer_id": "NP-1", "product_id": "P01", "quantity": 8, "to_store_id": "S1", "status": "APPROVED"}
        ],
        "transfers_in": [],
        "pending_deliveries": [
            {"transfer_id": "NP-1", "stage": "DONOR_OUT", "delivery_id": "NP-1:S3:DONOR_OUT"}
        ],
    }

    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=False,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
    ) as node:
        node_ref["node"] = node
        p01_before = node.inventory.products["P01"].on_hand
        node.apply_transfers(payload)
        assert node.inventory.products["P01"].on_hand == p01_before - 8
        assert node.transfers_out == 1
        assert node.units_out == 8
        # Second delivery replay retries /ack without duplicate stock decrement.
        node.apply_transfers(payload)
        assert node.inventory.products["P01"].on_hand == p01_before - 8
        assert node.transfers_out == 1
        assert node.units_out == 8
        assert events[0] == "ack"
