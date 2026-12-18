"""
Produce a deliberately messy CSV in a FOREIGN format, to exercise the adapter.

    python scripts/make_sample_external_csv.py

This is NOT a substitute for a real dataset - it is a test fixture. It mimics the
things that actually go wrong when you point this project at someone else's export:

  * different column names       (Date / StoreNbr / ItemNbr / UnitsSold)
  * dates as US-format strings   ("03/14/2024")
  * integer store and product ids, not the config's strings
  * duplicate store-product-day rows
  * negative quantities (returns)
  * a handful of unparseable dates
  * ~4% of calendar days simply absent
  * extra columns that must be ignored
  * more stores and products than you want in a demo
  * rows in no particular order

Use it to verify the ingest path end to end:

    python scripts/make_sample_external_csv.py
    python -m simulation.adapt_dataset --csv data/external_sample.csv \
        --date-col Date --store-col StoreNbr --product-col ItemNbr --units-col UnitsSold

Then swap in a genuine dataset (Kaggle "Store Item Demand Forecasting", Rossmann, M5,
or your own POS export) with the same command and different column names.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.config import DATA_DIR  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate a messy external-format CSV")
    parser.add_argument(
        "--out",
        default=str(DATA_DIR / "external_sample.csv"),
        help="written inside the project so the path works on every OS",
    )
    parser.add_argument("--days", type=int, default=400)
    parser.add_argument("--stores", type=int, default=6)
    parser.add_argument("--products", type=int, default=20)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    rng = np.random.default_rng(args.seed)
    start = date(2024, 1, 1)
    rows = []

    for offset in range(args.days):
        day = start + timedelta(days=offset)
        weekly = [0.90, 0.85, 0.90, 1.00, 1.20, 1.45, 1.30][day.weekday()]
        for store in range(1, args.stores + 1):
            for item in range(1, args.products + 1):
                if rng.random() < 0.04:          # this day is simply missing from the file
                    continue
                base = 8 + store * 2.5 + item * 0.7
                rows.append(
                    {
                        "Date": day.strftime("%m/%d/%Y"),
                        "StoreNbr": store,
                        "ItemNbr": item,
                        "UnitsSold": int(rng.poisson(max(base * weekly, 0.5))),
                        "Promo": int(rng.random() < 0.10),
                    }
                )

    df = pd.DataFrame(rows)
    df = pd.concat([df, df.sample(300, random_state=1)], ignore_index=True)   # duplicates
    idx = df.sample(120, random_state=2).index
    df.loc[idx, "UnitsSold"] = -df.loc[idx, "UnitsSold"].abs()                 # returns
    df.loc[df.sample(40, random_state=3).index, "Date"] = "not-a-date"         # bad dates
    df = df.sample(frac=1, random_state=4).reset_index(drop=True)              # unsorted

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out_path, index=False)
    print(f"Wrote {len(df):,} rows -> {out_path}")
    print(f"Columns: {list(df.columns)}")
    print("\nNow run:")
    print(f"  python -m simulation.adapt_dataset --csv {out_path} \\")
    print("      --date-col Date --store-col StoreNbr --product-col ItemNbr --units-col UnitsSold")


if __name__ == "__main__":
    main()
