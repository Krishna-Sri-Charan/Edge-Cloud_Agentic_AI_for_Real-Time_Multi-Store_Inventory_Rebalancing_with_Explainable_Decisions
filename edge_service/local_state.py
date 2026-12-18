"""
Local state held by one edge node (one store).

The edge node owns the physical truth: how many units are on the shelf, what is
on its way, and what was sold today. The cloud only ever sees a summary of
this. That separation is the whole point of an edge-cloud design - if the
network drops, the store keeps selling and simply reports later.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Deque, Dict, List, Optional

import numpy as np
import pandas as pd

from common.config import AppConfig
from common.schemas import ProductState
from ml_models.censoring import decensor_sales


@dataclass
class Shipment:
    """Units on their way to this store."""
    arrival_day: int          # sim_day on which they land
    product_id: str
    quantity: int
    source: str               # "supplier" or "transfer"
    reference: str = ""       # transfer_id, if any


@dataclass
class ProductLocalState:
    product_id: str
    on_hand: int
    recent_sales: Deque[float] = field(default_factory=lambda: deque(maxlen=60))
    # True where the shelf ended that day empty, so recorded sales understate demand.
    # This is observable in a real store (an empty shelf), unlike the lost units themselves.
    censored_days: Deque[bool] = field(default_factory=lambda: deque(maxlen=60))
    units_lost_today: int = 0
    units_sold_total: int = 0
    units_lost_total: int = 0
    stockout_days: int = 0


class LocalInventory:
    """Inventory ledger for a single store."""

    def __init__(self, cfg: AppConfig, store_id: str, demand_model, history: Optional[pd.DataFrame] = None):
        self.cfg = cfg
        self.store_id = store_id
        self.store_name = cfg.store(store_id).name
        self.demand_model = demand_model

        self.sim_day: int = 0
        self.current_date: date = cfg.history_end_date
        self.shipments: List[Shipment] = []
        self.holding_cost_accrued: float = 0.0

        self.products: Dict[str, ProductLocalState] = {}
        for product in cfg.products:
            sales = deque(maxlen=60)
            censored = deque(maxlen=60)
            if history is not None:
                mask = (history["store_id"] == store_id) & (history["product_id"] == product.id)
                series = history.loc[mask].sort_values("date")["units_sold"].tolist()
                for value in series[-60:]:
                    sales.append(float(value))
                    censored.append(False)  # the generated history never stocks out
            self.products[product.id] = ProductLocalState(
                product_id=product.id,
                on_hand=demand_model.initial_stock(store_id, product.id),
                recent_sales=sales,
                censored_days=censored,
            )

    # ------------------------------------------------------------- inventory
    def in_transit(self, product_id: str) -> int:
        return sum(s.quantity for s in self.shipments if s.product_id == product_id)

    def receive_arrivals(self) -> List[Shipment]:
        """Land every shipment whose arrival day has come."""
        arrived = [s for s in self.shipments if s.arrival_day <= self.sim_day]
        for shipment in arrived:
            self.products[shipment.product_id].on_hand += shipment.quantity
        self.shipments = [s for s in self.shipments if s.arrival_day > self.sim_day]
        return arrived

    def schedule(self, product_id: str, quantity: int, lead_time: int, source: str, reference: str = "") -> None:
        if quantity <= 0:
            return
        self.shipments.append(
            Shipment(
                arrival_day=self.sim_day + max(lead_time, 0),
                product_id=product_id,
                quantity=int(quantity),
                source=source,
                reference=reference,
            )
        )

    def dispatch(self, product_id: str, quantity: int) -> int:
        """
        Ship units out of this store. Never ships more than is physically here,
        which protects the simulation from negative stock if the cloud's view
        was slightly stale.
        """
        state = self.products[product_id]
        shipped = int(min(quantity, state.on_hand))
        state.on_hand -= shipped
        return shipped

    # ----------------------------------------------------------------- a day
    def sell_one_day(self) -> Dict[str, int]:
        """Serve one day of customer demand; return {product_id: units lost}."""
        lost_map: Dict[str, int] = {}
        for product in self.cfg.products:
            state = self.products[product.id]
            demand = self.demand_model.realised_demand(self.store_id, product.id, self.current_date)
            sold = min(demand, state.on_hand)
            lost = demand - sold

            state.on_hand -= sold
            state.recent_sales.append(float(sold))
            # An empty shelf at the end of the day means today's sales figure is a
            # lower bound on demand, not demand. Flag it for the forecaster.
            state.censored_days.append(state.on_hand <= 0)
            state.units_lost_today = lost
            state.units_sold_total += sold
            state.units_lost_total += lost
            if lost > 0:
                state.stockout_days += 1

            lost_map[product.id] = lost

        self.holding_cost_accrued += (
            sum(p.on_hand for p in self.products.values())
            * self.cfg.costs.holding_cost_per_unit_per_day
        )
        return lost_map

    def advance_day(self) -> None:
        self.sim_day += 1
        self.current_date = self.current_date + timedelta(days=1)

    # ------------------------------------------------------- supplier policy
    def supplier_review(self) -> List[tuple]:
        """
        Classic order-up-to replenishment (the baseline every retailer runs).

        Rebalancing is an addition on top of this, never a replacement - which
        is exactly what the evaluation is designed to measure.
        """
        sup = self.cfg.supplier
        if not sup.enabled or self.sim_day % sup.review_period_days != 0:
            return []

        orders = []
        fc = self.cfg.forecasting
        for product in self.cfg.products:
            state = self.products[product.id]
            recent = list(state.recent_sales)[-14:]

            # The order-up-to level is the other place recorded sales are used as a
            # demand proxy, and censoring hurts most here: a store that ran out
            # recorded low sales, so it reorders LESS, and runs out again. Correcting
            # the window first breaks that loop.
            if fc.decensor_enabled and state.censored_days:
                recent = decensor_sales(
                    recent,
                    list(state.censored_days)[-14:],
                    uplift=fc.decensor_uplift,
                    window=fc.decensor_window,
                    weekday_of_last=self.current_date.weekday(),
                )

            avg_daily = float(np.mean(recent)) if recent else 0.0
            order_up_to = avg_daily * sup.order_up_to_days
            position = state.on_hand + self.in_transit(product.id)
            quantity = int(round(max(0.0, order_up_to - position)))
            if quantity > 0:
                self.schedule(product.id, quantity, sup.lead_time_days, "supplier")
                orders.append((product.id, quantity))
        return orders

    # --------------------------------------------------------------- reports
    def to_product_states(self, window: int) -> List[ProductState]:
        """Build the payload sent to the cloud."""
        return [
            ProductState(
                product_id=p.product_id,
                on_hand=p.on_hand,
                in_transit=self.in_transit(p.product_id),
                recent_sales=list(p.recent_sales)[-window:],
                censored_days=list(p.censored_days)[-window:],
                units_lost_yesterday=p.units_lost_today,
            )
            for p in self.products.values()
        ]

    def summary(self) -> Dict[str, float]:
        return {
            "on_hand": sum(p.on_hand for p in self.products.values()),
            "in_transit": sum(s.quantity for s in self.shipments),
            "units_sold": sum(p.units_sold_total for p in self.products.values()),
            "units_lost": sum(p.units_lost_total for p in self.products.values()),
            "holding_cost": round(self.holding_cost_accrued, 2),
        }
