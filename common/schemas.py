"""
Shared data contracts (the "language" edge and cloud speak).

Every message that crosses the network is defined here once, using Pydantic.
FastAPI uses these classes to validate incoming JSON automatically, and the
edge service uses them to build correct payloads. If a field name changes,
it changes in exactly one place.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


# Validation bounds shared across schemas and services.
# 365 days covers one full seasonal cycle (exceeding the 28-day edge window,
# 60-day edge deque, and 180-day training history) while blocking DoS payloads.
MAX_RECENT_SALES_LENGTH = 365


def utc_now() -> datetime:
    """Return the current UTC timestamp as a timezone-aware datetime."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Enumerations - fixed vocabularies, so typos become errors
# --------------------------------------------------------------------------- #
class StockStatus(str, Enum):
    SHORTAGE = "SHORTAGE"   # below the minimum days of cover
    LOW = "LOW"             # below target but above minimum
    HEALTHY = "HEALTHY"
    EXCESS = "EXCESS"       # above the excess threshold -> can donate


class RiskLevel(str, Enum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class ReasonCode(str, Enum):
    """Machine-readable reasons. The Explainer turns these into English."""
    RECEIVER_BELOW_MIN_COVER = "RECEIVER_BELOW_MIN_COVER"
    RECEIVER_PROJECTED_STOCKOUT = "RECEIVER_PROJECTED_STOCKOUT"
    RECEIVER_DEMAND_SPIKE = "RECEIVER_DEMAND_SPIKE"
    DONOR_EXCESS_COVER = "DONOR_EXCESS_COVER"
    DONOR_SAFE_AFTER_TRANSFER = "DONOR_SAFE_AFTER_TRANSFER"
    TRANSFER_NET_BENEFIT_POSITIVE = "TRANSFER_NET_BENEFIT_POSITIVE"
    RISK_REDUCED = "RISK_REDUCED"
    QTY_CAPPED_BY_POLICY = "QTY_CAPPED_BY_POLICY"
    NO_DONOR_AVAILABLE = "NO_DONOR_AVAILABLE"
    BENEFIT_BELOW_COST = "BENEFIT_BELOW_COST"


# --------------------------------------------------------------------------- #
# Edge -> Cloud
# --------------------------------------------------------------------------- #
class ProductState(BaseModel):
    """One product's situation at one store, as seen by the edge node."""
    product_id: str
    on_hand: int = Field(ge=0, description="Units physically on the shelf/backroom")
    in_transit: int = Field(default=0, ge=0, description="Units already shipped to this store")
    recent_sales: List[float] = Field(
        default_factory=list,
        max_length=MAX_RECENT_SALES_LENGTH,
        description="Units sold per day, oldest first, most recent last",
    )
    units_lost_yesterday: int = Field(default=0, ge=0, description="Demand that could not be served")
    censored_days: List[bool] = Field(
        default_factory=list,
        description=(
            "Aligned with recent_sales: True where the shelf ended the day empty, so that "
            "day's figure is a lower bound on demand rather than demand itself."
        ),
    )

    @field_validator("recent_sales")
    @classmethod
    def _validate_recent_sales(cls, values: List[float]) -> List[float]:
        for idx, value in enumerate(values):
            if not math.isfinite(value):
                raise ValueError(f"recent_sales[{idx}] must be finite, got {value}")
            if value < 0:
                raise ValueError(f"recent_sales[{idx}] must be >= 0, got {value}")
        return values


class StoreStateUpdate(BaseModel):
    """The heartbeat message every Store Agent sends to the cloud each tick."""
    store_id: str
    store_name: str = ""
    sim_day: int = Field(default=0, ge=0, description="Simulated day index since history ended")
    as_of_date: date
    sent_at: datetime = Field(default_factory=utc_now)
    products: List[ProductState] = Field(min_length=1)

    @field_validator("products")
    @classmethod
    def _validate_unique_products(cls, products: List[ProductState]) -> List[ProductState]:
        seen = set()
        duplicates = []
        for product in products:
            if product.product_id in seen and product.product_id not in duplicates:
                duplicates.append(product.product_id)
            seen.add(product.product_id)
        if duplicates:
            raise ValueError(f"Duplicate product_id(s) in payload: {sorted(duplicates)}")
        return products


# --------------------------------------------------------------------------- #
# Cloud internal / Cloud -> clients
# --------------------------------------------------------------------------- #
class ProductMetrics(BaseModel):
    """Everything the Store Agent computes for one store-product pair."""
    store_id: str
    store_name: str = ""
    product_id: str
    product_name: str = ""

    on_hand: int = 0
    in_transit: int = 0
    available: int = 0

    forecast_daily: List[float] = Field(default_factory=list)
    forecast_horizon_total: float = 0.0
    avg_daily_demand: float = 0.0
    demand_std: float = 0.0

    days_of_cover: float = 0.0
    safety_stock: float = 0.0
    target_stock: float = 0.0
    shortage_qty: float = 0.0          # units needed to reach target
    excess_qty: float = 0.0            # units that could be given away
    projected_stockout_day: Optional[int] = None
    expected_lost_units: float = 0.0   # unmet demand over the horizon if nothing is done

    status: StockStatus = StockStatus.HEALTHY
    stockout_risk: RiskLevel = RiskLevel.LOW

    # censored demand diagnostics
    censoring_rate: float = 0.0        # share of recent days that ran out of stock
    demand_correction: float = 0.0     # units per day added by unconstraining


class TransferRecommendation(BaseModel):
    """One suggested store-to-store movement, with its justification."""
    transfer_id: str
    created_at: datetime = Field(default_factory=utc_now)
    sim_day: int = 0

    from_store_id: str
    from_store_name: str = ""
    to_store_id: str
    to_store_name: str = ""
    product_id: str
    product_name: str = ""
    quantity: int

    reason_codes: List[ReasonCode] = Field(default_factory=list)
    explanation: List[str] = Field(default_factory=list)
    headline: str = ""

    # cost / benefit audit trail
    expected_benefit: float = 0.0
    transfer_cost: float = 0.0
    net_benefit: float = 0.0

    risk_before: RiskLevel = RiskLevel.HIGH
    risk_after: RiskLevel = RiskLevel.LOW
    donor_cover_before: float = 0.0
    donor_cover_after: float = 0.0
    receiver_cover_before: float = 0.0
    receiver_cover_after: float = 0.0

    status: str = "PENDING"  # PENDING -> DISPATCHED -> RECEIVED


class Alert(BaseModel):
    """A shortage/overstock condition surfaced on the dashboard."""
    level: str                 # CRITICAL | WARNING | INFO
    kind: str                  # SHORTAGE | OVERSTOCK | UNRESOLVED_SHORTAGE
    store_id: str
    product_id: str
    message: str
    days_of_cover: float = 0.0


class CoordinationResult(BaseModel):
    """Output of one Coordinator Agent run."""
    generated_at: datetime = Field(default_factory=utc_now)
    sim_day: int = 0
    metrics: List[ProductMetrics] = Field(default_factory=list)
    transfers: List[TransferRecommendation] = Field(default_factory=list)
    alerts: List[Alert] = Field(default_factory=list)
    rejected: List[Dict[str, object]] = Field(default_factory=list)


class StateUpdateResponse(BaseModel):
    """What the cloud returns to an edge node after it reports its state."""
    accepted: bool = True
    store_id: str
    sim_day: int = 0
    metrics: List[ProductMetrics] = Field(default_factory=list)
    transfers_out: List[TransferRecommendation] = Field(default_factory=list)
    transfers_in: List[TransferRecommendation] = Field(default_factory=list)
    message: str = ""


class Snapshot(BaseModel):
    """One call that gives the dashboard everything it needs to draw a screen."""
    generated_at: datetime = Field(default_factory=utc_now)
    sim_day: int = 0
    stores_reporting: List[str] = Field(default_factory=list)
    forecaster: str = "unknown"
    metrics: List[ProductMetrics] = Field(default_factory=list)
    transfers: List[TransferRecommendation] = Field(default_factory=list)
    alerts: List[Alert] = Field(default_factory=list)
    kpis: Dict[str, float] = Field(default_factory=dict)
    transfer_log: List[TransferRecommendation] = Field(default_factory=list)
