"""
State storage for the cloud service.

Provides a single ``StateStoreProtocol`` implemented by:

* ``InMemoryStateStore`` (aliased as ``StateStore``) — default when
  ``DATABASE_URL`` is unset; keeps offline evaluation scripts and unit tests fast.
* ``SqlStateStore`` — SQLAlchemy 2.0 Core backend supporting SQLite locally and
  PostgreSQL in hosted deployments via ``DATABASE_URL``.

Everything the cloud knows lives behind this interface: latest store reports,
computed Store Agent metrics, coordination runs, full transfer audit log,
durable per-store delivery tracking (``delivery_log``), cumulative lost-unit
counters, and (D2 / FR1.4) daily sales events.
"""

from __future__ import annotations

import json
import threading
import zlib
from collections import defaultdict
from contextlib import nullcontext
from datetime import date, datetime, timezone
from typing import Callable, Dict, List, Optional, Protocol, runtime_checkable

from sqlalchemy import Engine, case, delete, func, select, text, update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from cloud_service.db import (
    cloud_runtime,
    coordination_runs,
    create_db_engine,
    delivery_acknowledgements,
    delivery_log,
    delivery_offers,
    normalize_database_url,
    run_migrations,
    sales_events,
    store_metrics,
    store_metrics_by_day,
    store_state,
    transfers,
    verify_schema_present,
)
from common.schemas import (
    Alert,
    CoordinationResult,
    DeliveryAckResponse,
    DeliveryStage,
    ProductMetrics,
    SalesEvent,
    StoreDeliveryState,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
    make_delivery_id,
    utc_now,
)

_EXECUTED_STATUSES = (
    TransferStatus.APPROVED.value,
    TransferStatus.DISPATCHED.value,
    TransferStatus.RECEIVED.value,
)


def _status_value(status: str | TransferStatus) -> str:
    return status.value if isinstance(status, TransferStatus) else str(status)


def _is_eligible_for_ack(
    rec: TransferRecommendation,
    stage_enum: DeliveryStage,
    *,
    has_matching_offer: bool,
) -> bool:
    """Return True if a delivery ack is allowed currently or as a proven late retry."""
    status = _status_value(rec.status)
    if stage_enum == DeliveryStage.DONOR_OUT:
        if status == TransferStatus.APPROVED.value:
            return True
        if not has_matching_offer:
            return False
        if status == TransferStatus.DISPATCHED.value:
            return (
                rec.shipped_qty is not None
                and rec.shipped_qty > 0
                and rec.dispatched_at is not None
            )
        if status == TransferStatus.CANCELLED.value:
            return rec.shipped_qty == 0 and rec.dispatched_at is not None
        return False

    if (
        status == TransferStatus.DISPATCHED.value
        and rec.shipped_qty is not None
        and rec.shipped_qty > 0
    ):
        return True
    if not has_matching_offer:
        return False
    return (
        status == TransferStatus.RECEIVED.value
        and rec.shipped_qty is not None
        and rec.shipped_qty > 0
        and rec.dispatched_at is not None
        and rec.received_qty is not None
        and rec.received_at is not None
    )


def _compute_approval_kpis(transfer_items: List[TransferRecommendation]) -> Dict[str, float]:
    """Compute status-split transfer counts and acceptance rate (Decision A4)."""
    proposed = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.PROPOSED.value)
    approved_exec = sum(1 for t in transfer_items if _status_value(t.status) in _EXECUTED_STATUSES)
    rejected = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.REJECTED.value)
    expired = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.EXPIRED.value)
    cancelled = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.CANCELLED.value)
    decided = approved_exec + rejected
    approval_rate = round(100.0 * approved_exec / decided, 2) if decided > 0 else 0.0
    return {
        "transfers_proposed": float(proposed),
        "transfers_approved": float(approved_exec),
        "transfers_rejected": float(rejected),
        "transfers_expired": float(expired),
        "transfers_cancelled": float(cancelled),
        "approval_rate": approval_rate,
    }


def _compute_accounting_kpis(
    transfer_items: List[TransferRecommendation],
    pending_delivery_acks_count: int,
) -> Dict[str, float]:
    """
    Compute physical transfer-accounting KPIs without redefining legacy keys.

    * ``units_shipped``: sum of non-NULL ``shipped_qty`` (never recommended qty).
    * ``units_received``: sum of non-NULL ``received_qty`` (never shipped/recommended).
    * ``dispatch_shortfall_units``: sum of ``max(0, quantity - shipped_qty)`` over
      transfers with non-NULL ``shipped_qty`` (includes zero-shipped CANCELLED;
      excludes APPROVED/PROPOSED/REJECTED/EXPIRED/legacy NULL).
    * ``receipt_discrepancy_units``: sum of ``abs(received_qty - shipped_qty)``
      over transfers where both values are non-NULL (absolute operational magnitude;
      signed detail remains on ``ReceiptResponse.discrepancy_qty``).
    * ``pending_delivery_acks_count``: durable delivery offers lacking a matching
      acknowledgement on ``(transfer_id, store_id, stage, delivery_id)``.
    """
    units_shipped = 0
    units_received = 0
    dispatch_shortfall = 0
    receipt_discrepancy = 0
    for t in transfer_items:
        if t.shipped_qty is not None:
            units_shipped += int(t.shipped_qty)
            dispatch_shortfall += max(0, int(t.quantity) - int(t.shipped_qty))
        if t.received_qty is not None:
            units_received += int(t.received_qty)
        if t.shipped_qty is not None and t.received_qty is not None:
            receipt_discrepancy += abs(int(t.received_qty) - int(t.shipped_qty))
    return {
        "units_shipped": float(units_shipped),
        "units_received": float(units_received),
        "dispatch_shortfall_units": float(dispatch_shortfall),
        "receipt_discrepancy_units": float(receipt_discrepancy),
        "pending_delivery_acks_count": float(pending_delivery_acks_count),
    }

# Deterministic PostgreSQL advisory lock key for serializing coordination rounds.
# Uses CRC32 (never Python's randomized built-in hash()).
_COORD_ADVISORY_LOCK_KEY = zlib.crc32(b"inventory-rebalancing:coordinate") & 0x7FFFFFFF


@runtime_checkable
class StateStoreProtocol(Protocol):
    """Contract shared by in-memory and database-backed cloud state stores."""

    @property
    def started_at(self) -> datetime: ...

    @property
    def sim_day(self) -> int: ...

    @property
    def last_coordinated_day(self) -> int: ...

    @property
    def last_result(self) -> Optional[CoordinationResult]: ...

    @property
    def total_units_lost(self) -> int: ...

    def record_state(self, update: StoreStateUpdate) -> None: ...
    def get_state(self, store_id: str) -> Optional[StoreStateUpdate]: ...
    def record_metrics(
        self,
        store_id: str,
        metrics: List[ProductMetrics],
        sim_day: Optional[int] = None,
    ) -> None: ...
    def all_metrics(self) -> List[ProductMetrics]: ...
    def metrics_for_store(self, store_id: str) -> List[ProductMetrics]: ...
    def alerts_for_store(self, store_id: str) -> List[Alert]: ...
    def stores_reporting(self) -> List[str]: ...
    def all_stores_reported_day(self, expected_stores: List[str], day: int) -> bool: ...
    def register_result(self, result: CoordinationResult) -> None: ...
    def coordinate_once(
        self,
        sim_day: int,
        expected_stores: List[str],
        coordinate_fn: Callable[[List[ProductMetrics]], CoordinationResult],
    ) -> Optional[CoordinationResult]: ...
    def pending_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]: ...
    def issue_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]: ...
    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]: ...
    def acknowledge_delivery(
        self,
        transfer_id: str,
        store_id: str,
        stage: DeliveryStage | str,
        delivery_id: str,
    ) -> tuple[str, Optional[DeliveryAckResponse]]: ...
    def get_transfer(self, transfer_id: str) -> Optional[TransferRecommendation]: ...
    def record_decision(
        self,
        transfer_id: str,
        new_status: TransferStatus,
        *,
        approver: str,
        note: Optional[str] = None,
        current_sim_day: Optional[int] = None,
    ) -> tuple[str, Optional[TransferRecommendation]]: ...
    def expire_stale_transfers(self, current_sim_day: int) -> int: ...
    def record_dispatch(
        self, transfer_id: str, shipped_qty: int
    ) -> tuple[str, Optional[TransferRecommendation]]: ...
    def record_receipt(
        self, transfer_id: str, received_qty: Optional[int] = None
    ) -> tuple[str, Optional[TransferRecommendation]]: ...
    def mark_received_status(self, transfer_id: str) -> str: ...
    def mark_received(self, transfer_id: str) -> bool: ...
    def recent_transfers(
        self, limit: int = 50, status: Optional[str] = None
    ) -> List[TransferRecommendation]: ...
    def transfers_for_store(
        self,
        store_id: str,
        *,
        direction: Optional[str] = None,
        limit: int = 50,
    ) -> List[TransferRecommendation]: ...
    def delivery_states_for_store(self, store_id: str) -> List[StoreDeliveryState]: ...
    def store_transfer_kpis(self, store_id: str) -> Dict[str, float]: ...
    def current_alerts(self) -> List[Alert]: ...
    def kpis(self) -> Dict[str, float]: ...
    def store_last_seen(self) -> Dict[str, tuple[int, datetime]]: ...
    def pending_approvals_count(self) -> int: ...
    def database_health(self) -> tuple[str, bool]: ...
    def upsert_sales(self, store_id: str, events: List[SalesEvent]) -> int: ...
    def get_sales_history(
        self, store_id: str, product_id: str, limit: int = 365
    ) -> List[SalesEvent]: ...
    def reset(self) -> None: ...
    def close(self) -> None: ...


class InMemoryStateStore:
    """Thread-safe in-memory state store (default when DATABASE_URL is unset)."""

    def __init__(self) -> None:
        self._lock = threading.RLock()

        self.latest_state: Dict[str, StoreStateUpdate] = {}
        self.latest_metrics: Dict[str, List[ProductMetrics]] = {}
        self.latest_metrics_day: Dict[str, int] = {}
        self.metrics_by_day: Dict[int, Dict[str, List[ProductMetrics]]] = {}
        self.last_seen_at: Dict[str, datetime] = {}
        self._last_result: Optional[CoordinationResult] = None

        # transfer_id -> recommendation (full audit log, newest last)
        self.transfer_log: Dict[str, TransferRecommendation] = {}
        # (transfer_id, store_id, stage) -> (delivery_id, offered_at)
        self.delivery_offers: Dict[tuple[str, str, str], tuple[str, datetime]] = {}
        # (transfer_id, store_id, stage) -> (delivery_id, acknowledged_at)
        self.delivery_acks: Dict[tuple[str, str, str], tuple[str, datetime]] = {}

        self._last_coordinated_day: int = -1
        self._sim_day: int = 0
        self._started_at: datetime = utc_now()

        # running totals reported by the edges
        self._total_units_lost: int = 0
        self.units_lost_by_store: Dict[str, int] = defaultdict(int)

        # (store_id, product_id, sale_date) -> SalesEvent
        self._sales: Dict[tuple[str, str, date], SalesEvent] = {}

    # ------------------------------------------------------------- properties
    @property
    def started_at(self) -> datetime:
        return self._started_at

    @property
    def sim_day(self) -> int:
        with self._lock:
            return self._sim_day

    @sim_day.setter
    def sim_day(self, value: int) -> None:
        with self._lock:
            self._sim_day = value

    @property
    def last_coordinated_day(self) -> int:
        with self._lock:
            return self._last_coordinated_day

    @last_coordinated_day.setter
    def last_coordinated_day(self, value: int) -> None:
        with self._lock:
            self._last_coordinated_day = value

    @property
    def last_result(self) -> Optional[CoordinationResult]:
        with self._lock:
            return self._last_result

    @last_result.setter
    def last_result(self, value: Optional[CoordinationResult]) -> None:
        with self._lock:
            self._last_result = value

    @property
    def total_units_lost(self) -> int:
        with self._lock:
            return self._total_units_lost

    @total_units_lost.setter
    def total_units_lost(self, value: int) -> None:
        with self._lock:
            self._total_units_lost = value

    # ------------------------------------------------------------------ state
    def record_state(self, update: StoreStateUpdate) -> None:
        with self._lock:
            previous = self.latest_state.get(update.store_id)
            self.latest_state[update.store_id] = update
            self.last_seen_at[update.store_id] = utc_now()
            self._sim_day = max(self._sim_day, update.sim_day)

            # Only count losses from a genuinely new tick, never a re-post.
            if previous is None or update.sim_day > previous.sim_day:
                lost = sum(p.units_lost_yesterday for p in update.products)
                self._total_units_lost += lost
                self.units_lost_by_store[update.store_id] += lost

    def get_state(self, store_id: str) -> Optional[StoreStateUpdate]:
        with self._lock:
            return self.latest_state.get(store_id)

    def record_metrics(
        self,
        store_id: str,
        metrics: List[ProductMetrics],
        sim_day: Optional[int] = None,
    ) -> None:
        with self._lock:
            if sim_day is None:
                state_update = self.latest_state.get(store_id)
                if state_update is None:
                    raise ValueError(
                        f"Cannot record metrics for store '{store_id}' without sim_day or prior store state"
                    )
                effective_day = int(state_update.sim_day)
            else:
                if isinstance(sim_day, bool):
                    raise ValueError("sim_day must be an integer, not bool")
                effective_day = int(sim_day)
            if effective_day < 0:
                raise ValueError(f"sim_day must be >= 0, got {effective_day}")

            snapshot = list(metrics)
            self.metrics_by_day.setdefault(effective_day, {})[store_id] = snapshot
            prev_day = self.latest_metrics_day.get(store_id)
            if prev_day is None or effective_day >= prev_day:
                self.latest_metrics[store_id] = snapshot
                self.latest_metrics_day[store_id] = effective_day

    def all_metrics(self) -> List[ProductMetrics]:
        with self._lock:
            out: List[ProductMetrics] = []
            for metrics in self.latest_metrics.values():
                out.extend(metrics)
            return out

    def metrics_for_store(self, store_id: str) -> List[ProductMetrics]:
        with self._lock:
            return list(self.latest_metrics.get(store_id, ()))

    def alerts_for_store(self, store_id: str) -> List[Alert]:
        return [a for a in self.current_alerts() if a.store_id == store_id]

    def stores_reporting(self) -> List[str]:
        with self._lock:
            return sorted(self.latest_state.keys())

    def all_stores_reported_day(self, expected_stores: List[str], day: int) -> bool:
        """True once every expected store has a metrics snapshot for exactly `day`."""
        expected = list(dict.fromkeys(expected_stores))
        if not expected:
            return True
        with self._lock:
            day_bucket = self.metrics_by_day.get(int(day), {})
            return all(sid in day_bucket for sid in expected)

    def _load_metrics_for_day(self, expected_stores: List[str], day: int) -> List[ProductMetrics]:
        expected = sorted(dict.fromkeys(expected_stores))
        if not expected:
            return []
        day_bucket = self.metrics_by_day.get(int(day), {})
        out: List[ProductMetrics] = []
        for sid in expected:
            if sid in day_bucket:
                out.extend(day_bucket[sid])
        return out

    # -------------------------------------------------------------- transfers
    def register_result(self, result: CoordinationResult) -> None:
        """Store a coordination round; eligible transfers stay pending until acknowledged."""
        with self._lock:
            self._last_result = result
            self._last_coordinated_day = result.sim_day
            for transfer in result.transfers:
                # Never overwrite an existing transfer audit record (parity with SQL ON CONFLICT DO NOTHING).
                self.transfer_log.setdefault(transfer.transfer_id, transfer)

    def coordinate_once(
        self,
        sim_day: int,
        expected_stores: List[str],
        coordinate_fn: Callable[[List[ProductMetrics]], CoordinationResult],
    ) -> Optional[CoordinationResult]:
        """Atomically check, run coordination once for ``sim_day``, and persist it."""
        with self._lock:
            if self._last_coordinated_day >= sim_day:
                return self._last_result
            if not self.all_stores_reported_day(expected_stores, sim_day):
                return None
            result = coordinate_fn(self._load_metrics_for_day(expected_stores, sim_day))
            self.register_result(result)
            return result

    def pending_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]:
        """
        Return unacknowledged eligible deliveries for ``store_id`` without consuming them.

        * ``APPROVED`` transfers are deliverable ONLY to ``from_store_id`` (stage ``DONOR_OUT``).
        * ``DISPATCHED`` transfers with ``shipped_qty > 0`` are deliverable ONLY to
          ``to_store_id`` (stage ``RECEIVER_IN``). Legacy ``DISPATCHED`` rows with NULL
          ``shipped_qty`` fail closed and are never delivered.
        * All other statuses are never delivered.
        """
        with self._lock:
            found: List[tuple[TransferRecommendation, DeliveryStage, str]] = []
            for t in self.transfer_log.values():
                status = _status_value(t.status)
                stage: Optional[DeliveryStage] = None
                if status == TransferStatus.APPROVED.value and t.from_store_id == store_id:
                    stage = DeliveryStage.DONOR_OUT
                elif (
                    status == TransferStatus.DISPATCHED.value
                    and t.to_store_id == store_id
                    and t.shipped_qty is not None
                    and t.shipped_qty > 0
                ):
                    stage = DeliveryStage.RECEIVER_IN
                if stage is None:
                    continue
                if (t.transfer_id, store_id, stage.value) in self.delivery_acks:
                    continue
                found.append((t, stage, make_delivery_id(t.transfer_id, store_id, stage)))
            return found

    def issue_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]:
        """Record conflict-safe delivery offers for eligible unacked transfers and return them."""
        with self._lock:
            items = self.pending_deliveries_for(store_id)
            now_dt = utc_now()
            for rec, stage, delivery_id in items:
                key = (rec.transfer_id, store_id, stage.value)
                self.delivery_offers.setdefault(key, (delivery_id, now_dt))
            return items

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """Return unacknowledged eligible transfers for ``store_id`` without marking delivered."""
        return [rec for rec, _stage, _did in self.pending_deliveries_for(store_id)]

    def acknowledge_delivery(
        self,
        transfer_id: str,
        store_id: str,
        stage: DeliveryStage | str,
        delivery_id: str,
    ) -> tuple[str, Optional[DeliveryAckResponse]]:
        """Idempotently record durable edge acknowledgement of a transfer delivery."""
        try:
            stage_enum = stage if isinstance(stage, DeliveryStage) else DeliveryStage(str(stage))
        except ValueError:
            return "invalid_stage", None

        expected_id = make_delivery_id(transfer_id, store_id, stage_enum)
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return "not_found", None
            intended_store = (
                transfer.from_store_id
                if stage_enum == DeliveryStage.DONOR_OUT
                else transfer.to_store_id
            )
            if store_id != intended_store:
                return "unauthorized", None
            if delivery_id != expected_id:
                return "conflict", None

            key = (transfer_id, store_id, stage_enum.value)
            existing = self.delivery_acks.get(key)
            if existing is not None:
                existing_id, ack_at = existing
                if existing_id == delivery_id:
                    return (
                        "ok",
                        DeliveryAckResponse(
                            transfer_id=transfer_id,
                            store_id=store_id,
                            stage=stage_enum,
                            delivery_id=existing_id,
                            acknowledged_at=ack_at,
                        ),
                    )
                return "conflict", None

            offer = self.delivery_offers.get(key)
            has_matching_offer = offer is not None and offer[0] == delivery_id
            if not _is_eligible_for_ack(
                transfer, stage_enum, has_matching_offer=has_matching_offer
            ):
                return "invalid_state", None

            ack_at = utc_now()
            self.delivery_acks[key] = (delivery_id, ack_at)
            return (
                "ok",
                DeliveryAckResponse(
                    transfer_id=transfer_id,
                    store_id=store_id,
                    stage=stage_enum,
                    delivery_id=delivery_id,
                    acknowledged_at=ack_at,
                ),
            )

    def get_transfer(self, transfer_id: str) -> Optional[TransferRecommendation]:
        with self._lock:
            return self.transfer_log.get(transfer_id)

    def record_decision(
        self,
        transfer_id: str,
        new_status: TransferStatus,
        *,
        approver: str,
        note: Optional[str] = None,
        current_sim_day: Optional[int] = None,
    ) -> tuple[str, Optional[TransferRecommendation]]:
        if new_status not in (TransferStatus.APPROVED, TransferStatus.REJECTED):
            raise ValueError(f"Unsupported decision status: {new_status}")
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return "not_found", None
            if _status_value(transfer.status) != TransferStatus.PROPOSED.value:
                return "invalid_state", transfer
            effective_day = self._sim_day if current_sim_day is None else current_sim_day
            if (
                new_status == TransferStatus.APPROVED
                and transfer.expires_after_day is not None
                and effective_day > transfer.expires_after_day
            ):
                transfer.status = TransferStatus.EXPIRED
                return "expired", transfer
            transfer.status = new_status
            transfer.decided_by = approver
            transfer.decided_at = utc_now()
            transfer.decision_note = note
            return "ok", transfer

    def expire_stale_transfers(self, current_sim_day: int) -> int:
        with self._lock:
            count = 0
            for transfer in self.transfer_log.values():
                if (
                    _status_value(transfer.status) == TransferStatus.PROPOSED.value
                    and transfer.expires_after_day is not None
                    and current_sim_day > transfer.expires_after_day
                ):
                    transfer.status = TransferStatus.EXPIRED
                    count += 1
            return count

    def record_dispatch(
        self, transfer_id: str, shipped_qty: int
    ) -> tuple[str, Optional[TransferRecommendation]]:
        """Atomically record donor physical dispatch (idempotent on exact replay)."""
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return "not_found", None
            current = _status_value(transfer.status)
            if current in (TransferStatus.DISPATCHED.value, TransferStatus.CANCELLED.value):
                if transfer.shipped_qty is None:
                    return "invalid_state", transfer
                if transfer.shipped_qty == shipped_qty:
                    return "ok", transfer
                return "conflict", transfer
            if current != TransferStatus.APPROVED.value:
                return "invalid_state", transfer
            if shipped_qty < 0 or shipped_qty > transfer.quantity:
                return "exceeds_recommended", transfer
            transfer.shipped_qty = int(shipped_qty)
            transfer.dispatched_at = utc_now()
            if shipped_qty > 0:
                transfer.status = TransferStatus.DISPATCHED
            else:
                transfer.status = TransferStatus.CANCELLED
            return "ok", transfer

    def record_receipt(
        self, transfer_id: str, received_qty: Optional[int] = None
    ) -> tuple[str, Optional[TransferRecommendation]]:
        """Atomically record transfer receipt (quantity-aware with legacy NULL compatibility)."""
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return "not_found", None
            current = _status_value(transfer.status)
            if current == TransferStatus.RECEIVED.value:
                if (
                    transfer.shipped_qty is None
                    and transfer.received_qty is None
                    and received_qty is None
                ):
                    return "ok", transfer
                if received_qty is not None and transfer.received_qty == received_qty:
                    return "ok", transfer
                return "conflict", transfer
            if current != TransferStatus.DISPATCHED.value:
                return "invalid_state", transfer
            if transfer.shipped_qty is None:
                # Legacy DISPATCHED transfer without recorded shipped_qty: allow empty body only.
                if received_qty is not None:
                    return "invalid_state", transfer
                transfer.status = TransferStatus.RECEIVED
                transfer.received_at = utc_now()
                return "ok", transfer
            if received_qty is None:
                return "missing_received_qty", transfer
            if transfer.shipped_qty <= 0:
                return "invalid_state", transfer
            if received_qty < 0:
                return "invalid_received_qty", transfer
            transfer.received_qty = int(received_qty)
            transfer.received_at = utc_now()
            transfer.status = TransferStatus.RECEIVED
            return "ok", transfer

    def mark_received_status(self, transfer_id: str) -> str:
        return self.record_receipt(transfer_id, received_qty=None)[0]

    def mark_received(self, transfer_id: str) -> bool:
        return self.mark_received_status(transfer_id) == "ok"

    def recent_transfers(
        self, limit: int = 50, status: Optional[str] = None
    ) -> List[TransferRecommendation]:
        with self._lock:
            items = list(self.transfer_log.values())
            if status is not None:
                wanted = _status_value(status)
                items = [t for t in items if _status_value(t.status) == wanted]
            return items[-limit:][::-1]

    def transfers_for_store(
        self,
        store_id: str,
        *,
        direction: Optional[str] = None,
        limit: int = 50,
    ) -> List[TransferRecommendation]:
        if limit <= 0:
            return []
        if direction not in (None, "OUT", "IN"):
            raise ValueError(f"Unsupported transfer direction: {direction!r}")
        with self._lock:
            items = []
            for t in self.transfer_log.values():
                if direction == "OUT" and t.from_store_id != store_id:
                    continue
                if direction == "IN" and t.to_store_id != store_id:
                    continue
                if direction is None and store_id not in (t.from_store_id, t.to_store_id):
                    continue
                items.append(t)
            return items[-limit:][::-1]

    def delivery_states_for_store(self, store_id: str) -> List[StoreDeliveryState]:
        with self._lock:
            merged: Dict[tuple[str, str], Dict[str, object]] = {}
            for (tid, sid, stage_val), (did, offered_at) in self.delivery_offers.items():
                if sid != store_id:
                    continue
                merged[(tid, stage_val)] = {
                    "delivery_id": did,
                    "offered_at": offered_at,
                    "acknowledged_at": None,
                }
            for (tid, sid, stage_val), (did, acked_at) in self.delivery_acks.items():
                if sid != store_id:
                    continue
                existing = merged.get((tid, stage_val))
                if existing is not None:
                    # Only mark an offer acknowledged when delivery_id matches exactly.
                    if existing["delivery_id"] == did:
                        existing["acknowledged_at"] = acked_at
                else:
                    merged[(tid, stage_val)] = {
                        "delivery_id": did,
                        "offered_at": None,
                        "acknowledged_at": acked_at,
                    }
            return [
                StoreDeliveryState(
                    transfer_id=tid,
                    stage=DeliveryStage(stage_val),
                    delivery_id=str(data["delivery_id"]),
                    offered_at=data["offered_at"],  # type: ignore[arg-type]
                    acknowledged_at=data["acknowledged_at"],  # type: ignore[arg-type]
                )
                for (tid, stage_val), data in sorted(merged.items())
            ]

    def store_transfer_kpis(self, store_id: str) -> Dict[str, float]:
        with self._lock:
            pending_out = 0
            pending_in = 0
            cancelled_out = 0
            units_shipped_out = 0
            units_received_in = 0
            dispatch_shortfall_units = 0
            receipt_discrepancy_units = 0
            discrepancy_transfers_count = 0

            for t in self.transfer_log.values():
                status = _status_value(t.status)
                is_out = t.from_store_id == store_id
                is_in = t.to_store_id == store_id
                if not is_out and not is_in:
                    continue
                if is_out:
                    if status == TransferStatus.APPROVED.value:
                        pending_out += 1
                    elif status == TransferStatus.CANCELLED.value:
                        cancelled_out += 1
                    if t.shipped_qty is not None:
                        units_shipped_out += int(t.shipped_qty)
                        dispatch_shortfall_units += max(0, int(t.quantity) - int(t.shipped_qty))
                if is_in:
                    if (
                        status == TransferStatus.DISPATCHED.value
                        and t.shipped_qty is not None
                        and t.shipped_qty > 0
                    ):
                        pending_in += 1
                    if t.received_qty is not None:
                        units_received_in += int(t.received_qty)
                    if t.shipped_qty is not None and t.received_qty is not None:
                        receipt_discrepancy_units += abs(int(t.received_qty) - int(t.shipped_qty))
                if (
                    t.shipped_qty is not None
                    and t.received_qty is not None
                    and int(t.received_qty) != int(t.shipped_qty)
                ):
                    discrepancy_transfers_count += 1

            pending_acks = sum(
                1
                for key, (offer_did, _offered_at) in self.delivery_offers.items()
                if key[1] == store_id
                and ((ack := self.delivery_acks.get(key)) is None or ack[0] != offer_did)
            )
            return {
                "pending_outgoing_dispatch": float(pending_out),
                "pending_incoming_receipt": float(pending_in),
                "cancelled_outgoing_count": float(cancelled_out),
                "units_shipped_out": float(units_shipped_out),
                "units_received_in": float(units_received_in),
                "dispatch_shortfall_units": float(dispatch_shortfall_units),
                "receipt_discrepancy_units": float(receipt_discrepancy_units),
                "discrepancy_transfers_count": float(discrepancy_transfers_count),
                "pending_delivery_acks_count": float(pending_acks),
            }

    def current_alerts(self) -> List[Alert]:
        with self._lock:
            return list(self._last_result.alerts) if self._last_result else []

    # -------------------------------------------------------------------- KPI
    def kpis(self) -> Dict[str, float]:
        with self._lock:
            metrics = self.all_metrics()
            transfer_items = list(self.transfer_log.values())
            executed = [t for t in transfer_items if _status_value(t.status) in _EXECUTED_STATUSES]

            total_units = sum(m.available for m in metrics)
            shortages = sum(1 for m in metrics if m.status.value == "SHORTAGE")
            excesses = sum(1 for m in metrics if m.status.value == "EXCESS")
            covers = [m.days_of_cover for m in metrics if m.days_of_cover < 900]

            result = {
                "sim_day": float(self._sim_day),
                "stores_reporting": float(len(self.latest_state)),
                "sku_lines": float(len(metrics)),
                "total_units_on_hand": float(total_units),
                "shortage_lines": float(shortages),
                "excess_lines": float(excesses),
                "avg_days_of_cover": round(sum(covers) / len(covers), 2) if covers else 0.0,
                "transfers_recommended": float(len(transfer_items)),
                "units_transferred": float(sum(t.quantity for t in executed)),
                "transfer_cost": round(sum(t.transfer_cost for t in executed), 2),
                "expected_benefit": round(sum(t.expected_benefit for t in executed), 2),
                "net_benefit": round(sum(t.net_benefit for t in executed), 2),
                "units_lost_to_stockouts": float(self._total_units_lost),
            }
            result.update(_compute_approval_kpis(transfer_items))
            pending_acks = sum(
                1
                for key, (offer_did, _offered_at) in self.delivery_offers.items()
                if (ack := self.delivery_acks.get(key)) is None or ack[0] != offer_did
            )
            result.update(_compute_accounting_kpis(transfer_items, pending_acks))
            return result

    # ------------------------------------------------------------------ health
    def store_last_seen(self) -> Dict[str, tuple[int, datetime]]:
        with self._lock:
            out: Dict[str, tuple[int, datetime]] = {}
            for sid, state_update in self.latest_state.items():
                seen_at = self.last_seen_at.get(sid, state_update.sent_at)
                if seen_at.tzinfo is None:
                    seen_at = seen_at.replace(tzinfo=timezone.utc)
                out[sid] = (state_update.sim_day, seen_at)
            return out

    def pending_approvals_count(self) -> int:
        with self._lock:
            return sum(
                1
                for t in self.transfer_log.values()
                if _status_value(t.status) == TransferStatus.PROPOSED.value
            )

    def database_health(self) -> tuple[str, bool]:
        return "memory", True

    # ------------------------------------------------------------------ sales
    def upsert_sales(self, store_id: str, events: List[SalesEvent]) -> int:
        with self._lock:
            for event in events:
                self._sales[(store_id, event.product_id, event.sale_date)] = event
            return len(events)

    def get_sales_history(
        self, store_id: str, product_id: str, limit: int = 365
    ) -> List[SalesEvent]:
        with self._lock:
            matched = [
                ev
                for (sid, pid, _), ev in self._sales.items()
                if sid == store_id and pid == product_id
            ]
            matched.sort(key=lambda ev: ev.sale_date)
            if limit > 0:
                matched = matched[-limit:]
            return matched

    # --------------------------------------------------------------- lifecycle
    def reset(self) -> None:
        with self._lock:
            self.latest_state.clear()
            self.latest_metrics.clear()
            self.latest_metrics_day.clear()
            self.metrics_by_day.clear()
            self.last_seen_at.clear()
            self.transfer_log.clear()
            self.delivery_offers.clear()
            self.delivery_acks.clear()
            self._last_result = None
            self._last_coordinated_day = -1
            self._sim_day = 0
            self._total_units_lost = 0
            self.units_lost_by_store.clear()
            self._sales.clear()

    def close(self) -> None:
        return None


# Backwards-compatible alias for existing imports (e.g. tests/test_validation.py).
StateStore = InMemoryStateStore


class SqlStateStore:
    """
    SQLAlchemy 2.0 Core state store (SQLite locally, PostgreSQL hosted).

    * Process uptime (``started_at``) stays process-local.
    * All durable state mutations execute in explicit single transactions.
    * ``delivery_log`` PK ``(transfer_id, store_id)`` uses atomic
      ``INSERT ... ON CONFLICT DO NOTHING RETURNING`` so neither restarts nor
      concurrent threads/workers can deliver a transfer twice to the same store.
    * ``transfers.seq`` preserves exact insertion order independently of
      timestamp resolution.
    """

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._dialect = engine.dialect.name
        self._lock = threading.RLock()
        self._started_at: datetime = utc_now()
        self._ensure_runtime_row()

    # ---------------------------------------------------------------- helpers
    def _insert_for(self, table):
        if self._dialect == "postgresql":
            return pg_insert(table)
        return sqlite_insert(table)

    def _ensure_runtime_row(self, conn=None) -> None:
        stmt = (
            self._insert_for(cloud_runtime)
            .values(
                id=1,
                sim_day=0,
                last_coordinated_day=-1,
                total_units_lost=0,
                units_lost_by_store_json="{}",
                updated_at=utc_now().isoformat(),
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )
        if conn is not None:
            conn.execute(stmt)
            return
        with self._lock:
            with self._engine.begin() as tx:
                tx.execute(stmt)

    def _load_runtime_row(self, conn, *, for_update: bool = False):
        self._ensure_runtime_row(conn)
        stmt = select(cloud_runtime).where(cloud_runtime.c.id == 1)
        if for_update and self._dialect == "postgresql":
            stmt = stmt.with_for_update()
        return conn.execute(stmt).mappings().one()

    @staticmethod
    def _hydrate_transfer(row) -> TransferRecommendation:
        payload_json = row["payload"]
        # Normalize legacy pre-Phase-8 serialized PENDING status before strict enum validation.
        if '"PENDING"' in payload_json:
            parsed = json.loads(payload_json)
            if isinstance(parsed, dict) and parsed.get("status") == "PENDING":
                parsed["status"] = TransferStatus.APPROVED.value
                payload_json = json.dumps(parsed)
        rec = TransferRecommendation.model_validate_json(payload_json)
        # Keep indexed DB columns authoritative over the serialized JSON copy.
        rec.status = TransferStatus(str(row["status"]))
        if "decided_by" in row:
            rec.decided_by = row["decided_by"]
        if "decided_at" in row:
            rec.decided_at = datetime.fromisoformat(row["decided_at"]) if row["decided_at"] else None
        if "decision_note" in row:
            rec.decision_note = row["decision_note"]
        if "expires_after_day" in row:
            rec.expires_after_day = row["expires_after_day"]
        if "shipped_qty" in row:
            rec.shipped_qty = row["shipped_qty"]
        if "dispatched_at" in row:
            rec.dispatched_at = (
                datetime.fromisoformat(row["dispatched_at"]) if row["dispatched_at"] else None
            )
        if "received_qty" in row:
            rec.received_qty = row["received_qty"]
        if "received_at" in row:
            rec.received_at = (
                datetime.fromisoformat(row["received_at"]) if row["received_at"] else None
            )
        return rec

    @staticmethod
    def _transfer_select_columns():
        return (
            transfers.c.transfer_id,
            transfers.c.status,
            transfers.c.decided_by,
            transfers.c.decided_at,
            transfers.c.decision_note,
            transfers.c.expires_after_day,
            transfers.c.shipped_qty,
            transfers.c.dispatched_at,
            transfers.c.received_qty,
            transfers.c.received_at,
            transfers.c.payload,
        )

    def _load_all_metrics(self, conn) -> List[ProductMetrics]:
        rows = conn.execute(
            select(store_metrics.c.payload).order_by(store_metrics.c.store_id.asc())
        ).scalars()
        out: List[ProductMetrics] = []
        for raw in rows:
            for item in json.loads(raw):
                out.append(ProductMetrics.model_validate(item))
        return out

    def _all_stores_reported_day(self, conn, expected_stores: List[str], day: int) -> bool:
        expected = list(dict.fromkeys(expected_stores))
        if not expected:
            return True
        found = set(
            conn.execute(
                select(store_metrics_by_day.c.store_id)
                .where(store_metrics_by_day.c.sim_day == int(day))
                .where(store_metrics_by_day.c.store_id.in_(expected))
            ).scalars()
        )
        return len(found) == len(expected)

    def _load_metrics_for_day(
        self, conn, expected_stores: List[str], day: int
    ) -> List[ProductMetrics]:
        expected = sorted(dict.fromkeys(expected_stores))
        if not expected:
            return []
        rows = conn.execute(
            select(store_metrics_by_day.c.payload)
            .where(store_metrics_by_day.c.sim_day == int(day))
            .where(store_metrics_by_day.c.store_id.in_(expected))
            .order_by(store_metrics_by_day.c.store_id.asc())
        ).scalars()
        out: List[ProductMetrics] = []
        for raw in rows:
            for item in json.loads(raw):
                out.append(ProductMetrics.model_validate(item))
        return out

    def _load_last_result(self, conn) -> Optional[CoordinationResult]:
        run_row = conn.execute(
            select(coordination_runs)
            .order_by(coordination_runs.c.run_id.desc())
            .limit(1)
        ).mappings().first()
        if run_row is None:
            return None

        transfer_ids: List[str] = json.loads(run_row["transfer_ids_json"])
        hydrated_transfers: List[TransferRecommendation] = []
        if transfer_ids:
            t_rows = conn.execute(
                select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id.in_(transfer_ids)
                )
            ).mappings().all()
            by_id = {row["transfer_id"]: self._hydrate_transfer(row) for row in t_rows}
            hydrated_transfers = [by_id[tid] for tid in transfer_ids if tid in by_id]

        alerts = [Alert.model_validate(a) for a in json.loads(run_row["alerts_json"])]
        rejected = json.loads(run_row["rejected_json"])
        return CoordinationResult(
            generated_at=datetime.fromisoformat(run_row["generated_at"]),
            sim_day=run_row["sim_day"],
            metrics=self._load_all_metrics(conn),
            transfers=hydrated_transfers,
            alerts=alerts,
            rejected=rejected,
        )

    def _write_result(self, conn, result: CoordinationResult) -> None:
        transfer_ids: List[str] = []
        for transfer in result.transfers:
            transfer_ids.append(transfer.transfer_id)
            stmt = (
                self._insert_for(transfers)
                .values(
                    transfer_id=transfer.transfer_id,
                    sim_day=transfer.sim_day,
                    created_at=transfer.created_at.isoformat(),
                    from_store_id=transfer.from_store_id,
                    to_store_id=transfer.to_store_id,
                    product_id=transfer.product_id,
                    quantity=transfer.quantity,
                    expected_benefit=transfer.expected_benefit,
                    transfer_cost=transfer.transfer_cost,
                    net_benefit=transfer.net_benefit,
                    status=_status_value(transfer.status),
                    decided_by=transfer.decided_by,
                    decided_at=transfer.decided_at.isoformat() if transfer.decided_at else None,
                    decision_note=transfer.decision_note,
                    expires_after_day=transfer.expires_after_day,
                    shipped_qty=transfer.shipped_qty,
                    dispatched_at=(
                        transfer.dispatched_at.isoformat() if transfer.dispatched_at else None
                    ),
                    received_qty=transfer.received_qty,
                    received_at=(
                        transfer.received_at.isoformat() if transfer.received_at else None
                    ),
                    payload=transfer.model_dump_json(),
                )
                # Never silently overwrite an existing transfer audit record.
                .on_conflict_do_nothing(index_elements=["transfer_id"])
            )
            conn.execute(stmt)

        conn.execute(
            coordination_runs.insert().values(
                sim_day=result.sim_day,
                generated_at=result.generated_at.isoformat(),
                transfer_ids_json=json.dumps(transfer_ids),
                alerts_json=json.dumps([a.model_dump(mode="json") for a in result.alerts]),
                rejected_json=json.dumps(result.rejected, default=str),
            )
        )

        runtime = self._load_runtime_row(conn, for_update=True)
        conn.execute(
            sa_update(cloud_runtime)
            .where(cloud_runtime.c.id == 1)
            .values(
                last_coordinated_day=result.sim_day,
                sim_day=max(runtime["sim_day"], result.sim_day),
                updated_at=utc_now().isoformat(),
            )
        )

    # ------------------------------------------------------------- properties
    @property
    def started_at(self) -> datetime:
        return self._started_at

    @property
    def sim_day(self) -> int:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(cloud_runtime.c.sim_day).where(cloud_runtime.c.id == 1)
            ).first()
            return int(row[0]) if row else 0

    @property
    def last_coordinated_day(self) -> int:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(cloud_runtime.c.last_coordinated_day).where(cloud_runtime.c.id == 1)
            ).first()
            return int(row[0]) if row else -1

    @property
    def last_result(self) -> Optional[CoordinationResult]:
        with self._engine.connect() as conn:
            return self._load_last_result(conn)

    @property
    def total_units_lost(self) -> int:
        with self._engine.connect() as conn:
            row = conn.execute(
                select(cloud_runtime.c.total_units_lost).where(cloud_runtime.c.id == 1)
            ).first()
            return int(row[0]) if row else 0

    # ------------------------------------------------------------------ state
    def record_state(self, update: StoreStateUpdate) -> None:
        now_iso = utc_now().isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                runtime = self._load_runtime_row(conn, for_update=True)
                prev_stmt = select(store_state.c.sim_day).where(
                    store_state.c.store_id == update.store_id
                )
                if self._dialect == "postgresql":
                    prev_stmt = prev_stmt.with_for_update()
                previous_day = conn.execute(prev_stmt).scalar_one_or_none()

                upsert_stmt = self._insert_for(store_state).values(
                    store_id=update.store_id,
                    sim_day=update.sim_day,
                    as_of_date=update.as_of_date.isoformat(),
                    received_at=now_iso,
                    payload=update.model_dump_json(),
                )
                upsert_stmt = upsert_stmt.on_conflict_do_update(
                    index_elements=["store_id"],
                    set_={
                        "sim_day": upsert_stmt.excluded.sim_day,
                        "as_of_date": upsert_stmt.excluded.as_of_date,
                        "received_at": upsert_stmt.excluded.received_at,
                        "payload": upsert_stmt.excluded.payload,
                    },
                )
                conn.execute(upsert_stmt)

                new_sim_day = max(int(runtime["sim_day"]), update.sim_day)
                total_lost = int(runtime["total_units_lost"])
                by_store: Dict[str, int] = json.loads(runtime["units_lost_by_store_json"])

                # Only count losses from a genuinely new tick, never a re-post.
                if previous_day is None or update.sim_day > int(previous_day):
                    lost = sum(p.units_lost_yesterday for p in update.products)
                    total_lost += lost
                    by_store[update.store_id] = by_store.get(update.store_id, 0) + lost

                conn.execute(
                    sa_update(cloud_runtime)
                    .where(cloud_runtime.c.id == 1)
                    .values(
                        sim_day=new_sim_day,
                        total_units_lost=total_lost,
                        units_lost_by_store_json=json.dumps(by_store),
                        updated_at=now_iso,
                    )
                )

    def get_state(self, store_id: str) -> Optional[StoreStateUpdate]:
        with self._engine.connect() as conn:
            raw = conn.execute(
                select(store_state.c.payload).where(store_state.c.store_id == store_id)
            ).scalar_one_or_none()
            if raw is None:
                return None
            return StoreStateUpdate.model_validate_json(raw)

    def record_metrics(
        self,
        store_id: str,
        metrics: List[ProductMetrics],
        sim_day: Optional[int] = None,
    ) -> None:
        if sim_day is not None:
            if isinstance(sim_day, bool):
                raise ValueError("sim_day must be an integer, not bool")
            explicit_day: Optional[int] = int(sim_day)
            if explicit_day < 0:
                raise ValueError(f"sim_day must be >= 0, got {explicit_day}")
        else:
            explicit_day = None

        now_iso = utc_now().isoformat()
        payload = json.dumps([m.model_dump(mode="json") for m in metrics])
        with self._lock:
            with self._engine.begin() as conn:
                if explicit_day is None:
                    row_day = conn.execute(
                        select(store_state.c.sim_day).where(store_state.c.store_id == store_id)
                    ).scalar_one_or_none()
                    if row_day is None:
                        raise ValueError(
                            f"Cannot record metrics for store '{store_id}' without sim_day or prior store state"
                        )
                    effective_day = int(row_day)
                    if effective_day < 0:
                        raise ValueError(f"sim_day must be >= 0, got {effective_day}")
                else:
                    effective_day = explicit_day

                history_stmt = self._insert_for(store_metrics_by_day).values(
                    store_id=store_id,
                    sim_day=effective_day,
                    updated_at=now_iso,
                    payload=payload,
                )
                history_stmt = history_stmt.on_conflict_do_update(
                    index_elements=["store_id", "sim_day"],
                    set_={
                        "updated_at": history_stmt.excluded.updated_at,
                        "payload": history_stmt.excluded.payload,
                    },
                )
                conn.execute(history_stmt)

                latest_stmt = self._insert_for(store_metrics).values(
                    store_id=store_id,
                    sim_day=effective_day,
                    updated_at=now_iso,
                    payload=payload,
                )
                latest_stmt = latest_stmt.on_conflict_do_update(
                    index_elements=["store_id"],
                    set_={
                        "sim_day": latest_stmt.excluded.sim_day,
                        "updated_at": latest_stmt.excluded.updated_at,
                        "payload": latest_stmt.excluded.payload,
                    },
                    where=store_metrics.c.sim_day <= latest_stmt.excluded.sim_day,
                )
                conn.execute(latest_stmt)

    def all_metrics(self) -> List[ProductMetrics]:
        with self._engine.connect() as conn:
            return self._load_all_metrics(conn)

    def metrics_for_store(self, store_id: str) -> List[ProductMetrics]:
        with self._engine.connect() as conn:
            raw = conn.execute(
                select(store_metrics.c.payload).where(store_metrics.c.store_id == store_id)
            ).scalar_one_or_none()
            if raw is None:
                return []
            return [ProductMetrics.model_validate(item) for item in json.loads(raw)]

    def alerts_for_store(self, store_id: str) -> List[Alert]:
        return [a for a in self.current_alerts() if a.store_id == store_id]

    def stores_reporting(self) -> List[str]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(store_state.c.store_id).order_by(store_state.c.store_id.asc())
            ).scalars()
            return list(rows)

    def all_stores_reported_day(self, expected_stores: List[str], day: int) -> bool:
        with self._engine.connect() as conn:
            return self._all_stores_reported_day(conn, expected_stores, day)

    # -------------------------------------------------------------- transfers
    def register_result(self, result: CoordinationResult) -> None:
        with self._lock:
            with self._engine.begin() as conn:
                self._write_result(conn, result)

    def coordinate_once(
        self,
        sim_day: int,
        expected_stores: List[str],
        coordinate_fn: Callable[[List[ProductMetrics]], CoordinationResult],
    ) -> Optional[CoordinationResult]:
        with self._lock:
            with self._engine.begin() as conn:
                if self._dialect == "postgresql":
                    conn.execute(
                        text("SELECT pg_advisory_xact_lock(:lock_key)"),
                        {"lock_key": _COORD_ADVISORY_LOCK_KEY},
                    )
                runtime = self._load_runtime_row(conn, for_update=True)
                if int(runtime["last_coordinated_day"]) >= sim_day:
                    return self._load_last_result(conn)
                if not self._all_stores_reported_day(conn, expected_stores, sim_day):
                    return None
                metrics = self._load_metrics_for_day(conn, expected_stores, sim_day)
                result = coordinate_fn(metrics)
                self._write_result(conn, result)
                return result

    def _pending_deliveries_query(self, store_id: str):
        donor_unacked = (
            (transfers.c.status == TransferStatus.APPROVED.value)
            & (transfers.c.from_store_id == store_id)
            & (
                ~select(1)
                .select_from(delivery_acknowledgements)
                .where(
                    (delivery_acknowledgements.c.transfer_id == transfers.c.transfer_id)
                    & (delivery_acknowledgements.c.store_id == store_id)
                    & (delivery_acknowledgements.c.stage == DeliveryStage.DONOR_OUT.value)
                )
                .exists()
            )
        )
        receiver_unacked = (
            (transfers.c.status == TransferStatus.DISPATCHED.value)
            & (transfers.c.to_store_id == store_id)
            & (transfers.c.shipped_qty.is_not(None))
            & (transfers.c.shipped_qty > 0)
            & (
                ~select(1)
                .select_from(delivery_acknowledgements)
                .where(
                    (delivery_acknowledgements.c.transfer_id == transfers.c.transfer_id)
                    & (delivery_acknowledgements.c.store_id == store_id)
                    & (delivery_acknowledgements.c.stage == DeliveryStage.RECEIVER_IN.value)
                )
                .exists()
            )
        )
        return (
            select(*self._transfer_select_columns())
            .where(donor_unacked | receiver_unacked)
            .order_by(transfers.c.seq.asc())
        )

    def _rows_to_pending_deliveries(
        self, rows, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]:
        out: List[tuple[TransferRecommendation, DeliveryStage, str]] = []
        for row in rows:
            rec = self._hydrate_transfer(row)
            stage = (
                DeliveryStage.DONOR_OUT
                if rec.status == TransferStatus.APPROVED
                else DeliveryStage.RECEIVER_IN
            )
            out.append((rec, stage, make_delivery_id(rec.transfer_id, store_id, stage)))
        return out

    def pending_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]:
        """
        Return unacknowledged eligible deliveries for ``store_id`` without consuming them.

        Reads ONLY ``delivery_acknowledgements`` (never legacy ``delivery_log``), so a
        lost HTTP response or edge crash safely redelivers on the next poll until the
        edge explicitly acknowledges durable local application.
        """
        with self._engine.connect() as conn:
            rows = conn.execute(self._pending_deliveries_query(store_id)).mappings().all()
            return self._rows_to_pending_deliveries(rows, store_id)

    def issue_deliveries_for(
        self, store_id: str
    ) -> List[tuple[TransferRecommendation, DeliveryStage, str]]:
        """
        Atomically lock eligible unacked transfer rows, record conflict-safe offers, and return them.

        Lock order matches ``acknowledge_delivery``, ``record_dispatch``, and ``record_receipt``
        (``transfers`` rows in ascending ``seq`` order first), with no global PostgreSQL lock.
        On PostgreSQL, ``FOR UPDATE`` re-checks row eligibility under READ COMMITTED so a
        concurrent dispatch/receipt transition cannot produce a stale offer.
        """
        now_iso = utc_now().isoformat()
        lock_ctx = self._lock if self._dialect == "sqlite" else nullcontext()
        with lock_ctx:
            with self._engine.begin() as conn:
                stmt = self._pending_deliveries_query(store_id)
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                rows = conn.execute(stmt).mappings().all()
                items = self._rows_to_pending_deliveries(rows, store_id)
                if items:
                    offer_stmt = (
                        self._insert_for(delivery_offers)
                        .values(
                            [
                                {
                                    "transfer_id": rec.transfer_id,
                                    "store_id": store_id,
                                    "stage": stage.value,
                                    "delivery_id": delivery_id,
                                    "offered_at": now_iso,
                                }
                                for rec, stage, delivery_id in items
                            ]
                        )
                        .on_conflict_do_nothing(
                            index_elements=["transfer_id", "store_id", "stage"]
                        )
                    )
                    conn.execute(offer_stmt)
                return items

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """Return unacknowledged eligible transfers for ``store_id`` without marking delivered."""
        return [rec for rec, _stage, _did in self.pending_deliveries_for(store_id)]

    def acknowledge_delivery(
        self,
        transfer_id: str,
        store_id: str,
        stage: DeliveryStage | str,
        delivery_id: str,
    ) -> tuple[str, Optional[DeliveryAckResponse]]:
        """Atomically and idempotently record edge acknowledgement of a transfer delivery."""
        try:
            stage_enum = stage if isinstance(stage, DeliveryStage) else DeliveryStage(str(stage))
        except ValueError:
            return "invalid_stage", None

        expected_id = make_delivery_id(transfer_id, store_id, stage_enum)
        lock_ctx = self._lock if self._dialect == "sqlite" else nullcontext()
        with lock_ctx:
            with self._engine.begin() as conn:
                stmt = select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id == transfer_id
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return "not_found", None
                rec = self._hydrate_transfer(row)
                intended_store = (
                    rec.from_store_id
                    if stage_enum == DeliveryStage.DONOR_OUT
                    else rec.to_store_id
                )
                if store_id != intended_store:
                    return "unauthorized", None
                if delivery_id != expected_id:
                    return "conflict", None

                existing_stmt = select(
                    delivery_acknowledgements.c.delivery_id,
                    delivery_acknowledgements.c.acknowledged_at,
                ).where(
                    (delivery_acknowledgements.c.transfer_id == transfer_id)
                    & (delivery_acknowledgements.c.store_id == store_id)
                    & (delivery_acknowledgements.c.stage == stage_enum.value)
                )
                existing = conn.execute(existing_stmt).mappings().first()
                if existing is not None:
                    if existing["delivery_id"] == delivery_id:
                        return (
                            "ok",
                            DeliveryAckResponse(
                                transfer_id=transfer_id,
                                store_id=store_id,
                                stage=stage_enum,
                                delivery_id=str(existing["delivery_id"]),
                                acknowledged_at=datetime.fromisoformat(str(existing["acknowledged_at"])),
                            ),
                        )
                    return "conflict", None

                offer_did = conn.execute(
                    select(delivery_offers.c.delivery_id).where(
                        (delivery_offers.c.transfer_id == transfer_id)
                        & (delivery_offers.c.store_id == store_id)
                        & (delivery_offers.c.stage == stage_enum.value)
                    )
                ).scalar_one_or_none()
                has_matching_offer = offer_did == delivery_id
                if not _is_eligible_for_ack(
                    rec, stage_enum, has_matching_offer=has_matching_offer
                ):
                    return "invalid_state", None

                now_dt = utc_now()
                insert_stmt = (
                    self._insert_for(delivery_acknowledgements)
                    .values(
                        transfer_id=transfer_id,
                        store_id=store_id,
                        stage=stage_enum.value,
                        delivery_id=delivery_id,
                        acknowledged_at=now_dt.isoformat(),
                    )
                    .on_conflict_do_nothing(index_elements=["transfer_id", "store_id", "stage"])
                    .returning(delivery_acknowledgements.c.acknowledged_at)
                )
                inserted_ts = conn.execute(insert_stmt).scalar_one_or_none()
                if inserted_ts is not None:
                    return (
                        "ok",
                        DeliveryAckResponse(
                            transfer_id=transfer_id,
                            store_id=store_id,
                            stage=stage_enum,
                            delivery_id=delivery_id,
                            acknowledged_at=datetime.fromisoformat(str(inserted_ts)),
                        ),
                    )
                winner = conn.execute(existing_stmt).mappings().first()
                if winner is not None and winner["delivery_id"] == delivery_id:
                    return (
                        "ok",
                        DeliveryAckResponse(
                            transfer_id=transfer_id,
                            store_id=store_id,
                            stage=stage_enum,
                            delivery_id=str(winner["delivery_id"]),
                            acknowledged_at=datetime.fromisoformat(str(winner["acknowledged_at"])),
                        ),
                    )
                return "conflict", None

    def get_transfer(self, transfer_id: str) -> Optional[TransferRecommendation]:
        with self._engine.connect() as conn:
            row = (
                conn.execute(
                    select(*self._transfer_select_columns()).where(
                        transfers.c.transfer_id == transfer_id
                    )
                )
                .mappings()
                .first()
            )
            if row is None:
                return None
            return self._hydrate_transfer(row)

    def record_decision(
        self,
        transfer_id: str,
        new_status: TransferStatus,
        *,
        approver: str,
        note: Optional[str] = None,
        current_sim_day: Optional[int] = None,
    ) -> tuple[str, Optional[TransferRecommendation]]:
        """Atomically approve or reject a PROPOSED transfer (guarding double-decisions)."""
        if new_status not in (TransferStatus.APPROVED, TransferStatus.REJECTED):
            raise ValueError(f"Unsupported decision status: {new_status}")
        now_dt = utc_now()
        now_iso = now_dt.isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                stmt = select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id == transfer_id
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return "not_found", None
                rec = self._hydrate_transfer(row)
                if rec.status != TransferStatus.PROPOSED:
                    return "invalid_state", rec

                if current_sim_day is None:
                    runtime = self._load_runtime_row(conn)
                    effective_day = int(runtime["sim_day"])
                else:
                    effective_day = int(current_sim_day)

                if (
                    new_status == TransferStatus.APPROVED
                    and rec.expires_after_day is not None
                    and effective_day > rec.expires_after_day
                ):
                    rec.status = TransferStatus.EXPIRED
                    conn.execute(
                        sa_update(transfers)
                        .where(transfers.c.transfer_id == transfer_id)
                        .where(transfers.c.status == TransferStatus.PROPOSED.value)
                        .values(
                            status=TransferStatus.EXPIRED.value,
                            payload=rec.model_dump_json(),
                        )
                    )
                    return "expired", rec

                rec.status = new_status
                rec.decided_by = approver
                rec.decided_at = now_dt
                rec.decision_note = note
                result = conn.execute(
                    sa_update(transfers)
                    .where(transfers.c.transfer_id == transfer_id)
                    .where(transfers.c.status == TransferStatus.PROPOSED.value)
                    .values(
                        status=new_status.value,
                        decided_by=approver,
                        decided_at=now_iso,
                        decision_note=note,
                        payload=rec.model_dump_json(),
                    )
                )
                if result.rowcount != 1:
                    latest = conn.execute(stmt).mappings().first()
                    return "invalid_state", self._hydrate_transfer(latest) if latest else None
                return "ok", rec

    def expire_stale_transfers(self, current_sim_day: int) -> int:
        """Transition expired PROPOSED transfers to EXPIRED atomically."""
        with self._lock:
            with self._engine.begin() as conn:
                stmt = (
                    select(*self._transfer_select_columns())
                    .where(transfers.c.status == TransferStatus.PROPOSED.value)
                    .where(transfers.c.expires_after_day.is_not(None))
                    .where(transfers.c.expires_after_day < int(current_sim_day))
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                rows = conn.execute(stmt).mappings().all()
                count = 0
                for row in rows:
                    rec = self._hydrate_transfer(row)
                    rec.status = TransferStatus.EXPIRED
                    res = conn.execute(
                        sa_update(transfers)
                        .where(transfers.c.transfer_id == rec.transfer_id)
                        .where(transfers.c.status == TransferStatus.PROPOSED.value)
                        .values(
                            status=TransferStatus.EXPIRED.value,
                            payload=rec.model_dump_json(),
                        )
                    )
                    if res.rowcount == 1:
                        count += 1
                return count

    def record_dispatch(
        self, transfer_id: str, shipped_qty: int
    ) -> tuple[str, Optional[TransferRecommendation]]:
        """Atomically record donor physical dispatch (idempotent on exact replay)."""
        with self._lock:
            with self._engine.begin() as conn:
                stmt = select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id == transfer_id
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return "not_found", None
                rec = self._hydrate_transfer(row)
                current = _status_value(rec.status)
                if current in (TransferStatus.DISPATCHED.value, TransferStatus.CANCELLED.value):
                    if rec.shipped_qty is None:
                        return "invalid_state", rec
                    if rec.shipped_qty == shipped_qty:
                        return "ok", rec
                    return "conflict", rec
                if current != TransferStatus.APPROVED.value:
                    return "invalid_state", rec
                if shipped_qty < 0 or shipped_qty > rec.quantity:
                    return "exceeds_recommended", rec
                now_dt = utc_now()
                new_status = (
                    TransferStatus.DISPATCHED if shipped_qty > 0 else TransferStatus.CANCELLED
                )
                rec.shipped_qty = int(shipped_qty)
                rec.dispatched_at = now_dt
                rec.status = new_status
                res = conn.execute(
                    sa_update(transfers)
                    .where(transfers.c.transfer_id == transfer_id)
                    .where(transfers.c.status == TransferStatus.APPROVED.value)
                    .values(
                        status=new_status.value,
                        shipped_qty=int(shipped_qty),
                        dispatched_at=now_dt.isoformat(),
                        payload=rec.model_dump_json(),
                    )
                )
                if res.rowcount != 1:
                    latest = conn.execute(stmt).mappings().first()
                    if latest is None:
                        return "not_found", None
                    latest_rec = self._hydrate_transfer(latest)
                    if (
                        latest_rec.shipped_qty == shipped_qty
                        and latest_rec.status in (TransferStatus.DISPATCHED, TransferStatus.CANCELLED)
                    ):
                        return "ok", latest_rec
                    return "conflict", latest_rec
                return "ok", rec

    def record_receipt(
        self, transfer_id: str, received_qty: Optional[int] = None
    ) -> tuple[str, Optional[TransferRecommendation]]:
        """Atomically record transfer receipt (quantity-aware with legacy NULL compatibility)."""
        with self._lock:
            with self._engine.begin() as conn:
                stmt = select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id == transfer_id
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return "not_found", None
                rec = self._hydrate_transfer(row)
                current = _status_value(rec.status)
                if current == TransferStatus.RECEIVED.value:
                    if rec.shipped_qty is None and rec.received_qty is None and received_qty is None:
                        return "ok", rec
                    if received_qty is not None and rec.received_qty == received_qty:
                        return "ok", rec
                    return "conflict", rec
                if current != TransferStatus.DISPATCHED.value:
                    return "invalid_state", rec
                now_dt = utc_now()
                if rec.shipped_qty is None:
                    # Legacy DISPATCHED transfer without recorded shipped_qty: empty body only.
                    if received_qty is not None:
                        return "invalid_state", rec
                    rec.status = TransferStatus.RECEIVED
                    rec.received_at = now_dt
                    res = conn.execute(
                        sa_update(transfers)
                        .where(transfers.c.transfer_id == transfer_id)
                        .where(transfers.c.status == TransferStatus.DISPATCHED.value)
                        .values(
                            status=TransferStatus.RECEIVED.value,
                            received_at=now_dt.isoformat(),
                            payload=rec.model_dump_json(),
                        )
                    )
                    if res.rowcount != 1:
                        latest = conn.execute(stmt).mappings().first()
                        if latest is None:
                            return "not_found", None
                        latest_rec = self._hydrate_transfer(latest)
                        if (
                            latest_rec.status == TransferStatus.RECEIVED
                            and latest_rec.shipped_qty is None
                            and latest_rec.received_qty is None
                        ):
                            return "ok", latest_rec
                        return "conflict", latest_rec
                    return "ok", rec
                if received_qty is None:
                    return "missing_received_qty", rec
                if rec.shipped_qty <= 0:
                    return "invalid_state", rec
                if received_qty < 0:
                    return "invalid_received_qty", rec
                rec.received_qty = int(received_qty)
                rec.received_at = now_dt
                rec.status = TransferStatus.RECEIVED
                res = conn.execute(
                    sa_update(transfers)
                    .where(transfers.c.transfer_id == transfer_id)
                    .where(transfers.c.status == TransferStatus.DISPATCHED.value)
                    .values(
                        status=TransferStatus.RECEIVED.value,
                        received_qty=int(received_qty),
                        received_at=now_dt.isoformat(),
                        payload=rec.model_dump_json(),
                    )
                )
                if res.rowcount != 1:
                    latest = conn.execute(stmt).mappings().first()
                    if latest is None:
                        return "not_found", None
                    latest_rec = self._hydrate_transfer(latest)
                    if latest_rec.status == TransferStatus.RECEIVED and latest_rec.received_qty == received_qty:
                        return "ok", latest_rec
                    return "conflict", latest_rec
                return "ok", rec

    def mark_received_status(self, transfer_id: str) -> str:
        return self.record_receipt(transfer_id, received_qty=None)[0]

    def mark_received(self, transfer_id: str) -> bool:
        return self.mark_received_status(transfer_id) == "ok"

    def recent_transfers(
        self, limit: int = 50, status: Optional[str] = None
    ) -> List[TransferRecommendation]:
        with self._engine.connect() as conn:
            stmt = select(*self._transfer_select_columns()).order_by(transfers.c.seq.desc())
            if status is not None:
                stmt = stmt.where(transfers.c.status == _status_value(status))
            if limit > 0:
                stmt = stmt.limit(limit)
            rows = conn.execute(stmt).mappings().all()
            return [self._hydrate_transfer(r) for r in rows]

    def transfers_for_store(
        self,
        store_id: str,
        *,
        direction: Optional[str] = None,
        limit: int = 50,
    ) -> List[TransferRecommendation]:
        if limit <= 0:
            return []
        if direction not in (None, "OUT", "IN"):
            raise ValueError(f"Unsupported transfer direction: {direction!r}")
        with self._engine.connect() as conn:
            stmt = select(*self._transfer_select_columns()).order_by(transfers.c.seq.desc())
            if direction == "OUT":
                stmt = stmt.where(transfers.c.from_store_id == store_id)
            elif direction == "IN":
                stmt = stmt.where(transfers.c.to_store_id == store_id)
            else:
                stmt = stmt.where(
                    (transfers.c.from_store_id == store_id)
                    | (transfers.c.to_store_id == store_id)
                )
            stmt = stmt.limit(limit)
            rows = conn.execute(stmt).mappings().all()
            return [self._hydrate_transfer(r) for r in rows]

    def delivery_states_for_store(self, store_id: str) -> List[StoreDeliveryState]:
        def _parse_ts(raw: object) -> Optional[datetime]:
            if raw is None:
                return None
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt

        with self._engine.connect() as conn:
            offer_rows = conn.execute(
                select(
                    delivery_offers.c.transfer_id,
                    delivery_offers.c.stage,
                    delivery_offers.c.delivery_id,
                    delivery_offers.c.offered_at,
                ).where(delivery_offers.c.store_id == store_id)
            ).mappings().all()
            ack_rows = conn.execute(
                select(
                    delivery_acknowledgements.c.transfer_id,
                    delivery_acknowledgements.c.stage,
                    delivery_acknowledgements.c.delivery_id,
                    delivery_acknowledgements.c.acknowledged_at,
                ).where(delivery_acknowledgements.c.store_id == store_id)
            ).mappings().all()

        merged: Dict[tuple[str, str], Dict[str, object]] = {}
        for row in offer_rows:
            key = (str(row["transfer_id"]), str(row["stage"]))
            merged[key] = {
                "delivery_id": str(row["delivery_id"]),
                "offered_at": _parse_ts(row["offered_at"]),
                "acknowledged_at": None,
            }
        for row in ack_rows:
            key = (str(row["transfer_id"]), str(row["stage"]))
            ack_did = str(row["delivery_id"])
            ack_ts = _parse_ts(row["acknowledged_at"])
            existing = merged.get(key)
            if existing is not None:
                # Only mark an offer acknowledged when delivery_id matches exactly.
                if existing["delivery_id"] == ack_did:
                    existing["acknowledged_at"] = ack_ts
            else:
                merged[key] = {
                    "delivery_id": ack_did,
                    "offered_at": None,
                    "acknowledged_at": ack_ts,
                }

        return [
            StoreDeliveryState(
                transfer_id=tid,
                stage=DeliveryStage(stage_val),
                delivery_id=str(data["delivery_id"]),
                offered_at=data["offered_at"],  # type: ignore[arg-type]
                acknowledged_at=data["acknowledged_at"],  # type: ignore[arg-type]
            )
            for (tid, stage_val), data in sorted(merged.items())
        ]

    def store_transfer_kpis(self, store_id: str) -> Dict[str, float]:
        """Compute complete store-scoped transfer KPIs via SQL aggregates (independent of limit)."""
        with self._engine.connect() as conn:
            out_row = conn.execute(
                select(
                    func.coalesce(
                        func.sum(case((transfers.c.status == TransferStatus.APPROVED.value, 1), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(case((transfers.c.status == TransferStatus.CANCELLED.value, 1), else_=0)),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case((transfers.c.shipped_qty.is_not(None), transfers.c.shipped_qty), else_=0)
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    transfers.c.shipped_qty.is_not(None)
                                    & (transfers.c.quantity > transfers.c.shipped_qty),
                                    transfers.c.quantity - transfers.c.shipped_qty,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                ).where(transfers.c.from_store_id == store_id)
            ).one()

            in_row = conn.execute(
                select(
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    (transfers.c.status == TransferStatus.DISPATCHED.value)
                                    & transfers.c.shipped_qty.is_not(None)
                                    & (transfers.c.shipped_qty > 0),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case((transfers.c.received_qty.is_not(None), transfers.c.received_qty), else_=0)
                        ),
                        0,
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    transfers.c.shipped_qty.is_not(None)
                                    & transfers.c.received_qty.is_not(None),
                                    func.abs(transfers.c.received_qty - transfers.c.shipped_qty),
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                ).where(transfers.c.to_store_id == store_id)
            ).one()

            discrepancy_count = int(
                conn.execute(
                    select(func.count(transfers.c.transfer_id)).where(
                        ((transfers.c.from_store_id == store_id) | (transfers.c.to_store_id == store_id))
                        & transfers.c.shipped_qty.is_not(None)
                        & transfers.c.received_qty.is_not(None)
                        & (transfers.c.received_qty != transfers.c.shipped_qty)
                    )
                ).scalar_one()
            )

            pending_acks = int(
                conn.execute(
                    select(func.count())
                    .select_from(delivery_offers)
                    .where(
                        (delivery_offers.c.store_id == store_id)
                        & (
                            ~select(1)
                            .select_from(delivery_acknowledgements)
                            .where(
                                (delivery_acknowledgements.c.transfer_id == delivery_offers.c.transfer_id)
                                & (delivery_acknowledgements.c.store_id == delivery_offers.c.store_id)
                                & (delivery_acknowledgements.c.stage == delivery_offers.c.stage)
                                & (delivery_acknowledgements.c.delivery_id == delivery_offers.c.delivery_id)
                            )
                            .exists()
                        )
                    )
                ).scalar_one()
            )

            return {
                "pending_outgoing_dispatch": float(out_row[0]),
                "pending_incoming_receipt": float(in_row[0]),
                "cancelled_outgoing_count": float(out_row[1]),
                "units_shipped_out": float(out_row[2]),
                "units_received_in": float(in_row[1]),
                "dispatch_shortfall_units": float(out_row[3]),
                "receipt_discrepancy_units": float(in_row[2]),
                "discrepancy_transfers_count": float(discrepancy_count),
                "pending_delivery_acks_count": float(pending_acks),
            }

    def current_alerts(self) -> List[Alert]:
        with self._engine.connect() as conn:
            raw = conn.execute(
                select(coordination_runs.c.alerts_json)
                .order_by(coordination_runs.c.run_id.desc())
                .limit(1)
            ).scalar_one_or_none()
            if raw is None:
                return []
            return [Alert.model_validate(a) for a in json.loads(raw)]

    # -------------------------------------------------------------------- KPI
    def kpis(self) -> Dict[str, float]:
        with self._engine.connect() as conn:
            runtime = self._load_runtime_row(conn)
            metrics = self._load_all_metrics(conn)
            store_count = conn.execute(
                select(func.count()).select_from(store_state)
            ).scalar_one()

            agg = conn.execute(
                select(
                    func.count(transfers.c.transfer_id),
                    func.coalesce(func.sum(transfers.c.quantity), 0),
                    func.coalesce(func.sum(transfers.c.transfer_cost), 0.0),
                    func.coalesce(func.sum(transfers.c.expected_benefit), 0.0),
                    func.coalesce(func.sum(transfers.c.net_benefit), 0.0),
                ).where(transfers.c.status.in_(_EXECUTED_STATUSES))
            ).one()
            total_recommended = conn.execute(
                select(func.count(transfers.c.transfer_id))
            ).scalar_one()
            status_rows = conn.execute(
                select(transfers.c.status, func.count(transfers.c.transfer_id)).group_by(
                    transfers.c.status
                )
            ).all()
            by_status = {str(s): int(c) for s, c in status_rows}
            proposed = by_status.get(TransferStatus.PROPOSED.value, 0)
            approved_exec = sum(by_status.get(s, 0) for s in _EXECUTED_STATUSES)
            rejected = by_status.get(TransferStatus.REJECTED.value, 0)
            expired = by_status.get(TransferStatus.EXPIRED.value, 0)
            cancelled = by_status.get(TransferStatus.CANCELLED.value, 0)
            decided = approved_exec + rejected
            approval_rate = round(100.0 * approved_exec / decided, 2) if decided > 0 else 0.0

            acct = conn.execute(
                select(
                    transfers.c.quantity,
                    transfers.c.shipped_qty,
                    transfers.c.received_qty,
                ).where(
                    transfers.c.shipped_qty.is_not(None)
                    | transfers.c.received_qty.is_not(None)
                )
            ).all()
            units_shipped = 0
            units_received = 0
            dispatch_shortfall = 0
            receipt_discrepancy = 0
            for rec_qty, shipped_qty, received_qty in acct:
                if shipped_qty is not None:
                    units_shipped += int(shipped_qty)
                    dispatch_shortfall += max(0, int(rec_qty) - int(shipped_qty))
                if received_qty is not None:
                    units_received += int(received_qty)
                if shipped_qty is not None and received_qty is not None:
                    receipt_discrepancy += abs(int(received_qty) - int(shipped_qty))

            pending_acks = int(
                conn.execute(
                    select(func.count())
                    .select_from(delivery_offers)
                    .where(
                        ~select(1)
                        .select_from(delivery_acknowledgements)
                        .where(
                            (delivery_acknowledgements.c.transfer_id == delivery_offers.c.transfer_id)
                            & (delivery_acknowledgements.c.store_id == delivery_offers.c.store_id)
                            & (delivery_acknowledgements.c.stage == delivery_offers.c.stage)
                            & (delivery_acknowledgements.c.delivery_id == delivery_offers.c.delivery_id)
                        )
                        .exists()
                    )
                ).scalar_one()
            )

            total_units = sum(m.available for m in metrics)
            shortages = sum(1 for m in metrics if m.status.value == "SHORTAGE")
            excesses = sum(1 for m in metrics if m.status.value == "EXCESS")
            covers = [m.days_of_cover for m in metrics if m.days_of_cover < 900]

            return {
                "sim_day": float(runtime["sim_day"]),
                "stores_reporting": float(store_count),
                "sku_lines": float(len(metrics)),
                "total_units_on_hand": float(total_units),
                "shortage_lines": float(shortages),
                "excess_lines": float(excesses),
                "avg_days_of_cover": round(sum(covers) / len(covers), 2) if covers else 0.0,
                "transfers_recommended": float(total_recommended),
                "units_transferred": float(agg[1]),
                "transfer_cost": round(float(agg[2]), 2),
                "expected_benefit": round(float(agg[3]), 2),
                "net_benefit": round(float(agg[4]), 2),
                "units_lost_to_stockouts": float(runtime["total_units_lost"]),
                "transfers_proposed": float(proposed),
                "transfers_approved": float(approved_exec),
                "transfers_rejected": float(rejected),
                "transfers_expired": float(expired),
                "transfers_cancelled": float(cancelled),
                "approval_rate": approval_rate,
                "units_shipped": float(units_shipped),
                "units_received": float(units_received),
                "dispatch_shortfall_units": float(dispatch_shortfall),
                "receipt_discrepancy_units": float(receipt_discrepancy),
                "pending_delivery_acks_count": float(pending_acks),
            }

    # ------------------------------------------------------------------ health
    def store_last_seen(self) -> Dict[str, tuple[int, datetime]]:
        with self._engine.connect() as conn:
            rows = conn.execute(
                select(
                    store_state.c.store_id,
                    store_state.c.sim_day,
                    store_state.c.received_at,
                )
            ).mappings().all()
            out: Dict[str, tuple[int, datetime]] = {}
            for row in rows:
                seen_at = datetime.fromisoformat(str(row["received_at"]).replace("Z", "+00:00"))
                if seen_at.tzinfo is None:
                    seen_at = seen_at.replace(tzinfo=timezone.utc)
                out[str(row["store_id"])] = (int(row["sim_day"]), seen_at)
            return out

    def pending_approvals_count(self) -> int:
        with self._engine.connect() as conn:
            count = conn.execute(
                select(func.count(transfers.c.transfer_id)).where(
                    transfers.c.status == TransferStatus.PROPOSED.value
                )
            ).scalar_one()
            return int(count)

    def database_health(self) -> tuple[str, bool]:
        backend = self._engine.dialect.name
        try:
            with self._engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return backend, True
        except Exception:
            return backend, False

    # ------------------------------------------------------------------ sales
    def upsert_sales(self, store_id: str, events: List[SalesEvent]) -> int:
        if not events:
            return 0
        now_iso = utc_now().isoformat()
        # Deduplicate within the batch (last write wins) because PostgreSQL
        # forbids ON CONFLICT DO UPDATE from touching the same key twice in one command.
        deduped: Dict[tuple[str, str], SalesEvent] = {}
        for ev in events:
            deduped[(ev.product_id, ev.sale_date.isoformat())] = ev

        rows = [
            {
                "store_id": store_id,
                "product_id": product_id,
                "sale_date": sale_date_str,
                "quantity": float(ev.quantity),
                "censored": bool(ev.censored),
                "received_at": now_iso,
            }
            for (product_id, sale_date_str), ev in deduped.items()
        ]
        with self._lock:
            with self._engine.begin() as conn:
                stmt = self._insert_for(sales_events).values(rows)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["store_id", "product_id", "sale_date"],
                    set_={
                        "quantity": stmt.excluded.quantity,
                        "censored": stmt.excluded.censored,
                        "received_at": stmt.excluded.received_at,
                    },
                )
                conn.execute(stmt)
        return len(rows)

    def get_sales_history(
        self, store_id: str, product_id: str, limit: int = 365
    ) -> List[SalesEvent]:
        with self._engine.connect() as conn:
            stmt = (
                select(
                    sales_events.c.product_id,
                    sales_events.c.sale_date,
                    sales_events.c.quantity,
                    sales_events.c.censored,
                )
                .where(sales_events.c.store_id == store_id)
                .where(sales_events.c.product_id == product_id)
                .order_by(sales_events.c.sale_date.desc())
            )
            if limit > 0:
                stmt = stmt.limit(limit)
            rows = conn.execute(stmt).mappings().all()
            out = [
                SalesEvent(
                    product_id=row["product_id"],
                    date=date.fromisoformat(row["sale_date"]),
                    quantity=float(row["quantity"]),
                    censored=bool(row["censored"]),
                )
                for row in reversed(rows)
            ]
            return out

    # --------------------------------------------------------------- lifecycle
    def reset(self) -> None:
        now_iso = utc_now().isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                conn.execute(delete(delivery_offers))
                conn.execute(delete(delivery_acknowledgements))
                conn.execute(delete(delivery_log))
                conn.execute(delete(transfers))
                conn.execute(delete(coordination_runs))
                conn.execute(delete(store_metrics_by_day))
                conn.execute(delete(store_metrics))
                conn.execute(delete(store_state))
                conn.execute(delete(sales_events))
                self._ensure_runtime_row(conn)
                conn.execute(
                    sa_update(cloud_runtime)
                    .where(cloud_runtime.c.id == 1)
                    .values(
                        sim_day=0,
                        last_coordinated_day=-1,
                        total_units_lost=0,
                        units_lost_by_store_json="{}",
                        updated_at=now_iso,
                    )
                )

    def close(self) -> None:
        self._engine.dispose()


def build_state_store(
    raw_database_url: str = "",
    *,
    auto_migrate: bool = False,
    connect_timeout: int = 10,
) -> StateStoreProtocol:
    """
    Construct the configured cloud state store.

    Returns ``InMemoryStateStore`` when ``raw_database_url`` is empty. When set,
    fails loudly on invalid URLs, unreachable databases, or missing migrations
    rather than silently falling back to ephemeral memory.
    """
    url = (raw_database_url or "").strip()
    if not url:
        return InMemoryStateStore()

    normalized = normalize_database_url(url)
    if auto_migrate:
        run_migrations(normalized)

    engine = create_db_engine(normalized, connect_timeout=connect_timeout)
    try:
        verify_schema_present(engine)
    except Exception:
        engine.dispose()
        raise
    return SqlStateStore(engine)
