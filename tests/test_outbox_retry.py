"""Phase 13C-3 regression tests: durable outbox retry scheduling, quarantine, and starvation protection."""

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
from edge_service.ledger_store import (
    SCHEMA_VERSION,
    EdgeLedgerStore,
    OutboxItem,
    _MIGRATIONS,
)
from edge_service.main import EdgeNode

T0 = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)


class _FakeResponse:
    def __init__(self, status_code: int, body: dict | str) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = {"X-Request-ID": "req-outbox"}
        self.reason = ""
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
        self.calls.append({"method": method, "url": url, "json": json, "headers": headers})
        return self._handler(method, url, data, json, timeout)

    def close(self) -> None:
        return None


def _dispatch_ack(tid: str, qty: int) -> _FakeResponse:
    status = "DISPATCHED" if qty > 0 else "CANCELLED"
    return _FakeResponse(
        200,
        {
            "transfer_id": tid,
            "status": status,
            "shipped_qty": qty,
            "dispatched_at": "2026-12-25T12:00:00+00:00",
        },
    )


def _receipt_ack(tid: str, shipped_qty: int, received_qty: int) -> _FakeResponse:
    diff = received_qty - shipped_qty
    return _FakeResponse(
        200,
        {
            "transfer_id": tid,
            "status": "RECEIVED",
            "shipped_qty": shipped_qty,
            "received_qty": received_qty,
            "received_at": "2026-12-25T12:00:00+00:00",
            "reconciliation_discrepancy": diff != 0,
            "discrepancy_qty": diff,
        },
    )


def _make_transfer(tid: str, qty: int = 10) -> TransferRecommendation:
    return TransferRecommendation(
        transfer_id=tid,
        sim_day=1,
        from_store_id="S3",
        to_store_id="S1",
        product_id="P01",
        quantity=qty,
        status=TransferStatus.APPROVED,
    )


def _create_v2_ledger(db: Path) -> None:
    """Create a realistic v2 edge ledger with pending outbox rows."""
    conn = sqlite3.connect(str(db))
    try:
        for ddl in _MIGRATIONS[1]:
            conn.execute(ddl)
        for ddl in _MIGRATIONS[2]:
            conn.execute(ddl)
        conn.execute(
            """
            INSERT INTO outbox_events (
                event_id, dedupe_key, kind, payload_json, sim_day, attempts, last_error, created_at
            ) VALUES
                (3, 'dispatch:TX-D1', 'DISPATCH_CONFIRM', '{"transfer_id":"TX-D1","shipped_qty":10}', 2, 2, 'HTTP 503', '2026-12-25T01:00:00+00:00'),
                (9, 'receipt:TX-R1', 'RECEIPT_CONFIRM', '{"transfer_id":"TX-R1","received_qty":8}', 3, 1, 'Timeout', '2026-12-25T02:00:00+00:00'),
                (12, 'sales:S1:2025-07-03', 'SALES_BATCH', '{"store_id":"S1","events":[]}', 3, 0, '', '2026-12-25T03:00:00+00:00')
            """
        )
        conn.execute("PRAGMA user_version = 2")
        conn.commit()
    finally:
        conn.close()


def test_v2_to_v3_migration_preserves_rows_and_sent_events_stay_sent(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_v2.db"
    _create_v2_ledger(db)

    with EdgeLedgerStore(db, "S1") as store:
        assert SCHEMA_VERSION == 3
        assert store.schema_version() == 3
        rows = store.pending_outbox(now=T0)
        assert [r.event_id for r in rows] == [3, 9, 12]
        assert [r.dedupe_key for r in rows] == [
            "dispatch:TX-D1",
            "receipt:TX-R1",
            "sales:S1:2025-07-03",
        ]
        assert rows[0].payload == {"transfer_id": "TX-D1", "shipped_qty": 10}
        assert rows[0].attempts == 2
        assert rows[0].last_error == "HTTP 503"
        assert rows[0].failure_class == ""
        assert rows[0].next_attempt_at is None
        assert rows[0].quarantined_at is None

        # Sent event is deleted and stays gone after reopen.
        store.mark_outbox_sent(12)

    with EdgeLedgerStore(db, "S1") as reopened:
        assert reopened.schema_version() == 3
        rows = reopened.pending_outbox(now=T0)
        assert [r.event_id for r in rows] == [3, 9]
        assert reopened.quarantined_outbox() == []

    check = sqlite3.connect(str(db))
    try:
        assert check.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert check.execute("PRAGMA user_version").fetchone()[0] == 3
    finally:
        check.close()


def test_attempt_persistence_backoff_schedule_and_quarantine(tmp_path: Path) -> None:
    db = tmp_path / "edge_S3_backoff.db"
    now_box = {"now": T0}
    calls: List[str] = []

    def timeout_handler(_method, url, _data, _json_body, _timeout):
        calls.append(url)
        raise requests.Timeout("timed out")

    # Max 3 attempts, base 30s, cap 45s -> delays: 30s, 45s, then quarantine on attempt 3.
    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(timeout_handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
        outbox_max_attempts=3,
        outbox_backoff_base_seconds=30.0,
        outbox_backoff_max_seconds=45.0,
    ) as node:
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("dispatch:T-TO", "DISPATCH_CONFIRM", {"transfer_id": "T-TO", "shipped_qty": 5}, 1)],
                T0.isoformat(),
            )
        # Attempt 1: timeout stays retryable, scheduled at T0 + 30s.
        assert node.flush_outbox() == 0
        calls_after_1 = len(calls)
        assert node.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=29)) == []
        eligible = node.ledger.pending_outbox(now=now_box["now"] + timedelta(seconds=30))
        assert len(eligible) == 1
        assert eligible[0].attempts == 1
        assert eligible[0].failure_class == "transient_network"
        assert eligible[0].quarantined_at is None

        # Must NOT retry before next_attempt_at.
        now_box["now"] = T0 + timedelta(seconds=10)
        assert node.flush_outbox() == 0
        assert len(calls) == calls_after_1

    # Reopen ledger: attempt count and next_attempt_at persist across restart.
    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(timeout_handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
        outbox_max_attempts=3,
        outbox_backoff_base_seconds=30.0,
        outbox_backoff_max_seconds=45.0,
    ) as reopened:
        assert reopened.ledger.pending_outbox(now=T0 + timedelta(seconds=29)) == []
        # Attempt 2 at T0 + 30s -> capped delay 45s -> next at T0 + 75s.
        now_box["now"] = T0 + timedelta(seconds=30)
        assert reopened.flush_outbox() == 0
        eligible2 = reopened.ledger.pending_outbox(now=T0 + timedelta(seconds=75))
        assert len(eligible2) == 1
        assert eligible2[0].attempts == 2
        assert reopened.ledger.pending_outbox(now=T0 + timedelta(seconds=74)) == []

        # Attempt 3 at T0 + 75s -> quarantined durably and excluded from pending_outbox.
        now_box["now"] = T0 + timedelta(seconds=75)
        assert reopened.flush_outbox() == 0
        assert reopened.ledger.pending_outbox(now=T0 + timedelta(days=365)) == []
        quarantined = reopened.ledger.quarantined_outbox()
        assert len(quarantined) == 1
        assert quarantined[0].attempts == 3
        assert quarantined[0].failure_class == "transient_network"
        assert quarantined[0].quarantined_at is not None
        assert quarantined[0].next_attempt_at is None


def test_quarantined_and_delayed_oldest_events_do_not_starve_newer_events(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_nostarve.db"
    now_box = {"now": T0}

    def handler(_method, url, _data, _json_body, _timeout):
        if "/api/v1/sales" in url:
            return _FakeResponse(200, {"accepted": True, "upserted": 1})
        if "/T-NEW-REC/received" in url:
            return _receipt_ack("T-NEW-REC", 4, 4)
        if "/T-NEW-DISP/dispatched" in url:
            return _dispatch_ack("T-NEW-DISP", 6)
        return _FakeResponse(422, {"detail": "schema rejected"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node:
        # 25 older events: 15 permanently quarantined (422) + 10 delayed into the future.
        old_items = [
            OutboxItem(f"old-q:{i}", "DISPATCH_CONFIRM", {"transfer_id": f"Q-{i}", "shipped_qty": 1}, 1)
            for i in range(15)
        ] + [
            OutboxItem(f"old-d:{i}", "RECEIPT_CONFIRM", {"transfer_id": f"D-{i}", "received_qty": 1}, 1)
            for i in range(10)
        ]
        new_items = [
            OutboxItem("dispatch:T-NEW-DISP", "DISPATCH_CONFIRM", {"transfer_id": "T-NEW-DISP", "shipped_qty": 6}, 2),
            OutboxItem("receipt:T-NEW-REC", "RECEIPT_CONFIRM", {"transfer_id": "T-NEW-REC", "received_qty": 4}, 2),
            OutboxItem("sales:S1:2025-07-02", "SALES_BATCH", {"store_id": "S1", "events": []}, 2),
        ]
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(tx, old_items + new_items, T0.isoformat())

        rows = node.ledger.pending_outbox(limit=100, now=T0)
        for r in rows[:15]:
            node.ledger.mark_outbox_failed(
                r.event_id,
                "HTTP 422",
                failure_class="permanent_http",
                quarantine=True,
                now=T0,
            )
        for r in rows[15:25]:
            node.ledger.mark_outbox_failed(
                r.event_id,
                "HTTP 409",
                failure_class="http_conflict_retryable",
                next_attempt_at=T0 + timedelta(minutes=10),
                now=T0,
            )

        # Even with limit=20 (less than 25 older ineligible events), all 3 newer events drain immediately.
        assert node.flush_outbox(limit=20) == 3
        assert node.ledger.pending_outbox(limit=50, now=T0) == []
        assert len(node.ledger.quarantined_outbox(limit=50)) == 15
        assert len(node.ledger.pending_outbox(limit=50, now=T0 + timedelta(minutes=11))) == 10


def test_single_event_failure_does_not_block_later_eligible_events_across_kinds(
    tmp_path: Path,
) -> None:
    db = tmp_path / "edge_S1_mixed.db"
    now_box = {"now": T0}

    def handler(_method, url, _data, _json_body, _timeout):
        if "/T-CONFLICT/dispatched" in url:
            return _FakeResponse(409, {"detail": "state conflict"})
        if "/T-BADACK/received" in url:
            return _FakeResponse(200, {"status": "RECEIVED"})  # invalid strict ack
        if "/T-404/received" in url:
            return _FakeResponse(404, {"detail": "missing"})
        if "/T-422/dispatched" in url:
            return _FakeResponse(422, {"detail": "invalid body"})
        if "/T-OK-DISP/dispatched" in url:
            return _dispatch_ack("T-OK-DISP", 7)
        if "/T-OK-REC/received" in url:
            return _receipt_ack("T-OK-REC", 5, 5)
        if "/api/v1/sales" in url:
            return _FakeResponse(200, {"accepted": True, "upserted": 0})
        return _FakeResponse(500, {"detail": "unexpected"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
    ) as node:
        items = [
            OutboxItem("dispatch:T-422", "DISPATCH_CONFIRM", {"transfer_id": "T-422", "shipped_qty": 3}, 1),
            OutboxItem("dispatch:T-CONFLICT", "DISPATCH_CONFIRM", {"transfer_id": "T-CONFLICT", "shipped_qty": 3}, 1),
            OutboxItem("receipt:T-BADACK", "RECEIPT_CONFIRM", {"transfer_id": "T-BADACK", "received_qty": 3}, 1),
            OutboxItem("receipt:T-404", "RECEIPT_CONFIRM", {"transfer_id": "T-404", "received_qty": 3}, 1),
            OutboxItem("dispatch:T-OK-DISP", "DISPATCH_CONFIRM", {"transfer_id": "T-OK-DISP", "shipped_qty": 7}, 1),
            OutboxItem("receipt:T-OK-REC", "RECEIPT_CONFIRM", {"transfer_id": "T-OK-REC", "received_qty": 5}, 1),
            OutboxItem("sales:S1:2025-07-01", "SALES_BATCH", {"store_id": "S1", "events": []}, 1),
        ]
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(tx, items, T0.isoformat())

        assert node.flush_outbox(limit=20) == 3

        quarantined = node.ledger.quarantined_outbox()
        assert [(r.dedupe_key, r.failure_class) for r in quarantined] == [
            ("dispatch:T-422", "permanent_http"),
        ]
        deferred = node.ledger.pending_outbox(now=T0 + timedelta(minutes=1))
        assert [(r.dedupe_key, r.failure_class) for r in deferred] == [
            ("dispatch:T-CONFLICT", "http_conflict_retryable"),
            ("receipt:T-BADACK", "invalid_ack"),
            ("receipt:T-404", "not_found_qty_bearing"),
        ]


def test_auth_failure_stops_tick_and_redacts_secrets_in_last_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_key = "top-secret-store-key-9876"
    monkeypatch.setenv("STORE_KEY_S1", secret_key)
    db = tmp_path / "edge_S1_auth.db"
    calls: List[str] = []

    def handler(_method, url, _data, _json_body, _timeout):
        calls.append(url)
        return _FakeResponse(401, {"detail": f"Invalid X-API-Key={secret_key}"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: T0,
    ) as node:
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [
                    OutboxItem("sales:S1:d1", "SALES_BATCH", {"store_id": "S1", "events": []}, 1),
                    OutboxItem("sales:S1:d2", "SALES_BATCH", {"store_id": "S1", "events": []}, 2),
                ],
                T0.isoformat(),
            )
        assert node.flush_outbox() == 0
        # Stop flushing this tick on 401 so second event is untouched.
        assert len(calls) == 1
        later = node.ledger.pending_outbox(now=T0 + timedelta(minutes=1))
        assert len(later) == 2
        assert later[0].failure_class == "auth_failure"
        assert later[0].attempts == 1
        assert secret_key not in later[0].last_error
        assert "***" in later[0].last_error
        assert later[1].attempts == 0


def test_requeue_preserves_identity_and_replayed_dispatch_and_receipt_are_idempotent(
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
            transfers=[_make_transfer("T-IDEM", qty=10)],
        )
    )

    def bridge(key: str):
        def _handler(method, url, data, json_body, timeout):
            path = url.replace("http://test-cloud", "")
            hdrs = {"X-API-Key": key}
            if "/api/v1/state" in path:
                return _FakeResponse(200, {"metrics": [], "transfers_out": [], "transfers_in": []})
            if json_body is not None:
                r = client.request(method, path, json=json_body, headers=hdrs)
            else:
                r = client.request(method, path, content=data, headers=hdrs)
            return _FakeResponse(r.status_code, r.text)

        return _handler

    # Donor dispatch confirm: send once, then re-enqueue same event, quarantine, requeue, flush -> idempotent.
    donor_db = tmp_path / "edge_S3_requeue.db"
    with EdgeNode(
        "S3",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=donor_db,
        http_session=_FakeSession(bridge("s3-secret")),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: T0,
    ) as donor:
        donor.inventory.products["P01"].on_hand = 20
        donor.apply_transfers(
            {
                "transfers_out": [
                    {"transfer_id": "T-IDEM", "product_id": "P01", "quantity": 10, "to_store_id": "S1", "status": "APPROVED"}
                ],
                "transfers_in": [],
            }
        )
        assert donor.flush_outbox() == 1
        first_disp = cloud_main.state.get_transfer("T-IDEM")
        assert first_disp is not None and first_disp.status == TransferStatus.DISPATCHED
        orig_disp_ts = first_disp.dispatched_at

        # Insert and quarantine a duplicate dispatch confirmation representing manual recovery.
        with donor.ledger._transaction() as tx:
            donor.ledger._insert_outbox_items(
                tx,
                [OutboxItem("dispatch:T-IDEM", "DISPATCH_CONFIRM", {"transfer_id": "T-IDEM", "shipped_qty": 10}, 1)],
                T0.isoformat(),
            )
        row = donor.ledger.pending_outbox(now=T0)[0]
        donor.ledger.mark_outbox_failed(
            row.event_id,
            "simulated quarantine",
            failure_class="transient_network",
            quarantine=True,
            now=T0,
        )
        assert donor.ledger.pending_outbox(now=T0) == []
        q_row = donor.ledger.quarantined_outbox()[0]
        assert donor.ledger.requeue_outbox_event(q_row.event_id) is True
        # Non-quarantined event cannot be requeued.
        assert donor.ledger.requeue_outbox_event(q_row.event_id) is False

        requeued = donor.ledger.pending_outbox(now=T0)[0]
        assert requeued.event_id == q_row.event_id
        assert requeued.dedupe_key == q_row.dedupe_key
        assert requeued.kind == q_row.kind
        assert requeued.payload == q_row.payload
        assert requeued.sim_day == q_row.sim_day
        assert requeued.created_at == q_row.created_at
        assert requeued.attempts == 0
        assert requeued.quarantined_at is None
        assert requeued.next_attempt_at is None
        assert requeued.failure_class == ""
        assert requeued.last_error == ""

        # Replaying preserves cloud timestamp and local donor stock.
        assert donor.flush_outbox() == 1
        second_disp = cloud_main.state.get_transfer("T-IDEM")
        assert second_disp is not None and second_disp.dispatched_at == orig_disp_ts
        assert donor.inventory.products["P01"].on_hand == 10

    # Receiver receipt confirm: same requeue + idempotency proof.
    recv_db = tmp_path / "edge_S1_requeue.db"
    with EdgeNode(
        "S1",
        cloud_url="http://test-cloud",
        persist=True,
        ledger_path=recv_db,
        http_session=_FakeSession(bridge("s1-secret")),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: T0,
    ) as recv:
        recv.inventory.schedule("P01", 10, 1, "transfer", "T-IDEM")
        recv.ledger.save_tick_state(recv.inventory.export_snapshot(), recv._counters())
        recv.tick()
        first_recv = cloud_main.state.get_transfer("T-IDEM")
        assert first_recv is not None and first_recv.status == TransferStatus.RECEIVED
        orig_recv_ts = first_recv.received_at
        on_hand_after = recv.inventory.products["P01"].on_hand

        with recv.ledger._transaction() as tx:
            recv.ledger._insert_outbox_items(
                tx,
                [OutboxItem("receipt:T-IDEM", "RECEIPT_CONFIRM", {"transfer_id": "T-IDEM", "received_qty": 10}, 1)],
                T0.isoformat(),
            )
        r_row = recv.ledger.pending_outbox(now=T0)[0]
        recv.ledger.mark_outbox_failed(
            r_row.event_id,
            "simulated quarantine",
            failure_class="transient_network",
            quarantine=True,
            now=T0,
        )
        assert recv.ledger.requeue_outbox_event(r_row.event_id) is True
        assert recv.flush_outbox() == 1
        second_recv = cloud_main.state.get_transfer("T-IDEM")
        assert second_recv is not None and second_recv.received_at == orig_recv_ts
        assert recv.inventory.products["P01"].on_hand == on_hand_after


def test_sales_batch_transient_retries_then_quarantines_without_dropping(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1_sales_retry.db"
    now_box = {"now": T0}

    def handler(_method, _url, _data, _json_body, _timeout):
        return _FakeResponse(503, {"detail": "down"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(handler),
        sleep_fn=lambda _s: None,
        clock_fn=lambda: now_box["now"],
        outbox_max_attempts=2,
        outbox_backoff_base_seconds=10.0,
        outbox_backoff_max_seconds=20.0,
    ) as node:
        with node.ledger._transaction() as tx:
            node.ledger._insert_outbox_items(
                tx,
                [OutboxItem("sales:S1:2025-07-01", "SALES_BATCH", {"store_id": "S1", "events": []}, 1)],
                T0.isoformat(),
            )
        assert node.flush_outbox() == 0
        assert node.ledger.pending_outbox(now=T0) == []
        assert len(node.ledger.pending_outbox(now=T0 + timedelta(seconds=10))) == 1

        now_box["now"] = T0 + timedelta(seconds=10)
        assert node.flush_outbox() == 0
        assert node.ledger.pending_outbox(now=T0 + timedelta(days=1)) == []
        q = node.ledger.quarantined_outbox()
        assert len(q) == 1
        assert q[0].kind == "SALES_BATCH"
        assert q[0].failure_class == "retryable_http"
        assert q[0].attempts == 2
