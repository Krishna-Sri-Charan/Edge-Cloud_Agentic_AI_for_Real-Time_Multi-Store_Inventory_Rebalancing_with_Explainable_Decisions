"""
Edge service - one process per store.

Run one terminal per store:
    python -m edge_service.main --store-id S1
    python -m edge_service.main --store-id S2
    python -m edge_service.main --store-id S3

Each tick (default: 3 real seconds = 1 simulated day) the node:

    1. advances the day and receives shipments that have arrived
    2. serves one day of customer demand from local stock
    3. runs the weekly supplier order-up-to review
    4. runs the local hybrid StoreAgent (moving-average fallback, D1)
    5. atomically persists local state + receipt confirmations to SQLite (Q13)
    6. POSTs its state summary to the cloud with timeout/retry/backoff
    7. applies transfer recommendations idempotently and drains offline outbox

If the cloud is unreachable the store keeps trading, logs local alerts,
queues offline events, and retries on later ticks.
"""

from __future__ import annotations

import argparse
import logging
import os
import random
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Tuple

import requests

from agents.store_agent import StoreAgent
from common.config import (
    cloud_base_url,
    edge_ledger_dir,
    edge_persist_ledger,
    load_config,
    load_dotenv_if_present,
    log_format,
    log_level,
    store_api_key,
)
from common.logging_config import REQUEST_ID_HEADER, configure_logging, normalize_request_id
from common.schemas import ProductMetrics, StockStatus, StoreStateUpdate, utc_now
from edge_service.ledger_store import (
    DEFAULT_OUTBOX_BACKOFF_BASE_SECONDS,
    DEFAULT_OUTBOX_BACKOFF_MAX_SECONDS,
    DEFAULT_OUTBOX_MAX_ATTEMPTS,
    AppliedTransferRecord,
    EdgeCounters,
    EdgeLedgerStore,
    OutboxItem,
    OutboxRow,
)
from edge_service.local_state import LocalInventory
from edge_service.sources import SalesSource, build_sales_source
from ml_models.features import build_index_maps
from ml_models.forecaster import DemandForecaster

STATUS_MARK = {"SHORTAGE": "!!", "LOW": "! ", "HEALTHY": "  ", "EXCESS": "++"}
RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_iso_timestamp(value: object) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        datetime.fromisoformat(raw)
    except ValueError:
        return False
    return True


def _valid_dispatch_ack(body: object, transfer_id: str, shipped_qty: int) -> bool:
    if not isinstance(body, dict):
        return False
    expected_status = "DISPATCHED" if shipped_qty > 0 else "CANCELLED"
    return (
        body.get("transfer_id") == transfer_id
        and str(body.get("status", "")).upper() == expected_status
        and _is_strict_int(body.get("shipped_qty"))
        and int(body["shipped_qty"]) == shipped_qty
        and _is_valid_iso_timestamp(body.get("dispatched_at"))
    )


def _valid_delivery_ack(
    body: object,
    transfer_id: str,
    store_id: str,
    stage: str,
    delivery_id: str,
) -> bool:
    if not isinstance(body, dict):
        return False
    return (
        body.get("transfer_id") == transfer_id
        and body.get("store_id") == store_id
        and str(body.get("stage", "")).upper() == stage.upper()
        and body.get("delivery_id") == delivery_id
        and _is_valid_iso_timestamp(body.get("acknowledged_at"))
    )


def _delivery_ack_map(response: dict) -> Dict[Tuple[str, str], str]:
    raw_items = response.get("pending_deliveries")
    if not isinstance(raw_items, list):
        return {}
    mapping: Dict[Tuple[str, str], str] = {}
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        tid = str(item.get("transfer_id") or "").strip()
        stage = str(item.get("stage") or "").strip().upper()
        did = str(item.get("delivery_id") or "").strip()
        if tid and stage in ("DONOR_OUT", "RECEIVER_IN") and did:
            mapping[(tid, stage)] = did
    return mapping


def _valid_receipt_ack(body: object, transfer_id: str, expected_qty: Optional[int]) -> bool:
    if not isinstance(body, dict):
        return False
    if str(body.get("status", "")).upper() != "RECEIVED":
        return False
    if expected_qty is None:
        # Legacy empty-payload RECEIPT_CONFIRM compatibility only.
        if "transfer_id" in body and body.get("transfer_id") != transfer_id:
            return False
        if body.get("received_at") is not None and not _is_valid_iso_timestamp(body.get("received_at")):
            return False
        return True
    shipped_qty = body.get("shipped_qty")
    received_qty = body.get("received_qty")
    discrepancy_flag = body.get("reconciliation_discrepancy")
    discrepancy_qty = body.get("discrepancy_qty")
    if (
        body.get("transfer_id") != transfer_id
        or not _is_strict_int(received_qty)
        or int(received_qty) != expected_qty
        or not _is_valid_iso_timestamp(body.get("received_at"))
        or not _is_strict_int(shipped_qty)
        or int(shipped_qty) <= 0
        or not isinstance(discrepancy_flag, bool)
        or not _is_strict_int(discrepancy_qty)
    ):
        return False
    expected_diff = expected_qty - int(shipped_qty)
    return (
        int(discrepancy_qty) == expected_diff
        and discrepancy_flag == (expected_diff != 0)
    )
logger = logging.getLogger("edge_service.main")


def _safe_error_detail(response: Optional[requests.Response]) -> str:
    """Extract a short, credential-free summary from an HTTP error response."""
    if response is None:
        return ""
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict) and "detail" in body:
            detail = str(body["detail"])
    except ValueError:
        detail = response.reason or ""
    return detail.strip()[:160]


class EdgeNode:
    """The Store Agent's runtime: local ledger, hybrid alerts, and resilient cloud client."""

    def __init__(
        self,
        store_id: str,
        config_path: Optional[str] = None,
        cloud_url: Optional[str] = None,
        *,
        persist: Optional[bool] = None,
        ledger_path: Optional[str | Path] = None,
        reset_ledger: bool = False,
        confirm_reset_ledger: bool = False,
        load_dotenv: bool = False,
        api_key: Optional[str] = None,
        sales_source: Optional[SalesSource] = None,
        replay_csv: Optional[str | Path] = None,
        http_session: Optional[requests.Session] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        rng: Optional[random.Random] = None,
        clock_fn: Optional[Callable[[], datetime]] = None,
        outbox_max_attempts: int = DEFAULT_OUTBOX_MAX_ATTEMPTS,
        outbox_backoff_base_seconds: float = DEFAULT_OUTBOX_BACKOFF_BASE_SECONDS,
        outbox_backoff_max_seconds: float = DEFAULT_OUTBOX_BACKOFF_MAX_SECONDS,
    ):
        if reset_ledger and not confirm_reset_ledger:
            raise ValueError(
                "reset_ledger=True requires explicit confirm_reset_ledger=True "
                "(--confirm-reset-ledger on CLI) before opening or modifying any ledger."
            )
        if load_dotenv:
            load_dotenv_if_present()
        self.cfg = load_config(config_path)
        self.store_id = store_id
        self.store = self.cfg.store(store_id)
        self.cloud_url = (cloud_url or cloud_base_url(self.cfg, load_dotenv=False)).rstrip("/")

        self._owns_session = http_session is None
        self.session = http_session if http_session is not None else requests.Session()
        edge_key = (
            api_key.strip()
            if api_key is not None
            else store_api_key(store_id, load_dotenv=False)
        )
        if edge_key:
            self.session.headers["X-API-Key"] = edge_key

        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._rng = rng if rng is not None else random.Random()
        self._clock_fn = clock_fn if clock_fn is not None else utc_now
        self.outbox_max_attempts = max(1, int(outbox_max_attempts))
        base_delay = max(0.0, float(outbox_backoff_base_seconds))
        self.outbox_backoff_base_seconds = base_delay
        self.outbox_backoff_max_seconds = max(base_delay, float(outbox_backoff_max_seconds))

        # Sales source (Q11 seam): defaults to SimulatedSource matching DemandModel.
        if sales_source is not None:
            self.sales_source: SalesSource = sales_source
            history = None
        else:
            self.sales_source, history = build_sales_source(
                self.cfg, store_id, csv_path=replay_csv
            )
        # Backwards-compatible alias for any callers referencing node.demand_model.
        self.demand_model = self.sales_source

        self.inventory = LocalInventory(self.cfg, store_id, self.sales_source, history)

        # Hybrid StoreAgent (D1): moving-average fallback avoids joblib/LightGBM on edge.
        self.local_agent: Optional[StoreAgent] = None
        self.local_metrics: List[ProductMetrics] = []
        self.local_alerts: List[Dict[str, object]] = []
        if self.cfg.edge.local_store_agent_enabled:
            smap, pmap = build_index_maps(self.cfg.store_ids, self.cfg.product_ids)
            fallback_fc = DemandForecaster(store_map=smap, product_map=pmap)
            self.local_agent = StoreAgent(self.cfg, store_id, fallback_fc)

        self.transfers_in = 0
        self.transfers_out = 0
        self.units_in = 0
        self.units_out = 0
        self.offline_ticks = 0
        self.last_synced_day = -1
        self.last_request_id = ""
        self._applied_transfer_ids: Set[str] = set()
        self.resumed_from_ledger = False

        # Durable per-store SQLite ledger (Q13).
        should_persist = (
            persist
            if persist is not None
            else edge_persist_ledger(self.cfg.edge.persist_ledger, load_dotenv=False)
        )
        self.ledger: Optional[EdgeLedgerStore] = None
        self.ledger_path: Optional[Path] = None
        if should_persist:
            resolved_path = (
                Path(ledger_path)
                if ledger_path is not None
                else edge_ledger_dir(self.cfg.edge.ledger_dir, load_dotenv=False) / f"edge_{store_id}.db"
            )
            self.ledger_path = resolved_path
            ledger = EdgeLedgerStore(resolved_path, store_id)
            try:
                if reset_ledger:
                    ledger.reset()
                stored = ledger.load_state(self.cfg.product_ids)
                if stored is not None:
                    self.inventory.restore_snapshot(stored.inventory, self.cfg.product_ids)
                    self.transfers_in = stored.counters.transfers_in
                    self.transfers_out = stored.counters.transfers_out
                    self.units_in = stored.counters.units_in
                    self.units_out = stored.counters.units_out
                    self.offline_ticks = stored.counters.offline_ticks
                    self.last_synced_day = stored.counters.last_synced_day
                    self.local_alerts = ledger.load_local_alerts()
                    self.resumed_from_ledger = True
                    logger.info(
                        "[%s] resumed ledger '%s' at day %d (%s) | on hand %s | in transit %s",
                        self.store_id,
                        self.ledger_path,
                        self.inventory.sim_day,
                        self.inventory.current_date,
                        self.inventory.summary()["on_hand"],
                        self.inventory.summary()["in_transit"],
                        extra={
                            "event": "ledger_resumed",
                            "fields": {
                                "store_id": self.store_id,
                                "sim_day": self.inventory.sim_day,
                            },
                        },
                    )
                self.ledger = ledger
            except Exception:
                ledger.close()
                raise

    # --------------------------------------------------------------- helpers
    def _counters(self) -> EdgeCounters:
        return EdgeCounters(
            transfers_in=self.transfers_in,
            transfers_out=self.transfers_out,
            units_in=self.units_in,
            units_out=self.units_out,
            offline_ticks=self.offline_ticks,
            last_synced_day=self.last_synced_day,
        )

    def _compute_backoff(self, attempt: int) -> float:
        base = max(0.0, float(self.cfg.edge.http_backoff_base_seconds))
        cap = max(base, float(self.cfg.edge.http_backoff_max_seconds))
        raw = min(cap, base * (2 ** attempt))
        return raw * self._rng.uniform(0.5, 1.0)

    def _request_with_retry(
        self,
        method: str,
        path: str,
        *,
        data: Optional[str] = None,
        json_body: Optional[dict] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Optional[float] = None,
    ) -> Tuple[Optional[requests.Response], Optional[int], str]:
        """
        Execute an HTTP request with timeout and bounded exponential backoff + jitter.

        Retries only transient errors (connection errors, timeouts, 429, 5xx).
        Never logs credentials or Authorization/X-API-Key headers.
        Returns ``(response_or_none, status_code_or_none, error_summary)``.
        """
        url = f"{self.cloud_url}{path}"
        req_timeout = (
            float(timeout)
            if timeout is not None
            else float(self.cfg.edge.request_timeout_seconds)
        )
        max_retries = max(0, int(self.cfg.edge.http_max_retries))
        last_status: Optional[int] = None
        last_error = ""

        for attempt in range(max_retries + 1):
            attempt_req_id = normalize_request_id(None)
            attempt_headers = dict(headers) if headers else {}
            attempt_headers[REQUEST_ID_HEADER] = attempt_req_id
            self.last_request_id = attempt_req_id
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    data=data,
                    json=json_body,
                    headers=attempt_headers,
                    timeout=req_timeout,
                )
                resp_headers = getattr(response, "headers", None)
                echoed_id = resp_headers.get(REQUEST_ID_HEADER) if resp_headers else None
                effective_req_id = normalize_request_id(echoed_id or attempt_req_id)
                self.last_request_id = effective_req_id

                status = response.status_code
                if 200 <= status < 300:
                    return response, status, ""

                detail = _safe_error_detail(response)
                suffix = f": {detail}" if detail else ""
                last_status = status
                last_error = f"HTTP {status}{suffix} [req={effective_req_id}]"

                if status in RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                    self._sleep_fn(self._compute_backoff(attempt))
                    continue
                return response, status, last_error
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_status = None
                last_error = f"{exc.__class__.__name__} [req={attempt_req_id}]"
                if attempt < max_retries:
                    self._sleep_fn(self._compute_backoff(attempt))
                    continue
                return None, None, last_error
            except requests.RequestException as exc:
                return None, None, f"{exc.__class__.__name__} [req={attempt_req_id}]"

        return None, last_status, last_error

    def _evaluate_local_agent(self) -> List[Dict[str, object]]:
        """Run local StoreAgent with fallback forecaster for offline visibility (D1)."""
        if self.local_agent is None:
            return []
        states = self.inventory.to_product_states(self.cfg.edge.recent_sales_window)
        self.local_metrics = self.local_agent.evaluate_all(states, self.inventory.current_date)
        alerts: List[Dict[str, object]] = []
        for m in self.local_metrics:
            if m.status == StockStatus.SHORTAGE:
                alerts.append(
                    {
                        "level": "CRITICAL",
                        "kind": "SHORTAGE",
                        "store_id": self.store_id,
                        "product_id": m.product_id,
                        "product_name": m.product_name,
                        "on_hand": m.on_hand,
                        "days_of_cover": m.days_of_cover,
                        "stockout_risk": m.stockout_risk.value,
                    }
                )
            elif m.status == StockStatus.EXCESS:
                alerts.append(
                    {
                        "level": "INFO",
                        "kind": "EXCESS",
                        "store_id": self.store_id,
                        "product_id": m.product_id,
                        "product_name": m.product_name,
                        "on_hand": m.on_hand,
                        "days_of_cover": m.days_of_cover,
                        "stockout_risk": m.stockout_risk.value,
                    }
                )
        self.local_alerts = alerts
        return alerts

    def _build_daily_sales_outbox(self) -> Optional[OutboxItem]:
        """Build an idempotent sales batch payload for offline days (POST /api/v1/sales)."""
        sale_date = self.inventory.current_date.isoformat()
        events = []
        for p in self.inventory.products.values():
            if not p.recent_sales:
                continue
            events.append(
                {
                    "product_id": p.product_id,
                    "date": sale_date,
                    "quantity": float(p.recent_sales[-1]),
                    "censored": bool(p.censored_days[-1]) if p.censored_days else False,
                }
            )
        if not events:
            return None
        return OutboxItem(
            dedupe_key=f"sales:{self.store_id}:{sale_date}",
            kind="SALES_BATCH",
            payload={"store_id": self.store_id, "events": events},
            sim_day=self.inventory.sim_day,
        )

    # ------------------------------------------------------------------ cloud
    def push_state(self) -> Optional[dict]:
        payload = StoreStateUpdate(
            store_id=self.store_id,
            store_name=self.store.name,
            sim_day=self.inventory.sim_day,
            as_of_date=self.inventory.current_date,
            products=self.inventory.to_product_states(self.cfg.edge.recent_sales_window),
        )
        response, status, error = self._request_with_retry(
            "POST",
            "/api/v1/state",
            data=payload.model_dump_json(),
            headers={"Content-Type": "application/json"},
        )
        if response is not None and 200 <= response.status_code < 300:
            self.offline_ticks = 0
            self.last_synced_day = max(self.last_synced_day, self.inventory.sim_day)
            if self.ledger is not None:
                self.ledger.record_sync_outcome(
                    self.inventory.sim_day,
                    self.offline_ticks,
                    synced=True,
                )
            return response.json()

        self.offline_ticks += 1
        if self.ledger is not None:
            # Queue missed daily sales for idempotent replay to POST /api/v1/sales on recovery.
            sales_item = self._build_daily_sales_outbox() if status is None or status in RETRYABLE_HTTP_STATUSES else None
            self.ledger.record_sync_outcome(
                self.inventory.sim_day,
                self.offline_ticks,
                synced=False,
                enqueue_sales=sales_item,
            )

        if status is not None and status not in RETRYABLE_HTTP_STATUSES:
            logger.error(
                "[%s] cloud rejected state (%s) - trading locally, check config/credentials. "
                "Offline ticks: %d",
                self.store_id,
                error,
                self.offline_ticks,
                extra={
                    "event": "state_rejected",
                    "fields": {
                        "store_id": self.store_id,
                        "status_code": status,
                        "offline_ticks": self.offline_ticks,
                        "request_id": self.last_request_id,
                    },
                },
            )
        else:
            logger.warning(
                "[%s] cloud unreachable (%s) - trading locally, will retry. Offline ticks: %d",
                self.store_id,
                error,
                self.offline_ticks,
                extra={
                    "event": "cloud_unreachable",
                    "fields": {
                        "store_id": self.store_id,
                        "status_code": status,
                        "offline_ticks": self.offline_ticks,
                        "request_id": self.last_request_id,
                    },
                },
            )
        return None

    def _has_applied_transfer(self, transfer_id: str) -> bool:
        if transfer_id in self._applied_transfer_ids:
            return True
        if self.ledger is not None and self.ledger.has_applied_transfer(transfer_id):
            self._applied_transfer_ids.add(transfer_id)
            return True
        return False

    def _ack_delivery(self, transfer_id: str, stage: str, delivery_id: str) -> bool:
        """Acknowledge a cloud delivery after durable local application (idempotent)."""
        response, status, error = self._request_with_retry(
            "POST",
            f"/api/v1/transfers/{transfer_id}/ack",
            json_body={
                "store_id": self.store_id,
                "stage": stage,
                "delivery_id": delivery_id,
            },
            headers={"Content-Type": "application/json"},
        )
        if response is not None and 200 <= response.status_code < 300:
            try:
                ack = response.json()
            except ValueError:
                ack = None
            if _valid_delivery_ack(ack, transfer_id, self.store_id, stage, delivery_id):
                return True
            logger.warning(
                "[%s] invalid delivery ack for %s (%s; will retry on next poll)",
                self.store_id,
                transfer_id,
                stage,
                extra={
                    "event": "delivery_ack_invalid",
                    "fields": {
                        "store_id": self.store_id,
                        "transfer_id": transfer_id,
                        "stage": stage,
                        "delivery_id": delivery_id,
                        "request_id": self.last_request_id,
                    },
                },
            )
            return False
        logger.warning(
            "[%s] delivery ack failed for %s (%s: %s; will retry on next poll)",
            self.store_id,
            transfer_id,
            stage,
            error,
            extra={
                "event": "delivery_ack_deferred",
                "fields": {
                    "store_id": self.store_id,
                    "transfer_id": transfer_id,
                    "stage": stage,
                    "delivery_id": delivery_id,
                    "status": status,
                    "request_id": self.last_request_id,
                },
            },
        )
        return False

    def apply_transfers(self, response: dict) -> None:
        """Apply outgoing/incoming transfers exactly once, then acknowledge cloud delivery."""
        lead = self.cfg.policy.transfer_lead_time_days
        delivery_map = _delivery_ack_map(response)

        for transfer in response.get("transfers_out", []):
            tid = str(transfer["transfer_id"])
            status = str(transfer.get("status") or "").upper()
            donor_delivery_id = delivery_map.get((tid, "DONOR_OUT"))
            if status != "APPROVED":
                logger.warning(
                    "[%s] SKIP unapproved outgoing transfer %s (status=%s)",
                    self.store_id,
                    tid,
                    status,
                    extra={"event": "transfer_skipped", "fields": {"store_id": self.store_id, "transfer_id": tid, "direction": "OUT", "status": status}},
                )
                continue
            if self._has_applied_transfer(tid):
                logger.info(
                    "[%s] SKIP duplicate outgoing transfer %s",
                    self.store_id,
                    tid,
                    extra={"event": "transfer_duplicate", "fields": {"store_id": self.store_id, "transfer_id": tid, "direction": "OUT"}},
                )
                if donor_delivery_id:
                    self._ack_delivery(tid, "DONOR_OUT", donor_delivery_id)
                continue
            pid = transfer["product_id"]
            raw_qty = transfer.get("quantity")
            if not _is_strict_int(raw_qty) or int(raw_qty) <= 0:
                logger.warning(
                    "[%s] SKIP outgoing transfer %s with invalid recommended quantity %r",
                    self.store_id,
                    tid,
                    raw_qty,
                    extra={
                        "event": "transfer_skipped",
                        "fields": {
                            "store_id": self.store_id,
                            "transfer_id": tid,
                            "direction": "OUT",
                            "status": status,
                        },
                    },
                )
                continue
            qty = int(raw_qty)
            prev_on_hand = self.inventory.products[pid].on_hand
            prev_transfers_out = self.transfers_out
            prev_units_out = self.units_out
            shipped = self.inventory.dispatch(pid, qty)
            if shipped > 0:
                self.transfers_out += 1
                self.units_out += shipped
            dispatch_outbox = OutboxItem(
                dedupe_key=f"dispatch:{tid}",
                kind="DISPATCH_CONFIRM",
                payload={"transfer_id": tid, "shipped_qty": int(shipped)},
                sim_day=self.inventory.sim_day,
            )
            if self.ledger is not None:
                try:
                    applied = self.ledger.record_transfer_and_state(
                        AppliedTransferRecord(
                            transfer_id=tid,
                            direction="OUT",
                            product_id=pid,
                            recommended_qty=qty,
                            actual_qty=shipped,
                            applied_day=self.inventory.sim_day,
                        ),
                        self.inventory.export_snapshot(),
                        self._counters(),
                        enqueue_outbox=(dispatch_outbox,),
                    )
                except Exception:
                    self.inventory.products[pid].on_hand = prev_on_hand
                    self.transfers_out = prev_transfers_out
                    self.units_out = prev_units_out
                    raise
                if not applied:
                    self.inventory.products[pid].on_hand = prev_on_hand
                    self.transfers_out = prev_transfers_out
                    self.units_out = prev_units_out
                    self._applied_transfer_ids.add(tid)
                    if donor_delivery_id:
                        self._ack_delivery(tid, "DONOR_OUT", donor_delivery_id)
                    continue
            else:
                self._applied_transfer_ids.add(tid)
                if donor_delivery_id:
                    self._ack_delivery(tid, "DONOR_OUT", donor_delivery_id)
                self._confirm_dispatch(tid, shipped)
                note = "" if shipped == qty else f" (only {shipped} available)"
                logger.info(
                    "[%s] SHIP  %3d x %s -> %s%s",
                    self.store_id,
                    shipped,
                    pid,
                    transfer["to_store_id"],
                    note,
                    extra={"event": "transfer_dispatched", "fields": {"store_id": self.store_id, "transfer_id": tid, "product_id": pid, "qty": shipped}},
                )
                continue
            self._applied_transfer_ids.add(tid)
            if donor_delivery_id:
                self._ack_delivery(tid, "DONOR_OUT", donor_delivery_id)
            note = "" if shipped == qty else f" (only {shipped} available)"
            logger.info(
                "[%s] SHIP  %3d x %s -> %s%s",
                self.store_id,
                shipped,
                pid,
                transfer["to_store_id"],
                note,
                extra={"event": "transfer_dispatched", "fields": {"store_id": self.store_id, "transfer_id": tid, "product_id": pid, "qty": shipped}},
            )

        for transfer in response.get("transfers_in", []):
            tid = str(transfer["transfer_id"])
            status = str(transfer.get("status", "")).upper()
            raw_shipped = transfer.get("shipped_qty")
            recv_delivery_id = delivery_map.get((tid, "RECEIVER_IN"))
            if (
                status != "DISPATCHED"
                or not _is_strict_int(raw_shipped)
                or int(raw_shipped) <= 0
            ):
                logger.warning(
                    "[%s] SKIP unconfirmed or non-positive incoming transfer %s (status=%s, shipped_qty=%r)",
                    self.store_id,
                    tid,
                    status,
                    raw_shipped,
                    extra={
                        "event": "transfer_skipped",
                        "fields": {
                            "store_id": self.store_id,
                            "transfer_id": tid,
                            "direction": "IN",
                            "status": status,
                        },
                    },
                )
                continue
            if self._has_applied_transfer(tid):
                logger.info(
                    "[%s] SKIP duplicate incoming transfer %s",
                    self.store_id,
                    tid,
                    extra={"event": "transfer_duplicate", "fields": {"store_id": self.store_id, "transfer_id": tid, "direction": "IN"}},
                )
                if recv_delivery_id:
                    self._ack_delivery(tid, "RECEIVER_IN", recv_delivery_id)
                continue
            pid = transfer["product_id"]
            rec_qty = int(transfer["quantity"])
            qty = int(raw_shipped)
            prev_shipments = list(self.inventory.shipments)
            prev_transfers_in = self.transfers_in
            prev_units_in = self.units_in
            self.inventory.schedule(pid, qty, lead, "transfer", tid)
            self.transfers_in += 1
            self.units_in += qty
            if self.ledger is not None:
                try:
                    applied = self.ledger.record_transfer_and_state(
                        AppliedTransferRecord(
                            transfer_id=tid,
                            direction="IN",
                            product_id=pid,
                            recommended_qty=rec_qty,
                            actual_qty=qty,
                            applied_day=self.inventory.sim_day,
                        ),
                        self.inventory.export_snapshot(),
                        self._counters(),
                    )
                except Exception:
                    self.inventory.shipments = prev_shipments
                    self.transfers_in = prev_transfers_in
                    self.units_in = prev_units_in
                    raise
                if not applied:
                    self.inventory.shipments = prev_shipments
                    self.transfers_in = prev_transfers_in
                    self.units_in = prev_units_in
                    self._applied_transfer_ids.add(tid)
                    if recv_delivery_id:
                        self._ack_delivery(tid, "RECEIVER_IN", recv_delivery_id)
                    continue
            self._applied_transfer_ids.add(tid)
            if recv_delivery_id:
                self._ack_delivery(tid, "RECEIVER_IN", recv_delivery_id)
            logger.info(
                "[%s] EXPECT%3d x %s <- %s (arrives in %d day(s))",
                self.store_id,
                qty,
                pid,
                transfer["from_store_id"],
                lead,
                extra={"event": "transfer_expected", "fields": {"store_id": self.store_id, "transfer_id": tid, "product_id": pid, "qty": qty}},
            )
            for line in transfer.get("explanation", [])[:2]:
                logger.info("[%s]        why: %s", self.store_id, line)

    def _compute_outbox_retry_delay(self, attempt_number: int) -> float:
        """Deterministic capped exponential backoff for durable outbox retries."""
        exponent = max(0, int(attempt_number) - 1)
        return min(
            self.outbox_backoff_max_seconds,
            self.outbox_backoff_base_seconds * (2 ** exponent),
        )

    @staticmethod
    def _classify_outbox_http_failure(
        kind: str,
        status: Optional[int],
        *,
        has_qty: bool = False,
    ) -> Tuple[str, bool, bool]:
        """Return ``(failure_class, permanent, stop_flushing_this_tick)``."""
        if status is None:
            return "transient_network", False, True
        if status in RETRYABLE_HTTP_STATUSES:
            return "retryable_http", False, True
        if status in {401, 403}:
            return "auth_failure", False, True
        if status == 409:
            return "http_conflict_retryable", False, False
        if status == 404:
            if kind == "DISPATCH_CONFIRM" or (kind == "RECEIPT_CONFIRM" and has_qty):
                return "not_found_qty_bearing", False, False
            return "permanent_http", True, False
        if 400 <= status < 500:
            return "permanent_http", True, False
        return "unexpected_http", False, True

    def _record_outbox_failure(
        self,
        item: OutboxRow,
        error: str,
        *,
        failure_class: str,
        permanent: bool = False,
        now: Optional[datetime] = None,
    ) -> bool:
        assert self.ledger is not None
        effective_now = now if now is not None else self._clock_fn()
        next_attempt_number = item.attempts + 1
        should_quarantine = permanent or next_attempt_number >= self.outbox_max_attempts
        next_attempt_at = (
            None
            if should_quarantine
            else effective_now + timedelta(seconds=self._compute_outbox_retry_delay(next_attempt_number))
        )
        quarantined = self.ledger.mark_outbox_failed(
            item.event_id,
            error,
            failure_class=failure_class,
            next_attempt_at=next_attempt_at,
            quarantine=should_quarantine,
            now=effective_now,
        )
        if quarantined:
            logger.error(
                "[%s] quarantined outbox event %d (%s, class=%s, attempts=%d)",
                self.store_id,
                item.event_id,
                item.kind,
                failure_class,
                next_attempt_number,
                extra={
                    "event": "outbox_event_quarantined",
                    "fields": {
                        "store_id": self.store_id,
                        "event_id": item.event_id,
                        "kind": item.kind,
                        "failure_class": failure_class,
                        "attempts": next_attempt_number,
                    },
                },
            )
        return quarantined

    def flush_outbox(self, limit: int = 20, *, now: Optional[datetime] = None) -> int:
        """Drain eligible queued confirmations and offline sales events idempotently."""
        if self.ledger is None:
            return 0
        effective_now = now if now is not None else self._clock_fn()
        items = self.ledger.pending_outbox(limit=limit, now=effective_now)
        sent = 0
        for item in items:
            ok, stop = self._send_outbox_item(item, now=effective_now)
            if ok:
                sent += 1
            if stop:
                break
        return sent

    def _send_outbox_item(
        self,
        item: OutboxRow,
        *,
        now: Optional[datetime] = None,
    ) -> Tuple[bool, bool]:
        """Return ``(sent_or_dropped, stop_flushing_this_tick)``."""
        assert self.ledger is not None
        effective_now = now if now is not None else self._clock_fn()
        if item.kind == "DISPATCH_CONFIRM":
            raw_tid = item.payload.get("transfer_id") if isinstance(item.payload, dict) else None
            tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
            raw_qty = item.payload.get("shipped_qty") if isinstance(item.payload, dict) else None
            if not tid or not _is_strict_int(raw_qty) or int(raw_qty) < 0:
                self._record_outbox_failure(
                    item,
                    "invalid DISPATCH_CONFIRM payload",
                    failure_class="invalid_payload",
                    permanent=True,
                    now=effective_now,
                )
                logger.error(
                    "[%s] invalid DISPATCH_CONFIRM payload for event %d",
                    self.store_id,
                    item.event_id,
                    extra={"event": "dispatch_confirm_invalid_payload", "fields": {"store_id": self.store_id, "event_id": item.event_id}},
                )
                return False, False
            shipped_qty = int(raw_qty)
            response, status, error = self._request_with_retry(
                "POST",
                f"/api/v1/transfers/{tid}/dispatched",
                json_body={"shipped_qty": shipped_qty},
                headers={"Content-Type": "application/json"},
            )
            if response is not None and 200 <= response.status_code < 300:
                try:
                    ack = response.json()
                except ValueError:
                    ack = None
                if _valid_dispatch_ack(ack, tid, shipped_qty):
                    self.ledger.mark_outbox_sent(item.event_id)
                    return True, False
                self._record_outbox_failure(
                    item,
                    "invalid dispatch acknowledgement",
                    failure_class="invalid_ack",
                    permanent=False,
                    now=effective_now,
                )
                logger.error(
                    "[%s] invalid dispatch ack for %s (kept in outbox)",
                    self.store_id,
                    tid,
                    extra={
                        "event": "dispatch_confirm_invalid_ack",
                        "fields": {
                            "store_id": self.store_id,
                            "transfer_id": tid,
                            "request_id": self.last_request_id,
                        },
                    },
                )
                return False, False
            failure_class, permanent, stop = self._classify_outbox_http_failure(
                item.kind,
                status,
                has_qty=True,
            )
            self._record_outbox_failure(
                item,
                error,
                failure_class=failure_class,
                permanent=permanent,
                now=effective_now,
            )
            logger.warning(
                "[%s] dispatch confirm failed for %s (%s; kept in outbox)",
                self.store_id,
                tid,
                error,
                extra={
                    "event": "dispatch_confirm_conflict" if status == 409 else "dispatch_confirm_deferred",
                    "fields": {
                        "store_id": self.store_id,
                        "transfer_id": tid,
                        "status": status,
                        "failure_class": failure_class,
                        "request_id": self.last_request_id,
                    },
                },
            )
            return False, stop

        if item.kind == "RECEIPT_CONFIRM":
            raw_tid = item.payload.get("transfer_id") if isinstance(item.payload, dict) else None
            tid = raw_tid.strip() if isinstance(raw_tid, str) else ""
            if not tid:
                self._record_outbox_failure(
                    item,
                    "invalid RECEIPT_CONFIRM payload",
                    failure_class="invalid_payload",
                    permanent=True,
                    now=effective_now,
                )
                logger.error(
                    "[%s] invalid RECEIPT_CONFIRM payload for event %d",
                    self.store_id,
                    item.event_id,
                    extra={
                        "event": "receipt_confirm_invalid_payload",
                        "fields": {"store_id": self.store_id, "event_id": item.event_id},
                    },
                )
                return False, False
            has_qty = "received_qty" in item.payload and item.payload["received_qty"] is not None
            expected_qty: Optional[int] = None
            json_body: Optional[dict] = None
            headers: Optional[Dict[str, str]] = None
            if has_qty:
                raw_recv = item.payload["received_qty"]
                if not _is_strict_int(raw_recv) or int(raw_recv) < 0:
                    self._record_outbox_failure(
                        item,
                        "invalid RECEIPT_CONFIRM payload",
                        failure_class="invalid_payload",
                        permanent=True,
                        now=effective_now,
                    )
                    return False, False
                expected_qty = int(raw_recv)
                json_body = {"received_qty": expected_qty}
                headers = {"Content-Type": "application/json"}
            response, status, error = self._request_with_retry(
                "POST",
                f"/api/v1/transfers/{tid}/received",
                json_body=json_body,
                headers=headers,
            )
            if response is not None and 200 <= response.status_code < 300:
                try:
                    ack = response.json()
                except ValueError:
                    ack = None
                if _valid_receipt_ack(ack, tid, expected_qty):
                    self.ledger.mark_outbox_sent(item.event_id)
                    return True, False
                self._record_outbox_failure(
                    item,
                    "invalid receipt acknowledgement",
                    failure_class="invalid_ack",
                    permanent=False,
                    now=effective_now,
                )
                logger.error(
                    "[%s] invalid receipt ack for %s (kept in outbox)",
                    self.store_id,
                    tid,
                    extra={
                        "event": "receipt_confirm_invalid_ack",
                        "fields": {
                            "store_id": self.store_id,
                            "transfer_id": tid,
                            "request_id": self.last_request_id,
                        },
                    },
                )
                return False, False
            if status == 404 and not has_qty:
                logger.warning(
                    "[%s] dropping legacy receipt confirm for unknown transfer %s",
                    self.store_id,
                    tid,
                    extra={"event": "receipt_confirm_dropped", "fields": {"store_id": self.store_id, "transfer_id": tid}},
                )
                self.ledger.mark_outbox_sent(item.event_id)
                return False, False
            failure_class, permanent, stop = self._classify_outbox_http_failure(
                item.kind,
                status,
                has_qty=has_qty,
            )
            self._record_outbox_failure(
                item,
                error,
                failure_class=failure_class,
                permanent=permanent,
                now=effective_now,
            )
            logger.warning(
                "[%s] receipt confirm deferred for %s (%s)",
                self.store_id,
                tid,
                error,
                extra={
                    "event": "receipt_confirm_deferred",
                    "fields": {
                        "store_id": self.store_id,
                        "transfer_id": tid,
                        "status": status,
                        "failure_class": failure_class,
                        "request_id": self.last_request_id,
                    },
                },
            )
            return False, stop

        if item.kind == "SALES_BATCH":
            response, status, error = self._request_with_retry(
                "POST",
                "/api/v1/sales",
                json_body=item.payload,
                headers={"Content-Type": "application/json"},
            )
            if response is not None and 200 <= response.status_code < 300:
                self.ledger.mark_outbox_sent(item.event_id)
                return True, False
            failure_class, permanent, stop = self._classify_outbox_http_failure(
                item.kind,
                status,
                has_qty=False,
            )
            self._record_outbox_failure(
                item,
                error,
                failure_class=failure_class,
                permanent=permanent,
                now=effective_now,
            )
            logger.warning(
                "[%s] sales replay deferred (%s)",
                self.store_id,
                error,
                extra={
                    "event": "sales_replay_deferred",
                    "fields": {
                        "store_id": self.store_id,
                        "status": status,
                        "failure_class": failure_class,
                        "request_id": self.last_request_id,
                    },
                },
            )
            return False, stop

        self._record_outbox_failure(
            item,
            f"unknown outbox kind {item.kind}",
            failure_class="invalid_payload",
            permanent=True,
            now=effective_now,
        )
        return False, False

    def _confirm_dispatch(self, transfer_id: str, shipped_qty: int) -> None:
        """Best-effort dispatch confirmation used only when persistence is disabled."""
        response, _status, error = self._request_with_retry(
            "POST",
            f"/api/v1/transfers/{transfer_id}/dispatched",
            json_body={"shipped_qty": int(shipped_qty)},
            headers={"Content-Type": "application/json"},
        )
        if response is None or not (200 <= response.status_code < 300):
            logger.warning(
                "[%s] dispatch confirm failed for %s (%s)",
                self.store_id,
                transfer_id,
                error,
                extra={
                    "event": "dispatch_confirm_failed",
                    "fields": {
                        "store_id": self.store_id,
                        "transfer_id": transfer_id,
                        "request_id": self.last_request_id,
                    },
                },
            )

    def _confirm_receipt(self, transfer_id: str, received_qty: Optional[int] = None) -> None:
        """Best-effort receipt confirmation used only when persistence is disabled."""
        json_body = {"received_qty": int(received_qty)} if received_qty is not None else None
        headers = {"Content-Type": "application/json"} if json_body is not None else None
        response, status, error = self._request_with_retry(
            "POST",
            f"/api/v1/transfers/{transfer_id}/received",
            json_body=json_body,
            headers=headers,
        )
        if response is None or not (200 <= response.status_code < 300):
            logger.warning(
                "[%s] receipt confirm failed for %s (%s)",
                self.store_id,
                transfer_id,
                error,
                extra={
                    "event": "receipt_confirm_failed",
                    "fields": {
                        "store_id": self.store_id,
                        "transfer_id": transfer_id,
                        "request_id": self.last_request_id,
                    },
                },
            )

    # ------------------------------------------------------------------- tick
    def tick(self) -> None:
        self.inventory.advance_day()

        arrived = self.inventory.receive_arrivals()
        receipt_outbox: List[OutboxItem] = []
        for shipment in arrived:
            logger.info(
                "[%s] RECV  %3d x %s (%s)",
                self.store_id,
                shipment.quantity,
                shipment.product_id,
                shipment.source,
                extra={"event": "shipment_received", "fields": {"store_id": self.store_id, "product_id": shipment.product_id, "qty": shipment.quantity, "source": shipment.source}},
            )
            if shipment.source == "transfer" and shipment.reference:
                if self.ledger is not None:
                    receipt_outbox.append(
                        OutboxItem(
                            dedupe_key=f"receipt:{shipment.reference}",
                            kind="RECEIPT_CONFIRM",
                            payload={
                                "transfer_id": shipment.reference,
                                "received_qty": int(shipment.quantity),
                            },
                            sim_day=self.inventory.sim_day,
                        )
                    )
                else:
                    self._confirm_receipt(shipment.reference, shipment.quantity)

        lost = self.inventory.sell_one_day()
        orders = self.inventory.supplier_review()

        # Hybrid StoreAgent (D1): compute local alerts even when cloud is offline.
        alerts = self._evaluate_local_agent()

        # Commit local truth atomically BEFORE any network call.
        if self.ledger is not None:
            self.ledger.save_tick_state(
                self.inventory.export_snapshot(),
                self._counters(),
                enqueue_outbox=receipt_outbox,
                local_alerts=alerts,
            )

        response = self.push_state()

        total_lost = sum(lost.values())
        summary = self.inventory.summary()
        header = (
            f"[{self.store_id}] day {self.inventory.sim_day:>3} "
            f"({self.inventory.current_date}) | on hand {summary['on_hand']:>5} "
            f"| in transit {summary['in_transit']:>4} | lost today {total_lost:>3}"
        )
        logger.info(
            header,
            extra={
                "event": "edge_tick",
                "fields": {
                    "store_id": self.store_id,
                    "sim_day": self.inventory.sim_day,
                    "on_hand": summary["on_hand"],
                    "in_transit": summary["in_transit"],
                    "lost_today": total_lost,
                },
            },
        )

        if orders:
            units = sum(q for _, q in orders)
            logger.info(
                "[%s] SUPPLIER order placed: %d lines, %d units",
                self.store_id,
                len(orders),
                units,
                extra={"event": "supplier_order", "fields": {"store_id": self.store_id, "lines": len(orders), "units": units}},
            )

        if response:
            self.apply_transfers(response)
            self._print_worst_lines(response)
            self.flush_outbox()
        else:
            self._print_local_alerts()

    def _print_worst_lines(self, response: dict, top: int = 3) -> None:
        """Show the products this store should worry about most."""
        metrics = sorted(response.get("metrics", []), key=lambda m: m.get("days_of_cover", 999))
        for m in metrics[:top]:
            if m["status"] in ("HEALTHY", "EXCESS"):
                continue
            mark = STATUS_MARK.get(m["status"], "  ")
            logger.info(
                "[%s] %s %-22s stock %4d | cover %5.1fd | risk %s",
                self.store_id,
                mark,
                m["product_name"][:22],
                m["on_hand"],
                m["days_of_cover"],
                m["stockout_risk"],
            )

    def _print_local_alerts(self, top: int = 3) -> None:
        """Surface local fallback StoreAgent alerts while operating offline (D1)."""
        shortages = sorted(
            (a for a in self.local_alerts if a["kind"] == "SHORTAGE"),
            key=lambda a: float(a["days_of_cover"]),
        )
        for alert in shortages[:top]:
            logger.warning(
                "[%s] [LOCAL] !! %-22s stock %4d | cover %5.1fd | risk %s",
                self.store_id,
                str(alert["product_name"])[:22],
                int(alert["on_hand"]),
                float(alert["days_of_cover"]),
                alert["stockout_risk"],
                extra={"event": "local_shortage_alert", "fields": {"store_id": self.store_id, "product_id": alert.get("product_id")}},
            )

    # ------------------------------------------------------------------- loop
    def run(self, days: int, tick_seconds: float) -> None:
        logger.info("=" * 78)
        logger.info("EDGE NODE  %s - %s", self.store_id, self.store.name)
        logger.info("cloud      %s", self.cloud_url)
        logger.info("source     %s", self.sales_source.describe())
        logger.info(
            "ledger     %s",
            self.ledger_path if self.ledger is not None else "disabled (in-memory)",
        )
        logger.info("schedule   %d simulated days, %ss per day", days, tick_seconds)
        logger.info(
            "start date %s | day %d | stock %s units",
            self.inventory.current_date,
            self.inventory.sim_day,
            self.inventory.summary()["on_hand"],
        )
        logger.info("=" * 78)

        try:
            for _ in range(days):
                self.tick()
                time.sleep(tick_seconds)
        except KeyboardInterrupt:
            logger.info("[%s] stopped by user", self.store_id)
        finally:
            self.print_report()
            self.close()

    def print_report(self) -> None:
        summary = self.inventory.summary()
        served = summary["units_sold"] + summary["units_lost"]
        fill_rate = 100.0 * summary["units_sold"] / served if served else 100.0
        logger.info("-" * 78)
        logger.info("[%s] FINAL after %d days", self.store_id, self.inventory.sim_day)
        logger.info("  units sold         : %.0f", summary["units_sold"])
        logger.info("  units lost         : %.0f", summary["units_lost"])
        logger.info("  fill rate          : %.2f%%", fill_rate)
        logger.info("  holding cost       : %.0f", summary["holding_cost"])
        logger.info("  transfers received : %d (%d units)", self.transfers_in, self.units_in)
        logger.info("  transfers shipped  : %d (%d units)", self.transfers_out, self.units_out)
        logger.info("  offline ticks      : %d", self.offline_ticks)
        logger.info("-" * 78)

    def close(self) -> None:
        """Close SQLite ledger handle and owned HTTP session cleanly (Windows-safe)."""
        if self.ledger is not None:
            self.ledger.close()
            self.ledger = None
        if self._owns_session:
            self.session.close()

    def __enter__(self) -> "EdgeNode":
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one store's edge service")
    parser.add_argument("--store-id", required=True, help="e.g. S1")
    parser.add_argument("--config", default=None)
    parser.add_argument("--cloud-url", default=None, help="overrides CLOUD_URL / config")
    parser.add_argument("--days", type=int, default=None, help="required positive simulated days to run")
    parser.add_argument("--tick-seconds", type=float, default=None)
    parser.add_argument("--ledger-path", default=None, help="custom path for per-store SQLite ledger")
    parser.add_argument("--no-persist", action="store_true", help="disable durable SQLite ledger")
    parser.add_argument("--reset-ledger", action="store_true", help="wipe existing ledger before start (requires --confirm-reset-ledger)")
    parser.add_argument(
        "--confirm-reset-ledger",
        action="store_true",
        help="explicit confirmation required when using --reset-ledger",
    )
    parser.add_argument(
        "--load-dotenv",
        action="store_true",
        help="explicitly opt in to loading environment variables from repository .env",
    )
    parser.add_argument("--replay-csv", default=None, help="CSV file to replay via CsvReplaySource")
    args = parser.parse_args()

    if args.days is None or args.days <= 0:
        parser.error("--days must be an explicit positive integer to execute simulation ticks")
    if args.reset_ledger and not args.confirm_reset_ledger:
        parser.error(
            "--reset-ledger requires --confirm-reset-ledger to confirm permanent deletion "
            "of local ledger data"
        )

    if args.load_dotenv:
        load_dotenv_if_present()
    configure_logging(
        level=log_level(load_dotenv=args.load_dotenv),
        log_format=log_format(load_dotenv=args.load_dotenv),
        service_name=f"edge_{args.store_id}",
    )
    persist = False if args.no_persist else None
    node = EdgeNode(
        args.store_id,
        args.config,
        args.cloud_url,
        persist=persist,
        ledger_path=args.ledger_path,
        reset_ledger=args.reset_ledger,
        confirm_reset_ledger=args.confirm_reset_ledger,
        load_dotenv=args.load_dotenv,
        replay_csv=args.replay_csv,
    )

    days = args.days
    tick_seconds = args.tick_seconds
    if tick_seconds is None:
        tick_seconds = float(os.getenv("EDGE_TICK_SECONDS", node.cfg.edge.tick_seconds))

    node.run(days=days, tick_seconds=tick_seconds)


if __name__ == "__main__":
    sys.exit(main())
