"""Tests for the CoordinatorAgent LP matcher and validation."""

from __future__ import annotations

from datetime import date

import pytest

from agents.coordinator_agent import CoordinatorAgent
from agents.store_agent import StoreAgent
from common.config import AppConfig
from common.schemas import ProductState
from ml_models.forecaster import DemandForecaster


def test_lp_matcher_agrees_with_greedy_on_single_pair(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    starving = StoreAgent(cfg, "S1", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=3, recent_sales=[20.0] * 30), day
    )
    donor = StoreAgent(cfg, "S3", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=900, recent_sales=[20.0] * 30), day
    )

    greedy = CoordinatorAgent(cfg, matcher="greedy").coordinate([starving, donor], sim_day=1)
    lp = CoordinatorAgent(cfg, matcher="lp").coordinate([starving, donor], sim_day=1)

    assert len(lp.transfers) >= 1
    assert lp.transfers[0].quantity == greedy.transfers[0].quantity
    assert len(lp.transfers[0].explanation) >= 4


def test_lp_matcher_handles_multiple_stores(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    r1 = StoreAgent(cfg, "S1", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=2, recent_sales=[25.0] * 28), day
    )
    r2 = StoreAgent(cfg, "S2", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=4, recent_sales=[18.0] * 28), day
    )
    d3 = StoreAgent(cfg, "S3", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=900, recent_sales=[15.0] * 28), day
    )

    lp = CoordinatorAgent(cfg, matcher="lp").coordinate([r1, r2, d3], sim_day=1)
    assert len(lp.transfers) == 2
    assert sum(t.quantity for t in lp.transfers) <= d3.excess_qty


def test_invalid_matcher_raises_value_error(cfg: AppConfig) -> None:
    with pytest.raises(ValueError, match="matcher must be"):
        CoordinatorAgent(cfg, matcher="nonsense")
