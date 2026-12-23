"""
Phase 10 observability, structured logging, detailed health, and banner tests.

All tests run deterministically offline without live PostgreSQL, Docker, or Render.
"""

from __future__ import annotations

import io
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Dict

import pytest
import requests
from fastapi.testclient import TestClient

from cloud_service import main as cloud_main
from cloud_service.state_store import InMemoryStateStore, build_state_store
from common.config import (
    ROOT_DIR,
    load_config,
    log_format,
    log_level,
    stale_store_seconds,
)
from common.logging_config import (
    REQUEST_ID_HEADER,
    JsonLogFormatter,
    SecretRedactionFilter,
    configure_logging,
    normalize_request_id,
    redact_sensitive_text,
    reset_request_id,
    resolve_log_format,
    resolve_log_level,
    set_request_id,
)
from common.schemas import (
    CoordinationResult,
    ProductState,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
    utc_now,
)
from dashboard.approval_client import submit_decision, summarize_store_health
from ml_models.forecaster import DemandForecaster


class _FakeHttpResponse:
    def __init__(self, status_code: int, payload=None, reason: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.reason = reason

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _sample_update(store_id: str, sim_day: int = 1) -> StoreStateUpdate:
    cfg = load_config()
    return StoreStateUpdate(
        store_id=store_id,
        store_name=store_id,
        sim_day=sim_day,
        as_of_date=date(2025, 7, 1) + timedelta(days=sim_day),
        products=[
            ProductState(
                product_id=cfg.product_ids[0],
                on_hand=20,
                in_transit=0,
                recent_sales=[5.0] * 14,
            )
        ],
    )


def _sample_snapshot() -> Dict[str, object]:
    return {
        "sim_day": 3,
        "stores_reporting": ["S1", "S2", "S3"],
        "forecaster": "lightgbm",
        "metrics": [
            {
                "store_id": "S1",
                "store_name": "Kondapur City Centre",
                "product_id": "P01",
                "product_name": "Toned Milk 1L",
                "on_hand": 25,
                "in_transit": 0,
                "avg_daily_demand": 10.0,
                "forecast_horizon_total": 70.0,
                "days_of_cover": 2.5,
                "safety_stock": 12.0,
                "shortage_qty": 45.0,
                "excess_qty": 0.0,
                "status": "SHORTAGE",
                "stockout_risk": "HIGH",
                "forecast_daily": [10.0] * 7,
                "projected_stockout_day": 3,
            }
        ],
        "kpis": {
            "total_units_on_hand": 25,
            "shortage_lines": 1,
            "excess_lines": 0,
            "avg_days_of_cover": 2.5,
            "units_lost_to_stockouts": 0,
            "net_benefit": 0,
        },
        "alerts": [],
        "transfers": [],
        "transfer_log": [],
        "pending_transfers": [],
    }


def test_structured_json_logging_and_secret_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    secret_admin = "super-secret-admin-98765"
    secret_store = "super-secret-store-12345"
    db_url = "postgresql://dbuser:dbpass123@db.internal:5432/rebalance"
    monkeypatch.setenv("ADMIN_API_KEY", secret_admin)
    monkeypatch.setenv("STORE_KEY_S1", secret_store)
    monkeypatch.setenv("DATABASE_URL", db_url)

    stream = io.StringIO()
    configure_logging(level="INFO", log_format="json", service_name="cloud_test", stream=stream)
    # Re-calling configure_logging must replace its handler instead of duplicating lines.
    configure_logging(level="INFO", log_format="json", service_name="cloud_test", stream=stream)

    test_logger = logging.getLogger("tests.observability")
    token = set_request_id("req-abc-123")
    try:
        try:
            test_logger.info(
                "Testing redaction admin=%s store=%s db=%s X-API-Key=inline-secret",
                secret_admin,
                secret_store,
                db_url,
                extra={
                    "event": "redaction_check",
                    "fields": {"nested": {"token": secret_admin, "ok": True}},
                },
            )
            try:
                raise RuntimeError(f"boom with {secret_admin} and {db_url}")
            except RuntimeError:
                test_logger.exception("caught error")
        finally:
            reset_request_id(token)

        lines = [line for line in stream.getvalue().splitlines() if line.strip()]
        assert len(lines) == 2
        payload = json.loads(lines[0])
        assert payload["level"] == "INFO"
        assert payload["logger"] == "tests.observability"
        assert payload["service"] == "cloud_test"
        assert payload["request_id"] == "req-abc-123"
        assert payload["event"] == "redaction_check"
        assert payload["timestamp"]
        assert payload["fields"]["nested"]["ok"] is True

        raw = stream.getvalue()
        for secret in (secret_admin, secret_store, "dbpass123", "inline-secret"):
            assert secret not in raw

        exc_payload = json.loads(lines[1])
        assert "exception" in exc_payload
        assert secret_admin not in exc_payload["exception"]
        assert "dbpass123" not in exc_payload["exception"]

        assert "dbpass123" not in redact_sensitive_text(
            "failed connecting to postgres://alice:dbpass123@host/db"
        )
        assert normalize_request_id("bad header with spaces!") != "bad header with spaces!"
        assert normalize_request_id("valid-req_01.ok") == "valid-req_01.ok"

        # Formatter + filter also redact pre-rendered exc_text and direct request_id values.
        record = logging.LogRecord(
            name="direct",
            level=logging.WARNING,
            pathname=__file__,
            lineno=1,
            msg="key=%s",
            args=(secret_admin,),
            exc_info=None,
        )
        record.exc_text = f"Traceback secret={secret_store}"
        record.request_id = f"req-{secret_admin}"
        assert SecretRedactionFilter().filter(record) is True
        assert secret_store not in record.exc_text
        assert secret_admin not in record.request_id
        rendered = JsonLogFormatter().format(record)
        assert secret_admin not in rendered
        assert secret_store not in rendered
    finally:
        # Always remove our test handler so other tests keep clean output.
        root = logging.getLogger()
        for handler in list(root.handlers):
            if getattr(handler, "_inventory_rebalancing_handler", False):
                root.removeHandler(handler)


def test_logging_and_health_config_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STALE_STORE_SECONDS", "45")
    monkeypatch.setenv("LOG_LEVEL", "debug")
    monkeypatch.setenv("LOG_FORMAT", "json")
    assert stale_store_seconds() == 45
    assert log_level() == "DEBUG"
    assert log_format() == "json"

    monkeypatch.delenv("LOG_FORMAT", raising=False)
    assert log_format(env="production") == "json"
    assert log_format(env="development") == "text"

    monkeypatch.setenv("STALE_STORE_SECONDS", "0")
    with pytest.raises(ValueError):
        stale_store_seconds()

    monkeypatch.setenv("LOG_LEVEL", "TRACE")
    with pytest.raises(ValueError):
        log_level()

    monkeypatch.setenv("LOG_FORMAT", "xml")
    with pytest.raises(ValueError):
        log_format()

    # D-P11-1: logging_config resolvers also raise on explicit invalid non-empty values.
    with pytest.raises(ValueError):
        resolve_log_level("VERBOSE")
    with pytest.raises(ValueError):
        resolve_log_format("yaml")
    assert resolve_log_level("") == "INFO"
    assert resolve_log_format("", env_name="production") == "json"
    assert resolve_log_format("", env_name="development") == "text"


def test_request_id_header_and_detailed_health_in_memory(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    store = InMemoryStateStore()
    monkeypatch.setattr(cloud_main, "state", store)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("STALE_STORE_SECONDS", "30")

    client = TestClient(cloud_main.create_app())

    # Existing /health keys remain intact and X-Request-ID is generated.
    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    assert REQUEST_ID_HEADER in health_resp.headers
    assert set(health_resp.json().keys()) == {
        "status",
        "uptime_seconds",
        "sim_day",
        "stores_reporting",
        "forecaster_trained",
    }

    # Valid incoming X-Request-ID is echoed verbatim.
    echoed = client.get("/health", headers={REQUEST_ID_HEADER: "trace-id-42"})
    assert echoed.headers[REQUEST_ID_HEADER] == "trace-id-42"

    # Error paths (401 and 413) also carry X-Request-ID and emit matching http_request logs.
    monkeypatch.setenv("ADMIN_API_KEY", "obs-admin-key")
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "16")
    err_client = TestClient(cloud_main.create_app())
    with caplog.at_level(logging.INFO, logger="cloud_service.main"):
        unauth_resp = err_client.get(
            "/api/v1/health/detailed", headers={REQUEST_ID_HEADER: "trace-401-id"}
        )
        too_big = err_client.post(
            "/api/v1/state",
            content="x" * 100,
            headers={REQUEST_ID_HEADER: "trace-413-id", "Content-Type": "application/json"},
        )
    assert unauth_resp.status_code == 401
    assert unauth_resp.headers[REQUEST_ID_HEADER] == "trace-401-id"
    assert too_big.status_code == 413
    assert too_big.headers[REQUEST_ID_HEADER] == "trace-413-id"
    logged_ids = {
        getattr(rec, "request_id", None)
        for rec in caplog.records
        if getattr(rec, "event", None) == "http_request"
    }
    assert "trace-401-id" in logged_ids
    assert "trace-413-id" in logged_ids

    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("MAX_REQUEST_BODY_BYTES", raising=False)

    # Invalid incoming X-Request-ID is replaced.
    replaced = client.get("/health", headers={REQUEST_ID_HEADER: "bad value with spaces\n"})
    assert replaced.headers[REQUEST_ID_HEADER] != "bad value with spaces\n"
    assert len(replaced.headers[REQUEST_ID_HEADER]) >= 8

    # Record S1 (fresh), S2 (stale), leave S3 missing, and add one PROPOSED transfer.
    store.record_state(_sample_update("S1", sim_day=2))
    store.record_state(_sample_update("S2", sim_day=1))
    store.last_seen_at["S2"] = utc_now() - timedelta(seconds=120)
    store.register_result(
        CoordinationResult(
            sim_day=2,
            transfers=[
                TransferRecommendation(
                    transfer_id="TX-OBS-1",
                    sim_day=2,
                    from_store_id="S3",
                    to_store_id="S1",
                    product_id="P01",
                    quantity=10,
                    status=TransferStatus.PROPOSED,
                )
            ],
        )
    )

    detail_resp = client.get("/api/v1/health/detailed")
    assert detail_resp.status_code == 200
    body = detail_resp.json()
    assert body["status"] == "ok"
    assert body["database_backend"] == "memory"
    assert body["database_ok"] is True
    assert body["stale_threshold_seconds"] == 30
    assert body["pending_approvals_count"] == 1
    assert body["last_coordination_day"] == 2
    assert body["stores_reporting"] == ["S1", "S2"]

    by_id = {entry["store_id"]: entry for entry in body["stores"]}
    assert by_id["S1"]["status"] == "OK"
    assert by_id["S1"]["last_seen_seconds_ago"] < 10
    assert by_id["S2"]["status"] == "STALE"
    assert by_id["S2"]["last_seen_seconds_ago"] >= 100
    assert by_id["S3"]["status"] == "MISSING"
    assert by_id["S3"]["last_seen_at"] is None


def test_detailed_health_sqlite_and_degraded_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "cloud_obs.db"
    sql_store = build_state_store(f"sqlite:///{db_file.as_posix()}", auto_migrate=True)
    try:
        sql_store.record_state(_sample_update("S1", sim_day=4))
        monkeypatch.setattr(cloud_main, "state", sql_store)
        monkeypatch.delenv("ADMIN_API_KEY", raising=False)
        monkeypatch.setenv("ENVIRONMENT", "development")

        client = TestClient(cloud_main.create_app())
        resp = client.get("/api/v1/health/detailed")
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "ok"
        assert body["database_backend"] == "sqlite"
        assert body["database_ok"] is True
        by_id = {entry["store_id"]: entry for entry in body["stores"]}
        assert by_id["S1"]["status"] == "OK"
        assert by_id["S1"]["sim_day"] == 4
        assert by_id["S2"]["status"] == "MISSING"
        assert by_id["S3"]["status"] == "MISSING"

        # Simulated DB ping failure yields degraded status cleanly without 500.
        monkeypatch.setattr(sql_store, "database_health", lambda: ("sqlite", False))
        degraded = client.get("/api/v1/health/detailed")
        assert degraded.status_code == 200
        assert degraded.json()["status"] == "degraded"
        assert degraded.json()["database_ok"] is False

        # Partial read failure (store_last_seen succeeds, pending_approvals_count raises)
        # must reset store entries so degraded payload never mixes OK stores with database_ok=False.
        monkeypatch.setattr(sql_store, "database_health", lambda: ("sqlite", True))

        def _boom() -> int:
            raise RuntimeError("transient read error")

        monkeypatch.setattr(sql_store, "pending_approvals_count", _boom)
        partial = client.get("/api/v1/health/detailed")
        assert partial.status_code == 200
        pbody = partial.json()
        assert pbody["status"] == "degraded"
        assert pbody["database_ok"] is False
        assert pbody["stores_reporting"] == []
        assert all(entry["status"] == "MISSING" for entry in pbody["stores"])
    finally:
        sql_store.close()


def test_summarize_store_health_and_decision_note_redaction() -> None:
    stale, missing, msg = summarize_store_health(
        {
            "stale_threshold_seconds": 60,
            "stores": [
                {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 3.0},
                {"store_id": "S2", "status": "STALE", "last_seen_seconds_ago": 95.0},
                {"store_id": "S3", "status": "MISSING"},
            ],
        }
    )
    assert len(stale) == 1 and stale[0]["store_id"] == "S2"
    assert len(missing) == 1 and missing[0]["store_id"] == "S3"
    assert "S2 (STALE, last seen 95s ago)" in msg
    assert "S3 (MISSING)" in msg

    assert summarize_store_health(None) == ([], [], "")
    assert summarize_store_health({"stores": [{"store_id": "S1", "status": "OK"}]}) == (
        [],
        [],
        "",
    )

    # Non-numeric last_seen_seconds_ago degrades cleanly instead of raising ValueError.
    bad_stale, bad_missing, bad_msg = summarize_store_health(
        {"stores": [{"store_id": "S2", "status": "STALE", "last_seen_seconds_ago": "not-a-num"}]}
    )
    assert len(bad_stale) == 1 and bad_missing == []
    assert "S2 (STALE, last seen stale)" in bad_msg

    # Phase 9 F-12 polish: secret echoed inside decision_note is redacted.
    secret = "admin-secret-xyz-999"
    result = submit_decision(
        "http://mock-cloud",
        "TX-RED-1",
        "approve",
        secret,
        "alice",
        "ok",
        http_post=lambda *_a, **_kw: _FakeHttpResponse(
            200,
            {
                "transfer_id": "TX-RED-1",
                "status": "APPROVED",
                "decided_by": "alice",
                "decided_at": "2025-07-01T12:00:00+00:00",
                "decision_note": f"echo {secret}",
            },
        ),
    )
    assert result.ok is True
    assert result.decision_note is not None
    assert secret not in result.decision_note
    assert "***" in result.decision_note


def test_dashboard_apptest_stale_and_missing_store_banners(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest
    import streamlit as st

    health_state = {
        "payload": {
            "status": "ok",
            "stale_threshold_seconds": 60,
            "database_ok": True,
            "pending_approvals_count": 2,
            "stores": [
                {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 5.0},
                {"store_id": "S2", "status": "STALE", "last_seen_seconds_ago": 112.0},
            ],
        }
    }

    def _get(url, headers=None, timeout=None):
        if "/api/v1/health/detailed" in str(url):
            if isinstance(health_state["payload"], Exception):
                raise health_state["payload"]
            return _FakeHttpResponse(200, health_state["payload"])
        return _FakeHttpResponse(200, _sample_snapshot())

    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-key")
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")
    monkeypatch.setattr(requests, "get", _get)

    st.cache_data.clear()
    at = AppTest.from_file(str(ROOT_DIR / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    assert not at.exception
    assert any("S2 (STALE, last seen 112s ago)" in w.value for w in at.warning)
    assert any("pending approvals: 2" in c.value for c in at.caption)

    # Missing store + DB failure + malformed pending_approvals_count render cleanly.
    health_state["payload"] = {
        "status": "degraded",
        "stale_threshold_seconds": 60,
        "database_ok": False,
        "pending_approvals_count": "bad-int",
        "stores": [
            {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 1.0},
            {"store_id": "S3", "status": "MISSING"},
        ],
    }
    st.cache_data.clear()
    at.run()
    assert not at.exception
    assert any("database health check failed" in e.value.lower() for e in at.error)
    assert any("S3 (MISSING)" in e.value for e in at.error)

    # Graceful degradation when /api/v1/health/detailed is unreachable.
    health_state["payload"] = requests.ConnectionError("boom")
    st.cache_data.clear()
    at.run()
    assert not at.exception
    assert any("diagnostics unavailable" in c.value.lower() for c in at.caption)


def test_runtime_services_use_logging_not_print(caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    runtime_files = [
        ROOT_DIR / "edge_service" / "main.py",
        ROOT_DIR / "edge_service" / "sources.py",
        ROOT_DIR / "agents" / "coordinator_agent.py",
        ROOT_DIR / "ml_models" / "forecaster.py",
    ]
    for file_path in runtime_files:
        text = file_path.read_text(encoding="utf-8")
        assert "print(" not in text, f"Unexpected print() left in {file_path}"

    with caplog.at_level(logging.WARNING, logger="ml_models.forecaster"):
        fc = DemandForecaster.load(path=tmp_path / "does_not_exist.joblib")
    assert fc.backend == "moving-average-fallback"
    assert any("moving-average fallback" in rec.message for rec in caplog.records)
