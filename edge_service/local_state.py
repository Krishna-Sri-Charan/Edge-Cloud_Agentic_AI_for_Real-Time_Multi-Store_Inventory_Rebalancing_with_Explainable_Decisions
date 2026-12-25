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
import math
from typing import Deque, Dict, List, Optional, Sequence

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


@dataclass
class ProductSnapshot:
    """Serializable copy of one product's local ledger state."""
    product_id: str
    on_hand: int
    recent_sales: List[float]
    censored_days: List[bool]
    units_lost_today: int = 0
    units_sold_total: int = 0
    units_lost_total: int = 0
    stockout_days: int = 0


@dataclass
class InventorySnapshot:
    """Serializable point-in-time snapshot of a store's LocalInventory."""
    store_id: str
    sim_day: int
    current_date: date
    holding_cost_accrued: float
    products: List[ProductSnapshot]
    shipments: List[Shipment]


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
        if isinstance(quantity, bool) or quantity <= 0:
            raise ValueError(f"dispatch quantity must be a positive integer, got {quantity!r}")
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

    # ------------------------------------------------------------ persistence
    def export_snapshot(self) -> InventorySnapshot:
        """Return a detached, serializable copy of the current inventory ledger."""
        return InventorySnapshot(
            store_id=self.store_id,
            sim_day=int(self.sim_day),
            current_date=self.current_date,
            holding_cost_accrued=float(self.holding_cost_accrued),
            products=[
                ProductSnapshot(
                    product_id=p.product_id,
                    on_hand=int(p.on_hand),
                    recent_sales=[float(x) for x in p.recent_sales],
                    censored_days=[bool(x) for x in p.censored_days],
                    units_lost_today=int(p.units_lost_today),
                    units_sold_total=int(p.units_sold_total),
                    units_lost_total=int(p.units_lost_total),
                    stockout_days=int(p.stockout_days),
                )
                for p in self.products.values()
            ],
            shipments=[
                Shipment(
                    arrival_day=int(s.arrival_day),
                    product_id=s.product_id,
                    quantity=int(s.quantity),
                    source=s.source,
                    reference=s.reference,
                )
                for s in self.shipments
            ],
        )

    def restore_snapshot(
        self,
        snapshot: InventorySnapshot,
        expected_product_ids: Optional[Sequence[str]] = None,
    ) -> None:
        """Restore LocalInventory from a validated snapshot (preserving deque maxlen=60)."""
        if snapshot.store_id != self.store_id:
            raise ValueError(
                f"Snapshot store_id '{snapshot.store_id}' does not match "
                f"LocalInventory store_id '{self.store_id}'"
            )
        if snapshot.sim_day < 0:
            raise ValueError(f"Snapshot sim_day must be >= 0, got {snapshot.sim_day}")
        if not math.isfinite(snapshot.holding_cost_accrued) or snapshot.holding_cost_accrued < 0:
            raise ValueError(
                f"Snapshot holding_cost_accrued must be finite and >= 0, "
                f"got {snapshot.holding_cost_accrued}"
            )

        required = set(expected_product_ids or self.products.keys())
        by_id = {p.product_id: p for p in snapshot.products}
        if len(by_id) != len(snapshot.products):
            raise ValueError("Snapshot contains duplicate product_id entries")
        missing = sorted(required - set(by_id.keys()))
        if missing:
            raise ValueError(f"Snapshot is missing configured product_id(s): {missing}")

        restored_products: Dict[str, ProductLocalState] = {}
        for product_id in self.cfg.product_ids:
            ps = by_id[product_id]
            if ps.on_hand < 0:
                raise ValueError(
                    f"Snapshot on_hand must be >= 0 for {product_id}, got {ps.on_hand}"
                )
            for label, val in (
                ("units_lost_today", ps.units_lost_today),
                ("units_sold_total", ps.units_sold_total),
                ("units_lost_total", ps.units_lost_total),
                ("stockout_days", ps.stockout_days),
            ):
                if val < 0:
                    raise ValueError(f"Snapshot {label} must be >= 0 for {product_id}, got {val}")
            sales_vals = [float(v) for v in ps.recent_sales]
            if any(not math.isfinite(v) or v < 0 for v in sales_vals):
                raise ValueError(
                    f"Snapshot recent_sales contains invalid value for {product_id}"
                )
            restored_products[product_id] = ProductLocalState(
                product_id=product_id,
                on_hand=int(ps.on_hand),
                recent_sales=deque(sales_vals[-60:], maxlen=60),
                censored_days=deque([bool(c) for c in ps.censored_days][-60:], maxlen=60),
                units_lost_today=int(ps.units_lost_today),
                units_sold_total=int(ps.units_sold_total),
                units_lost_total=int(ps.units_lost_total),
                stockout_days=int(ps.stockout_days),
            )

        known_products = set(restored_products.keys())
        restored_shipments: List[Shipment] = []
        for s in snapshot.shipments:
            if s.product_id not in known_products:
                raise ValueError(f"Snapshot shipment references unknown product_id '{s.product_id}'")
            if s.quantity <= 0:
                raise ValueError(
                    f"Snapshot shipment quantity must be > 0 for {s.product_id}, got {s.quantity}"
                )
            if s.source not in {"supplier", "transfer"}:
                raise ValueError(f"Snapshot shipment has invalid source '{s.source}'")
            restored_shipments.append(
                Shipment(
                    arrival_day=int(s.arrival_day),
                    product_id=s.product_id,
                    quantity=int(s.quantity),
                    source=s.source,
                    reference=str(s.reference),
                )
            )

        self.sim_day = int(snapshot.sim_day)
        self.current_date = snapshot.current_date
        self.holding_cost_accrued = float(snapshot.holding_cost_accrued)
        self.products = restored_products
        self.shipments = restored_shipments
