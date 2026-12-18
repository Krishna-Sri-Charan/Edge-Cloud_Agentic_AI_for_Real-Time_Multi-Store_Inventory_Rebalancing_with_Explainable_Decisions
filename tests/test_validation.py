"""Phase 2 regression tests for input validation (Q1-Q3) and UTC datetimes (Q9)."""

from __future__ import annotations

import json
import warnings
from datetime import date, timezone
from typing import Callable

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import cloud_service.main as cloud_main
from agents.store_agent import StoreAgent
from cloud_service.state_store import StateStore
from common.config import AppConfig
from common.schemas import (
    MAX_RECENT_SALES_LENGTH,
    CoordinationResult,
    ProductState,
    Snapshot,
    StoreStateUpdate,
    TransferRecommendation,
    utc_now,
)
from ml_models.forecaster import DemandForecaster


# --------------------------------------------------------------------------- #
# Q1: Unknown product_id returns HTTP 422 naming unknown IDs, no state mutation
# --------------------------------------------------------------------------- #
def test_unknown_product_ids_listed_and_state_unmodified(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload(
        "S1",
        sim_day=5,
        products=[
            ProductState(product_id="P01", on_hand=10, units_lost_yesterday=7),
            ProductState(product_id="P99", on_hand=5, units_lost_yesterday=3),
            ProductState(product_id="P88", on_hand=2, units_lost_yesterday=1),
        ],
    )
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422
    detail = str(resp.json()["detail"])
    assert "P88" in detail
    assert "P99" in detail
    assert "P01" not in detail.split("Configured:")[0]

    # Invalid update must not mutate StateStore.
    assert cloud_main.state.stores_reporting() == []
    assert cloud_main.state.sim_day == 0
    assert cloud_main.state.total_units_lost == 0


def test_store_agent_rejects_unknown_product_before_forecasting(
    cfg: AppConfig, forecaster: DemandForecaster, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = StoreAgent(cfg, "S1", forecaster)
    called = False

    def _unexpected_forecast(*args, **kwargs):
        nonlocal called
        called = True
        return [1.0] * cfg.policy.forecast_horizon_days

    monkeypatch.setattr(agent.forecaster, "forecast", _unexpected_forecast)
    with pytest.raises(KeyError, match="P99"):
        agent.evaluate_product(ProductState(product_id="P99", on_hand=10), date(2025, 7, 1))
    assert called is False


# --------------------------------------------------------------------------- #
# Q2: sim_day >= 0 and configurable maximum; decreasing sim_day unchanged
# --------------------------------------------------------------------------- #
def test_sim_day_bounds_and_configurable_max(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    max_day = cloud_main.cfg.cloud.max_sim_day
    assert max_day == 3650

    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=0)).status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=max_day)).status_code == 200

    over = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=max_day + 1))
    assert over.status_code == 422
    assert str(max_day) in str(over.json()["detail"])
    assert cloud_main.state.sim_day == max_day

    # Lower configured maximum rejects previously valid value.
    monkeypatch.setattr(cloud_main.cfg.cloud, "max_sim_day", 10)
    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=10)).status_code == 200
    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=11)).status_code == 422

    # Higher configured maximum allows values above the default 3650.
    monkeypatch.setattr(cloud_main.cfg.cloud, "max_sim_day", 5000)
    assert client.post("/api/v1/state", json=make_state_payload("S1", sim_day=4000)).status_code == 200


def test_decreasing_sim_day_still_accepted(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    first = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=5))
    second = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=1))
    assert first.status_code == 200
    assert second.status_code == 200


def test_sim_day_negative_rejected_by_schema() -> None:
    with pytest.raises(ValidationError):
        StoreStateUpdate(
            store_id="S1",
            sim_day=-1,
            as_of_date=date(2025, 7, 1),
            products=[ProductState(product_id="P01", on_hand=10)],
        )


# --------------------------------------------------------------------------- #
# Q3: recent_sales finite & >= 0, length cap, non-empty unique products
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("bad_value", [-0.01, -5.0, float("nan"), float("inf"), float("-inf")])
def test_product_state_rejects_negative_and_non_finite_sales(bad_value: float) -> None:
    with pytest.raises(ValidationError):
        ProductState(product_id="P01", on_hand=10, recent_sales=[1.0, bad_value])


@pytest.mark.parametrize("raw_token", ["NaN", "Infinity", "-Infinity"])
def test_api_rejects_non_finite_json_sales(
    client: TestClient, make_state_payload: Callable[..., dict], raw_token: str
) -> None:
    payload = make_state_payload("S1")
    payload["products"] = [{"product_id": "P01", "on_hand": 10, "recent_sales": [1.0, 2.0]}]
    raw_body = json.dumps(payload).replace("2.0", raw_token, 1)
    resp = client.post(
        "/api/v1/state",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422


def test_recent_sales_length_cap_boundary(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    ok_payload = make_state_payload("S1")
    ok_payload["products"] = [
        {"product_id": "P01", "on_hand": 10, "recent_sales": [1.0] * MAX_RECENT_SALES_LENGTH}
    ]
    assert client.post("/api/v1/state", json=ok_payload).status_code == 200

    too_long = make_state_payload("S1")
    too_long["products"] = [
        {"product_id": "P01", "on_hand": 10, "recent_sales": [1.0] * (MAX_RECENT_SALES_LENGTH + 1)}
    ]
    assert client.post("/api/v1/state", json=too_long).status_code == 422


def test_duplicate_product_ids_named_in_error(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload("S1")
    payload["products"] = [
        {"product_id": "P01", "on_hand": 10},
        {"product_id": "P02", "on_hand": 10},
        {"product_id": "P01", "on_hand": 20},
        {"product_id": "P02", "on_hand": 30},
    ]
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422
    detail = str(resp.json()["detail"])
    assert "P01" in detail
    assert "P02" in detail


# --------------------------------------------------------------------------- #
# Q9: Timezone-aware UTC datetimes everywhere, no utcnow deprecation warnings
# --------------------------------------------------------------------------- #
def test_all_default_timestamps_are_timezone_aware_utc(client: TestClient) -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", DeprecationWarning)

        now = utc_now()
        update = StoreStateUpdate(
            store_id="S1",
            as_of_date=date(2025, 7, 1),
            products=[ProductState(product_id="P01", on_hand=10)],
        )
        transfer = TransferRecommendation(
            transfer_id="T1",
            from_store_id="S3",
            to_store_id="S1",
            product_id="P01",
            quantity=10,
        )
        coord = CoordinationResult()
        snap = Snapshot()
        store = StateStore()
        health = client.get("/health")

    utcnow_warnings = [w for w in caught if "utcnow" in str(w.message)]
    assert utcnow_warnings == []

    for dt in (
        now,
        update.sent_at,
        transfer.created_at,
        coord.generated_at,
        snap.generated_at,
        store.started_at,
        cloud_main.state.started_at,
    ):
        assert dt.tzinfo is not None
        assert dt.utcoffset() == timezone.utc.utcoffset(dt)

    assert health.status_code == 200
    assert health.json()["uptime_seconds"] >= 0.0
