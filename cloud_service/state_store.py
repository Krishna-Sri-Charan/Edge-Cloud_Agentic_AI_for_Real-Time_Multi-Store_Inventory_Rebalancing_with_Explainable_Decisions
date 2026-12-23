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
from datetime import date, datetime, timezone
from typing import Callable, Dict, List, Optional, Protocol, runtime_checkable

from sqlalchemy import Engine, delete, func, select, text, update as sa_update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from cloud_service.db import (
    cloud_runtime,
    coordination_runs,
    create_db_engine,
    delivery_log,
    normalize_database_url,
    run_migrations,
    sales_events,
    store_metrics,
    store_state,
    transfers,
    verify_schema_present,
)
from common.schemas import (
    Alert,
    CoordinationResult,
    ProductMetrics,
    SalesEvent,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
    utc_now,
)

# Transfers authorized to be delivered to donor and receiver edge nodes.
# Both APPROVED (first store poll) and DISPATCHED (second store poll) remain
# claimable once per store via delivery_log.
_DELIVERABLE_STATUSES = (
    TransferStatus.APPROVED.value,
    TransferStatus.DISPATCHED.value,
)
_EXECUTED_STATUSES = (
    TransferStatus.APPROVED.value,
    TransferStatus.DISPATCHED.value,
    TransferStatus.RECEIVED.value,
)


def _status_value(status: str | TransferStatus) -> str:
    return status.value if isinstance(status, TransferStatus) else str(status)


def _compute_approval_kpis(transfer_items: List[TransferRecommendation]) -> Dict[str, float]:
    """Compute status-split transfer counts and acceptance rate (Decision A4)."""
    proposed = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.PROPOSED.value)
    approved_exec = sum(1 for t in transfer_items if _status_value(t.status) in _EXECUTED_STATUSES)
    rejected = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.REJECTED.value)
    expired = sum(1 for t in transfer_items if _status_value(t.status) == TransferStatus.EXPIRED.value)
    decided = approved_exec + rejected
    approval_rate = round(100.0 * approved_exec / decided, 2) if decided > 0 else 0.0
    return {
        "transfers_proposed": float(proposed),
        "transfers_approved": float(approved_exec),
        "transfers_rejected": float(rejected),
        "transfers_expired": float(expired),
        "approval_rate": approval_rate,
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
    def record_metrics(self, store_id: str, metrics: List[ProductMetrics]) -> None: ...
    def all_metrics(self) -> List[ProductMetrics]: ...
    def stores_reporting(self) -> List[str]: ...
    def all_stores_reported_day(self, expected_stores: List[str], day: int) -> bool: ...
    def register_result(self, result: CoordinationResult) -> None: ...
    def coordinate_once(
        self,
        sim_day: int,
        expected_stores: List[str],
        coordinate_fn: Callable[[List[ProductMetrics]], CoordinationResult],
    ) -> Optional[CoordinationResult]: ...
    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]: ...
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
    def mark_received_status(self, transfer_id: str) -> str: ...
    def mark_received(self, transfer_id: str) -> bool: ...
    def recent_transfers(
        self, limit: int = 50, status: Optional[str] = None
    ) -> List[TransferRecommendation]: ...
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
        self.last_seen_at: Dict[str, datetime] = {}
        self._last_result: Optional[CoordinationResult] = None

        # transfer_id -> recommendation (full audit log, newest last)
        self.transfer_log: Dict[str, TransferRecommendation] = {}
        # store_id -> transfer_ids not yet handed to that edge node
        self.undelivered: Dict[str, List[str]] = defaultdict(list)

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

    def record_metrics(self, store_id: str, metrics: List[ProductMetrics]) -> None:
        with self._lock:
            self.latest_metrics[store_id] = metrics

    def all_metrics(self) -> List[ProductMetrics]:
        with self._lock:
            out: List[ProductMetrics] = []
            for metrics in self.latest_metrics.values():
                out.extend(metrics)
            return out

    def stores_reporting(self) -> List[str]:
        with self._lock:
            return sorted(self.latest_state.keys())

    def all_stores_reported_day(self, expected_stores: List[str], day: int) -> bool:
        """True once every configured store has reported for `day`."""
        with self._lock:
            return all(
                sid in self.latest_state and self.latest_state[sid].sim_day >= day
                for sid in expected_stores
            )

    # -------------------------------------------------------------- transfers
    def register_result(self, result: CoordinationResult) -> None:
        """Store a coordination round and queue deliverable transfers for both stores."""
        with self._lock:
            self._last_result = result
            self._last_coordinated_day = result.sim_day
            for transfer in result.transfers:
                self.transfer_log[transfer.transfer_id] = transfer
                if _status_value(transfer.status) in _DELIVERABLE_STATUSES:
                    self.undelivered[transfer.from_store_id].append(transfer.transfer_id)
                    self.undelivered[transfer.to_store_id].append(transfer.transfer_id)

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
            result = coordinate_fn(self.all_metrics())
            self.register_result(result)
            return result

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """
        Return authorized transfers this store has not seen yet, and mark them delivered.

        Only APPROVED (first store) and DISPATCHED (second store) transfers are
        eligible. PROPOSED, REJECTED, and EXPIRED transfers are never returned.
        """
        with self._lock:
            ids = self.undelivered.pop(store_id, [])
            found = [
                self.transfer_log[i]
                for i in ids
                if i in self.transfer_log
                and _status_value(self.transfer_log[i].status) in _DELIVERABLE_STATUSES
            ]
            for t in found:
                if _status_value(t.status) == TransferStatus.APPROVED.value:
                    t.status = TransferStatus.DISPATCHED
            return found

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
            if new_status == TransferStatus.APPROVED:
                self.undelivered[transfer.from_store_id].append(transfer.transfer_id)
                self.undelivered[transfer.to_store_id].append(transfer.transfer_id)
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

    def mark_received_status(self, transfer_id: str) -> str:
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return "not_found"
            current = _status_value(transfer.status)
            if current == TransferStatus.RECEIVED.value:
                return "ok"
            if current not in _DELIVERABLE_STATUSES:
                return "invalid_state"
            transfer.status = TransferStatus.RECEIVED
            return "ok"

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
            self.last_seen_at.clear()
            self.transfer_log.clear()
            self.undelivered.clear()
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
        if not expected_stores:
            return True
        rows = conn.execute(
            select(store_state.c.store_id, store_state.c.sim_day).where(
                store_state.c.store_id.in_(expected_stores)
            )
        ).all()
        by_store = {sid: sd for sid, sd in rows}
        return all(sid in by_store and by_store[sid] >= day for sid in expected_stores)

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

    def record_metrics(self, store_id: str, metrics: List[ProductMetrics]) -> None:
        now_iso = utc_now().isoformat()
        payload = json.dumps([m.model_dump(mode="json") for m in metrics])
        with self._lock:
            with self._engine.begin() as conn:
                runtime = self._load_runtime_row(conn)
                stmt = self._insert_for(store_metrics).values(
                    store_id=store_id,
                    sim_day=int(runtime["sim_day"]),
                    updated_at=now_iso,
                    payload=payload,
                )
                stmt = stmt.on_conflict_do_update(
                    index_elements=["store_id"],
                    set_={
                        "sim_day": stmt.excluded.sim_day,
                        "updated_at": stmt.excluded.updated_at,
                        "payload": stmt.excluded.payload,
                    },
                )
                conn.execute(stmt)

    def all_metrics(self) -> List[ProductMetrics]:
        with self._engine.connect() as conn:
            return self._load_all_metrics(conn)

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
                metrics = self._load_all_metrics(conn)
                result = coordinate_fn(metrics)
                self._write_result(conn, result)
                return result

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """
        Atomically claim and return undelivered authorized transfers for ``store_id``.

        Filters to ``status IN ('APPROVED', 'DISPATCHED')`` so PROPOSED, REJECTED,
        and EXPIRED transfers never reach an edge, while both donor and receiver
        claim an APPROVED transfer exactly once via ``delivery_log``.
        """
        now_iso = utc_now().isoformat()
        with self._lock:
            with self._engine.begin() as conn:
                undelivered_select = (
                    select(
                        transfers.c.transfer_id,
                    )
                    .where(
                        (transfers.c.from_store_id == store_id)
                        | (transfers.c.to_store_id == store_id)
                    )
                    .where(transfers.c.status.in_(_DELIVERABLE_STATUSES))
                    .where(
                        ~select(1)
                        .select_from(delivery_log)
                        .where(
                            (delivery_log.c.transfer_id == transfers.c.transfer_id)
                            & (delivery_log.c.store_id == store_id)
                        )
                        .exists()
                    )
                    .order_by(transfers.c.seq.asc())
                )
                candidate_ids = list(conn.execute(undelivered_select).scalars())
                if not candidate_ids:
                    return []

                claim_stmt = (
                    self._insert_for(delivery_log)
                    .values(
                        [
                            {
                                "transfer_id": tid,
                                "store_id": store_id,
                                "delivered_at": now_iso,
                            }
                            for tid in candidate_ids
                        ]
                    )
                    .on_conflict_do_nothing(index_elements=["transfer_id", "store_id"])
                    .returning(delivery_log.c.transfer_id)
                )
                claimed_ids = list(conn.execute(claim_stmt).scalars())
                if not claimed_ids:
                    return []

                rows = conn.execute(
                    select(*self._transfer_select_columns())
                    .where(transfers.c.transfer_id.in_(claimed_ids))
                    .order_by(transfers.c.seq.asc())
                ).mappings().all()

                out: List[TransferRecommendation] = []
                for row in rows:
                    rec = self._hydrate_transfer(row)
                    if rec.status == TransferStatus.APPROVED:
                        rec.status = TransferStatus.DISPATCHED
                        conn.execute(
                            sa_update(transfers)
                            .where(transfers.c.transfer_id == rec.transfer_id)
                            .where(transfers.c.status == TransferStatus.APPROVED.value)
                            .values(
                                status=TransferStatus.DISPATCHED.value,
                                payload=rec.model_dump_json(),
                            )
                        )
                    out.append(rec)
                return out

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

    def mark_received_status(self, transfer_id: str) -> str:
        with self._lock:
            with self._engine.begin() as conn:
                stmt = select(*self._transfer_select_columns()).where(
                    transfers.c.transfer_id == transfer_id
                )
                if self._dialect == "postgresql":
                    stmt = stmt.with_for_update()
                row = conn.execute(stmt).mappings().first()
                if row is None:
                    return "not_found"
                rec = self._hydrate_transfer(row)
                if rec.status == TransferStatus.RECEIVED:
                    return "ok"
                if rec.status.value not in _DELIVERABLE_STATUSES:
                    return "invalid_state"
                rec.status = TransferStatus.RECEIVED
                conn.execute(
                    sa_update(transfers)
                    .where(transfers.c.transfer_id == transfer_id)
                    .values(
                        status=TransferStatus.RECEIVED.value,
                        payload=rec.model_dump_json(),
                    )
                )
                return "ok"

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
            decided = approved_exec + rejected
            approval_rate = round(100.0 * approved_exec / decided, 2) if decided > 0 else 0.0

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
                "approval_rate": approval_rate,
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
                conn.execute(delete(delivery_log))
                conn.execute(delete(transfers))
                conn.execute(delete(coordination_runs))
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
