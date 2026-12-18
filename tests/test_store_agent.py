"""Tests for StoreAgent inventory health classification and metrics."""

from __future__ import annotations

from datetime import date

from agents.store_agent import StoreAgent
from common.config import AppConfig
from common.schemas import ProductState, RiskLevel, StockStatus
from ml_models.forecaster import DemandForecaster


def test_store_agent_flags_shortage_and_excess(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    day = date(2025, 3, 5)
    agent = StoreAgent(cfg, "S1", forecaster)
    starving = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=3, recent_sales=[20.0] * 30), day
    )
    loaded = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=900, recent_sales=[20.0] * 30), day
    )

    assert starving.status == StockStatus.SHORTAGE
    assert starving.stockout_risk == RiskLevel.HIGH
    assert starving.projected_stockout_day == 1
    assert loaded.status == StockStatus.EXCESS
    assert loaded.stockout_risk == RiskLevel.LOW
    assert starving.days_of_cover < loaded.days_of_cover


def test_store_agent_low_and_healthy_statuses(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    day = date(2025, 3, 5)
    agent = StoreAgent(cfg, "S2", forecaster)
    fixed_fc = [10.0] * cfg.policy.forecast_horizon_days

    low = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=50, recent_sales=[10.0] * 28), day, forecast=fixed_fc
    )
    healthy = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=90, recent_sales=[10.0] * 28), day, forecast=fixed_fc
    )
    assert low.status == StockStatus.LOW
    assert healthy.status == StockStatus.HEALTHY


def test_store_agent_decensors_sales_and_reports_diagnostics(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    agent = StoreAgent(cfg, "S1", forecaster)
    sales = [15.0] * 26 + [2.0, 0.0]
    flags = [False] * 26 + [True, True]

    m = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=10, recent_sales=sales, censored_days=flags), day
    )
    assert m.censoring_rate > 0
    assert m.demand_correction > 0


def test_cover_if_and_risk_if(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    day = date(2025, 3, 5)
    agent = StoreAgent(cfg, "S1", forecaster)
    m = agent.evaluate_product(
        ProductState(product_id="P01", on_hand=5, recent_sales=[20.0] * 28), day
    )
    assert agent.cover_if(m, 100) > m.days_of_cover
    assert agent.risk_if(m, 500) == RiskLevel.LOW
