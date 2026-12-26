"""FastAPI TestClient tests covering all endpoints and API-key authentication."""

from __future__ import annotations

from typing import Callable

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
from common.config import AppConfig
from common.schemas import ProductState


def _post_all_stores_with_imbalance(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    headers_by_store: dict[str, dict[str, str]] | None = None,
) -> dict:
    """Post S1 (shortage), S2 (healthy), S3 (excess) for sim_day=1."""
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

    hdrs = headers_by_store or {}
    r1 = client.post(
        "/api/v1/state",
        json=make_state_payload("S1", sim_day=1, products=s1_products),
        headers=hdrs.get("S1", {}),
    )
    r2 = client.post(
        "/api/v1/state",
        json=make_state_payload("S2", sim_day=1, products=s2_products),
        headers=hdrs.get("S2", {}),
    )
    r3 = client.post(
        "/api/v1/state",
        json=make_state_payload("S3", sim_day=1, products=s3_products),
        headers=hdrs.get("S3", {}),
    )
    assert r1.status_code == 200
    assert r2.status_code == 200
    assert r3.status_code == 200
    return r3.json()


def test_meta_endpoints(client: TestClient, cfg: AppConfig) -> None:
    root = client.get("/")
    assert root.status_code == 200
    assert root.json()["stores"] == cfg.store_ids
    assert root.json()["products"] == len(cfg.products)

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["forecaster_trained"] is True

    config_resp = client.get("/api/v1/config")
    assert config_resp.status_code == 200
    assert config_resp.json()["currency"] == cfg.meta.get("currency", "INR")
    assert len(config_resp.json()["stores"]) == len(cfg.stores)


def test_full_coordination_and_dashboard_endpoints(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin-key")
    admin_headers = {"X-API-Key": "test-admin-key"}

    # Coordinate before any store reports returns 409
    empty_coord = client.post("/api/v1/coordinate", headers=admin_headers)
    assert empty_coord.status_code == 409

    s3_resp = _post_all_stores_with_imbalance(client, cfg, make_state_payload)
    assert len(s3_resp["transfers_out"]) >= 1
    transfer_id = s3_resp["transfers_out"][0]["transfer_id"]

    # S1 receives its incoming transfer notice on next poll or /coordinate already stored it
    recs = client.get("/api/v1/recommendations", headers=admin_headers)
    assert recs.status_code == 200
    assert len(recs.json()) >= 1

    inv = client.get("/api/v1/inventory", headers=admin_headers)
    assert inv.status_code == 200
    assert len(inv.json()) == len(cfg.stores) * len(cfg.products)

    metrics = client.get("/api/v1/metrics", headers=admin_headers)
    assert metrics.status_code == 200
    assert len(metrics.json()) == len(cfg.stores) * len(cfg.products)

    forecasts_all = client.get("/api/v1/forecasts", headers=admin_headers)
    assert forecasts_all.status_code == 200
    assert len(forecasts_all.json()) == len(cfg.stores) * len(cfg.products)

    forecasts_one = client.get(
        "/api/v1/forecasts",
        params={"store_id": "S1", "product_id": "P01"},
        headers=admin_headers,
    )
    assert forecasts_one.status_code == 200
    assert len(forecasts_one.json()) == 1
    assert len(forecasts_one.json()[0]["dates"]) == cfg.policy.forecast_horizon_days

    alerts = client.get("/api/v1/alerts", headers=admin_headers)
    assert alerts.status_code == 200
    assert len(alerts.json()) >= 1

    transfers = client.get("/api/v1/transfers", headers=admin_headers)
    assert transfers.status_code == 200
    assert len(transfers.json()) >= 1

    rejected = client.get("/api/v1/rejected", headers=admin_headers)
    assert rejected.status_code == 200
    assert isinstance(rejected.json(), list)

    snapshot = client.get("/api/v1/snapshot", headers=admin_headers)
    assert snapshot.status_code == 200
    snap_json = snapshot.json()
    assert snap_json["sim_day"] == 1
    assert snap_json["stores_reporting"] == ["S1", "S2", "S3"]
    assert len(snap_json["transfers"]) >= 1

    # Forced coordination round
    forced = client.post("/api/v1/coordinate", headers=admin_headers)
    assert forced.status_code == 200
    assert forced.json()["sim_day"] == 1

    # Confirm donor dispatch then mark transfer received (happy path + unknown id)
    transfer_qty = s3_resp["transfers_out"][0]["quantity"]
    disp_ok = client.post(
        f"/api/v1/transfers/{transfer_id}/dispatched",
        json={"shipped_qty": transfer_qty},
    )
    assert disp_ok.status_code == 200
    assert disp_ok.json()["status"] == "DISPATCHED"

    recv_ok = client.post(
        f"/api/v1/transfers/{transfer_id}/received",
        json={"received_qty": transfer_qty},
    )
    assert recv_ok.status_code == 200
    assert recv_ok.json()["status"] == "RECEIVED"

    recv_missing = client.post("/api/v1/transfers/nonexistent-id/received")
    assert recv_missing.status_code == 404

    # Reset state
    reset = client.post("/api/v1/reset", headers=admin_headers)
    assert reset.status_code == 200
    assert reset.json() == {"status": "reset"}
    assert client.get("/health").json()["stores_reporting"] == []


def test_unknown_store_id_returns_400(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    resp = client.post("/api/v1/state", json=make_state_payload("S99"))
    assert resp.status_code == 400


def test_api_key_authentication_enforced_when_configured(
    client: TestClient,
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S1", "store-s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "store-s2-secret")
    monkeypatch.setenv("STORE_KEY_S3", "store-s3-secret")
    monkeypatch.setenv("ADMIN_API_KEY", "admin-secret")
    payload = make_state_payload("S1")

    # Missing or wrong key -> 401 on protected POST routes
    assert client.post("/api/v1/state", json=payload).status_code == 401
    assert client.post("/api/v1/state", json=payload, headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.post("/api/v1/state", json=payload, headers={"X-API-Key": "store-s2-secret"}).status_code == 401
    assert client.post("/api/v1/state", json=payload, headers={"X-API-Key": "admin-secret"}).status_code == 401
    assert client.post("/api/v1/coordinate").status_code == 401
    assert client.post("/api/v1/coordinate", headers={"X-API-Key": "store-s1-secret"}).status_code == 401
    assert client.post("/api/v1/transfers/abc/received").status_code == 401
    assert client.post("/api/v1/reset").status_code == 401
    assert client.post("/api/v1/reset", headers={"X-API-Key": "store-s1-secret"}).status_code == 401

    # Correct per-store keys -> allowed for own store
    store_headers = {
        "S1": {"X-API-Key": "store-s1-secret"},
        "S2": {"X-API-Key": "store-s2-secret"},
        "S3": {"X-API-Key": "store-s3-secret"},
    }
    admin_headers = {"X-API-Key": "admin-secret"}
    s3_resp = _post_all_stores_with_imbalance(
        client, cfg, make_state_payload, headers_by_store=store_headers
    )
    transfer = s3_resp["transfers_out"][0]
    tid = transfer["transfer_id"]
    donor_headers = store_headers[transfer["from_store_id"]]
    receiver_headers = store_headers[transfer["to_store_id"]]
    qty = transfer["quantity"]

    assert client.post("/api/v1/coordinate", headers=admin_headers).status_code == 200
    assert (
        client.post(
            f"/api/v1/transfers/{tid}/dispatched",
            json={"shipped_qty": qty},
            headers=donor_headers,
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/v1/transfers/{tid}/received",
            json={"received_qty": qty},
            headers=receiver_headers,
        ).status_code
        == 200
    )
    assert client.post("/api/v1/reset", headers=admin_headers).status_code == 200

    # Clean up state explicitly
    cloud_main.state.reset()


def test_api_persists_full_state_across_restart(
    cfg: AppConfig,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    from cloud_service.state_store import build_state_store

    db_url = f"sqlite:///{(tmp_path / 'api_restart.db').as_posix()}"
    original_state = cloud_main.state
    monkeypatch.setenv("API_KEY", "")

    store_1 = build_state_store(db_url, auto_migrate=True)
    monkeypatch.setattr(cloud_main, "state", store_1)
    try:
        with TestClient(cloud_main.app) as tc:
            s3_resp = _post_all_stores_with_imbalance(tc, cfg, make_state_payload)
            assert len(s3_resp["transfers_out"]) >= 1
            transfer = s3_resp["transfers_out"][0]
            transfer_id = transfer["transfer_id"]
            qty = transfer["quantity"]
            assert (
                tc.post(
                    f"/api/v1/transfers/{transfer_id}/dispatched",
                    json={"shipped_qty": qty},
                ).status_code
                == 200
            )
            assert (
                tc.post(
                    f"/api/v1/transfers/{transfer_id}/received",
                    json={"received_qty": qty},
                ).status_code
                == 200
            )
            before_snap = tc.get("/api/v1/snapshot").json()
            before_transfers = tc.get("/api/v1/transfers").json()
    finally:
        store_1.close()

    # Simulate a complete cloud process restart connected to the same database.
    store_2 = build_state_store(db_url, auto_migrate=False)
    monkeypatch.setattr(cloud_main, "state", store_2)
    try:
        with TestClient(cloud_main.app) as tc:
            health = tc.get("/health").json()
            assert health["sim_day"] == 1
            assert health["stores_reporting"] == ["S1", "S2", "S3"]

            after_snap = tc.get("/api/v1/snapshot").json()
            assert after_snap["sim_day"] == before_snap["sim_day"]
            assert after_snap["stores_reporting"] == before_snap["stores_reporting"]
            assert after_snap["kpis"] == before_snap["kpis"]
            assert after_snap["alerts"] == before_snap["alerts"]
            assert len(after_snap["metrics"]) == len(before_snap["metrics"])

            after_transfers = tc.get("/api/v1/transfers").json()
            assert [t["transfer_id"] for t in after_transfers] == [
                t["transfer_id"] for t in before_transfers
            ]
            assert after_transfers[0]["status"] == "RECEIVED"

            # Recommendations must hydrate authoritative RECEIVED status too.
            recs = tc.get("/api/v1/recommendations").json()
            rec_by_id = {r["transfer_id"]: r for r in recs}
            assert rec_by_id[transfer_id]["status"] == "RECEIVED"

            # Already-delivered S3 must NOT receive the transfer again after restart.
            replay = tc.post("/api/v1/state", json=make_state_payload("S3", sim_day=1))
            assert replay.status_code == 200
            assert replay.json()["transfers_out"] == []
            assert replay.json()["transfers_in"] == []
    finally:
        store_2.close()
        monkeypatch.setattr(cloud_main, "state", original_state)
