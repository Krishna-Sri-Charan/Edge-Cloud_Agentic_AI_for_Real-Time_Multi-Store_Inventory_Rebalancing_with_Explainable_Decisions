"""Shared pytest fixtures for the inventory rebalancing test suite."""

from __future__ import annotations

from datetime import date
import os
from typing import Callable, List

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
import common.config as common_config
from common.config import AppConfig, load_config
from common.schemas import ProductState, StoreStateUpdate
from ml_models.forecaster import DemandForecaster


@pytest.fixture(scope="session")
def cfg() -> AppConfig:
    """Loaded project configuration from configs/config.yaml."""
    return load_config()


@pytest.fixture(scope="session")
def forecaster(cfg: AppConfig) -> DemandForecaster:
    """Shipped DemandForecaster loaded once per test session."""
    return DemandForecaster.load(store_ids=cfg.store_ids, product_ids=cfg.product_ids)


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    """Isolated FastAPI TestClient in unkeyed development mode with clean StateStore."""
    for env_name in list(os.environ):
        if env_name.startswith("STORE_KEY_"):
            monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    monkeypatch.delenv("MAX_REQUEST_BODY_BYTES", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    cloud_main.state.reset()
    with TestClient(cloud_main.app) as tc:
        yield tc
    cloud_main.state.reset()


@pytest.fixture
def make_state_payload(cfg: AppConfig) -> Callable[..., dict]:
    """Build a valid StoreStateUpdate JSON payload for API tests."""

    def _build(
        store_id: str = "S1",
        sim_day: int = 1,
        as_of: date = date(2025, 7, 1),
        on_hand: int = 50,
        sales_value: float = 10.0,
        products: List[ProductState] | None = None,
    ) -> dict:
        if products is None:
            products = [
                ProductState(
                    product_id=p.id,
                    on_hand=on_hand,
                    in_transit=0,
                    recent_sales=[sales_value] * 28,
                    censored_days=[False] * 28,
                    units_lost_yesterday=0,
                )
                for p in cfg.products
            ]
        payload = StoreStateUpdate(
            store_id=store_id,
            store_name=cfg.store(store_id).name if store_id in cfg.store_ids else store_id,
            sim_day=sim_day,
            as_of_date=as_of,
            products=products,
        )
        return payload.model_dump(mode="json")

    return _build
