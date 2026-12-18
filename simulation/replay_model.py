"""
Replay real demand instead of simulating it.

`DemandModel` invents demand from a statistical recipe. `ReplayDemandModel` reads it
from a file: on day D it returns what the dataset says was actually sold at that store,
for that product, on that date.

Why this matters for the report
-------------------------------
It converts the evaluation from "my system beats a baseline in a world I designed" to
"my system beats a baseline on demand that really happened". The forecaster is trained
on the earlier portion of the same dataset and the evaluation runs on the held-out tail,
so nothing the model saw in training is reused at evaluation time.

The honest caveat, which you should state rather than let an examiner find: recorded
sales in a real dataset are themselves censored - the original store also ran out
sometimes - so "real demand" here means "real recorded sales". The replayed figures are
a lower bound on what customers wanted, exactly as discussed in ml_models/censoring.py.

The class deliberately exposes the same methods as DemandModel, so LocalInventory,
Scenario and the edge service all work with either one and nothing else changes.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from common.config import AppConfig


class ReplayDemandModel:
    """Serves demand from a real dataset, with the same interface as DemandModel."""

    def __init__(self, cfg: AppConfig, data: pd.DataFrame):
        self.cfg = cfg
        self.start_date = cfg.simulation.start_date
        self.history_days = cfg.simulation.history_days

        frame = data.copy()
        frame["date"] = pd.to_datetime(frame["date"]).dt.date

        # {(store, product, date): units} - a dict lookup is far faster than
        # filtering a DataFrame once per store-product-day.
        self._lookup: Dict[Tuple[str, str, date], int] = {
            (str(s), str(p), d): int(u)
            for s, p, d, u in zip(
                frame["store_id"], frame["product_id"], frame["date"], frame["units_sold"]
            )
        }

        means = frame.groupby(["store_id", "product_id"])["units_sold"].mean()
        self._means: Dict[Tuple[str, str], float] = {
            (str(s), str(p)): float(v) for (s, p), v in means.items()
        }
        self._global_mean = float(frame["units_sold"].mean()) if len(frame) else 0.0

        self.available_dates = sorted({d for (_, _, d) in self._lookup})
        self.misses = 0

    # -- the DemandModel interface ------------------------------------------
    def day_index(self, day: date) -> int:
        return (day - self.start_date).days

    def sim_day(self, day: date) -> int:
        return self.day_index(day) - self.history_days

    def realised_demand(self, store_id: str, product_id: str, day: date) -> int:
        """What this store actually sold on this date."""
        value = self._lookup.get((str(store_id), str(product_id), day))
        if value is None:
            # Past the end of the dataset, or a series with a gap. Fall back to the
            # series mean rather than zero: zero would look like a day of no demand
            # and would silently flatter the system's service level.
            self.misses += 1
            return int(round(self.mean_daily_demand(store_id, product_id)))
        return value

    def expected_demand(self, store_id: str, product_id: str, day: date) -> float:
        return float(self.realised_demand(store_id, product_id, day))

    def mean_daily_demand(self, store_id: str, product_id: str) -> float:
        return self._means.get((str(store_id), str(product_id)), self._global_mean)

    def initial_stock(self, store_id: str, product_id: str) -> int:
        store = self.cfg.store(store_id)
        return int(round(self.mean_daily_demand(store_id, product_id) * store.initial_cover_days))

    def active_events(self, store_id: str, product_id: str, day: date) -> List[str]:
        return []  # real data carries its own shocks; we do not label them

    def date_range(self, start: date, days: int) -> List[date]:
        return [start + timedelta(days=i) for i in range(days)]

    # -- diagnostics ---------------------------------------------------------
    def coverage(self, stores: List[str], products: List[str], start: date, days: int) -> float:
        """Share of the requested store-product-days actually present in the data."""
        wanted = 0
        found = 0
        for day in self.date_range(start, days):
            for s in stores:
                for p in products:
                    wanted += 1
                    if (str(s), str(p), day) in self._lookup:
                        found += 1
        return round(100.0 * found / wanted, 2) if wanted else 0.0

    def describe(self) -> str:
        if not self.available_dates:
            return "replay (empty dataset)"
        return (
            f"replay of real data, {self.available_dates[0]} to {self.available_dates[-1]}, "
            f"{len(self._means)} series"
        )


def load_replay_model(cfg: AppConfig, csv_path) -> Tuple[ReplayDemandModel, pd.DataFrame]:
    """
    Build a replay model plus the history slice used for warm-start and training.

    Returns (model, history) where `history` contains only the days BEFORE the
    evaluation window, so the forecaster never sees the days it is judged on.
    """
    frame = pd.read_csv(csv_path, parse_dates=["date"])
    frame["store_id"] = frame["store_id"].astype(str)
    frame["product_id"] = frame["product_id"].astype(str)

    split = cfg.history_end_date
    history = frame[frame["date"].dt.date <= split].copy()

    model = ReplayDemandModel(cfg, frame)
    return model, history
