"""
In-memory state for the cloud service.

Everything the cloud knows lives here: the last report from each store, the
metrics computed from it, the transfers that have been issued, and a few
running KPIs. A single lock protects it because uvicorn serves requests on
several threads.

Why not a database? A dictionary is enough for 3 stores x 15 products, it needs
zero setup on a free-tier host, and it keeps the demo focused on the agent
logic. Swapping this class for SQLite or Postgres later would not change any
other file - that is the point of keeping it behind one small interface.
"""

from __future__ import annotations

import threading
from collections import defaultdict
from datetime import datetime
from typing import Dict, List, Optional

from common.schemas import (
    Alert,
    CoordinationResult,
    ProductMetrics,
    StoreStateUpdate,
    TransferRecommendation,
)


class StateStore:
    def __init__(self) -> None:
        self._lock = threading.RLock()

        self.latest_state: Dict[str, StoreStateUpdate] = {}
        self.latest_metrics: Dict[str, List[ProductMetrics]] = {}
        self.last_result: Optional[CoordinationResult] = None

        # transfer_id -> recommendation (full audit log, newest last)
        self.transfer_log: Dict[str, TransferRecommendation] = {}
        # store_id -> transfer_ids not yet handed to that edge node
        self.undelivered: Dict[str, List[str]] = defaultdict(list)

        self.last_coordinated_day: int = -1
        self.sim_day: int = 0
        self.started_at = datetime.utcnow()

        # running totals reported by the edges
        self.total_units_lost: int = 0
        self.units_lost_by_store: Dict[str, int] = defaultdict(int)

    # ------------------------------------------------------------------ state
    def record_state(self, update: StoreStateUpdate) -> None:
        with self._lock:
            previous = self.latest_state.get(update.store_id)
            self.latest_state[update.store_id] = update
            self.sim_day = max(self.sim_day, update.sim_day)

            # Only count losses from a genuinely new tick, never a re-post.
            if previous is None or update.sim_day > previous.sim_day:
                lost = sum(p.units_lost_yesterday for p in update.products)
                self.total_units_lost += lost
                self.units_lost_by_store[update.store_id] += lost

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
        """Store a coordination round and queue its transfers for both stores."""
        with self._lock:
            self.last_result = result
            self.last_coordinated_day = result.sim_day
            for transfer in result.transfers:
                self.transfer_log[transfer.transfer_id] = transfer
                self.undelivered[transfer.from_store_id].append(transfer.transfer_id)
                self.undelivered[transfer.to_store_id].append(transfer.transfer_id)

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """
        Return transfers this store has not seen yet, and mark them delivered.

        Each edge node receives every transfer exactly once, so applying them to
        local inventory is safe (no double counting).
        """
        with self._lock:
            ids = self.undelivered.pop(store_id, [])
            transfers = [self.transfer_log[i] for i in ids if i in self.transfer_log]
            for t in transfers:
                if t.status == "PENDING":
                    t.status = "DISPATCHED"
            return transfers

    def mark_received(self, transfer_id: str) -> bool:
        with self._lock:
            transfer = self.transfer_log.get(transfer_id)
            if transfer is None:
                return False
            transfer.status = "RECEIVED"
            return True

    def recent_transfers(self, limit: int = 50) -> List[TransferRecommendation]:
        with self._lock:
            return list(self.transfer_log.values())[-limit:][::-1]

    def current_alerts(self) -> List[Alert]:
        with self._lock:
            return list(self.last_result.alerts) if self.last_result else []

    # -------------------------------------------------------------------- KPI
    def kpis(self) -> Dict[str, float]:
        with self._lock:
            metrics = self.all_metrics()
            transfers = list(self.transfer_log.values())

            total_units = sum(m.available for m in metrics)
            shortages = sum(1 for m in metrics if m.status.value == "SHORTAGE")
            excesses = sum(1 for m in metrics if m.status.value == "EXCESS")
            covers = [m.days_of_cover for m in metrics if m.days_of_cover < 900]

            return {
                "sim_day": float(self.sim_day),
                "stores_reporting": float(len(self.latest_state)),
                "sku_lines": float(len(metrics)),
                "total_units_on_hand": float(total_units),
                "shortage_lines": float(shortages),
                "excess_lines": float(excesses),
                "avg_days_of_cover": round(sum(covers) / len(covers), 2) if covers else 0.0,
                "transfers_recommended": float(len(transfers)),
                "units_transferred": float(sum(t.quantity for t in transfers)),
                "transfer_cost": round(sum(t.transfer_cost for t in transfers), 2),
                "expected_benefit": round(sum(t.expected_benefit for t in transfers), 2),
                "net_benefit": round(sum(t.net_benefit for t in transfers), 2),
                "units_lost_to_stockouts": float(self.total_units_lost),
            }

    def reset(self) -> None:
        with self._lock:
            self.latest_state.clear()
            self.latest_metrics.clear()
            self.transfer_log.clear()
            self.undelivered.clear()
            self.last_result = None
            self.last_coordinated_day = -1
            self.sim_day = 0
            self.total_units_lost = 0
            self.units_lost_by_store.clear()
