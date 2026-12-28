"""
Shared data contracts (the "language" edge and cloud speak).

Every message that crosses the network is defined here once, using Pydantic.
FastAPI uses these classes to validate incoming JSON automatically, and the
edge service uses them to build correct payloads. If a field name changes,
it changes in exactly one place.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator, model_validator


# Validation bounds shared across schemas and services.
# 365 days covers one full seasonal cycle (exceeding the 28-day edge window,
# 60-day edge deque, and 180-day training history) while blocking DoS payloads.
MAX_RECENT_SALES_LENGTH = 365
MIN_FORECAST_HORIZON = 1
MAX_FORECAST_HORIZON = 30
MAX_SALES_BATCH_LENGTH = 500


def _validate_non_negative_finite(value: float, label: str) -> float:
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite, got {value}")
    if value < 0:
        raise ValueError(f"{label} must be >= 0, got {value}")
    return value


def _validate_recent_sales_values(values: List[float]) -> List[float]:
    for idx, value in enumerate(values):
        _validate_non_negative_finite(value, f"recent_sales[{idx}]")
    return values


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


class TransferStatus(str, Enum):
    """Lifecycle states for a transfer recommendation (Phase 8 / D4; CANCELLED added Phase 13B-1)."""
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    DISPATCHED = "DISPATCHED"
    RECEIVED = "RECEIVED"


class DeliveryStage(str, Enum):
    """Two-phase transfer delivery stages requiring explicit edge acknowledgement (Phase 13B-6)."""
    DONOR_OUT = "DONOR_OUT"
    RECEIVER_IN = "RECEIVER_IN"


def make_delivery_id(transfer_id: str, store_id: str, stage: DeliveryStage | str) -> str:
    """Return the deterministic acknowledgement key for a (transfer, store, stage) delivery."""
    stage_val = stage.value if isinstance(stage, DeliveryStage) else str(stage)
    return f"{transfer_id}:{store_id}:{stage_val}"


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
        return _validate_recent_sales_values(values)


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
    quantity: int = Field(gt=0)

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

    status: TransferStatus = TransferStatus.APPROVED
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None
    expires_after_day: Optional[int] = None

    # physical dispatch / receipt accounting (Phase 13B-1; null until recorded)
    shipped_qty: Optional[int] = Field(default=None, ge=0)
    dispatched_at: Optional[datetime] = None
    received_qty: Optional[int] = Field(default=None, ge=0)
    received_at: Optional[datetime] = None


class DecisionRequest(BaseModel):
    """Admin decision payload for approving or rejecting a PROPOSED transfer."""
    approver: str = Field(min_length=1, max_length=120, description="Name or ID of reviewer")
    note: Optional[str] = Field(
        default=None,
        max_length=500,
        description="Optional context/rationale stored in the audit trail",
    )

    @field_validator("approver")
    @classmethod
    def _strip_approver(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("approver must not be blank")
        return cleaned

    @field_validator("note")
    @classmethod
    def _normalize_note(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class DecisionResponse(BaseModel):
    """Confirmation returned after an approve or reject decision."""
    transfer_id: str
    status: TransferStatus
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None


class DispatchRequest(BaseModel):
    """Donor confirmation of physical units dispatched (POST /api/v1/transfers/{id}/dispatched)."""
    shipped_qty: StrictInt = Field(
        ge=0,
        description="Physical units shipped by the donor store (0 cancels the transfer)",
    )


class DispatchResponse(BaseModel):
    """Confirmation returned after recording donor physical dispatch."""
    transfer_id: str
    status: TransferStatus
    shipped_qty: int
    dispatched_at: datetime


class ReceiptRequest(BaseModel):
    """Optional receiver confirmation payload (POST /api/v1/transfers/{id}/received)."""
    received_qty: Optional[StrictInt] = Field(
        default=None,
        ge=0,
        description="Physical units received; required for transfers with recorded shipped_qty",
    )


class ReceiptResponse(BaseModel):
    """Confirmation returned after recording transfer receipt."""
    transfer_id: str
    status: TransferStatus
    shipped_qty: Optional[int] = None
    received_qty: Optional[int] = None
    received_at: Optional[datetime] = None
    reconciliation_discrepancy: bool = False
    discrepancy_qty: Optional[int] = None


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


class PendingDelivery(BaseModel):
    """Metadata pairing a delivered transfer with its deterministic acknowledgement key."""
    transfer_id: str
    stage: DeliveryStage
    delivery_id: str


class DeliveryAckRequest(BaseModel):
    """Edge acknowledgement confirming durable local application of a delivery."""
    store_id: str = Field(min_length=1, max_length=64)
    stage: DeliveryStage
    delivery_id: str = Field(min_length=1, max_length=160)


class DeliveryAckResponse(BaseModel):
    """Confirmation returned after recording a delivery acknowledgement."""
    transfer_id: str
    store_id: str
    stage: DeliveryStage
    delivery_id: str
    acknowledged_at: datetime


class StateUpdateResponse(BaseModel):
    """What the cloud returns to an edge node after it reports its state."""
    accepted: bool = True
    store_id: str
    sim_day: int = 0
    metrics: List[ProductMetrics] = Field(default_factory=list)
    transfers_out: List[TransferRecommendation] = Field(default_factory=list)
    transfers_in: List[TransferRecommendation] = Field(default_factory=list)
    pending_deliveries: List[PendingDelivery] = Field(default_factory=list)
    message: str = ""


class ForecastRequest(BaseModel):
    """Input payload for direct demand forecasting (POST /api/v1/forecast)."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "store_id": "S1",
                "product_id": "P01",
                "recent_sales": [
                    18.0, 20.0, 17.0, 22.0, 25.0, 29.0, 26.0,
                    19.0, 18.0, 21.0, 23.0, 27.0, 30.0, 28.0,
                ],
                "last_date": "2025-06-30",
                "horizon": 7,
                "censored_days": [
                    False, False, False, False, False, False, False,
                    False, False, False, False, False, False, True,
                ],
            }
        }
    )

    store_id: str = Field(min_length=1, description="Configured store identifier, e.g. S1")
    product_id: str = Field(min_length=1, description="Configured product identifier, e.g. P01")
    recent_sales: List[float] = Field(
        min_length=1,
        max_length=MAX_RECENT_SALES_LENGTH,
        description="Units sold per day, oldest first, ending on last_date",
    )
    last_date: date = Field(description="Date of the final observation in recent_sales (YYYY-MM-DD)")
    horizon: int = Field(
        ge=MIN_FORECAST_HORIZON,
        le=MAX_FORECAST_HORIZON,
        description="Number of future days to forecast (1..30 inclusive)",
    )
    censored_days: Optional[List[StrictBool]] = Field(
        default=None,
        description=(
            "Optional stockout flags aligned with recent_sales: True where the shelf ended "
            "the day empty. When non-empty, length must match recent_sales."
        ),
    )

    @field_validator("recent_sales")
    @classmethod
    def _validate_recent_sales(cls, values: List[float]) -> List[float]:
        return _validate_recent_sales_values(values)

    @model_validator(mode="after")
    def _validate_cross_fields(self) -> "ForecastRequest":
        if self.censored_days and len(self.censored_days) != len(self.recent_sales):
            raise ValueError(
                f"censored_days length ({len(self.censored_days)}) must match "
                f"recent_sales length ({len(self.recent_sales)})"
            )
        if self.last_date > date.max - timedelta(days=self.horizon):
            raise ValueError(
                f"last_date {self.last_date} plus horizon {self.horizon} exceeds maximum valid date"
            )
        return self


class ForecastResponse(BaseModel):
    """Output payload returned by POST /api/v1/forecast."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "store_id": "S1",
                "product_id": "P01",
                "last_date": "2025-06-30",
                "horizon": 7,
                "dates": [
                    "2025-07-01",
                    "2025-07-02",
                    "2025-07-03",
                    "2025-07-04",
                    "2025-07-05",
                    "2025-07-06",
                    "2025-07-07",
                ],
                "forecast": [17.87, 16.26, 27.53, 32.93, 39.2, 33.98, 20.6],
                "backend": "lightgbm",
                "decensor_applied": False,
                "generated_at": "2025-06-30T18:30:00Z",
            }
        }
    )

    store_id: str
    product_id: str
    last_date: date
    horizon: int
    dates: List[date]
    forecast: List[float]
    backend: str = Field(description="Forecasting model backend used, e.g. lightgbm")
    decensor_applied: bool = Field(
        default=False,
        description="Whether censored-demand unconstraining adjusted recent_sales before forecasting",
    )
    generated_at: datetime = Field(default_factory=utc_now)


class SalesEvent(BaseModel):
    """One daily sales observation pushed by an edge node (FR1.4 / D2)."""

    model_config = ConfigDict(populate_by_name=True)

    product_id: str = Field(min_length=1, description="Configured product identifier, e.g. P01")
    sale_date: date = Field(alias="date", description="Calendar date of the sale (YYYY-MM-DD)")
    quantity: float = Field(description="Units sold on this date (>= 0, finite)")
    censored: StrictBool = Field(
        default=False,
        description="True when the shelf ran out of stock on this date",
    )

    @field_validator("quantity")
    @classmethod
    def _validate_quantity(cls, value: float) -> float:
        return _validate_non_negative_finite(value, "quantity")


class SalesIngestRequest(BaseModel):
    """Batch payload for POST /api/v1/sales (idempotent upsert)."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "store_id": "S1",
                "events": [
                    {
                        "product_id": "P01",
                        "date": "2025-07-01",
                        "quantity": 24.0,
                        "censored": False,
                    }
                ],
            }
        }
    )

    store_id: str = Field(min_length=1, description="Configured store identifier, e.g. S1")
    events: List[SalesEvent] = Field(
        min_length=1,
        max_length=MAX_SALES_BATCH_LENGTH,
        description="Daily sales events to upsert, keyed by (store_id, product_id, date)",
    )


class SalesIngestResponse(BaseModel):
    """Confirmation returned by POST /api/v1/sales."""

    accepted: bool = True
    store_id: str
    upserted: int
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
    pending_transfers: List[TransferRecommendation] = Field(default_factory=list)


class StoreHealthStatus(str, Enum):
    """Freshness state of an edge node as seen by the cloud coordinator."""
    OK = "OK"
    STALE = "STALE"
    MISSING = "MISSING"


class StoreHealthEntry(BaseModel):
    """Per-store heartbeat freshness reported by GET /api/v1/health/detailed."""
    store_id: str
    store_name: str = ""
    status: StoreHealthStatus
    sim_day: Optional[int] = None
    last_seen_at: Optional[datetime] = None
    last_seen_seconds_ago: Optional[float] = None


class DetailedHealthResponse(BaseModel):
    """Operational diagnostics for admins and monitoring (Phase 10)."""
    status: str
    uptime_seconds: float
    sim_day: int
    last_coordination_day: int
    stale_threshold_seconds: int
    database_backend: str
    database_ok: bool
    forecaster_trained: bool
    pending_approvals_count: int
    stores_reporting: List[str] = Field(default_factory=list)
    stores: List[StoreHealthEntry] = Field(default_factory=list)


class StoreDeliveryState(BaseModel):
    """Read-only delivery offer and acknowledgement state for one store/stage."""
    transfer_id: str
    stage: DeliveryStage
    delivery_id: str
    offered_at: Optional[datetime] = None
    acknowledged_at: Optional[datetime] = None


class StoreReconciliationEntry(BaseModel):
    """Derived reconciliation view of one transfer involving the authenticated store."""
    transfer_id: str
    sim_day: int = 0
    direction: str  # "OUT" | "IN"
    counterparty_store_id: str
    counterparty_store_name: str = ""
    product_id: str
    product_name: str = ""
    status: TransferStatus
    recommended_qty: int = Field(gt=0)
    shipped_qty: Optional[int] = Field(default=None, ge=0)
    received_qty: Optional[int] = Field(default=None, ge=0)
    shortfall_qty: Optional[int] = Field(default=None, ge=0)
    discrepancy_qty: Optional[int] = None
    reconciliation_discrepancy: bool = False
    reconciliation_status: str
    dispatched_at: Optional[datetime] = None
    received_at: Optional[datetime] = None


class StoreSnapshot(BaseModel):
    """Strictly store-scoped read-only snapshot (GET /api/v1/stores/{store_id}/snapshot)."""
    generated_at: datetime = Field(default_factory=utc_now)
    store_id: str
    store_name: str = ""
    sim_day: int = 0
    store_sim_day: Optional[int] = None
    last_seen_at: Optional[datetime] = None
    status: StoreHealthStatus = StoreHealthStatus.MISSING
    currency: str = "INR"
    metrics: List[ProductMetrics] = Field(default_factory=list)
    alerts: List[Alert] = Field(default_factory=list)
    outgoing_transfers: List[TransferRecommendation] = Field(default_factory=list)
    incoming_transfers: List[TransferRecommendation] = Field(default_factory=list)
    delivery_states: List[StoreDeliveryState] = Field(default_factory=list)
    reconciliation: List[StoreReconciliationEntry] = Field(default_factory=list)
    kpis: Dict[str, float] = Field(default_factory=dict)
