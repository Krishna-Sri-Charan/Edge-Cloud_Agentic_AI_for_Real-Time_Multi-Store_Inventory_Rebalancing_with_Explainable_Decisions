"""
Ingest a real retail dataset.

    python -m simulation.adapt_dataset --csv path/to/train.csv \
        --date-col date --store-col store --product-col item --units-col sales

The project's own simulator is fine for developing the logic, but "we validated it on
synthetic data we generated ourselves" is a weak sentence in a report. This module lets
you point the whole pipeline at a real dataset - Kaggle's *Store Item Demand
Forecasting* set, *Rossmann Store Sales*, *M5*, or an exported POS file - without
touching any other code.

What it does
------------
1. Reads the CSV and maps your column names onto the canonical four:
   date, store_id, product_id, units_sold.
2. Validates it and prints a data quality report - date range, gaps, duplicates,
   coverage per series, share of zero-sales days.
3. Repairs what can be safely repaired: duplicate rows summed, missing calendar days
   filled with zero, negative values (returns) clipped.
4. Optionally trims to the busiest N stores and M products, because a 50-store,
   3000-SKU dataset will not run pleasantly in a viva.
5. Writes `data/sales_history.csv` plus a matching config file, with stores and
   products discovered from the data rather than hand-written.

After that the normal pipeline works unchanged:

    python -m ml_models.train_forecaster --config configs/config.real.yaml
    python -m simulation.run_simulation --config configs/config.real.yaml --replay

The `--replay` flag matters: it evaluates against *held-out real demand* instead of
the synthetic demand model. See simulation/replay_model.py.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yaml

from common.config import DATA_DIR, ROOT_DIR

CANONICAL = ["date", "store_id", "product_id", "units_sold"]


# --------------------------------------------------------------------------- #
# Loading and cleaning
# --------------------------------------------------------------------------- #
def load_and_map(
    csv_path: Path,
    date_col: str,
    store_col: str,
    product_col: str,
    units_col: str,
    sep: str = ",",
) -> pd.DataFrame:
    """Read the CSV and rename the four columns we care about."""
    df = pd.read_csv(csv_path, sep=sep)
    missing = [c for c in (date_col, store_col, product_col, units_col) if c not in df.columns]
    if missing:
        raise SystemExit(
            f"Columns {missing} are not in {csv_path.name}.\n"
            f"Available columns: {list(df.columns)}\n"
            f"Pass the right names with --date-col / --store-col / --product-col / --units-col."
        )

    out = df[[date_col, store_col, product_col, units_col]].copy()
    out.columns = CANONICAL
    out["date"] = pd.to_datetime(out["date"], errors="coerce")
    out["store_id"] = out["store_id"].astype(str).str.strip()
    out["product_id"] = out["product_id"].astype(str).str.strip()
    out["units_sold"] = pd.to_numeric(out["units_sold"], errors="coerce")
    return out


def quality_report(df: pd.DataFrame) -> Dict[str, object]:
    """Facts about the dataset. Print these in your report - examiners like them."""
    bad_dates = int(df["date"].isna().sum())
    bad_units = int(df["units_sold"].isna().sum())
    clean = df.dropna(subset=["date", "units_sold"])

    series = clean.groupby(["store_id", "product_id"])["date"]
    span_days = (clean["date"].max() - clean["date"].min()).days + 1 if len(clean) else 0
    expected = span_days * clean.groupby(["store_id", "product_id"]).ngroups if span_days else 0

    return {
        "rows": len(df),
        "unparseable_dates": bad_dates,
        "non_numeric_units": bad_units,
        "duplicate_rows": int(clean.duplicated(subset=["date", "store_id", "product_id"]).sum()),
        "negative_units": int((clean["units_sold"] < 0).sum()),
        "stores": clean["store_id"].nunique(),
        "products": clean["product_id"].nunique(),
        "series": int(series.ngroups),
        "date_min": str(clean["date"].min().date()) if len(clean) else "-",
        "date_max": str(clean["date"].max().date()) if len(clean) else "-",
        "span_days": span_days,
        "missing_days": max(0, expected - len(clean)),
        "coverage_pct": round(100.0 * len(clean) / expected, 2) if expected else 0.0,
        "zero_sales_share_pct": round(100.0 * float((clean["units_sold"] == 0).mean()), 2) if len(clean) else 0.0,
        "mean_units": round(float(clean["units_sold"].mean()), 2) if len(clean) else 0.0,
    }


def print_report(report: Dict[str, object]) -> None:
    print("\nData quality")
    print("-" * 52)
    for key, value in report.items():
        print(f"  {key:<24}{value}")
    print("-" * 52)

    if report["coverage_pct"] < 90:
        print("  NOTE: under 90% coverage - many calendar days are absent from the file.")
        print("        They are filled with zero, which the model will read as 'sold nothing'.")
        print("        If those days were store closures rather than zero demand, drop them")
        print("        instead, or the forecast will be biased low.")
    if report["zero_sales_share_pct"] > 40:
        print("  NOTE: over 40% of rows are zero. Slow-moving SKUs need intermittent-demand")
        print("        methods (Croston, TSB); gradient boosting on lags will underperform.")


def clean_frame(df: pd.DataFrame, fill_missing_days: bool = True) -> pd.DataFrame:
    """Repair what can safely be repaired, and say what was done."""
    before = len(df)
    df = df.dropna(subset=["date", "units_sold"]).copy()
    if len(df) < before:
        print(f"  dropped {before - len(df):,} rows with an unparseable date or quantity")

    negatives = int((df["units_sold"] < 0).sum())
    if negatives:
        print(f"  clipped {negatives:,} negative quantities to 0 (returns are not demand)")
        df["units_sold"] = df["units_sold"].clip(lower=0)

    duplicates = int(df.duplicated(subset=["date", "store_id", "product_id"]).sum())
    if duplicates:
        print(f"  summed {duplicates:,} duplicate store-product-day rows into one")
        df = (
            df.groupby(["date", "store_id", "product_id"], as_index=False)["units_sold"]
            .sum()
        )

    if fill_missing_days:
        df = _fill_calendar(df)

    df["units_sold"] = df["units_sold"].round().astype(int)
    return df.sort_values(["store_id", "product_id", "date"]).reset_index(drop=True)


def _fill_calendar(df: pd.DataFrame) -> pd.DataFrame:
    """Give every series a row for every day in the overall range."""
    full_range = pd.date_range(df["date"].min(), df["date"].max(), freq="D")
    keys = df[["store_id", "product_id"]].drop_duplicates()

    grid = keys.merge(pd.DataFrame({"date": full_range}), how="cross")
    merged = grid.merge(df, on=["date", "store_id", "product_id"], how="left")
    added = int(merged["units_sold"].isna().sum())
    if added:
        print(f"  filled {added:,} missing calendar days with 0")
    merged["units_sold"] = merged["units_sold"].fillna(0.0)
    return merged


def select(df: pd.DataFrame, stores: Optional[str], products: Optional[str]) -> pd.DataFrame:
    """
    Keep an explicitly named subset of stores/products.

    Selecting the *busiest* stores (see trim) tends to give a set of similar stores
    with little to rebalance. Naming stores lets you build a realistic chain with a
    genuine spread of demand - and lets a reader reproduce exactly the subset you
    reported, which 'the three busiest' does not guarantee across dataset versions.
    """
    if stores:
        wanted = [s.strip() for s in stores.split(",")]
        df = df[df["store_id"].isin(wanted)]
        print(f"  selected stores {wanted}")
    if products:
        wanted = [p.strip() for p in products.split(",")]
        df = df[df["product_id"].isin(wanted)]
        print(f"  selected {len(wanted)} named products")
    return df.reset_index(drop=True)


def trim(df: pd.DataFrame, max_stores: Optional[int], max_products: Optional[int]) -> pd.DataFrame:
    """Keep the busiest stores and products so the demo stays responsive."""
    if max_stores:
        top = df.groupby("store_id")["units_sold"].sum().nlargest(max_stores).index
        df = df[df["store_id"].isin(top)]
        print(f"  kept the {len(top)} busiest stores: {sorted(top)}")
    if max_products:
        top = df.groupby("product_id")["units_sold"].sum().nlargest(max_products).index
        df = df[df["product_id"].isin(top)]
        print(f"  kept the {len(top)} busiest products")
    return df.reset_index(drop=True)


# --------------------------------------------------------------------------- #
# Config generation
# --------------------------------------------------------------------------- #
def build_config(
    df: pd.DataFrame,
    template_path: Path,
    holdout_days: int,
    default_unit_cost: float = 145.0,
) -> Tuple[dict, int]:
    """
    Produce a config file whose stores and products come from the data.

    History = everything up to the split point; the last `holdout_days` are kept
    back so the evaluation can replay real, unseen demand.
    """
    with open(template_path, "r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)

    span_days = (df["date"].max() - df["date"].min()).days + 1
    holdout = min(holdout_days, max(1, span_days // 4))
    history_days = span_days - holdout

    per_store = df.groupby("store_id")["units_sold"].mean()
    overall = float(per_store.mean()) or 1.0

    cfg["stores"] = [
        {
            "id": str(store_id),
            "name": f"Store {store_id}",
            "demand_factor": round(float(mean_units) / overall, 3),
            "initial_cover_days": 10.0,
        }
        for store_id, mean_units in per_store.sort_index().items()
    ]

    per_product = df.groupby("product_id")["units_sold"].mean()
    store_factor = float(per_store.mean()) / overall if overall else 1.0
    cfg["products"] = [
        {
            "id": str(product_id),
            "name": f"Product {product_id}",
            "category": "Unknown",
            "base_demand": round(float(mean_units) / max(store_factor, 1e-6), 2),
            "unit_cost": default_unit_cost,
        }
        for product_id, mean_units in per_product.sort_index().items()
    ]

    cfg["simulation"]["start_date"] = str(df["date"].min().date())
    cfg["simulation"]["history_days"] = int(history_days)
    cfg["simulation"]["horizon_days"] = int(holdout)
    cfg["simulation"]["events"] = []  # real data has its own shocks; do not invent more
    cfg["meta"]["project_name"] = cfg["meta"].get("project_name", "") + " (real data)"

    return cfg, holdout


# --------------------------------------------------------------------------- #
def main() -> None:
    parser = argparse.ArgumentParser(description="Convert a real retail CSV into project format")
    parser.add_argument("--csv", required=True)
    parser.add_argument("--date-col", default="date")
    parser.add_argument("--store-col", default="store")
    parser.add_argument("--product-col", default="item")
    parser.add_argument("--units-col", default="sales")
    parser.add_argument("--sep", default=",")
    parser.add_argument("--stores", default=None,
                        help="comma-separated store ids to keep, e.g. 2,4,7 (overrides --max-stores)")
    parser.add_argument("--products", default=None,
                        help="comma-separated product ids to keep")
    parser.add_argument("--max-stores", type=int, default=3)
    parser.add_argument("--max-products", type=int, default=15)
    parser.add_argument("--holdout-days", type=int, default=45,
                        help="days held back for evaluation with --replay")
    parser.add_argument("--no-fill-missing", action="store_true")
    parser.add_argument("--out", default=str(DATA_DIR / "real_sales_history.csv"),
                        help="kept separate so the synthetic demo data is not overwritten")
    parser.add_argument("--template", default=str(ROOT_DIR / "configs" / "config.yaml"))
    parser.add_argument("--write-config", default=str(ROOT_DIR / "configs" / "config.real.yaml"))
    args = parser.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        raise SystemExit(f"{csv_path} not found")

    print(f"Reading {csv_path}")
    df = load_and_map(csv_path, args.date_col, args.store_col, args.product_col,
                      args.units_col, sep=args.sep)
    print_report(quality_report(df))

    print("\nCleaning")
    df = clean_frame(df, fill_missing_days=not args.no_fill_missing)
    df = select(df, args.stores, args.products)
    df = trim(df, None if args.stores else args.max_stores,
              None if args.products else args.max_products)

    if df.empty:
        raise SystemExit("Nothing left after cleaning - check your column mapping.")

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    print(f"\nWrote {len(df):,} rows -> {out_path}")

    cfg, holdout = build_config(df, Path(args.template), args.holdout_days)
    config_path = Path(args.write_config)
    with open(config_path, "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    print(f"Wrote config with {len(cfg['stores'])} stores and {len(cfg['products'])} products "
          f"-> {config_path}")

    print(f"\nHistory: {cfg['simulation']['history_days']} days from "
          f"{cfg['simulation']['start_date']}   |   held out for evaluation: {holdout} days")
    model_path = ROOT_DIR / "ml_models" / "artifacts" / "forecaster_real.joblib"
    print("\nNext:")
    print(f"  python -m ml_models.train_forecaster --config {config_path} \\")
    print(f"      --data {out_path} --out {model_path}")
    print(f"  python -m simulation.run_simulation --config {config_path} \\")
    print(f"      --data {out_path} --model {model_path} --replay")


if __name__ == "__main__":
    main()
