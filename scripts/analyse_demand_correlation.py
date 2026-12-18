"""
Measure how independently stores behave — the precondition for rebalancing.

    python scripts/analyse_demand_correlation.py data/kaggle_sales.csv
    python scripts/analyse_demand_correlation.py data/sales_history.csv

Why this matters
----------------
Lateral rebalancing moves stock from a store with spare units to a store that is
short. That is only possible when the two stores are short at *different times*. If
every store in the chain surges together, they all run out together, no store holds
spare stock, and there is nothing to transfer — the correct response is a supplier
order, not a transfer.

So the benefit of the whole approach is conditional on one measurable property of the
data: how correlated daily demand is across stores for the same product. This script
measures it.

Store size is divided out first, so the statistic captures the *shape* of demand over
time rather than how big each store is. Two stores can differ tenfold in volume and
still be perfectly correlated in shape — and it is shape, not size, that decides
whether they run short at the same moment.

Interpretation (rule of thumb)
    > 0.7   stores move together; expect few transfer opportunities from demand alone.
            Imbalance will come from allocation errors instead.
    0.3-0.7 mixed; some transfer opportunities.
    < 0.3   largely independent stores; strong conditions for rebalancing.
"""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def cross_store_correlation(df: pd.DataFrame) -> tuple:
    """Return (per-pair correlations, per-product means) of normalised daily demand."""
    df = df.copy()
    df["store_id"] = df["store_id"].astype(str)
    df["product_id"] = df["product_id"].astype(str)
    df["date"] = pd.to_datetime(df["date"])

    pair_values = []
    product_means = {}

    for product_id, group in df.groupby("product_id"):
        pivot = group.pivot_table(index="date", columns="store_id", values="units_sold")
        if pivot.shape[1] < 2:
            continue
        # Divide out store size: we care about the shape of demand, not its scale.
        pivot = pivot / pivot.mean()
        corr = pivot.corr()

        values = [
            corr.loc[a, b] for a, b in itertools.combinations(pivot.columns, 2)
            if not np.isnan(corr.loc[a, b])
        ]
        if values:
            pair_values.extend(values)
            product_means[product_id] = float(np.mean(values))

    return pair_values, product_means


def verdict(mean_corr: float) -> str:
    if mean_corr > 0.7:
        return (
            "HIGH — stores move together. Expect few transfer opportunities from demand\n"
            "  alone; shortages will tend to hit the whole network at once, which a\n"
            "  transfer cannot fix. Imbalance in such a chain comes from allocation\n"
            "  errors rather than from divergent demand."
        )
    if mean_corr > 0.3:
        return "MODERATE — partially independent stores; some transfer opportunities."
    return (
        "LOW — stores are largely independent. Strong conditions for lateral\n"
        "  rebalancing: one store's surge coincides with another's quiet spell."
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Cross-store demand correlation")
    parser.add_argument("csv", help="CSV with date, store_id, product_id, units_sold")
    parser.add_argument("--top", type=int, default=5, help="how many products to list")
    args = parser.parse_args()

    path = Path(args.csv)
    if not path.exists():
        raise SystemExit(f"{path} not found")

    df = pd.read_csv(path, parse_dates=["date"])
    required = {"date", "store_id", "product_id", "units_sold"}
    missing = required - set(df.columns)
    if missing:
        raise SystemExit(f"{path} is missing columns {sorted(missing)}. "
                         f"Run it through simulation.adapt_dataset first.")

    pairs, per_product = cross_store_correlation(df)
    if not pairs:
        raise SystemExit("Need at least two stores per product to compute a correlation.")

    mean_corr = float(np.mean(pairs))

    print(f"\nDataset : {path}")
    print(f"Stores  : {df['store_id'].nunique()}   Products: {df['product_id'].nunique()}   "
          f"Rows: {len(df):,}")
    print(f"Span    : {df['date'].min().date()} to {df['date'].max().date()}")
    print("\nCross-store correlation of daily demand (store size normalised out)")
    print("-" * 66)
    print(f"  mean   {mean_corr:.3f}")
    print(f"  median {float(np.median(pairs)):.3f}")
    print(f"  min    {float(np.min(pairs)):.3f}")
    print(f"  max    {float(np.max(pairs)):.3f}")
    print(f"  pairs  {len(pairs)}")
    print("-" * 66)
    print(f"\nVerdict: {verdict(mean_corr)}")

    ordered = sorted(per_product.items(), key=lambda kv: kv[1])
    print(f"\nMost independent products (best rebalancing candidates):")
    for pid, value in ordered[: args.top]:
        print(f"  product {pid:<10}{value:.3f}")
    print(f"\nMost correlated products (rebalancing will rarely help):")
    for pid, value in ordered[-args.top:][::-1]:
        print(f"  product {pid:<10}{value:.3f}")


if __name__ == "__main__":
    main()
