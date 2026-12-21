"""
Edge service - one process per store.

Run one terminal per store:
    python -m edge_service.main --store-id S1
    python -m edge_service.main --store-id S2
    python -m edge_service.main --store-id S3

Each tick (default: 3 real seconds = 1 simulated day) the node:

    1. receives shipments that have arrived
    2. serves one day of customer demand from local stock
    3. runs the weekly supplier order-up-to review
    4. POSTs its state summary to the cloud
    5. applies the transfers the cloud sends back

If the cloud is unreachable the store keeps trading and retries on the next
tick - the edge never blocks on the network.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path
from typing import Optional

import pandas as pd
import requests

from common.config import (
    DATA_DIR,
    cloud_base_url,
    load_config,
    load_dotenv_if_present,
    store_api_key,
)
from common.schemas import StoreStateUpdate
from edge_service.local_state import LocalInventory
from simulation.demand_model import DemandModel

STATUS_MARK = {"SHORTAGE": "!!", "LOW": "! ", "HEALTHY": "  ", "EXCESS": "++"}


class EdgeNode:
    """The Store Agent's runtime: local simulation + cloud client."""

    def __init__(self, store_id: str, config_path: Optional[str] = None, cloud_url: Optional[str] = None):
        load_dotenv_if_present()
        self.cfg = load_config(config_path)
        self.store_id = store_id
        self.store = self.cfg.store(store_id)
        self.cloud_url = (cloud_url or cloud_base_url(self.cfg)).rstrip("/")
        self.session = requests.Session()
        edge_key = store_api_key(store_id)
        if edge_key:
            self.session.headers["X-API-Key"] = edge_key

        self.demand_model = DemandModel(self.cfg)
        history = self._load_history()
        self.inventory = LocalInventory(self.cfg, store_id, self.demand_model, history)

        self.transfers_in = 0
        self.transfers_out = 0
        self.units_in = 0
        self.units_out = 0
        self.offline_ticks = 0

    # ------------------------------------------------------------------ setup
    def _load_history(self) -> Optional[pd.DataFrame]:
        path = Path(DATA_DIR / "sales_history.csv")
        if not path.exists():
            print(f"[{self.store_id}] WARNING: {path} missing - starting with no sales history.")
            print(f"[{self.store_id}] Run:  python -m simulation.generate_data")
            return None
        df = pd.read_csv(path, parse_dates=["date"])
        return df[df["store_id"] == self.store_id]

    # ------------------------------------------------------------------ cloud
    def push_state(self) -> Optional[dict]:
        payload = StoreStateUpdate(
            store_id=self.store_id,
            store_name=self.store.name,
            sim_day=self.inventory.sim_day,
            as_of_date=self.inventory.current_date,
            products=self.inventory.to_product_states(self.cfg.edge.recent_sales_window),
        )
        try:
            response = self.session.post(
                f"{self.cloud_url}/api/v1/state",
                data=payload.model_dump_json(),
                headers={"Content-Type": "application/json"},
                timeout=15,
            )
            response.raise_for_status()
            self.offline_ticks = 0
            return response.json()
        except requests.RequestException as exc:
            self.offline_ticks += 1
            print(f"[{self.store_id}] cloud unreachable ({exc.__class__.__name__}) - "
                  f"trading locally, will retry. Offline ticks: {self.offline_ticks}")
            return None

    def apply_transfers(self, response: dict) -> None:
        """Ship outgoing units now; expect incoming units after the lead time."""
        lead = self.cfg.policy.transfer_lead_time_days

        for transfer in response.get("transfers_out", []):
            shipped = self.inventory.dispatch(transfer["product_id"], transfer["quantity"])
            self.transfers_out += 1
            self.units_out += shipped
            note = "" if shipped == transfer["quantity"] else f" (only {shipped} available)"
            print(f"[{self.store_id}] SHIP  {shipped:>3} x {transfer['product_id']} "
                  f"-> {transfer['to_store_id']}{note}")

        for transfer in response.get("transfers_in", []):
            self.inventory.schedule(
                transfer["product_id"], transfer["quantity"], lead, "transfer", transfer["transfer_id"]
            )
            self.transfers_in += 1
            self.units_in += transfer["quantity"]
            print(f"[{self.store_id}] EXPECT{transfer['quantity']:>3} x {transfer['product_id']} "
                  f"<- {transfer['from_store_id']} (arrives in {lead} day(s))")
            for line in transfer.get("explanation", [])[:2]:
                print(f"[{self.store_id}]        why: {line}")

    # ------------------------------------------------------------------- tick
    def tick(self) -> None:
        self.inventory.advance_day()

        arrived = self.inventory.receive_arrivals()
        for shipment in arrived:
            print(f"[{self.store_id}] RECV  {shipment.quantity:>3} x {shipment.product_id} "
                  f"({shipment.source})")
            if shipment.source == "transfer" and shipment.reference:
                self._confirm_receipt(shipment.reference)

        lost = self.inventory.sell_one_day()
        orders = self.inventory.supplier_review()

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

    def _confirm_receipt(self, transfer_id: str) -> None:
        try:
            self.session.post(
                f"{self.cloud_url}/api/v1/transfers/{transfer_id}/received", timeout=10
            )
        except requests.RequestException:
            pass  # confirmation is best-effort, never block the store

    def _print_worst_lines(self, response: dict, top: int = 3) -> None:
        """Show the products this store should worry about most."""
        metrics = sorted(response.get("metrics", []), key=lambda m: m.get("days_of_cover", 999))
        for m in metrics[:top]:
            if m["status"] in ("HEALTHY", "EXCESS"):
                continue
            mark = STATUS_MARK.get(m["status"], "  ")
            print(f"[{self.store_id}] {mark} {m['product_name'][:22]:<22} "
                  f"stock {m['on_hand']:>4} | cover {m['days_of_cover']:>5.1f}d "
                  f"| risk {m['stockout_risk']}")

    # ------------------------------------------------------------------- loop
    def run(self, days: int, tick_seconds: float) -> None:
        print("=" * 78)
        print(f"EDGE NODE  {self.store_id} - {self.store.name}")
        print(f"cloud      {self.cloud_url}")
        print(f"schedule   {days} simulated days, {tick_seconds}s per day")
        print(f"start date {self.inventory.current_date} | opening stock "
              f"{self.inventory.summary()['on_hand']} units")
        print("=" * 78)

        try:
            for _ in range(days):
                self.tick()
                time.sleep(tick_seconds)
        except KeyboardInterrupt:
            print(f"\n[{self.store_id}] stopped by user")

        self.print_report()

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
        print("-" * 78)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one store's edge service")
    parser.add_argument("--store-id", required=True, help="e.g. S1")
    parser.add_argument("--config", default=None)
    parser.add_argument("--cloud-url", default=None, help="overrides CLOUD_URL / config")
    parser.add_argument("--days", type=int, default=None, help="simulated days to run")
    parser.add_argument("--tick-seconds", type=float, default=None)
    args = parser.parse_args()

    load_dotenv_if_present()
    node = EdgeNode(args.store_id, args.config, args.cloud_url)

    days = args.days if args.days is not None else node.cfg.simulation.horizon_days
    tick_seconds = args.tick_seconds
    if tick_seconds is None:
        tick_seconds = float(os.getenv("EDGE_TICK_SECONDS", node.cfg.edge.tick_seconds))

    node.run(days=days, tick_seconds=tick_seconds)


if __name__ == "__main__":
    sys.exit(main())
