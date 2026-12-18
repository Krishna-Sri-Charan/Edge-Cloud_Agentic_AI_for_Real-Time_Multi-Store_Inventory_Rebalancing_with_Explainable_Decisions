"""
Step 4 of the pipeline: the evaluation that goes in your report.

    python -m simulation.run_simulation --days 45

It runs the SAME days twice, against byte-identical customer demand:

    BASELINE : weekly supplier order-up-to replenishment only
    PROPOSED : the same replenishment PLUS agentic store-to-store rebalancing

and reports stockouts, fill rate, days of cover, holding cost, transfer cost
and total cost for both. Because the demand model is seeded per
(store, product, day), any difference between the two columns is caused by the
rebalancing decisions and nothing else. That is what makes this a fair test.

No servers are needed - this runs entirely in-process, which makes it safe to
re-run during a viva.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from agents.coordinator_agent import CoordinatorAgent
from agents.explainer import Explainer
from agents.store_agent import StoreAgent
from common.config import DATA_DIR, REPORT_DIR, AppConfig, load_config
from common.schemas import StockStatus
from edge_service.local_state import LocalInventory
from ml_models.forecaster import DemandForecaster
from simulation.demand_model import DemandModel


class Scenario:
    """One end-to-end run of the retail network over N days."""

    def __init__(
        self,
        name: str,
        cfg: AppConfig,
        forecaster: DemandForecaster,
        history: Optional[pd.DataFrame],
        rebalancing: bool,
        demand_model=None,
        matcher: str = "greedy",
    ):
        self.name = name
        self.cfg = cfg
        self.rebalancing = rebalancing
        self.matcher = matcher
        # Either the synthetic model or a ReplayDemandModel over real data. Both
        # expose the same interface, so nothing below this line changes.
        self.demand_model = demand_model or DemandModel(cfg)
        self.forecaster = forecaster

        self.stores: Dict[str, LocalInventory] = {
            s.id: LocalInventory(
                cfg,
                s.id,
                self.demand_model,
                history[history["store_id"] == s.id] if history is not None else None,
            )
            for s in cfg.stores
        }

        explainer = Explainer(cfg.policy.forecast_horizon_days, forecaster.top_features(3))
        self.agents = {s.id: StoreAgent(cfg, s.id, forecaster) for s in cfg.stores}
        self.coordinator = CoordinatorAgent(cfg, explainer=explainer, matcher=matcher)
        self.coordination_seconds = 0.0
        self.coordination_rounds = 0
        self.decision_value = 0.0  # sum of net benefit of every transfer recommended

        self.daily: List[dict] = []
        self.transfers: List[dict] = []
        self.total_demand = 0
        self.shortage_lines_seen = 0
        self.cover_samples: List[float] = []

    # ------------------------------------------------------------------ day
    def _rebalance(self, day: int) -> None:
        """Run Store Agents + Coordinator, then physically move the units."""
        window = self.cfg.edge.recent_sales_window
        metrics = []
        for store_id, inventory in self.stores.items():
            states = inventory.to_product_states(window)
            metrics.extend(self.agents[store_id].evaluate_all(states, inventory.current_date))

        self.shortage_lines_seen += sum(1 for m in metrics if m.status == StockStatus.SHORTAGE)
        self.cover_samples.extend(m.days_of_cover for m in metrics if m.days_of_cover < 900)

        if not self.rebalancing:
            return

        started = time.perf_counter()
        result = self.coordinator.coordinate(metrics, sim_day=day)
        self.coordination_seconds += time.perf_counter() - started
        self.coordination_rounds += 1
        self.decision_value += sum(t.net_benefit for t in result.transfers)

        lead = self.cfg.policy.transfer_lead_time_days

        for transfer in result.transfers:
            shipped = self.stores[transfer.from_store_id].dispatch(
                transfer.product_id, transfer.quantity
            )
            if shipped <= 0:
                continue
            self.stores[transfer.to_store_id].schedule(
                transfer.product_id, shipped, lead, "transfer", transfer.transfer_id
            )
            self.transfers.append(
                {
                    "day": day,
                    "from": transfer.from_store_id,
                    "to": transfer.to_store_id,
                    "product_id": transfer.product_id,
                    "product_name": transfer.product_name,
                    "quantity": shipped,
                    "net_benefit": transfer.net_benefit,
                    "headline": transfer.headline,
                    "explanation": " ".join(transfer.explanation),
                }
            )

    def run(self, days: int) -> "Scenario":
        for day in range(1, days + 1):
            day_demand = 0
            day_lost = 0

            for inventory in self.stores.values():
                inventory.advance_day()
                inventory.receive_arrivals()
                lost = inventory.sell_one_day()
                inventory.supplier_review()

                sold_today = sum(
                    p.recent_sales[-1] if p.recent_sales else 0 for p in inventory.products.values()
                )
                day_lost += sum(lost.values())
                day_demand += sold_today + sum(lost.values())

            self._rebalance(day)

            self.total_demand += day_demand
            self.daily.append(
                {
                    "day": day,
                    "date": list(self.stores.values())[0].current_date,
                    "demand": day_demand,
                    "lost_units": day_lost,
                    "on_hand": sum(s.summary()["on_hand"] for s in self.stores.values()),
                    "in_transit": sum(s.summary()["in_transit"] for s in self.stores.values()),
                }
            )
        return self

    # -------------------------------------------------------------- results
    def results(self) -> dict:
        c = self.cfg.costs
        sold = sum(s.summary()["units_sold"] for s in self.stores.values())
        lost = sum(s.summary()["units_lost"] for s in self.stores.values())
        holding = sum(s.summary()["holding_cost"] for s in self.stores.values())
        stockout_days = sum(
            p.stockout_days for s in self.stores.values() for p in s.products.values()
        )
        units_moved = sum(t["quantity"] for t in self.transfers)
        transfer_cost = (
            len(self.transfers) * c.transfer_fixed_cost + units_moved * c.transfer_cost_per_unit
        )
        stockout_cost = lost * c.stockout_penalty_per_unit
        demand = sold + lost

        return {
            "scenario": self.name,
            "units_demanded": demand,
            "units_sold": sold,
            "units_lost": lost,
            "fill_rate_pct": round(100.0 * sold / demand, 2) if demand else 100.0,
            "stockout_line_days": stockout_days,
            "avg_days_of_cover": round(float(np.mean(self.cover_samples)), 2) if self.cover_samples else 0.0,
            "shortage_lines_seen": self.shortage_lines_seen,
            "closing_stock": sum(s.summary()["on_hand"] for s in self.stores.values()),
            "holding_cost": round(holding, 0),
            "stockout_cost": round(stockout_cost, 0),
            "transfers": len(self.transfers),
            "units_transferred": units_moved,
            "transfer_cost": round(transfer_cost, 0),
            "total_cost": round(holding + stockout_cost + transfer_cost, 0),
            "decision_value": round(self.decision_value, 0),
            "coordination_ms_per_round": round(
                1000 * self.coordination_seconds / max(self.coordination_rounds, 1), 3
            ),
        }

    def per_store(self) -> List[dict]:
        rows = []
        for store_id, inventory in self.stores.items():
            summary = inventory.summary()
            demand = summary["units_sold"] + summary["units_lost"]
            rows.append(
                {
                    "scenario": self.name,
                    "store_id": store_id,
                    "store_name": inventory.store_name,
                    "units_sold": summary["units_sold"],
                    "units_lost": summary["units_lost"],
                    "fill_rate_pct": round(100.0 * summary["units_sold"] / demand, 2) if demand else 100.0,
                    "closing_stock": summary["on_hand"],
                    "holding_cost": summary["holding_cost"],
                }
            )
        return rows


# --------------------------------------------------------------------------- #
# Reporting
# --------------------------------------------------------------------------- #
def print_comparison(baseline: dict, proposed: dict, currency: str) -> None:
    labels = [
        ("units_demanded", "Units demanded", "{:,.0f}"),
        ("units_sold", "Units sold", "{:,.0f}"),
        ("units_lost", "Units lost to stockouts", "{:,.0f}"),
        ("fill_rate_pct", "Fill rate (%)", "{:.2f}"),
        ("stockout_line_days", "Stockout line-days", "{:,.0f}"),
        ("avg_days_of_cover", "Avg days of cover", "{:.2f}"),
        ("closing_stock", "Closing stock (units)", "{:,.0f}"),
        ("holding_cost", f"Holding cost ({currency})", "{:,.0f}"),
        ("stockout_cost", f"Stockout cost ({currency})", "{:,.0f}"),
        ("transfers", "Transfers executed", "{:,.0f}"),
        ("units_transferred", "Units transferred", "{:,.0f}"),
        ("transfer_cost", f"Transfer cost ({currency})", "{:,.0f}"),
        ("total_cost", f"TOTAL COST ({currency})", "{:,.0f}"),
    ]

    print("\n" + "=" * 74)
    print("EVALUATION: baseline replenishment vs agentic rebalancing")
    print("=" * 74)
    print(f"{'metric':<32}{'BASELINE':>14}{'PROPOSED':>14}{'CHANGE':>14}")
    print("-" * 74)
    for key, label, fmt in labels:
        b, p = baseline[key], proposed[key]
        if key == "fill_rate_pct":
            change = f"{p - b:+.2f} pp"
        elif b:
            change = f"{100 * (p - b) / b:+.1f}%"
        else:
            change = "-"
        print(f"{label:<32}{fmt.format(b):>14}{fmt.format(p):>14}{change:>14}")
    print("-" * 74)

    saved = baseline["total_cost"] - proposed["total_cost"]
    lost_avoided = baseline["units_lost"] - proposed["units_lost"]
    print(
        f"Rebalancing avoided {lost_avoided:,.0f} lost units and saved "
        f"{saved:,.0f} {currency} in total cost."
    )
    print("=" * 74)


def make_plots(baseline: Scenario, proposed: Scenario, out_dir: Path) -> List[Path]:
    import matplotlib

    matplotlib.use("Agg")  # no display needed - works over SSH / in CI
    import matplotlib.pyplot as plt

    out_dir.mkdir(parents=True, exist_ok=True)
    b = pd.DataFrame(baseline.daily)
    p = pd.DataFrame(proposed.daily)
    paths: List[Path] = []

    # 1. cumulative lost sales -------------------------------------------------
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.plot(b["day"], b["lost_units"].cumsum(), label="Baseline (supplier only)", lw=2)
    ax.plot(p["day"], p["lost_units"].cumsum(), label="Proposed (with rebalancing)", lw=2)
    ax.set_xlabel("Simulated day")
    ax.set_ylabel("Cumulative units of lost demand")
    ax.set_title("Stockouts over time")
    ax.legend()
    ax.grid(alpha=0.3)
    fig.tight_layout()
    path = out_dir / "cumulative_stockouts.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    # 2. network inventory -----------------------------------------------------
    fig, ax = plt.subplots(figsize=(9, 4.5))
    ax.plot(b["day"], b["on_hand"], label="Baseline", lw=2)
    ax.plot(p["day"], p["on_hand"], label="Proposed", lw=2)
    ax.set_xlabel("Simulated day")
    ax.set_ylabel("Units on hand across all stores")
    ax.set_title("Total network inventory")
    ax.legend()
    ax.grid(alpha=0.3)
    fig.tight_layout()
    path = out_dir / "network_inventory.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    # 3. cost breakdown --------------------------------------------------------
    rb, rp = baseline.results(), proposed.results()
    fig, ax = plt.subplots(figsize=(8, 4.5))
    categories = ["Holding", "Stockout", "Transfer"]
    values_b = [rb["holding_cost"], rb["stockout_cost"], rb["transfer_cost"]]
    values_p = [rp["holding_cost"], rp["stockout_cost"], rp["transfer_cost"]]
    x = np.arange(len(categories))
    ax.bar(x - 0.19, values_b, width=0.38, label="Baseline")
    ax.bar(x + 0.19, values_p, width=0.38, label="Proposed")
    ax.set_xticks(x, categories)
    ax.set_ylabel("Cost")
    ax.set_title(f"Cost breakdown (total {rb['total_cost']:,.0f} vs {rp['total_cost']:,.0f})")
    ax.legend()
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    path = out_dir / "cost_breakdown.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    # 4. fill rate per store ---------------------------------------------------
    fig, ax = plt.subplots(figsize=(8, 4.5))
    stores = [r["store_id"] for r in baseline.per_store()]
    fb = [r["fill_rate_pct"] for r in baseline.per_store()]
    fp = [r["fill_rate_pct"] for r in proposed.per_store()]
    x = np.arange(len(stores))
    ax.bar(x - 0.19, fb, width=0.38, label="Baseline")
    ax.bar(x + 0.19, fp, width=0.38, label="Proposed")
    ax.set_xticks(x, stores)
    ax.set_ylim(min(min(fb), min(fp)) - 3, 100.5)
    ax.set_ylabel("Fill rate (%)")
    ax.set_title("Service level per store")
    ax.legend()
    ax.grid(axis="y", alpha=0.3)
    fig.tight_layout()
    path = out_dir / "fill_rate_by_store.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    paths.append(path)

    return paths


# --------------------------------------------------------------------------- #
def main() -> None:
    parser = argparse.ArgumentParser(description="Baseline vs agentic rebalancing")
    parser.add_argument("--config", default=None)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--no-plots", action="store_true")
    parser.add_argument(
        "--replay",
        action="store_true",
        help="evaluate against real held-out demand from data/sales_history.csv "
             "instead of the synthetic demand model (see simulation/adapt_dataset.py)",
    )
    parser.add_argument("--data", default=str(DATA_DIR / "sales_history.csv"),
                        help="sales history CSV (warm-start, and the source for --replay)")
    parser.add_argument("--model", default=None, help="path to a specific forecaster.joblib")
    parser.add_argument("--matcher", choices=["greedy", "lp"], default="greedy",
                        help="how the coordinator allocates stock between stores")
    parser.add_argument("--out", default=str(REPORT_DIR))
    args = parser.parse_args()

    cfg = load_config(args.config)
    days = args.days or cfg.simulation.horizon_days
    currency = cfg.meta.get("currency", "INR")

    history_path = Path(args.data)
    history = pd.read_csv(history_path, parse_dates=["date"]) if history_path.exists() else None
    if history is None:
        print("No sales history found - run  python -m simulation.generate_data  first.")
    else:
        # Real datasets often use integer store/product ids; the config stores them
        # as strings, so normalise here rather than in five different places.
        history["store_id"] = history["store_id"].astype(str)
        history["product_id"] = history["product_id"].astype(str)

    forecaster = DemandForecaster.load(
        path=args.model, store_ids=cfg.store_ids, product_ids=cfg.product_ids
    )
    print(f"Forecaster: {forecaster.describe()}")

    demand_model = None
    if args.replay:
        from simulation.replay_model import load_replay_model

        demand_model, history = load_replay_model(cfg, history_path)
        coverage = demand_model.coverage(
            cfg.store_ids, cfg.product_ids, cfg.history_end_date, days
        )
        print(f"Demand source: {demand_model.describe()}")
        print(f"Evaluation window coverage: {coverage:.1f}% of store-product-days present")
        if coverage < 95:
            print("  NOTE: gaps are filled with the series mean, so the result is approximate.")
        print(f"History used for warm-start: {len(history):,} rows up to {cfg.history_end_date}")

    print(f"Running {days} simulated days x {len(cfg.stores)} stores x {len(cfg.products)} products\n")

    baseline = Scenario("baseline", cfg, forecaster, history, False, demand_model).run(days)
    print("Baseline finished.")
    proposed = Scenario(
        "proposed", cfg, forecaster, history, True, demand_model, matcher=args.matcher
    ).run(days)
    print("Proposed finished.")

    rb, rp = baseline.results(), proposed.results()
    print_comparison(rb, rp, currency)

    print("\nPer-store fill rate")
    store_df = pd.DataFrame(baseline.per_store() + proposed.per_store())
    pivot = store_df.pivot(index="store_id", columns="scenario", values="fill_rate_pct")
    print(pivot.round(2).to_string())

    if proposed.transfers:
        print(f"\nFirst transfers recommended ({len(proposed.transfers)} in total)")
        for t in proposed.transfers[:5]:
            print(f"  day {t['day']:>3}  {t['headline']}  (net benefit {t['net_benefit']:.0f} {currency})")
        print("\nFull explanation of the first transfer:")
        for sentence in proposed.transfers[0]["explanation"].split(". "):
            if sentence.strip():
                print(f"  - {sentence.strip().rstrip('.')}.")

    # ---- write artifacts ---------------------------------------------------
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame([rb, rp]).to_csv(out_dir / "comparison_summary.csv", index=False)
    store_df.to_csv(out_dir / "per_store_results.csv", index=False)
    pd.DataFrame(baseline.daily).assign(scenario="baseline").to_csv(
        out_dir / "daily_baseline.csv", index=False
    )
    pd.DataFrame(proposed.daily).assign(scenario="proposed").to_csv(
        out_dir / "daily_proposed.csv", index=False
    )
    if proposed.transfers:
        pd.DataFrame(proposed.transfers).to_csv(out_dir / "transfer_log.csv", index=False)

    if not args.no_plots:
        try:
            paths = make_plots(baseline, proposed, out_dir)
            print("\nPlots written:")
            for p in paths:
                print(f"  {p}")
        except ImportError:
            print("\nmatplotlib not installed - skipping plots (pip install matplotlib)")

    print(f"\nCSV results written to {out_dir}/")


if __name__ == "__main__":
    main()
