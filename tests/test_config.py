"""Tests for configuration loading and policy threshold invariants."""

from __future__ import annotations

from datetime import timedelta

import pytest

from common.config import AppConfig, cloud_base_url


def test_config_loads_stores_and_products(cfg: AppConfig) -> None:
    assert len(cfg.stores) >= 3
    assert len(cfg.products) >= 10
    assert cfg.store_ids == ["S1", "S2", "S3"]
    assert len(cfg.product_ids) == 15


def test_policy_thresholds_are_ordered(cfg: AppConfig) -> None:
    p = cfg.policy
    assert p.min_days_of_cover < p.target_days_of_cover
    assert p.target_days_of_cover <= p.donor_keep_days_of_cover
    assert p.donor_keep_days_of_cover < p.excess_days_of_cover


def test_store_and_product_lookup_and_unknown_errors(cfg: AppConfig) -> None:
    assert cfg.store("S1").demand_factor > cfg.store("S3").demand_factor
    assert cfg.product("P01").unit_cost > 0

    with pytest.raises(KeyError):
        cfg.store("UNKNOWN_STORE")
    with pytest.raises(KeyError):
        cfg.product("UNKNOWN_PRODUCT")


def test_history_end_date(cfg: AppConfig) -> None:
    expected = cfg.simulation.start_date + timedelta(days=cfg.simulation.history_days - 1)
    assert cfg.history_end_date == expected


def test_cloud_base_url_env_override(cfg: AppConfig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUD_URL", "https://example.onrender.com/")
    assert cloud_base_url(cfg) == "https://example.onrender.com"
