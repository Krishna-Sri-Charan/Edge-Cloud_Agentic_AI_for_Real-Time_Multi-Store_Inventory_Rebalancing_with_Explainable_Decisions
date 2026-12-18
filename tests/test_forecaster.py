"""Tests for DemandForecaster loading, inference, and fallback behavior."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from common.config import AppConfig
from ml_models.forecaster import DemandForecaster


def test_shipped_forecaster_loads_lightgbm(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    assert forecaster.is_trained
    assert forecaster.backend == "lightgbm"
    assert forecaster.store_map == {s: i for i, s in enumerate(sorted(cfg.store_ids))}


def test_forecast_length_and_non_negativity(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    horizon = cfg.policy.forecast_horizon_days
    preds = forecaster.forecast("S1", "P01", [20.0] * 30, date(2025, 3, 5), horizon)
    assert len(preds) == horizon
    assert all(v >= 0 for v in preds)


def test_forecast_batch_and_top_features(cfg: AppConfig, forecaster: DemandForecaster) -> None:
    day = date(2025, 3, 5)
    batch = forecaster.forecast_batch(
        [("S1", "P01", [20.0] * 30, day), ("S3", "P01", [8.0] * 30, day)],
        horizon=cfg.policy.forecast_horizon_days,
    )
    assert set(batch.keys()) == {("S1", "P01"), ("S3", "P01")}
    assert len(forecaster.top_features(3)) == 3


def test_missing_model_uses_moving_average_fallback(tmp_path: Path, cfg: AppConfig) -> None:
    missing = tmp_path / "does_not_exist.joblib"
    fallback = DemandForecaster.load(
        path=missing, store_ids=cfg.store_ids, product_ids=cfg.product_ids
    )
    assert not fallback.is_trained
    assert fallback.backend == "moving-average-fallback"
    preds = fallback.forecast("S1", "P01", [12.0] * 28, date(2025, 3, 5), horizon=7)
    assert len(preds) == 7
    assert all(v >= 0 for v in preds)
