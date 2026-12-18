"""Strict xfail regression tests documenting known defects Q1-Q5 in docs/STATUS.md."""

from __future__ import annotations

from typing import Callable

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
import common.config as common_config
from common.schemas import ProductState


@pytest.mark.xfail(strict=True, reason="Q1: unknown product_id in POST /api/v1/state returns HTTP 500")
def test_q1_unknown_product_id_returns_422(
    make_state_payload: Callable[..., dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    cloud_main.state.reset()
    payload = make_state_payload("S1", products=[ProductState(product_id="P99", on_hand=10)])
    with TestClient(cloud_main.app, raise_server_exceptions=False) as tc:
        resp = tc.post("/api/v1/state", json=payload)
    cloud_main.state.reset()
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q2: negative sim_day is accepted with HTTP 200")
def test_q2_negative_sim_day_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    resp = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=-3))
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q2: absurdly large sim_day is accepted with HTTP 200")
def test_q2_huge_sim_day_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    resp = client.post("/api/v1/state", json=make_state_payload("S1", sim_day=1_000_000_000))
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q3: negative recent_sales values are accepted with HTTP 200")
def test_q3_negative_recent_sales_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload(
        "S1",
        products=[ProductState(product_id="P01", on_hand=10, recent_sales=[-5.0, 10.0])],
    )
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q3: duplicate product lines are accepted with HTTP 200")
def test_q3_duplicate_product_lines_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload(
        "S1",
        products=[
            ProductState(product_id="P01", on_hand=10, recent_sales=[5.0]),
            ProductState(product_id="P01", on_hand=20, recent_sales=[5.0]),
        ],
    )
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q3: empty products list is accepted with HTTP 200")
def test_q3_empty_products_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload("S1", products=[])
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q3: 50,000-element recent_sales list is accepted with HTTP 200")
def test_q3_oversized_recent_sales_rejected(
    client: TestClient, make_state_payload: Callable[..., dict]
) -> None:
    payload = make_state_payload(
        "S1",
        products=[ProductState(product_id="P01", on_hand=10, recent_sales=[1.0] * 50_000)],
    )
    resp = client.post("/api/v1/state", json=payload)
    assert resp.status_code == 422


@pytest.mark.xfail(strict=True, reason="Q4: CORS preflight currently returns allow-origin: *")
def test_q4_cors_rejects_arbitrary_origin(client: TestClient) -> None:
    resp = client.options(
        "/api/v1/snapshot",
        headers={
            "Origin": "https://untrusted.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") != "*"


@pytest.mark.xfail(strict=True, reason="Q5: /api/v1/reset is unauthenticated when API_KEY is unset")
def test_q5_reset_requires_auth_when_api_key_unset(client: TestClient) -> None:
    resp = client.post("/api/v1/reset")
    assert resp.status_code in (401, 403, 503)


@pytest.mark.xfail(strict=True, reason="Q5: /api/v1/coordinate is unauthenticated when API_KEY is unset")
def test_q5_coordinate_requires_auth_when_api_key_unset(client: TestClient) -> None:
    resp = client.post("/api/v1/coordinate")
    assert resp.status_code in (401, 403, 503)
