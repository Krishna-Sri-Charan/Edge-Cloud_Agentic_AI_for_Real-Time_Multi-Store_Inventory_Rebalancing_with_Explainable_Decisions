"""Tests for deterministic template-based Explainer output."""

from __future__ import annotations

from datetime import date

from agents.explainer import Explainer
from agents.store_agent import StoreAgent
from common.config import AppConfig
from common.schemas import ProductState, ReasonCode, RiskLevel
from ml_models.forecaster import DemandForecaster


def test_explainer_builds_consistent_sentences_and_headline(
    cfg: AppConfig, forecaster: DemandForecaster
) -> None:
    day = date(2025, 3, 5)
    receiver = StoreAgent(cfg, "S1", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=3, recent_sales=[20.0] * 30), day
    )
    donor = StoreAgent(cfg, "S3", forecaster).evaluate_product(
        ProductState(product_id="P01", on_hand=900, recent_sales=[20.0] * 30), day
    )

    explainer = Explainer(horizon_days=7, top_features=["roll_mean_14", "roll_mean_7", "dow"])
    lines = explainer.explain_transfer(
        donor=donor,
        receiver=receiver,
        qty=80,
        reason_codes=[
            ReasonCode.RECEIVER_BELOW_MIN_COVER,
            ReasonCode.DONOR_EXCESS_COVER,
            ReasonCode.QTY_CAPPED_BY_POLICY,
            ReasonCode.TRANSFER_NET_BENEFIT_POSITIVE,
        ],
        benefit=1800.0,
        cost=370.0,
        risk_before=RiskLevel.HIGH,
        risk_after=RiskLevel.LOW,
        donor_cover_after=40.0,
        receiver_cover_after=4.1,
        requested_qty=120.0,
        max_transfer_qty=80,
        currency="INR",
    )

    assert len(lines) >= 6
    assert any("capped at 80" in line for line in lines)
    assert any("14-day average" in line for line in lines)
    assert explainer.headline(donor, receiver, 80) == (
        "Move 80 x Toned Milk 1L from Miyapur Suburban to Kondapur City Centre"
    )
    assert "supplier order" in explainer.unresolved_shortage(receiver)
