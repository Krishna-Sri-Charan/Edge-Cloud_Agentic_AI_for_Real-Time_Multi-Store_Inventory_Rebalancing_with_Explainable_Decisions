"""
Step 5: is the improvement real, or was it one lucky run?

    python -m simulation.run_experiments --seeds 8 --days 45

A single simulation proves nothing on its own. Random demand means one run could
favour either scenario by chance, so this script repeats the whole baseline-vs-proposed
comparison across several independent random seeds and reports the mean and spread of
the improvement. That is the difference between "my system saved 7.4%" and "my system
saves 7.4% on average, and it helped in every one of 8 independent trials".

What changes per seed and what does not
---------------------------------------
Changed : the demand realisations - a different random world each time.
Unchanged: the store/product setup, all policy thresholds, and the trained forecaster.

The forecaster is deliberately NOT retrained per seed. It was trained on the seed-42
history, so every other seed is genuinely unseen data for it - which makes this a
fairer test of the model than retraining on each world would be.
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

KEY_METRICS = [
    ("units_lost", "Units lost", True),
    ("fill_rate_pct", "Fill rate %", False),
    ("total_cost", "Total cost", True),
]


def run_one_seed(base_cfg, forecaster: DemandForecaster, seed: int, days: int) -> dict:
    """Run baseline and proposed in one freshly seeded world."""
    cfg = copy.deepcopy(base_cfg)
    cfg.simulation.seed = seed

    # Each world needs its own warm-start history, generated in memory.
    history = build_history(cfg, DemandModel(cfg))

    baseline = Scenario("baseline", cfg, forecaster, history, rebalancing=False).run(days).results()
    proposed = Scenario("proposed", cfg, forecaster, history, rebalancing=True).run(days).results()

    return {
        "seed": seed,
        "baseline_units_lost": baseline["units_lost"],
        "proposed_units_lost": proposed["units_lost"],
        "units_lost_reduction_pct": pct_change(baseline["units_lost"], proposed["units_lost"]),
        "baseline_fill_rate_pct": baseline["fill_rate_pct"],
        "proposed_fill_rate_pct": proposed["fill_rate_pct"],
        "fill_rate_gain_pp": round(proposed["fill_rate_pct"] - baseline["fill_rate_pct"], 2),
        "baseline_total_cost": baseline["total_cost"],
        "proposed_total_cost": proposed["total_cost"],
        "total_cost_reduction_pct": pct_change(baseline["total_cost"], proposed["total_cost"]),
        "transfers": proposed["transfers"],
        "units_transferred": proposed["units_transferred"],
        "demand_check_equal": baseline["units_demanded"] == proposed["units_demanded"],
    }


def pct_change(before: float, after: float) -> float:
    """Reduction as a positive percentage (higher is better)."""
    if not before:
        return 0.0
    return round(100.0 * (before - after) / before, 2)


def summarise(rows: List[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    summary = []
    for column, label in [
        ("units_lost_reduction_pct", "Lost units reduced by (%)"),
        ("fill_rate_gain_pp", "Fill rate gained (pp)"),
        ("total_cost_reduction_pct", "Total cost reduced by (%)"),
        ("transfers", "Transfers executed"),
    ]:
        values = df[column].to_numpy(dtype=float)
        summary.append(
            {
                "metric": label,
                "mean": round(float(np.mean(values)), 2),
                "std": round(float(np.std(values, ddof=1)), 2) if len(values) > 1 else 0.0,
                "min": round(float(np.min(values)), 2),
                "max": round(float(np.max(values)), 2),
                "seeds_improved": int(np.sum(values > 0)),
            }
        )
    return pd.DataFrame(summary)


def make_plot(df: pd.DataFrame, out_dir: Path) -> Path:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, axes = plt.subplots(1, 2, figsize=(11, 4.2))
    x = np.arange(len(df))

    axes[0].bar(x - 0.19, df["baseline_units_lost"], width=0.38, label="Baseline")
    axes[0].bar(x + 0.19, df["proposed_units_lost"], width=0.38, label="Proposed")
    axes[0].set_xticks(x, df["seed"].astype(str))
    axes[0].set_xlabel("Random seed")
    axes[0].set_ylabel("Units lost to stockouts")
    axes[0].set_title("Stockouts per independent run")
    axes[0].legend()
    axes[0].grid(axis="y", alpha=0.3)

    axes[1].axhline(0, color="black", lw=1)
    axes[1].bar(x, df["total_cost_reduction_pct"], width=0.55, color="#2a9d8f")
    axes[1].set_xticks(x, df["seed"].astype(str))
    axes[1].set_xlabel("Random seed")
    axes[1].set_ylabel("Total cost reduction (%)")
    axes[1].set_title("Cost saving per run (above zero = rebalancing won)")
    axes[1].grid(axis="y", alpha=0.3)

    fig.tight_layout()
    path = out_dir / "robustness_across_seeds.png"
    fig.savefig(path, dpi=130)
    plt.close(fig)
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description="Repeat the evaluation across random seeds")
    parser.add_argument("--config", default=None)
    parser.add_argument("--seeds", type=int, default=8, help="how many independent worlds to run")
    parser.add_argument("--start-seed", type=int, default=101)
    parser.add_argument("--days", type=int, default=None)
    parser.add_argument("--no-plots", action="store_true")
    parser.add_argument("--out", default=str(REPORT_DIR))
    args = parser.parse_args()

    cfg = load_config(args.config)
    days = args.days or cfg.simulation.horizon_days
    currency = cfg.meta.get("currency", "INR")

    forecaster = DemandForecaster.load(store_ids=cfg.store_ids, product_ids=cfg.product_ids)
    print(f"Forecaster: {forecaster.describe()}")
    print(f"Running {args.seeds} independent worlds x {days} days each\n")

    rows = []
    for i in range(args.seeds):
        seed = args.start_seed + i
        row = run_one_seed(cfg, forecaster, seed, days)
        rows.append(row)
        print(
            f"  seed {seed}: lost {row['baseline_units_lost']:>5.0f} -> "
            f"{row['proposed_units_lost']:>5.0f} ({row['units_lost_reduction_pct']:+.1f}%)  |  "
            f"cost {row['total_cost_reduction_pct']:+.2f}%  |  "
            f"fill {row['fill_rate_gain_pp']:+.2f} pp  |  "
            f"{row['transfers']:>3} transfers"
        )

    df = pd.DataFrame(rows)

    # Sanity gate: both scenarios must have faced identical demand in every world.
    if not df["demand_check_equal"].all():
        print("\nWARNING: demand differed between scenarios in some runs - the comparison is unfair.")
    else:
        print("\nFairness check passed: both scenarios faced identical demand in every run.")

    summary = summarise(rows)
    print("\n" + "=" * 78)
    print(f"ROBUSTNESS ACROSS {args.seeds} INDEPENDENT RUNS")
    print("=" * 78)
    print(f"{'metric':<30}{'mean':>10}{'std':>10}{'min':>10}{'max':>10}{'wins':>8}")
    print("-" * 78)
    for _, r in summary.iterrows():
        print(
            f"{r['metric']:<30}{r['mean']:>10.2f}{r['std']:>10.2f}"
            f"{r['min']:>10.2f}{r['max']:>10.2f}{r['seeds_improved']:>6}/{args.seeds}"
        )
    print("=" * 78)

    cost_row = summary[summary["metric"] == "Total cost reduced by (%)"].iloc[0]
    lost_row = summary[summary["metric"] == "Lost units reduced by (%)"].iloc[0]
    print(
        f"Rebalancing cut lost sales by {lost_row['mean']:.1f}% on average "
        f"(worst case {lost_row['min']:.1f}%) and total cost by {cost_row['mean']:.2f}% "
        f"(worst case {cost_row['min']:.2f}%), in {currency} terms, "
        f"winning in {int(cost_row['seeds_improved'])} of {args.seeds} independent worlds."
    )

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_dir / "robustness_by_seed.csv", index=False)
    summary.to_csv(out_dir / "robustness_summary.csv", index=False)
    print(f"\nWrote {out_dir}/robustness_by_seed.csv and robustness_summary.csv")

    if not args.no_plots:
        try:
            print(f"Wrote {make_plot(df, out_dir)}")
        except ImportError:
            print("matplotlib not installed - skipping the plot")


if __name__ == "__main__":
    main()
