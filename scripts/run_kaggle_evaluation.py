"""
Run the whole real-data evaluation with one command.

    python scripts/run_kaggle_evaluation.py

Prerequisite: place the Kaggle "Store Item Demand Forecasting Challenge" train.csv at

    data/kaggle/train.csv

The file is not included in this repository. It is ~17 MB and Kaggle's competition
rules discourage redistribution, so you must download it yourself:
  1. sign in at kaggle.com
  2. open the Store Item Demand Forecasting Challenge -> Data
  3. accept the competition rules (the download stays disabled until you do)
  4. save train.csv to data/kaggle/train.csv

What this script does, in order
  1. ingest and clean the raw CSV, selecting a demand-diverse trio of stores
  2. train the forecaster on the history window only (never the held-out days)
  3. measure cross-store demand correlation
  4. replay the held-out days twice:
       Scenario A - equal opening stock at every store
       Scenario B - unequal opening allocation (4 / 10 / 22 days of cover)

Both scenarios are reported. Scenario A is expected to produce no transfers on this
dataset, and that is a result rather than a failure: the stores' demand is highly
correlated, so shortages hit the whole network at once and no store holds spare
stock. Scenario B models an allocation error, which is where lateral rebalancing
applies. Reporting both is the honest presentation.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RAW = ROOT / "data" / "kaggle" / "train.csv"
CLEAN = ROOT / "data" / "kaggle_sales.csv"
CONFIG = ROOT / "configs" / "config.kaggle.yaml"
CONFIG_IMBALANCED = ROOT / "configs" / "config.kaggle.imbalanced.yaml"
MODEL = ROOT / "ml_models" / "artifacts" / "forecaster_kaggle.joblib"

# Stores 2, 4 and 7 span the demand range of the dataset (about 67, 55 and 36 units
# per store-product-day). Naming them explicitly, rather than taking "the three
# busiest", keeps the reported subset reproducible.
STORES = "2,4,7"


def run(label: str, command: list) -> None:
    print("\n" + "=" * 78)
    print(label)
    print("=" * 78)
    result = subprocess.run([sys.executable] + command, cwd=ROOT)
    if result.returncode != 0:
        raise SystemExit(f"Step failed: {label}")


def write_imbalanced_config(covers) -> None:
    """Derive scenario B from the generated config by varying opening stock only."""
    cfg = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    for store, cover in zip(cfg["stores"], covers):
        store["initial_cover_days"] = float(cover)
    with open(CONFIG_IMBALANCED, "w", encoding="utf-8") as fh:
        yaml.safe_dump(cfg, fh, sort_keys=False)
    pairs = [(s["id"], s["initial_cover_days"]) for s in cfg["stores"]]
    print(f"\nScenario B opening cover (days): {pairs}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Full Kaggle dataset evaluation")
    parser.add_argument("--raw", default=str(RAW))
    parser.add_argument("--days", type=int, default=45, help="held-out evaluation days")
    parser.add_argument("--products", type=int, default=15)
    parser.add_argument("--skip-ingest", action="store_true",
                        help="reuse an existing cleaned file and config")
    args = parser.parse_args()

    raw_path = Path(args.raw)
    if not args.skip_ingest and not raw_path.exists():
        raise SystemExit(
            f"{raw_path} not found.\n\n"
            f"Download train.csv from the Kaggle Store Item Demand Forecasting\n"
            f"Challenge (accept the competition rules first) and save it there.\n"
            f"The file is not redistributed with this repository."
        )

    if not args.skip_ingest:
        run("STEP 1/5  Ingest and clean the raw dataset", [
            "-m", "simulation.adapt_dataset",
            "--csv", str(raw_path),
            "--date-col", "date", "--store-col", "store",
            "--product-col", "item", "--units-col", "sales",
            "--stores", STORES, "--max-products", str(args.products),
            "--holdout-days", str(args.days),
            "--out", str(CLEAN), "--write-config", str(CONFIG),
        ])

    run("STEP 2/5  Train the forecaster on the history window only", [
        "-m", "ml_models.train_forecaster",
        "--config", str(CONFIG), "--data", str(CLEAN), "--out", str(MODEL),
    ])

    run("STEP 3/5  Measure cross-store demand correlation", [
        "scripts/analyse_demand_correlation.py", str(CLEAN),
    ])

    run("STEP 4/5  Scenario A - equal opening stock (neutral test)", [
        "-m", "simulation.run_simulation",
        "--config", str(CONFIG), "--data", str(CLEAN), "--model", str(MODEL),
        "--replay", "--days", str(args.days), "--no-plots",
        "--out", str(ROOT / "reports" / "kaggle_balanced"),
    ])

    write_imbalanced_config([4.0, 10.0, 22.0])
    run("STEP 5/5  Scenario B - unequal opening allocation", [
        "-m", "simulation.run_simulation",
        "--config", str(CONFIG_IMBALANCED), "--data", str(CLEAN), "--model", str(MODEL),
        "--replay", "--days", str(args.days),
        "--out", str(ROOT / "reports" / "kaggle_imbalanced"),
    ])

    print("\n" + "=" * 78)
    print("Done. Results written to reports/kaggle_balanced/ and reports/kaggle_imbalanced/")
    print("See docs/kaggle_dataset.md for how to interpret the two scenarios.")
    print("=" * 78)


if __name__ == "__main__":
    main()
