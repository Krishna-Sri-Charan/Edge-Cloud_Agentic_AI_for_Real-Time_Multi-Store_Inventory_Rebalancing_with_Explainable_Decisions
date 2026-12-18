"""Tests for the synthetic DemandModel determinism and structure."""

from __future__ import annotations

from datetime import date, timedelta

from common.config import AppConfig
from simulation.demand_model import DemandModel


def test_demand_is_deterministic_across_instances(cfg: AppConfig) -> None:
    day = date(2025, 3, 5)
    m1 = DemandModel(cfg)
    m2 = DemandModel(cfg)

    first = [m1.realised_demand(s.id, "P01", day) for s in cfg.stores]
    second = [m2.realised_demand(s.id, "P01", day) for s in cfg.stores]
    assert first == second
    assert all(isinstance(v, int) and v >= 0 for v in first)


def test_busy_store_outsells_quiet_store(cfg: AppConfig) -> None:
    model = DemandModel(cfg)
    assert model.mean_daily_demand("S1", "P01") > model.mean_daily_demand("S3", "P01")


def test_scripted_event_raises_expected_demand(cfg: AppConfig) -> None:
    model = DemandModel(cfg)
    event = cfg.simulation.events[0]
    event_day = cfg.history_end_date + timedelta(days=event.start_day + 1)
    quiet_day = cfg.history_end_date + timedelta(days=event.start_day - 5)

    assert event.name in model.active_events(event.store_id, event.product_ids[0], event_day)
    assert model.active_events(event.store_id, event.product_ids[0], quiet_day) == []
    assert (
        model.expected_demand(event.store_id, event.product_ids[0], event_day)
        > model.expected_demand(event.store_id, event.product_ids[0], quiet_day)
    )


def test_initial_stock_reflects_cover_days(cfg: AppConfig) -> None:
    model = DemandModel(cfg)
    assert model.initial_stock("S3", "P01") > model.initial_stock("S1", "P01")
