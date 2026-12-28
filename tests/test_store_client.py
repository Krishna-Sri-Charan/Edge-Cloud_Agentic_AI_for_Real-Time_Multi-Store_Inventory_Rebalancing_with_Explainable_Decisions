"""Phase 19 Stage 3 tests: strictly read-only Store Snapshot API client."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional

import pytest
import requests

import common.config as common_config
import dashboard.store_client as store_client
from common.schemas import DeliveryStage, StockStatus, StoreHealthStatus, TransferStatus

S1_KEY = "s1-client-secret-0123456789"
S2_KEY = "s2-client-secret-fedcba9876"
S3_KEY = "s3-client-secret-1111222233"
ADMIN_KEY = "admin-client-secret-99998888"
LEGACY_KEY = "legacy-client-secret-aaaaaaa"
ALL_SECRETS = (S1_KEY, S2_KEY, S3_KEY, ADMIN_KEY, LEGACY_KEY)


class _FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: object = None,
        *,
        raw_text: Optional[str] = None,
        reason: str = "",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._raw_text = raw_text
        self.reason = reason

    def json(self) -> object:
        if self._raw_text is not None:
            return json.loads(self._raw_text)
        return self._payload


def _valid_snapshot_payload(store_id: str = "S1") -> Dict[str, object]:
    now_iso = datetime(2025, 7, 5, 10, 30, tzinfo=timezone.utc).isoformat()
    names = {
        "S1": "Kondapur City Centre",
        "S2": "Gachibowli Express",
        "S3": "Miyapur Suburban",
    }
    return {
        "generated_at": now_iso,
        "store_id": store_id,
        "store_name": names.get(store_id, store_id),
        "sim_day": 5,
        "store_sim_day": 5,
        "last_seen_at": now_iso,
        "status": StoreHealthStatus.OK.value,
        "currency": "INR",
        "metrics": [
            {
                "store_id": store_id,
                "store_name": names.get(store_id, store_id),
                "product_id": "P01",
                "product_name": "Toned Milk 1L",
                "on_hand": 25,
                "in_transit": 10,
                "available": 35,
                "avg_daily_demand": 15.0,
                "forecast_horizon_total": 105.0,
                "days_of_cover": 2.3,
                "safety_stock": 8.0,
                "shortage_qty": 70.0,
                "excess_qty": 0.0,
                "projected_stockout_day": 3,
                "status": StockStatus.SHORTAGE.value,
                "stockout_risk": "HIGH",
            }
        ],
        "alerts": [
            {
                "level": "CRITICAL",
                "kind": "SHORTAGE",
                "store_id": store_id,
                "product_id": "P01",
                "message": "Below minimum cover",
                "days_of_cover": 2.3,
            }
        ],
        "outgoing_transfers": [
            {
                "transfer_id": "TX-OUT-1",
                "sim_day": 4,
                "from_store_id": store_id,
                "from_store_name": names.get(store_id, store_id),
                "to_store_id": "S2",
                "to_store_name": "Gachibowli Express",
                "product_id": "P02",
                "product_name": "Brown Bread 400g",
                "quantity": 30,
                "status": TransferStatus.APPROVED.value,
                "expires_after_day": 6,
            }
        ],
        "incoming_transfers": [
            {
                "transfer_id": "TX-IN-1",
                "sim_day": 5,
                "from_store_id": "S3",
                "from_store_name": "Miyapur Suburban",
                "to_store_id": store_id,
                "to_store_name": names.get(store_id, store_id),
                "product_id": "P01",
                "product_name": "Toned Milk 1L",
                "quantity": 80,
                "status": TransferStatus.RECEIVED.value,
                "shipped_qty": 75,
                "dispatched_at": now_iso,
                "received_qty": 70,
                "received_at": now_iso,
            }
        ],
        "delivery_states": [
            {
                "transfer_id": "TX-IN-1",
                "stage": DeliveryStage.RECEIVER_IN.value,
                "delivery_id": f"TX-IN-1:{store_id}:RECEIVER_IN",
                "offered_at": now_iso,
                "acknowledged_at": now_iso,
            }
        ],
        "reconciliation": [
            {
                "transfer_id": "TX-IN-1",
                "sim_day": 5,
                "direction": "IN",
                "counterparty_store_id": "S3",
                "counterparty_store_name": "Miyapur Suburban",
                "product_id": "P01",
                "product_name": "Toned Milk 1L",
                "status": TransferStatus.RECEIVED.value,
                "recommended_qty": 80,
                "shipped_qty": 75,
                "received_qty": 70,
                "shortfall_qty": 5,
                "discrepancy_qty": -5,
                "reconciliation_discrepancy": True,
                "reconciliation_status": "SHORT",
                "dispatched_at": now_iso,
                "received_at": now_iso,
            }
        ],
        "kpis": {"total_units_on_hand": 25.0, "pending_outgoing_dispatch": 1.0},
    }


def test_fetch_store_snapshot_sends_exact_store_url_and_key_for_all_stores() -> None:
    calls = []

    def fake_get(endpoint, *, params=None, headers=None, timeout=None):
        calls.append((endpoint, params, headers, timeout))
        sid = endpoint.split("/")[-2]
        return _FakeResponse(200, _valid_snapshot_payload(sid))

    for sid, key in (("S1", S1_KEY), ("S2", S2_KEY), ("S3", S3_KEY)):
        res = store_client.fetch_store_snapshot(
            "http://127.0.0.1:8000/",
            sid,
            key,
            limit=25,
            allowed_store_ids=("S1", "S2", "S3"),
            timeout=12.0,
            http_get=fake_get,
        )
        assert res.ok is True
        assert res.store_id == sid
        assert res.status_code == 200
        assert res.snapshot is not None
        assert res.snapshot.store_id == sid
        assert len(res.snapshot.metrics) == 1
        assert store_client.format_inventory_rows(res.snapshot)[0]["SKU"] == "P01"
        assert store_client.format_outgoing_transfer_rows(res.snapshot)[0]["ID"] == "TX-OUT-1"
        assert store_client.format_incoming_transfer_rows(res.snapshot)[0]["ID"] == "TX-IN-1"
        assert store_client.format_reconciliation_rows(res.snapshot)[0]["Discrepancy"] == -5
        assert store_client.format_delivery_state_rows(res.snapshot)[0]["State"] == "ACKNOWLEDGED"

    assert calls == [
        ("http://127.0.0.1:8000/api/v1/stores/S1/snapshot", {"limit": 25}, {"X-API-Key": S1_KEY}, 12.0),
        ("http://127.0.0.1:8000/api/v1/stores/S2/snapshot", {"limit": 25}, {"X-API-Key": S2_KEY}, 12.0),
        ("http://127.0.0.1:8000/api/v1/stores/S3/snapshot", {"limit": 25}, {"X-API-Key": S3_KEY}, 12.0),
    ]


def test_resolve_store_api_key_never_falls_back_to_admin_legacy_or_other_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.delenv("STORE_KEY_S1", raising=False)

    assert store_client.resolve_store_api_key("S1") == ""
    assert store_client.resolve_store_api_key("S2") == S2_KEY
    assert store_client.resolve_store_api_key("S1", override_key=f"  {S1_KEY}  ") == S1_KEY
    assert store_client.resolve_store_api_key("../admin") == ""

    # Missing key fails before any HTTP call.
    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("HTTP GET must not be called when store key is missing")

    res = store_client.fetch_store_snapshot("http://127.0.0.1:8000", "S1", "", http_get=fail_if_called)
    assert res.ok is False
    assert res.error_kind == "missing_key"
    assert called is False
    assert "STORE_KEY_S1" in res.message
    assert "ADMIN_API_KEY" not in res.message


@pytest.mark.parametrize(
    ("status_code", "expected_kind", "detail"),
    [
        (401, "auth", f"Bad key {S1_KEY} with X-API-Key={ADMIN_KEY}"),
        (404, "not_found", f"Unknown store S1 {S1_KEY}"),
        (422, "validation", "limit out of range"),
        (503, "unavailable", f"Service down {S1_KEY}"),
        (500, "http_error", f"Internal error https://user:{S1_KEY}@db.local/app"),
    ],
)
def test_http_errors_classified_and_secrets_redacted(
    status_code: int,
    expected_kind: str,
    detail: str,
) -> None:
    def fake_get(_endpoint, **_kwargs):
        return _FakeResponse(status_code, {"detail": detail})

    res = store_client.fetch_store_snapshot("http://127.0.0.1:8000", "S1", S1_KEY, http_get=fake_get)
    assert res.ok is False
    assert res.status_code == status_code
    assert res.error_kind == expected_kind
    for secret in ALL_SECRETS:
        assert secret not in res.message
    assert "user:" not in res.message


def test_timeout_connection_and_generic_network_errors_redact_credentials() -> None:
    def raise_timeout(_endpoint, **_kwargs):
        raise requests.Timeout(f"timeout with {S1_KEY}")

    def raise_conn(_endpoint, **_kwargs):
        raise requests.ConnectionError(f"conn failed X-API-Key={S1_KEY}")

    def raise_req(_endpoint, **_kwargs):
        raise requests.RequestException(f"https://alice:{S1_KEY}@cloud.example.com failed")

    r_timeout = store_client.fetch_store_snapshot("http://127.0.0.1:8000", "S1", S1_KEY, http_get=raise_timeout)
    r_conn = store_client.fetch_store_snapshot("http://127.0.0.1:8000", "S1", S1_KEY, http_get=raise_conn)
    r_net = store_client.fetch_store_snapshot("http://127.0.0.1:8000", "S1", S1_KEY, http_get=raise_req)

    assert r_timeout.error_kind == "timeout"
    assert r_conn.error_kind == "unreachable"
    assert r_net.error_kind == "network"
    for res in (r_timeout, r_conn, r_net):
        assert res.ok is False
        assert S1_KEY not in res.message
        assert "alice:" not in res.message


def test_rejects_malformed_json_schema_and_store_id_mismatch() -> None:
    responses = [
        _FakeResponse(200, raw_text="<html>not json</html>"),
        _FakeResponse(200, ["not", "a", "dict"]),
        _FakeResponse(200, {"store_id": "S1", "status": "BOGUS_STATUS"}),
        _FakeResponse(200, _valid_snapshot_payload("S2")),  # wrong store returned for S1 request!
    ]
    for fake in responses:
        res = store_client.fetch_store_snapshot(
            "http://127.0.0.1:8000",
            "S1",
            S1_KEY,
            http_get=lambda *_a, _r=fake, **_kw: _r,
        )
        assert res.ok is False
        assert res.error_kind == "invalid_response"
        assert res.snapshot is None
        assert S1_KEY not in res.message


def test_rejects_credential_bearing_urls_invalid_store_ids_and_bad_limits() -> None:
    called = False

    def fail_if_called(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("HTTP GET must not run for invalid inputs")

    bad_urls = [
        "https://user:secretpass@cloud.example.com",
        "http://cloud.example.com?api_key=leak",
        "ftp://cloud.example.com",
        "",
        "http://cloud.example.com:notaport",
    ]
    for bad_url in bad_urls:
        res = store_client.fetch_store_snapshot(bad_url, "S1", S1_KEY, http_get=fail_if_called)
        assert res.ok is False
        assert res.error_kind == "validation"
        assert "secretpass" not in res.message
        assert "leak" not in res.message

    for bad_sid in ("", "../S1", "S1/extra", "S99"):
        res = store_client.fetch_store_snapshot(
            "http://127.0.0.1:8000",
            bad_sid,
            S1_KEY,
            allowed_store_ids=("S1", "S2", "S3"),
            http_get=fail_if_called,
        )
        assert res.ok is False
        assert res.error_kind == "validation"

    for bad_limit in (0, -1, 501, True):
        res = store_client.fetch_store_snapshot(
            "http://127.0.0.1:8000",
            "S1",
            S1_KEY,
            limit=bad_limit,  # type: ignore[arg-type]
            http_get=fail_if_called,
        )
        assert res.ok is False
        assert res.error_kind == "validation"

    assert called is False


def test_store_client_is_streamlit_free_and_strictly_read_only() -> None:
    src_path = Path(store_client.__file__)
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported = set()
    attr_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute):
            attr_calls.add(node.attr)

    assert "streamlit" not in imported
    for forbidden_method in ("post", "put", "patch", "delete"):
        assert forbidden_method not in attr_calls
    for forbidden_name in ("admin_api_key", "api_key", "store_api_keys"):
        assert forbidden_name not in attr_calls
        assert f"import {forbidden_name}" not in source

    fp = store_client.cache_key_fingerprint(S1_KEY)
    assert len(fp) == 16
    assert S1_KEY not in fp
    assert store_client.cache_key_fingerprint("") == ""
