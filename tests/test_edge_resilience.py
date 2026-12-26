"""Phase 7 tests for EdgeNode restart recovery, offline sync, retries, D1, and SalesSource."""

from __future__ import annotations

import json
import random
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import pytest
import requests

import common.config as common_config
from common.config import AppConfig
from edge_service.main import EdgeNode
from edge_service.sources import CsvReplaySource, SimulatedSource, build_sales_source
from simulation.demand_model import DemandModel


class _FakeResponse:
    def __init__(self, status_code: int, json_body: Optional[dict] = None, reason: str = "") -> None:
        self.status_code = status_code
        self._json = json_body
        self.reason = reason

    def json(self) -> dict:
        if self._json is None:
            raise ValueError("No JSON body")
        return self._json


class _FakeSession:
    """Minimal requests.Session stand-in capturing outgoing calls."""

    def __init__(self, handler) -> None:
        self.headers: Dict[str, str] = {}
        self.calls: List[dict] = []
        self._handler = handler

    def request(
        self,
        method: str,
        url: str,
        *,
        data=None,
        json=None,
        headers=None,
        timeout=None,
    ):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "data": data,
                "json": json,
                "headers": headers,
                "timeout": timeout,
            }
        )
        return self._handler(method, url, data, json, timeout)

    def close(self) -> None:
        return None


def _ok_state_response(method: str, url: str, data, json_body, timeout):
    if url.endswith("/api/v1/state"):
        payload = json.loads(data)
        return _FakeResponse(
            200,
            {
                "accepted": True,
                "store_id": payload["store_id"],
                "sim_day": payload["sim_day"],
                "metrics": [],
                "transfers_out": [],
                "transfers_in": [],
            },
        )
    return _FakeResponse(200, {"status": "ok"})


def test_edge_config_env_helpers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("EDGE_PERSIST_LEDGER", "false")
    assert common_config.edge_persist_ledger(default=True) is False
    monkeypatch.setenv("EDGE_PERSIST_LEDGER", "yes")
    assert common_config.edge_persist_ledger(default=False) is True
    monkeypatch.setenv("EDGE_PERSIST_LEDGER", "maybe")
    with pytest.raises(ValueError, match="EDGE_PERSIST_LEDGER"):
        common_config.edge_persist_ledger()

    monkeypatch.setenv("EDGE_LEDGER_DIR", str(tmp_path / "ledgers"))
    assert common_config.edge_ledger_dir() == tmp_path / "ledgers"


def test_restart_continuity_in_process(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1.db"
    session1 = _FakeSession(_ok_state_response)
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=session1,
        sleep_fn=lambda _s: None,
    ) as node1:
        assert not node1.resumed_from_ledger
        for _ in range(3):
            node1.tick()
        day_after_run1 = node1.inventory.sim_day
        date_after_run1 = node1.inventory.current_date
        on_hand_after_run1 = node1.inventory.summary()["on_hand"]
        sold_after_run1 = node1.inventory.summary()["units_sold"]

    # Fresh EdgeNode resumes from the persisted SQLite ledger.
    session2 = _FakeSession(_ok_state_response)
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=session2,
        sleep_fn=lambda _s: None,
    ) as node2:
        assert node2.resumed_from_ledger is True
        assert node2.inventory.sim_day == day_after_run1 == 3
        assert node2.inventory.current_date == date_after_run1
        assert node2.inventory.summary()["on_hand"] == on_hand_after_run1
        assert node2.inventory.summary()["units_sold"] == sold_after_run1
        node2.tick()
        assert node2.inventory.sim_day == 4


def test_restart_continuity_subprocess(tmp_path: Path) -> None:
    """Run real edge subprocess twice and verify day counter resumes (2 -> 4)."""
    db = tmp_path / "edge_S1_sub.db"
    cmd_base = [
        sys.executable,
        "-m",
        "edge_service.main",
        "--store-id",
        "S1",
        "--cloud-url",
        "http://127.0.0.1:9",  # unreachable local port -> offline trading
        "--ledger-path",
        str(db),
        "--days",
        "2",
        "--tick-seconds",
        "0",
    ]
    res1 = subprocess.run(cmd_base, capture_output=True, text=True, timeout=60, check=True)
    assert "FINAL after 2 days" in res1.stdout

    res2 = subprocess.run(cmd_base, capture_output=True, text=True, timeout=60, check=True)
    assert "resumed ledger" in res2.stdout
    assert "FINAL after 4 days" in res2.stdout


def test_duplicate_transfer_response_applied_once_across_restart(tmp_path: Path) -> None:
    db = tmp_path / "edge_S3.db"
    response = {
        "transfers_out": [
            {
                "transfer_id": "T-OUT-1",
                "product_id": "P01",
                "quantity": 12,
                "to_store_id": "S1",
                "status": "APPROVED",
            }
        ],
        "transfers_in": [
            {
                "transfer_id": "T-IN-1",
                "product_id": "P02",
                "quantity": 18,
                "shipped_qty": 18,
                "status": "DISPATCHED",
                "from_store_id": "S2",
                "explanation": ["shortage cover"],
            }
        ],
    }

    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_ok_state_response),
        sleep_fn=lambda _s: None,
    ) as node1:
        p01_before = node1.inventory.products["P01"].on_hand
        node1.apply_transfers(response)
        node1.apply_transfers(response)  # duplicate in same process
        assert node1.transfers_out == 1
        assert node1.transfers_in == 1
        assert node1.units_out == 12
        assert node1.units_in == 18
        assert node1.inventory.products["P01"].on_hand == p01_before - 12
        assert node1.inventory.in_transit("P02") == 18

    with EdgeNode(
        "S3",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=_FakeSession(_ok_state_response),
        sleep_fn=lambda _s: None,
    ) as node2:
        node2.apply_transfers(response)  # replay after automatic ledger restore
        assert node2.transfers_out == 1
        assert node2.transfers_in == 1
        assert node2.units_out == 12
        assert node2.units_in == 18
        assert node2.inventory.products["P01"].on_hand == p01_before - 12
        assert node2.inventory.in_transit("P02") == 18


def test_offline_outage_queues_receipt_and_sales_then_recovers(tmp_path: Path) -> None:
    db = tmp_path / "edge_S1.db"
    online = {"flag": False}

    def handler(method, url, data, json_body, timeout):
        if not online["flag"]:
            raise requests.ConnectionError("cloud down")
        if url.endswith("/api/v1/state"):
            return _FakeResponse(
                200,
                {
                    "accepted": True,
                    "store_id": "S1",
                    "sim_day": json.loads(data)["sim_day"],
                    "metrics": [],
                    "transfers_out": [],
                    "transfers_in": [],
                },
            )
        if url.endswith("/api/v1/sales"):
            return _FakeResponse(200, {"accepted": True, "upserted": len(json_body["events"])})
        if "/received" in url:
            return _FakeResponse(
                200,
                {
                    "transfer_id": "T-REC-1",
                    "status": "RECEIVED",
                    "shipped_qty": 10,
                    "received_qty": 10,
                    "received_at": "2026-12-25T00:00:00Z",
                    "reconciliation_discrepancy": False,
                    "discrepancy_qty": 0,
                },
            )
        return _FakeResponse(404, {"detail": "not found"})

    session = _FakeSession(handler)
    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=db,
        http_session=session,
        sleep_fn=lambda _s: None,
    ) as node:
        # Schedule an incoming transfer that arrives on day 1.
        node.inventory.schedule("P01", 10, 1, "transfer", "T-REC-1")
        node.ledger.save_tick_state(node.inventory.export_snapshot(), node._counters())

        # Offline ticks 1 & 2: store keeps trading, queues receipt + 2 sales batches.
        node.tick()
        node.tick()
        assert node.offline_ticks == 2
        assert node.inventory.sim_day == 2
        assert len(node.local_metrics) == len(node.cfg.product_ids)
        assert node.local_agent.forecaster.backend == "moving-average-fallback"
        queued = node.ledger.pending_outbox()
        assert {r.kind for r in queued} == {"RECEIPT_CONFIRM", "SALES_BATCH"}
        assert sum(1 for r in queued if r.kind == "SALES_BATCH") == 2

        # Cloud returns: tick 3 pushes state, resets offline_ticks, drains outbox.
        online["flag"] = True
        node.tick()
        assert node.offline_ticks == 0
        assert node.last_synced_day == 3
        assert node.ledger.pending_outbox() == []
        called_urls = [c["url"] for c in session.calls]
        assert any("/api/v1/transfers/T-REC-1/received" in u for u in called_urls)
        assert sum(1 for u in called_urls if u.endswith("/api/v1/sales")) == 2


def test_retry_backoff_classifies_transient_vs_permanent_and_redacts_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_key = "super-secret-s1-key-xyz"
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("STORE_KEY_S1", secret_key)

    sleeps: List[float] = []
    attempts = {"count": 0}

    def transient_then_ok(method, url, data, json_body, timeout):
        attempts["count"] += 1
        if attempts["count"] <= 2:
            return _FakeResponse(503, {"detail": "Service unavailable"})
        return _FakeResponse(200, {"accepted": True, "transfers_out": [], "transfers_in": []})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=False,
        http_session=_FakeSession(transient_then_ok),
        sleep_fn=sleeps.append,
        rng=random.Random(42),
    ) as node:
        node.inventory.advance_day()
        resp = node.push_state()
        assert resp is not None
        assert attempts["count"] == 3
        assert len(sleeps) == 2
        assert all(0.0 < d <= node.cfg.edge.http_backoff_max_seconds for d in sleeps)

    # Permanent 401 must NOT retry and must log status code without leaking secret.
    attempts_401 = {"count": 0}
    sleeps_401: List[float] = []

    def always_401(method, url, data, json_body, timeout):
        attempts_401["count"] += 1
        return _FakeResponse(401, {"detail": "Invalid or missing X-API-Key header"})

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=False,
        http_session=_FakeSession(always_401),
        sleep_fn=sleeps_401.append,
    ) as node:
        node.inventory.advance_day()
        assert node.push_state() is None
        assert attempts_401["count"] == 1
        assert sleeps_401 == []

    captured = caplog.text
    assert "HTTP 401" in captured
    assert "req=" in captured
    assert secret_key not in captured


def test_edge_sends_and_correlates_request_id_without_leaking_key(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    secret_key = "super-secret-edge-reqid-key"
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("STORE_KEY_S1", secret_key)

    seen_headers: List[Dict[str, str]] = []

    def fail_with_echoed_id(method, url, data, json_body, timeout):
        return _FakeResponse(401, {"detail": "Unauthorized"})

    class _HeaderCapturingSession(_FakeSession):
        def request(self, method, url, data=None, json=None, headers=None, timeout=None):
            seen_headers.append(dict(headers or {}))
            resp = super().request(method, url, data=data, json=json, headers=headers, timeout=timeout)
            resp.headers = {"X-Request-ID": "cloud-echo-999"}
            return resp

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=False,
        http_session=_HeaderCapturingSession(fail_with_echoed_id),
        sleep_fn=lambda _s: None,
    ) as node:
        node.inventory.advance_day()
        assert node.push_state() is None
        assert len(seen_headers) == 1
        sent_id = seen_headers[0].get("X-Request-ID", "")
        assert len(sent_id) >= 8
        assert node.last_request_id == "cloud-echo-999"

    assert "cloud-echo-999" in caplog.text
    assert secret_key not in caplog.text


def test_hybrid_local_store_agent_flags_shortage_offline(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def always_down(method, url, data, json_body, timeout):
        raise requests.Timeout("timeout")

    with EdgeNode(
        "S1",
        cloud_url="http://fake-cloud",
        persist=True,
        ledger_path=tmp_path / "edge_S1.db",
        http_session=_FakeSession(always_down),
        sleep_fn=lambda _s: None,
    ) as node:
        node.inventory.products["P01"].on_hand = 0
        node.inventory.products["P01"].recent_sales.clear()
        for _ in range(14):
            node.inventory.products["P01"].recent_sales.append(25.0)
            node.inventory.products["P01"].censored_days.append(False)

        node.tick()
        shortage_ids = [a["product_id"] for a in node.local_alerts if a["kind"] == "SHORTAGE"]
        assert "P01" in shortage_ids
        assert "[LOCAL] !!" in caplog.text


def test_multi_store_ledger_isolation(tmp_path: Path) -> None:
    s1_db = tmp_path / "edge_S1.db"
    s2_db = tmp_path / "edge_S2.db"
    with (
        EdgeNode(
            "S1",
            cloud_url="http://fake-cloud",
            persist=True,
            ledger_path=s1_db,
            http_session=_FakeSession(_ok_state_response),
            sleep_fn=lambda _s: None,
        ) as s1,
        EdgeNode(
            "S2",
            cloud_url="http://fake-cloud",
            persist=True,
            ledger_path=s2_db,
            http_session=_FakeSession(_ok_state_response),
            sleep_fn=lambda _s: None,
        ) as s2,
    ):
        s1.tick()
        s1.tick()
        s2.tick()
        assert s1.inventory.sim_day == 2
        assert s2.inventory.sim_day == 1
        assert s1.ledger.load_state(s1.cfg.product_ids).inventory.store_id == "S1"
        assert s2.ledger.load_state(s2.cfg.product_ids).inventory.store_id == "S2"


def test_sales_sources_simulated_and_csv_replay(tmp_path: Path, cfg: AppConfig) -> None:
    dm = DemandModel(cfg)
    sim = SimulatedSource(cfg)
    day = cfg.history_end_date
    assert sim.realised_demand("S1", "P01", day) == dm.realised_demand("S1", "P01", day)
    assert sim.initial_stock("S1", "P01") == dm.initial_stock("S1", "P01")

    from datetime import timedelta

    csv_path = tmp_path / "replay.csv"
    hist_day_1 = cfg.history_end_date - timedelta(days=1)
    hist_day_0 = cfg.history_end_date
    eval_day_1 = cfg.history_end_date + timedelta(days=1)
    df = pd.DataFrame(
        [
            {"date": hist_day_1.isoformat(), "store_id": "S1", "product_id": "P01", "units_sold": 12},
            {"date": hist_day_0.isoformat(), "store_id": "S1", "product_id": "P01", "units_sold": -3},
            {"date": eval_day_1.isoformat(), "store_id": "S1", "product_id": "P01", "units_sold": 19},
        ]
    )
    df.to_csv(csv_path, index=False)

    source, history = build_sales_source(cfg, "S1", csv_path=csv_path)
    assert isinstance(source, CsvReplaySource)
    assert history is not None
    assert len(history) == 2
    assert source.realised_demand("S1", "P01", hist_day_1) == 12
    assert source.realised_demand("S1", "P01", hist_day_0) == 0
    assert source.clipped_negatives == 1
    assert source.realised_demand("S1", "P01", eval_day_1) == 19
