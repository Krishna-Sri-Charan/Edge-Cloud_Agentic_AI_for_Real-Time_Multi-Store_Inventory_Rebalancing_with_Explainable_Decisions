"""Slow golden regression test asserting the baseline metrics in AGENTS.md."""

from __future__ import annotations

import pandas as pd
import pytest

from common.config import DATA_DIR, AppConfig
from ml_models.forecaster import DemandForecaster
from simulation.generate_data import build_history
from simulation.demand_model import DemandModel
from simulation.run_simulation import Scenario


@pytest.mark.slow
def test_golden_regression_numbers(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    # 1. Shipped LightGBM forecaster validation MAE
    assert forecaster.backend == "lightgbm"
    mae = float(forecaster.meta["metrics"]["model"]["mae"])
    assert round(mae, 3) == 5.327

    # 2. Deterministic 180-day history (use existing CSV if present, else build identically)
    history_path = DATA_DIR / "sales_history.csv"
    if history_path.exists():
        history = pd.read_csv(history_path, parse_dates=["date"])
        history["store_id"] = history["store_id"].astype(str)
        history["product_id"] = history["product_id"].astype(str)
    else:
        history = build_history(cfg, DemandModel(cfg))

    # 3. 45-day baseline vs proposed evaluation with seed 42
    days = 45
    baseline = Scenario("baseline", cfg, forecaster, history, rebalancing=False).run(days)
    proposed = Scenario("proposed", cfg, forecaster, history, rebalancing=True).run(days)

    rb = baseline.results()
    rp = proposed.results()

    assert rb["units_lost"] == 2082
    assert rp["units_lost"] == 1237
    assert rb["fill_rate_pct"] == 94.06
    assert rp["fill_rate_pct"] == 96.47
    assert rp["transfers"] == 17
    assert rp["units_transferred"] == 809
    assert rb["total_cost"] == 80860
    assert rp["total_cost"] == 63858
