"""
Is greedy matching good enough? Measure it, do not assert it.

    python -m simulation.run_matcher_comparison --stores 8 --seeds 3

The Coordinator allocates stock with a greedy rule: most urgent receiver first,
largest donor first. That is fast and easy for a human to re-derive, but it is a
heuristic, and a report should not claim it is "close to optimal" without evidence.

This script runs the identical simulation twice - once with greedy matching, once
solving the same allocation as a transportation linear program - and reports the
difference in outcome, in decision value, and in runtime.

Why chain size matters
----------------------
With 3 stores there is usually one donor and one receiver per product, so greedy and
the LP make the same choice by construction and the comparison is vacuous. The
allocation problem only becomes interesting when several donors and several receivers
compete for the same stock, so this script builds a wider chain (default 8 stores) to
put the heuristic under real pressure.

The forecaster is retrained in memory on the wider chain, because the shipped model
knows nothing about stores it never saw during training.
"""

from __future__ import annotations

import argparse
import copy
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd

from common.config import REPORT_DIR, AppConfig, StoreConfig, load_config
from ml_models.features import FEATURE_COLUMNS, build_index_maps, build_training_frame
from ml_models.forecaster import DemandForecaster
from ml_models.train_forecaster import make_model
from simulation.demand_model import DemandModel
from simulation.generate_data import build_history
from simulation.run_simulation import Scenario


def widen_chain(cfg: AppConfig, n_stores: int) -> AppConfig:
    """
    Build a chain of `n_stores` with a deliberate spread of demand and opening stock,
    so that on any given day several stores are short and several are overstocked.
    """
    wide = copy.deepcopy(cfg)
    # Alternate busy/quiet stores and rich/poor opening positions.
    demand_factors = np.linspace(0.55, 1.45, n_stores)
    cover_days = np.linspace(20.0, 5.0, n_stores)

    wide.stores = [
        StoreConfig(
            id=f"S{i + 1}",
            name=f"Store {i + 1}",
            demand_factor=round(float(demand_factors[i]), 3),
            initial_cover_days=round(float(cover_days[i]), 1),
        )
        for i in range(n_stores)
    ]
    wide.simulation.events = []  # the spread itself creates the imbalance
    return wide


def train_in_memory(cfg: AppConfig, history: pd.DataFrame) -> DemandForecaster:
    """Train a forecaster for this chain without touching any file on disk."""
    store_map, product_map = build_index_maps(cfg.store_ids, cfg.product_ids)
    table = build_training_frame(history, store_map, product_map)
    model, backend = make_model()
    model.fit(table[FEATURE_COLUMNS].to_numpy(dtype=float), table["target"].to_numpy(dtype=float))
    return DemandForecaster(
        model=model, backend=backend, store_map=store_map, product_map=product_map
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Greedy vs LP allocation")
    parser.add_argument("--config", default=None)
    parser.add_argument("--stores", type=int, default=8)
    parser.add_argument("--seeds", type=int, default=3)
    parser.add_argument("--start-seed", type=int, default=301)
    parser.add_argument("--days", type=int, default=45)
    parser.add_argument("--out", default=str(REPORT_DIR))
    args = parser.parse_args()

    base = load_config(args.config)
    currency = base.meta.get("currency", "INR")
    wide = widen_chain(base, args.stores)

    print(f"Chain: {args.stores} stores x {len(wide.products)} products, {args.days} days")
    print(f"Seeds: {args.start_seed}..{args.start_seed + args.seeds - 1}\n")

    rows: List[dict] = []
    for i in range(args.seeds):
        seed = args.start_seed + i
        cfg = copy.deepcopy(wide)
        cfg.simulation.seed = seed
        history = build_history(cfg, DemandModel(cfg))
        forecaster = train_in_memory(cfg, history)

        line = f"  seed {seed}:"
        for matcher in ("greedy", "lp"):
            scenario = Scenario(
                matcher, cfg, forecaster, history, rebalancing=True, matcher=matcher
            ).run(args.days)
            result = scenario.results()
            rows.append({"seed": seed, "matcher": matcher, **result})
            line += (
                f"  {matcher:>6}: lost {result['units_lost']:>5.0f}, "
                f"cost {result['total_cost']:>8,.0f}, "
                f"{result['coordination_ms_per_round']:>6.1f} ms/round"
            )
        print(line)

    df = pd.DataFrame(rows)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_dir / "matcher_comparison.csv", index=False)

    g = df[df["matcher"] == "greedy"]
    l = df[df["matcher"] == "lp"]

    print("\n" + "=" * 80)
    print(f"GREEDY vs LP - mean over {args.seeds} worlds, {args.stores}-store chain")
    print("=" * 80)
    print(f"{'metric':<32}{'greedy':>14}{'LP':>14}{'difference':>18}")
    print("-" * 80)
    for key, label, fmt in [
        ("units_lost", "Units lost", "{:,.0f}"),
        ("fill_rate_pct", "Fill rate (%)", "{:.2f}"),
        ("transfers", "Transfers", "{:,.1f}"),
        ("units_transferred", "Units transferred", "{:,.0f}"),
        ("decision_value", f"Decision value ({currency})", "{:,.0f}"),
        ("total_cost", f"Total cost ({currency})", "{:,.0f}"),
        ("coordination_ms_per_round", "Coordination (ms/round)", "{:.2f}"),
    ]:
        gv, lv = float(g[key].mean()), float(l[key].mean())
        if key == "fill_rate_pct":
            diff = f"{lv - gv:+.2f} pp"
        elif gv:
            diff = f"{100 * (lv - gv) / gv:+.2f}%"
        else:
            diff = "-"
        print(f"{label:<32}{fmt.format(gv):>14}{fmt.format(lv):>14}{diff:>18}")
    print("-" * 80)

    gap = 100 * (float(g["total_cost"].mean()) - float(l["total_cost"].mean())) / float(g["total_cost"].mean())
    speed = float(l["coordination_ms_per_round"].mean()) / max(float(g["coordination_ms_per_round"].mean()), 1e-9)
    print(
        f"The LP changes total cost by {gap:+.2f}% and costs {speed:.1f}x more time per round.\n"
        f"Quote this measured number in your report instead of asserting that greedy is "
        f"'close to optimal'."
    )
    print(f"\nWrote {out_dir}/matcher_comparison.csv")


if __name__ == "__main__":
    main()
