"""
Step 1 of the pipeline: build the historical sales dataset.

    python -m simulation.generate_data

Writes data/sales_history.csv with one row per (date, store, product):

    date,store_id,product_id,units_sold

This file is what the demand-forecasting model is trained on, and what each
edge service loads at start-up so it already "knows" its recent sales.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

from common.config import DATA_DIR, load_config
from simulation.demand_model import DemandModel


def build_history(cfg, model: DemandModel) -> pd.DataFrame:
    rows = []
    for day in model.date_range(cfg.simulation.start_date, cfg.simulation.history_days):
        for store in cfg.stores:
            for product in cfg.products:
                rows.append(
                    {
                        "date": day,
                        "store_id": store.id,
                        "product_id": product.id,
                        "units_sold": model.realised_demand(store.id, product.id, day),
                    }
                )
    df = pd.DataFrame(rows)
    df["date"] = pd.to_datetime(df["date"])
    return df.sort_values(["store_id", "product_id", "date"]).reset_index(drop=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic sales history")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("--out", default=str(DATA_DIR / "sales_history.csv"))
    args = parser.parse_args()

    cfg = load_config(args.config)
    model = DemandModel(cfg)

    print(
        f"Generating {cfg.simulation.history_days} days x {len(cfg.stores)} stores "
        f"x {len(cfg.products)} products (seed={cfg.simulation.seed}) ..."
    )
    df = build_history(cfg, model)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)

    print(f"Wrote {len(df):,} rows -> {out_path}")
    print("\nUnits sold per day, by store:")
    summary = (
        df.groupby("store_id")["units_sold"]
        .agg(["mean", "std", "min", "max"])
        .round(2)
    )
    print(summary.to_string())
    print("\nWeekday pattern (mean units per store-product-day):")
    weekday = df.assign(weekday=df["date"].dt.day_name()).groupby("weekday")["units_sold"].mean()
    order = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    print(weekday.reindex(order).round(2).to_string())


if __name__ == "__main__":
    main()
