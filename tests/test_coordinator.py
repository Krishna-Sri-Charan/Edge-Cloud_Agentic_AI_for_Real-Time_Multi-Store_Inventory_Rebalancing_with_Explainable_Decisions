"""Tests for CoordinatorAgent donor/receiver matching, cost-benefit gate, and alerts."""

from __future__ import annotations

from datetime import date

from agents.coordinator_agent import CoordinatorAgent
from agents.store_agent import StoreAgent
from common.config import AppConfig
from common.schemas import ProductState, ReasonCode
from ml_models.forecaster import DemandForecaster


def test_coordinator_recommends_net_positive_transfer(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    starving = StoreAgent(cfg, "S1", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=3, recent_sales=[20.0] * 30), day
    )
    donor = StoreAgent(cfg, "S3", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=900, recent_sales=[20.0] * 30), day
    )

    result = CoordinatorAgent(cfg).coordinate([starving, donor], sim_day=1)
    assert len(result.transfers) >= 1

    t = result.transfers[0]
    assert t.from_store_id == "S3"
    assert t.to_store_id == "S1"
    assert t.net_benefit > 0
    assert t.quantity <= cfg.policy.max_transfer_qty
    assert t.quantity >= cfg.policy.min_transfer_qty
    assert len(t.reason_codes) >= 2
    assert ReasonCode.TRANSFER_NET_BENEFIT_POSITIVE in t.reason_codes
    assert len(result.alerts) >= 1


def test_coordinator_rejects_uneconomical_transfer_and_flags_unresolved(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    # High variance (std ~1.02 -> safety ~3.36) pushes shortage_qty >= 5, while
    # expected_lost_units=3.6 makes expected benefit (106.25) <= cost (107.50).
    sales = [0.0, 2.0] * 14
    forecast = [0.8] * cfg.policy.forecast_horizon_days
    receiver = StoreAgent(cfg, "S1", forecaster).evaluate_product(
        ProductState(product_id="P04", on_hand=2, recent_sales=sales),
        day,
        forecast=forecast,
    )
    donor = StoreAgent(cfg, "S3", forecaster).evaluate_product(
        ProductState(product_id="P04", on_hand=15, recent_sales=sales),
        day,
        forecast=forecast,
    )

    result = CoordinatorAgent(cfg).coordinate([receiver, donor], sim_day=2)
    assert result.transfers == []
    assert any(r["reason"] == ReasonCode.BENEFIT_BELOW_COST.value for r in result.rejected)
    assert any(a.kind == "UNRESOLVED_SHORTAGE" for a in result.alerts)
