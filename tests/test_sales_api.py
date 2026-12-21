"""Phase 5 (D2 / FR1.4) tests for POST /api/v1/sales."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
from cloud_service.state_store import build_state_store
from common.schemas import MAX_SALES_BATCH_LENGTH


def test_sales_ingest_idempotent_upsert_and_restart_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'sales.db').as_posix()}"
    original_state = cloud_main.state
    monkeypatch.setenv("API_KEY", "")

    store_1 = build_state_store(url, auto_migrate=True)
    monkeypatch.setattr(cloud_main, "state", store_1)
    try:
        with TestClient(cloud_main.app) as tc:
            resp1 = tc.post(
                "/api/v1/sales",
                json={
                    "store_id": "S1",
                    "events": [
                        {"product_id": "P01", "date": "2025-07-01", "quantity": 15.0, "censored": False},
                        {"product_id": "P01", "date": "2025-07-02", "quantity": 22.0, "censored": True},
                    ],
                },
            )
            assert resp1.status_code == 200
            assert resp1.json()["upserted"] == 2

            # Retry with updated quantity for the same (store_id, product_id, date) -> upsert, no duplicate.
            resp2 = tc.post(
                "/api/v1/sales",
                json={
                    "store_id": "S1",
                    "events": [
                        {"product_id": "P01", "date": "2025-07-01", "quantity": 18.5, "censored": True},
                    ],
                },
            )
            assert resp2.status_code == 200
            assert resp2.json()["upserted"] == 1
    finally:
        store_1.close()

    store_2 = build_state_store(url, auto_migrate=False)
    monkeypatch.setattr(cloud_main, "state", store_2)
    try:
        history = store_2.get_sales_history("S1", "P01")
        assert [(e.sale_date, e.quantity, e.censored) for e in history] == [
            (date(2025, 7, 1), 18.5, True),
            (date(2025, 7, 2), 22.0, True),
        ]
    finally:
        store_2.close()
        monkeypatch.setattr(cloud_main, "state", original_state)


def test_sales_ingest_deduplicates_within_same_batch(client: TestClient) -> None:
    resp = client.post(
        "/api/v1/sales",
        json={
            "store_id": "S1",
            "events": [
                {"product_id": "P01", "date": "2025-07-01", "quantity": 10.0},
                {"product_id": "P01", "date": "2025-07-01", "quantity": 14.0, "censored": True},
            ],
        },
    )
    assert resp.status_code == 200
    history = cloud_main.state.get_sales_history("S1", "P01")
    assert len(history) == 1
    assert history[0].quantity == 14.0
    assert history[0].censored is True


def test_sales_ingest_validation_and_auth(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unknown store -> 400
    bad_store = client.post(
        "/api/v1/sales",
        json={
            "store_id": "S99",
            "events": [{"product_id": "P01", "date": "2025-07-01", "quantity": 5.0}],
        },
    )
    assert bad_store.status_code == 400

    # Unknown product -> 422 naming unknown IDs, no partial write
    bad_prod = client.post(
        "/api/v1/sales",
        json={
            "store_id": "S1",
            "events": [
                {"product_id": "P01", "date": "2025-07-01", "quantity": 5.0},
                {"product_id": "P99", "date": "2025-07-01", "quantity": 5.0},
            ],
        },
    )
    assert bad_prod.status_code == 422
    assert "P99" in str(bad_prod.json()["detail"])
    assert cloud_main.state.get_sales_history("S1", "P01") == []

    # Empty batch -> 422
    assert client.post("/api/v1/sales", json={"store_id": "S1", "events": []}).status_code == 422

    # Oversized batch -> 422
    too_many = [
        {"product_id": "P01", "date": "2025-07-01", "quantity": 1.0}
        for _ in range(MAX_SALES_BATCH_LENGTH + 1)
    ]
    assert client.post("/api/v1/sales", json={"store_id": "S1", "events": too_many}).status_code == 422

    # Negative & NaN quantity -> 422
    neg = client.post(
        "/api/v1/sales",
        json={
            "store_id": "S1",
            "events": [{"product_id": "P01", "date": "2025-07-01", "quantity": -1.0}],
        },
    )
    assert neg.status_code == 422

    raw_nan = json.dumps(
        {
            "store_id": "S1",
            "events": [{"product_id": "P01", "date": "2025-07-01", "quantity": 1.0}],
        }
    ).replace("1.0", "NaN")
    nan_resp = client.post(
        "/api/v1/sales", content=raw_nan, headers={"Content-Type": "application/json"}
    )
    assert nan_resp.status_code == 422

    # Per-store auth enforced when STORE_KEY_* is set
    monkeypatch.setenv("STORE_KEY_S1", "sales-s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "sales-s2-secret")
    payload = {
        "store_id": "S1",
        "events": [{"product_id": "P01", "date": "2025-07-01", "quantity": 7.0}],
    }
    assert client.post("/api/v1/sales", json=payload).status_code == 401
    assert client.post("/api/v1/sales", json=payload, headers={"X-API-Key": "wrong"}).status_code == 401
    assert (
        client.post("/api/v1/sales", json=payload, headers={"X-API-Key": "sales-s2-secret"}).status_code
        == 401
    )
    assert (
        client.post("/api/v1/sales", json=payload, headers={"X-API-Key": "sales-s1-secret"}).status_code
        == 200
    )
