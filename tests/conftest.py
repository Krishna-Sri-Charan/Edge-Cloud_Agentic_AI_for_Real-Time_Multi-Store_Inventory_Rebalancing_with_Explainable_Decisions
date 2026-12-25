"""Shared pytest fixtures for the inventory rebalancing test suite."""

from __future__ import annotations

from datetime import date
import os
import sys
from typing import Callable, List

import pytest

import common.config as common_config

# Application env keys that must never leak from a developer's local .env (or shell)
# into pytest. TEST_POSTGRES_URL is intentionally excluded so CI Postgres tests run.
_ISOLATED_ENV_PREFIXES = ("STORE_KEY_",)
_ISOLATED_ENV_KEYS = (
    "API_KEY",
    "ADMIN_API_KEY",
    "DATABASE_URL",
    "DB_AUTO_MIGRATE",
    "DB_CONNECT_TIMEOUT",
    "ENVIRONMENT",
    "CORS_ORIGINS",
    "MAX_REQUEST_BODY_BYTES",
    "LOG_LEVEL",
    "LOG_FORMAT",
    "STALE_STORE_SECONDS",
    "CLOUD_URL",
    "DASHBOARD_TIMEOUT_SECONDS",
    "EDGE_PERSIST_LEDGER",
    "EDGE_LEDGER_DIR",
    "EDGE_TICK_SECONDS",
)


def _noop_load_dotenv() -> None:
    """Disable .env loading for the pytest process without altering production code."""


def _is_isolated_env_key(name: str) -> bool:
    return name in _ISOLATED_ENV_KEYS or name.startswith(_ISOLATED_ENV_PREFIXES)


# Neutralize .env loading BEFORE importing cloud_service.main (which reads env at import time).
common_config.load_dotenv_if_present = _noop_load_dotenv
for _env_name in list(os.environ):
    if _is_isolated_env_key(_env_name):
        os.environ.pop(_env_name, None)

from fastapi.testclient import TestClient  # noqa: E402

import cloud_service.main as cloud_main  # noqa: E402
from common.config import AppConfig, load_config  # noqa: E402
from common.schemas import ProductState, StoreStateUpdate  # noqa: E402
from ml_models.forecaster import DemandForecaster  # noqa: E402


@pytest.fixture(autouse=True)
def _isolate_dotenv_and_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure every test runs without values loaded from a local .env file."""
    monkeypatch.setattr(common_config, "load_dotenv_if_present", _noop_load_dotenv)
    edge_mod = sys.modules.get("edge_service.main")
    if edge_mod is not None and hasattr(edge_mod, "load_dotenv_if_present"):
        monkeypatch.setattr(edge_mod, "load_dotenv_if_present", _noop_load_dotenv)
    for env_name in list(os.environ):
        if _is_isolated_env_key(env_name):
            monkeypatch.delenv(env_name, raising=False)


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
