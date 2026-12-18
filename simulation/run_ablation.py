"""
Ablation: how much does each part actually contribute?

    python -m simulation.run_ablation --seeds 5 --days 45

A comparison against a baseline tells you the system works. An ablation tells you
*which part* makes it work - and that is the question that separates a project that
was measured from one that was merely built.

Three arms, identical demand in each:

    A  baseline              weekly supplier order-up-to only
    B  rebalancing, raw      + agentic transfers, forecasting on recorded sales
    C  rebalancing, corrected + agentic transfers, censored demand corrected first

B vs A isolates the value of rebalancing.
C vs B isolates the value of the censored demand correction alone.

Why C should beat B: a store that runs out records low sales, so an uncorrected
forecast falls exactly when real demand is rising. The store then looks adequately
covered, no stock is sent, and it runs out again. Correcting the history first
should break that loop - and if it does not, that result is worth reporting too.
"""

from __future__ import annotations

import argparse
import copy
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd

from common.config import REPORT_DIR, load_config
from ml_models.forecaster import DemandForecaster
from simulation.demand_model import DemandModel
from simulation.generate_data import build_history
from simulation.run_simulation import Scenario

ARMS = [
    ("A_baseline", "Baseline (supplier only)", False, False),
    ("B_rebalance_raw", "Rebalancing, uncorrected demand", True, False),
    ("C_rebalance_corrected", "Rebalancing + censored demand fix", True, True),
]


def run_arm(base_cfg, forecaster, history, seed: int, days: int,
            rebalancing: bool, decensor: bool) -> dict:
    cfg = copy.deepcopy(base_cfg)
    cfg.simulation.seed = seed
    cfg.forecasting.decensor_enabled = decensor
    return Scenario("arm", cfg, forecaster, history, rebalancing=rebalancing).run(days).results()


def main() -> None:
    parser = argparse.ArgumentParser(description="Ablation across random seeds")
    parser.add_argument("--config", default=None)
    parser.add_argument("--seeds", type=int, default=5)
    parser.add_argument("--start-seed", type=int, default=201)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--no-plots", action="store_true")
    parser.add_argument("--out", default=str(REPORT_DIR))
    args = parser.parse_args()

    cfg = load_config(args.config)
    days = args.days or cfg.simulation.horizon_days
    currency = cfg.meta.get("currency", "INR")

    forecaster = DemandForecaster.load(store_ids=cfg.store_ids, product_ids=cfg.product_ids)
    print(f"Forecaster: {forecaster.describe()}")
    print(f"{len(ARMS)} arms x {args.seeds} seeds x {days} days\n")

    rows: List[dict] = []
    for i in range(args.seeds):
        seed = args.start_seed + i
        world_cfg = copy.deepcopy(cfg)
        world_cfg.simulation.seed = seed
        history = build_history(world_cfg, DemandModel(world_cfg))

        line = f"  seed {seed}:"
        for key, _, rebalancing, decensor in ARMS:
            result = run_arm(cfg, forecaster, history, seed, days, rebalancing, decensor)
            rows.append({"seed": seed, "arm": key, **result})
            line += f"  {key.split('_')[0]} lost {result['units_lost']:>5.0f}"
        print(line)

    df = pd.DataFrame(rows)
    df.to_csv(Path(args.out) / "ablation_by_seed.csv", index=False)

    # ---- averages per arm --------------------------------------------------
    print("\n" + "=" * 82)
    print(f"ABLATION - mean over {args.seeds} independent worlds")
    print("=" * 82)
    print(f"{'arm':<36}{'units lost':>12}{'fill rate %':>13}{'transfers':>11}{'total cost':>12}")
    print("-" * 82)
    means = {}
    for key, label, _, _ in ARMS:
        sub = df[df["arm"] == key]
        means[key] = {
            "units_lost": float(sub["units_lost"].mean()),
            "fill_rate_pct": float(sub["fill_rate_pct"].mean()),
            "transfers": float(sub["transfers"].mean()),
            "total_cost": float(sub["total_cost"].mean()),
        }
        m = means[key]
        print(
            f"{label:<36}{m['units_lost']:>12,.0f}{m['fill_rate_pct']:>13.2f}"
            f"{m['transfers']:>11.1f}{m['total_cost']:>12,.0f}"
        )
    print("-" * 82)

    # ---- what each component bought ---------------------------------------
    a, b, c = means["A_baseline"], means["B_rebalance_raw"], means["C_rebalance_corrected"]

    def delta(before, after, key, pp=False):
        if pp:
            return f"{after[key] - before[key]:+.2f} pp"
        if not before[key]:
            return "n/a"
        return f"{100 * (before[key] - after[key]) / before[key]:+.1f}%"

    print("\nContribution of each component (mean over seeds)")
    print(f"  rebalancing alone       (B vs A): lost units {delta(a, b, 'units_lost')}, "
          f"fill rate {delta(a, b, 'fill_rate_pct', pp=True)}, "
          f"cost {delta(a, b, 'total_cost')}")
    print(f"  censored demand fix     (C vs B): lost units {delta(b, c, 'units_lost')}, "
          f"fill rate {delta(b, c, 'fill_rate_pct', pp=True)}, "
          f"cost {delta(b, c, 'total_cost')}")
    print(f"  full system             (C vs A): lost units {delta(a, c, 'units_lost')}, "
          f"fill rate {delta(a, c, 'fill_rate_pct', pp=True)}, "
          f"cost {delta(a, c, 'total_cost')}")

    wins = sum(
        1
        for seed in df["seed"].unique()
        if df[(df.seed == seed) & (df.arm == "C_rebalance_corrected")]["units_lost"].iloc[0]
        < df[(df.seed == seed) & (df.arm == "B_rebalance_raw")]["units_lost"].iloc[0]
    )
    print(f"\nThe censored demand fix reduced lost sales in {wins} of {args.seeds} worlds "
          f"(costs are in {currency}).")

    summary = pd.DataFrame(
        [{"arm": k, "label": lbl, **means[k]} for k, lbl, _, _ in ARMS]
    )
    summary.to_csv(Path(args.out) / "ablation_summary.csv", index=False)
    print(f"\nWrote {args.out}/ablation_by_seed.csv and ablation_summary.csv")

    if not args.no_plots:
        try:
            import matplotlib

            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            fig, ax = plt.subplots(figsize=(8.5, 4.6))
            labels = [lbl for _, lbl, _, _ in ARMS]
            values = [means[k]["units_lost"] for k, _, _, _ in ARMS]
            colours = ["#adb5bd", "#4c9be8", "#2a9d8f"]
            bars = ax.bar(np.arange(len(labels)), values, color=colours, width=0.55)
            ax.set_xticks(np.arange(len(labels)), ["A\nbaseline", "B\n+rebalancing", "C\n+demand fix"])
            ax.set_ylabel("Units lost to stockouts (mean)")
            ax.set_title(f"Ablation over {args.seeds} independent worlds")
            for bar, value in zip(bars, values):
                ax.text(bar.get_x() + bar.get_width() / 2, value, f"{value:,.0f}",
                        ha="center", va="bottom")
            ax.grid(axis="y", alpha=0.3)
            fig.tight_layout()
            path = Path(args.out) / "ablation.png"
            fig.savefig(path, dpi=130)
            plt.close(fig)
            print(f"Wrote {path}")
        except ImportError:
            print("matplotlib not installed - skipping the plot")


if __name__ == "__main__":
    main()
