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
import os
import random
import sys
import time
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
    store_api_key,
)
from common.schemas import ProductMetrics, StockStatus, StoreStateUpdate
from edge_service.ledger_store import (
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
UNAUTHORIZED_TRANSFER_STATUSES = frozenset({"PROPOSED", "REJECTED", "EXPIRED"})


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
        sales_source: Optional[SalesSource] = None,
        replay_csv: Optional[str | Path] = None,
        http_session: Optional[requests.Session] = None,
        sleep_fn: Optional[Callable[[float], None]] = None,
        rng: Optional[random.Random] = None,
    ):
        load_dotenv_if_present()
        self.cfg = load_config(config_path)
        self.store_id = store_id
        self.store = self.cfg.store(store_id)
        self.cloud_url = (cloud_url or cloud_base_url(self.cfg)).rstrip("/")

        self._owns_session = http_session is None
        self.session = http_session if http_session is not None else requests.Session()
        edge_key = store_api_key(store_id)
        if edge_key:
            self.session.headers["X-API-Key"] = edge_key

        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._rng = rng if rng is not None else random.Random()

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
        self._applied_transfer_ids: Set[str] = set()
        self.resumed_from_ledger = False

        # Durable per-store SQLite ledger (Q13).
        should_persist = (
            persist
            if persist is not None
            else edge_persist_ledger(self.cfg.edge.persist_ledger)
        )
        self.ledger: Optional[EdgeLedgerStore] = None
        self.ledger_path: Optional[Path] = None
        if should_persist:
            resolved_path = (
                Path(ledger_path)
                if ledger_path is not None
                else edge_ledger_dir(self.cfg.edge.ledger_dir) / f"edge_{store_id}.db"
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
                    print(
                        f"[{self.store_id}] resumed ledger '{self.ledger_path}' at "
                        f"day {self.inventory.sim_day} ({self.inventory.current_date}) | "
                        f"on hand {self.inventory.summary()['on_hand']} | "
                        f"in transit {self.inventory.summary()['in_transit']}"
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
            try:
                response = self.session.request(
                    method=method,
                    url=url,
                    data=data,
                    json=json_body,
                    headers=headers,
                    timeout=req_timeout,
                )
                status = response.status_code
                if 200 <= status < 300:
                    return response, status, ""

                detail = _safe_error_detail(response)
                suffix = f": {detail}" if detail else ""
                last_status = status
                last_error = f"HTTP {status}{suffix}"

                if status in RETRYABLE_HTTP_STATUSES and attempt < max_retries:
                    self._sleep_fn(self._compute_backoff(attempt))
                    continue
                return response, status, last_error
            except (requests.ConnectionError, requests.Timeout) as exc:
                last_status = None
                last_error = exc.__class__.__name__
                if attempt < max_retries:
                    self._sleep_fn(self._compute_backoff(attempt))
                    continue
                return None, None, last_error
            except requests.RequestException as exc:
                return None, None, exc.__class__.__name__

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
            print(
                f"[{self.store_id}] cloud rejected state ({error}) - "
                f"trading locally, check config/credentials. Offline ticks: {self.offline_ticks}"
            )
        else:
            print(
                f"[{self.store_id}] cloud unreachable ({error}) - "
                f"trading locally, will retry. Offline ticks: {self.offline_ticks}"
            )
        return None

    def _has_applied_transfer(self, transfer_id: str) -> bool:
        if transfer_id in self._applied_transfer_ids:
            return True
        if self.ledger is not None and self.ledger.has_applied_transfer(transfer_id):
            self._applied_transfer_ids.add(transfer_id)
            return True
        return False

    def apply_transfers(self, response: dict) -> None:
        """Apply outgoing/incoming transfers exactly once (replay-safe & atomic)."""
        lead = self.cfg.policy.transfer_lead_time_days

        for transfer in response.get("transfers_out", []):
            tid = str(transfer["transfer_id"])
            status = str(transfer.get("status", "")).upper()
            if status in UNAUTHORIZED_TRANSFER_STATUSES:
                print(f"[{self.store_id}] SKIP unapproved outgoing transfer {tid} (status={status})")
                continue
            if self._has_applied_transfer(tid):
                print(f"[{self.store_id}] SKIP duplicate outgoing transfer {tid}")
                continue
            pid = transfer["product_id"]
            qty = int(transfer["quantity"])
            shipped = self.inventory.dispatch(pid, qty)
            self.transfers_out += 1
            self.units_out += shipped
            if self.ledger is not None:
                self.ledger.record_transfer_and_state(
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
                )
            self._applied_transfer_ids.add(tid)
            note = "" if shipped == qty else f" (only {shipped} available)"
            print(
                f"[{self.store_id}] SHIP  {shipped:>3} x {pid} "
                f"-> {transfer['to_store_id']}{note}"
            )

        for transfer in response.get("transfers_in", []):
            tid = str(transfer["transfer_id"])
            status = str(transfer.get("status", "")).upper()
            if status in UNAUTHORIZED_TRANSFER_STATUSES:
                print(f"[{self.store_id}] SKIP unapproved incoming transfer {tid} (status={status})")
                continue
            if self._has_applied_transfer(tid):
                print(f"[{self.store_id}] SKIP duplicate incoming transfer {tid}")
                continue
            pid = transfer["product_id"]
            qty = int(transfer["quantity"])
            self.inventory.schedule(pid, qty, lead, "transfer", tid)
            self.transfers_in += 1
            self.units_in += qty
            if self.ledger is not None:
                self.ledger.record_transfer_and_state(
                    AppliedTransferRecord(
                        transfer_id=tid,
                        direction="IN",
                        product_id=pid,
                        recommended_qty=qty,
                        actual_qty=qty,
                        applied_day=self.inventory.sim_day,
                    ),
                    self.inventory.export_snapshot(),
                    self._counters(),
                )
            self._applied_transfer_ids.add(tid)
            print(
                f"[{self.store_id}] EXPECT{qty:>3} x {pid} "
                f"<- {transfer['from_store_id']} (arrives in {lead} day(s))"
            )
            for line in transfer.get("explanation", [])[:2]:
                print(f"[{self.store_id}]        why: {line}")

    def flush_outbox(self, limit: int = 20) -> int:
        """Drain queued receipt confirmations and offline sales events idempotently."""
        if self.ledger is None:
            return 0
        items = self.ledger.pending_outbox(limit=limit)
        sent = 0
        for item in items:
            ok, stop = self._send_outbox_item(item)
            if ok:
                sent += 1
            if stop:
                break
        return sent

    def _send_outbox_item(self, item: OutboxRow) -> Tuple[bool, bool]:
        """Return ``(sent_or_dropped, stop_flushing_this_tick)``."""
        assert self.ledger is not None
        if item.kind == "RECEIPT_CONFIRM":
            tid = str(item.payload["transfer_id"])
            response, status, error = self._request_with_retry(
                "POST",
                f"/api/v1/transfers/{tid}/received",
            )
            if response is not None and 200 <= response.status_code < 300:
                self.ledger.mark_outbox_sent(item.event_id)
                return True, False
            if status == 404:
                print(f"[{self.store_id}] dropping receipt confirm for unknown transfer {tid}")
                self.ledger.mark_outbox_sent(item.event_id)
                return False, False
            self.ledger.mark_outbox_failed(item.event_id, error)
            print(f"[{self.store_id}] receipt confirm deferred for {tid} ({error})")
            stop = status is None or status in RETRYABLE_HTTP_STATUSES or status in {401, 403}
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
            self.ledger.mark_outbox_failed(item.event_id, error)
            print(f"[{self.store_id}] sales replay deferred ({error})")
            stop = status is None or status in RETRYABLE_HTTP_STATUSES or status in {401, 403}
            return False, stop

        self.ledger.mark_outbox_failed(item.event_id, f"unknown outbox kind {item.kind}")
        return False, False

    def _confirm_receipt(self, transfer_id: str) -> None:
        """Best-effort receipt confirmation used only when persistence is disabled."""
        response, status, error = self._request_with_retry(
            "POST",
            f"/api/v1/transfers/{transfer_id}/received",
        )
        if response is None or not (200 <= response.status_code < 300):
            print(f"[{self.store_id}] receipt confirm failed for {transfer_id} ({error})")

    # ------------------------------------------------------------------- tick
    def tick(self) -> None:
        self.inventory.advance_day()

        arrived = self.inventory.receive_arrivals()
        receipt_outbox: List[OutboxItem] = []
        for shipment in arrived:
            print(
                f"[{self.store_id}] RECV  {shipment.quantity:>3} x {shipment.product_id} "
                f"({shipment.source})"
            )
            if shipment.source == "transfer" and shipment.reference:
                if self.ledger is not None:
                    receipt_outbox.append(
                        OutboxItem(
                            dedupe_key=f"receipt:{shipment.reference}",
                            kind="RECEIPT_CONFIRM",
                            payload={"transfer_id": shipment.reference},
                            sim_day=self.inventory.sim_day,
                        )
                    )
                else:
                    self._confirm_receipt(shipment.reference)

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
        print(header)

        if orders:
            units = sum(q for _, q in orders)
            print(f"[{self.store_id}] SUPPLIER order placed: {len(orders)} lines, {units} units")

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
            print(
                f"[{self.store_id}] {mark} {m['product_name'][:22]:<22} "
                f"stock {m['on_hand']:>4} | cover {m['days_of_cover']:>5.1f}d "
                f"| risk {m['stockout_risk']}"
            )

    def _print_local_alerts(self, top: int = 3) -> None:
        """Surface local fallback StoreAgent alerts while operating offline (D1)."""
        shortages = sorted(
            (a for a in self.local_alerts if a["kind"] == "SHORTAGE"),
            key=lambda a: float(a["days_of_cover"]),
        )
        for alert in shortages[:top]:
            print(
                f"[{self.store_id}] [LOCAL] !! {str(alert['product_name'])[:22]:<22} "
                f"stock {int(alert['on_hand']):>4} | cover {float(alert['days_of_cover']):>5.1f}d "
                f"| risk {alert['stockout_risk']}"
            )

    # ------------------------------------------------------------------- loop
    def run(self, days: int, tick_seconds: float) -> None:
        print("=" * 78)
        print(f"EDGE NODE  {self.store_id} - {self.store.name}")
        print(f"cloud      {self.cloud_url}")
        print(f"source     {self.sales_source.describe()}")
        print(f"ledger     {self.ledger_path if self.ledger is not None else 'disabled (in-memory)'}")
        print(f"schedule   {days} simulated days, {tick_seconds}s per day")
        print(
            f"start date {self.inventory.current_date} | day {self.inventory.sim_day} | "
            f"stock {self.inventory.summary()['on_hand']} units"
        )
        print("=" * 78)

        try:
            for _ in range(days):
                self.tick()
                time.sleep(tick_seconds)
        except KeyboardInterrupt:
            print(f"\n[{self.store_id}] stopped by user")
        finally:
            self.print_report()
            self.close()

    def print_report(self) -> None:
        summary = self.inventory.summary()
        served = summary["units_sold"] + summary["units_lost"]
        fill_rate = 100.0 * summary["units_sold"] / served if served else 100.0
        print("-" * 78)
        print(f"[{self.store_id}] FINAL after {self.inventory.sim_day} days")
        print(f"  units sold         : {summary['units_sold']:.0f}")
        print(f"  units lost         : {summary['units_lost']:.0f}")
        print(f"  fill rate          : {fill_rate:.2f}%")
        print(f"  holding cost       : {summary['holding_cost']:.0f}")
        print(f"  transfers received : {self.transfers_in} ({self.units_in} units)")
        print(f"  transfers shipped  : {self.transfers_out} ({self.units_out} units)")
        print(f"  offline ticks      : {self.offline_ticks}")
        print("-" * 78)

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
    parser.add_argument("--days", type=int, default=None, help="simulated days to run")
    parser.add_argument("--tick-seconds", type=float, default=None)
    parser.add_argument("--ledger-path", default=None, help="custom path for per-store SQLite ledger")
    parser.add_argument("--no-persist", action="store_true", help="disable durable SQLite ledger")
    parser.add_argument("--reset-ledger", action="store_true", help="wipe existing ledger before start")
    parser.add_argument("--replay-csv", default=None, help="CSV file to replay via CsvReplaySource")
    args = parser.parse_args()

    load_dotenv_if_present()
    persist = False if args.no_persist else None
    node = EdgeNode(
        args.store_id,
        args.config,
        args.cloud_url,
        persist=persist,
        ledger_path=args.ledger_path,
        reset_ledger=args.reset_ledger,
        replay_csv=args.replay_csv,
    )

    days = args.days if args.days is not None else node.cfg.simulation.horizon_days
    tick_seconds = args.tick_seconds
    if tick_seconds is None:
        tick_seconds = float(os.getenv("EDGE_TICK_SECONDS", node.cfg.edge.tick_seconds))

    node.run(days=days, tick_seconds=tick_seconds)


if __name__ == "__main__":
    sys.exit(main())
