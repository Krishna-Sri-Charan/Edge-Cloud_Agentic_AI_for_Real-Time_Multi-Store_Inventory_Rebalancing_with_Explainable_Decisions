"""Phase 3 tests for POST /api/v1/forecast (FR2.4)."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
from agents.store_agent import StoreAgent
from common.config import AppConfig
from common.schemas import MAX_RECENT_SALES_LENGTH, ProductState
from ml_models.forecaster import DemandForecaster


def _sample_request(
    store_id: str = "S1",
    product_id: str = "P01",
    last_date: str = "2025-06-30",
    horizon: int = 7,
    recent_sales: list[float] | None = None,
    censored_days: list[bool] | None = None,
) -> dict:
    payload: dict = {
        "store_id": store_id,
        "product_id": product_id,
        "recent_sales": recent_sales if recent_sales is not None else [20.0 + (i % 5) for i in range(28)],
        "last_date": last_date,
        "horizon": horizon,
    }
    if censored_days is not None:
        payload["censored_days"] = censored_days
    return payload


def test_valid_forecast_response_schema_dates_and_stateless(
    client: TestClient, forecaster: DemandForecaster
) -> None:
    req = _sample_request(last_date="2025-06-30", horizon=7)
    resp = client.post("/api/v1/forecast", json=req)
    assert resp.status_code == 200

    body = resp.json()
    assert body["store_id"] == "S1"
    assert body["product_id"] == "P01"
    assert body["last_date"] == "2025-06-30"
    assert body["horizon"] == 7
    assert body["backend"] == forecaster.backend
    assert body["decensor_applied"] is False

    expected_dates = [
        (date(2025, 6, 30) + timedelta(days=i)).isoformat() for i in range(1, 8)
    ]
    assert body["dates"] == expected_dates
    assert len(body["forecast"]) == 7
    assert all(isinstance(v, (int, float)) and v >= 0 for v in body["forecast"])

    generated = datetime.fromisoformat(body["generated_at"].replace("Z", "+00:00"))
    assert generated.tzinfo is not None
    assert generated.utcoffset() == timezone.utc.utcoffset(generated)

    # Stateless inference must not touch StateStore.
    assert cloud_main.state.stores_reporting() == []
    assert cloud_main.state.sim_day == 0


@pytest.mark.parametrize(
    ("store_id", "product_id", "as_of", "sales", "censored"),
    [
        ("S1", "P01", date(2025, 7, 1), [20.0] * 28, None),
        ("S2", "P04", date(2025, 7, 15), [6.0 + (i % 7) for i in range(28)], [False] * 28),
        (
            "S1",
            "P01",
            date(2025, 8, 2),
            [18.0] * 25 + [2.0, 1.0, 0.0],
            [False] * 25 + [True, True, True],
        ),
        (
            "S3",
            "P15",
            date(2025, 6, 30),
            [15.0 + (i % 4) for i in range(27)] + [0.0],
            [False] * 27 + [True],
        ),
    ],
)
def test_api_matches_store_agent_internal_forecast_exactly(
    client: TestClient,
    cfg: AppConfig,
    forecaster: DemandForecaster,
    store_id: str,
    product_id: str,
    as_of: date,
    sales: list[float],
    censored: list[bool] | None,
) -> None:
    agent = StoreAgent(cfg, store_id, forecaster)
    internal = agent.evaluate_product(
        ProductState(
            product_id=product_id,
            on_hand=50,
            recent_sales=sales,
            censored_days=censored or [],
        ),
        as_of=as_of,
    )

    resp = client.post(
        "/api/v1/forecast",
        json=_sample_request(
            store_id=store_id,
            product_id=product_id,
            last_date=as_of.isoformat(),
            horizon=cfg.policy.forecast_horizon_days,
            recent_sales=sales,
            censored_days=censored,
        ),
    )
    assert resp.status_code == 200
    body = resp.json()

    # Exact list equality (no approximate tolerance).
    assert body["forecast"] == internal.forecast_daily
    assert body["backend"] == forecaster.backend
    assert body["dates"] == [
        (as_of + timedelta(days=i)).isoformat()
        for i in range(1, cfg.policy.forecast_horizon_days + 1)
    ]


@pytest.mark.parametrize("horizon", [1, 30])
def test_horizon_min_and_max_accepted(client: TestClient, horizon: int) -> None:
    resp = client.post("/api/v1/forecast", json=_sample_request(horizon=horizon))
    assert resp.status_code == 200
    body = resp.json()
    assert body["horizon"] == horizon
    assert len(body["forecast"]) == horizon
    assert len(body["dates"]) == horizon
    assert body["dates"][0] == "2025-07-01"
    assert body["dates"][-1] == (date(2025, 6, 30) + timedelta(days=horizon)).isoformat()


@pytest.mark.parametrize("bad_horizon", [0, -1, -30, 31, 365])
def test_invalid_horizon_rejected(client: TestClient, bad_horizon: int) -> None:
    resp = client.post("/api/v1/forecast", json=_sample_request(horizon=bad_horizon))
    assert resp.status_code == 422


def test_unknown_store_and_product_ids(client: TestClient) -> None:
    bad_store = client.post("/api/v1/forecast", json=_sample_request(store_id="S99"))
    assert bad_store.status_code == 400
    assert "S99" in str(bad_store.json()["detail"])

    bad_product = client.post("/api/v1/forecast", json=_sample_request(product_id="P99"))
    assert bad_product.status_code == 422
    assert "P99" in str(bad_product.json()["detail"])


def test_recent_sales_empty_negative_and_length_cap(client: TestClient) -> None:
    assert client.post("/api/v1/forecast", json=_sample_request(recent_sales=[])).status_code == 422
    assert (
        client.post("/api/v1/forecast", json=_sample_request(recent_sales=[-1.0, 5.0])).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/forecast",
            json=_sample_request(recent_sales=[5.0] * MAX_RECENT_SALES_LENGTH),
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/forecast",
            json=_sample_request(recent_sales=[5.0] * (MAX_RECENT_SALES_LENGTH + 1)),
        ).status_code
        == 422
    )


@pytest.mark.parametrize("raw_token", ["NaN", "Infinity", "-Infinity"])
def test_non_finite_json_recent_sales_rejected_with_422(
    client: TestClient, raw_token: str
) -> None:
    payload = _sample_request(recent_sales=[10.0, 12.0, 15.0])
    raw_body = json.dumps(payload).replace("12.0", raw_token, 1)
    resp = client.post(
        "/api/v1/forecast",
        content=raw_body,
        headers={"Content-Type": "application/json"},
    )
    assert resp.status_code == 422
    assert "Traceback" not in resp.text


def test_optional_censored_days_behavior_and_validation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sales = [18.0] * 25 + [2.0, 1.0, 0.0]

    # Omitted and empty list produce identical uncensored output.
    omitted = client.post("/api/v1/forecast", json=_sample_request(recent_sales=sales))
    empty = client.post(
        "/api/v1/forecast", json=_sample_request(recent_sales=sales, censored_days=[])
    )
    assert omitted.status_code == 200
    assert empty.status_code == 200
    assert omitted.json()["forecast"] == empty.json()["forecast"]
    assert omitted.json()["decensor_applied"] is False
    assert empty.json()["decensor_applied"] is False

    # Valid flags adjust censored days and report decensor_applied=True.
    all_false = client.post(
        "/api/v1/forecast",
        json=_sample_request(recent_sales=sales, censored_days=[False] * len(sales)),
    )
    assert all_false.status_code == 200
    assert all_false.json()["forecast"] == omitted.json()["forecast"]
    assert all_false.json()["decensor_applied"] is False

    censored = client.post(
        "/api/v1/forecast",
        json=_sample_request(
            recent_sales=sales,
            censored_days=[False] * 25 + [True, True, True],
        ),
    )
    assert censored.status_code == 200
    assert censored.json()["decensor_applied"] is True
    assert censored.json()["forecast"] != omitted.json()["forecast"]

    # When decensoring is disabled in config, flags leave forecast unchanged.
    monkeypatch.setattr(cloud_main.cfg.forecasting, "decensor_enabled", False)
    disabled = client.post(
        "/api/v1/forecast",
        json=_sample_request(
            recent_sales=sales,
            censored_days=[False] * 25 + [True, True, True],
        ),
    )
    assert disabled.status_code == 200
    assert disabled.json()["decensor_applied"] is False
    assert disabled.json()["forecast"] == omitted.json()["forecast"]


@pytest.mark.parametrize(
    "bad_censored",
    [
        [True],  # shorter than recent_sales
        [False, False, False, False],  # longer than recent_sales
        ["yes", "no", "yes"],  # invalid string values
        [1, 0, 1],  # non-boolean ints rejected by StrictBool
        [False, None, False],  # null element
    ],
)
def test_invalid_censored_days_rejected(client: TestClient, bad_censored: list) -> None:
    payload = _sample_request(recent_sales=[10.0, 12.0, 15.0])
    payload["censored_days"] = bad_censored
    resp = client.post("/api/v1/forecast", json=payload)
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "missing_field",
    ["store_id", "product_id", "recent_sales", "last_date", "horizon"],
)
def test_missing_required_fields_rejected(client: TestClient, missing_field: str) -> None:
    payload = _sample_request()
    del payload[missing_field]
    resp = client.post("/api/v1/forecast", json=payload)
    assert resp.status_code == 422


def test_malformed_fields_and_date_overflow_rejected(client: TestClient) -> None:
    bad_date = _sample_request(last_date="not-a-date")
    assert client.post("/api/v1/forecast", json=bad_date).status_code == 422

    bad_horizon = _sample_request()
    bad_horizon["horizon"] = 3.5
    assert client.post("/api/v1/forecast", json=bad_horizon).status_code == 422

    overflow = _sample_request(last_date="9999-12-31", horizon=1)
    assert client.post("/api/v1/forecast", json=overflow).status_code == 422

    bad_json = client.post(
        "/api/v1/forecast",
        content="{not valid json",
        headers={"Content-Type": "application/json"},
    )
    assert bad_json.status_code == 422
    assert "Traceback" not in bad_json.text


def test_forecast_api_key_authentication(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    req = _sample_request(store_id="S1")

    # Unset keys keep demo behavior open.
    assert client.post("/api/v1/forecast", json=req).status_code == 200

    # When per-store and admin keys are set, enforce store binding or admin access.
    monkeypatch.setenv("STORE_KEY_S1", "phase6-s1-secret")
    monkeypatch.setenv("STORE_KEY_S2", "phase6-s2-secret")
    monkeypatch.setenv("ADMIN_API_KEY", "phase6-admin-secret")
    assert client.post("/api/v1/forecast", json=req).status_code == 401
    assert (
        client.post("/api/v1/forecast", json=req, headers={"X-API-Key": "wrong"}).status_code == 401
    )
    assert (
        client.post(
            "/api/v1/forecast", json=req, headers={"X-API-Key": "phase6-s2-secret"}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/forecast", json=req, headers={"X-API-Key": "phase6-s1-secret"}
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/forecast", json=req, headers={"X-API-Key": "phase6-admin-secret"}
        ).status_code
        == 200
    )


def test_openapi_contains_forecast_examples(client: TestClient) -> None:
    schema = client.get("/openapi.json").json()
    op = schema["paths"]["/api/v1/forecast"]["post"]
    assert op["summary"]
    assert "example" in schema["components"]["schemas"]["ForecastRequest"]
    assert "example" in schema["components"]["schemas"]["ForecastResponse"]
