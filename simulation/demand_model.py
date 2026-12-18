"""
Synthetic demand model.

This is the "real world" of the project. It decides how many units customers
*want* to buy for a given store, product and date. Everything downstream
(history file, edge services, offline evaluation) uses this same class, so the
whole system is consistent and - because the randomness is seeded per
(store, product, day) - perfectly reproducible.

Demand structure
----------------
    demand = base_demand
             x store_demand_factor          (busy store vs quiet store)
             x weekly_pattern[weekday]       (weekend uplift)
             x (1 + trend_per_day * t)       (slow growth)
             x event_multiplier              (festival / promotion)
             x lognormal noise               (day-to-day randomness)
             x occasional spike              (viral product, bulk buyer)

The final value is drawn from a Poisson distribution so the counts are whole
numbers and behave like real transaction counts.
"""

from __future__ import annotations

import zlib
from datetime import date, timedelta
from typing import List

import numpy as np

from common.config import AppConfig


def _stable_hash(text: str) -> int:
    """
    A hash that is identical in every Python process.

    Python's built-in hash() for strings is randomised per process (PYTHONHASHSEED),
    so using it here would silently make every run of the simulation produce
    different demand - and the "fixed seed, reproducible demo" promise would be
    false. CRC32 is stable, fast and good enough for seeding.
    """
    return zlib.crc32(text.encode("utf-8")) % 100_000


class DemandModel:
    """Reproducible demand generator shared by every part of the project."""

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.d = cfg.simulation.demand
        self.seed = cfg.simulation.seed
        self.start_date = cfg.simulation.start_date
        self.history_days = cfg.simulation.history_days

    # -- helpers -------------------------------------------------------------
    def day_index(self, day: date) -> int:
        """Days since the very first day of generated history."""
        return (day - self.start_date).days

    def sim_day(self, day: date) -> int:
        """Days since the END of history (0 = first live/simulated day)."""
        return self.day_index(day) - self.history_days

    def _rng(self, store_id: str, product_id: str, day: date) -> np.random.Generator:
        """
        One independent RNG per (store, product, date).

        Why not one global RNG? Because the offline evaluation runs the SAME
        days twice (baseline and agentic). Seeding per cell guarantees both
        scenarios face byte-for-byte identical customer demand, so any
        difference in the results comes from the rebalancing logic alone.
        """
        key = (
            self.seed * 1_000_003
            + _stable_hash(store_id) * 1_009
            + _stable_hash(product_id) * 13
            + self.day_index(day)
        )
        return np.random.default_rng(key % (2**32))

    def _event_multiplier(self, store_id: str, product_id: str, day: date) -> float:
        """Apply any scripted festival/promotion shock active on this day."""
        sd = self.sim_day(day)
        multiplier = 1.0
        for ev in self.cfg.simulation.events:
            if ev.store_id != store_id or product_id not in ev.product_ids:
                continue
            if ev.start_day <= sd <= ev.end_day:
                multiplier *= ev.multiplier
        return multiplier

    def active_events(self, store_id: str, product_id: str, day: date) -> List[str]:
        """Names of events currently affecting this cell (used in explanations)."""
        sd = self.sim_day(day)
        return [
            ev.name
            for ev in self.cfg.simulation.events
            if ev.store_id == store_id
            and product_id in ev.product_ids
            and ev.start_day <= sd <= ev.end_day
        ]

    # -- the public API ------------------------------------------------------
    def expected_demand(self, store_id: str, product_id: str, day: date) -> float:
        """Mean demand (a float) before random noise."""
        store = self.cfg.store(store_id)
        product = self.cfg.product(product_id)
        t = self.day_index(day)

        weekly = self.d.weekly_pattern[day.weekday()]
        trend = 1.0 + self.d.trend_per_day * t

        return (
            product.base_demand
            * store.demand_factor
            * weekly
            * trend
            * self._event_multiplier(store_id, product_id, day)
        )

    def realised_demand(self, store_id: str, product_id: str, day: date) -> int:
        """Actual customer demand (an integer) for this store-product-day."""
        rng = self._rng(store_id, product_id, day)
        mean = self.expected_demand(store_id, product_id, day)

        # Multiplicative lognormal noise keeps demand positive and skewed.
        sigma = self.d.noise_cv
        noise = float(rng.lognormal(mean=-0.5 * sigma**2, sigma=sigma))
        mean *= noise

        # Rare spikes: a bulk buyer, a viral reel, a rainy day.
        if rng.random() < self.d.spike_probability:
            mean *= float(
                rng.uniform(self.d.spike_multiplier_min, self.d.spike_multiplier_max)
            )

        return int(rng.poisson(max(mean, 0.01)))

    def mean_daily_demand(self, store_id: str, product_id: str) -> float:
        """Average demand ignoring weekday effects - used to size initial stock."""
        store = self.cfg.store(store_id)
        product = self.cfg.product(product_id)
        weekly_avg = float(np.mean(self.d.weekly_pattern))
        return product.base_demand * store.demand_factor * weekly_avg

    def initial_stock(self, store_id: str, product_id: str) -> int:
        """Opening inventory: cover-days x mean daily demand (see config)."""
        store = self.cfg.store(store_id)
        return int(round(self.mean_daily_demand(store_id, product_id) * store.initial_cover_days))

    def date_range(self, start: date, days: int) -> List[date]:
        return [start + timedelta(days=i) for i in range(days)]
