"""
Fast sanity check of every layer - run it before a demo.

    python scripts/smoke_test.py

Checks config loading, the demand model's determinism, feature/inference
consistency, the Store Agent, the Coordinator, and the explanation output.
Exits non-zero if anything fails.
"""

from __future__ import annotations

import sys
import tempfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents.coordinator_agent import CoordinatorAgent  # noqa: E402
from agents.store_agent import StoreAgent  # noqa: E402
from common.config import load_config  # noqa: E402
from common.schemas import ProductState, StockStatus  # noqa: E402
from ml_models.features import FEATURE_COLUMNS, build_feature_row  # noqa: E402
from ml_models.forecaster import DemandForecaster  # noqa: E402
from simulation.demand_model import DemandModel  # noqa: E402

passed = failed = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  PASS  {name}")
    else:
        failed += 1
        print(f"  FAIL  {name}  {detail}")


print("1. configuration")
cfg = load_config()
check("config loads", len(cfg.stores) >= 3 and len(cfg.products) >= 10,
      f"{len(cfg.stores)} stores, {len(cfg.products)} products")
check("thresholds are ordered",
      cfg.policy.min_days_of_cover < cfg.policy.target_days_of_cover
      <= cfg.policy.donor_keep_days_of_cover < cfg.policy.excess_days_of_cover)

print("2. demand model")
model = DemandModel(cfg)
day = date(2025, 3, 5)
first = [model.realised_demand(s.id, "P01", day) for s in cfg.stores]
second = [model.realised_demand(s.id, "P01", day) for s in cfg.stores]
check("demand is deterministic", first == second, f"{first} vs {second}")
check("busy store outsells quiet store",
      model.mean_daily_demand("S1", "P01") > model.mean_daily_demand("S3", "P01"))

print("3. features")
row = build_feature_row([5.0] * 20, day, 0, 1)
check("feature row width matches training",
      row.shape == (1, len(FEATURE_COLUMNS)), f"{row.shape}")

print("4. censored demand correction")
from ml_models.censoring import censoring_rate, decensor_sales  # noqa: E402

clean = [10.0] * 20
untouched = decensor_sales(clean, [False] * 20, uplift=1.15)
check("uncensored data is left alone", untouched == clean)

with_stockout = [10.0] * 18 + [2.0, 0.0]
fixed = decensor_sales(with_stockout, [False] * 18 + [True, True], uplift=1.15)
check("censored days are raised", fixed[-1] > with_stockout[-1] and fixed[-2] > with_stockout[-2],
      f"{fixed[-2:]}")
check("uncensored days are unchanged", fixed[:18] == with_stockout[:18])
check("correction never lowers a value", all(f >= o for f, o in zip(fixed, with_stockout)))
check("all-censored input is left alone",
      decensor_sales([3.0, 4.0], [True, True]) == [3.0, 4.0])
check("no flags means no change", decensor_sales([5.0, 6.0], None) == [5.0, 6.0])
check("censoring rate is correct", censoring_rate([True, False, False, False]) == 0.25)

print("5. forecaster")
fc = DemandForecaster.load(store_ids=cfg.store_ids, product_ids=cfg.product_ids)
forecast = fc.forecast("S1", "P01", [20.0] * 30, day, cfg.policy.forecast_horizon_days)
check("forecast has the right length", len(forecast) == cfg.policy.forecast_horizon_days)
check("forecast is non-negative", all(v >= 0 for v in forecast))
print(f"        backend: {fc.describe()}")

print("6. store agent")
agent = StoreAgent(cfg, "S1", fc)
starving = agent.evaluate_product(ProductState(product_id="P01", on_hand=3,
                                               recent_sales=[20.0] * 30), day)
loaded = agent.evaluate_product(ProductState(product_id="P01", on_hand=900,
                                             recent_sales=[20.0] * 30), day)
check("low stock is flagged SHORTAGE", starving.status == StockStatus.SHORTAGE, str(starving.status))
check("high stock is flagged EXCESS", loaded.status == StockStatus.EXCESS, str(loaded.status))
check("cover ordering is sane", starving.days_of_cover < loaded.days_of_cover)

print("7. real data adapter")
import pandas as pd  # noqa: E402
from simulation.adapt_dataset import clean_frame, load_and_map, quality_report  # noqa: E402

messy = pd.DataFrame(
    {
        "D": ["01/02/2024", "01/02/2024", "01/04/2024", "bad-date"],
        "St": [1, 1, 1, 1],
        "It": [9, 9, 9, 9],
        "U": [5, 3, -2, 7],
    }
)
# tempfile.gettempdir() resolves correctly on Windows, macOS and Linux;
# a hardcoded "/tmp/..." does not exist on Windows.
tmp = Path(tempfile.gettempdir()) / "_smoke_external.csv"
messy.to_csv(tmp, index=False)
mapped = load_and_map(tmp, "D", "St", "It", "U")
report = quality_report(mapped)
check("bad dates are detected", report["unparseable_dates"] == 1, str(report["unparseable_dates"]))
check("duplicates are detected", report["duplicate_rows"] == 1, str(report["duplicate_rows"]))

cleaned = clean_frame(mapped)
check("duplicate day is summed", int(cleaned.loc[cleaned["date"] == "2024-01-02", "units_sold"].sum()) == 8,
      cleaned.to_dict("records"))
check("negatives are clipped", (cleaned["units_sold"] >= 0).all())
check("calendar gap is filled", len(cleaned) == 3, f"{len(cleaned)} rows")
# pandas 3.0 gives string columns a dedicated dtype, so check the value not the dtype
check("ids become strings", isinstance(cleaned["store_id"].iloc[0], str),
      str(type(cleaned["store_id"].iloc[0])))
tmp.unlink(missing_ok=True)

print("8. coordinator + explainer")
donor = StoreAgent(cfg, "S3", fc).evaluate_product(
    ProductState(product_id="P01", on_hand=900, recent_sales=[20.0] * 30), day)
result = CoordinatorAgent(cfg).coordinate([starving, donor], sim_day=1)
check("a transfer is recommended", len(result.transfers) >= 1)
if result.transfers:
    t = result.transfers[0]
    check("transfer moves donor -> receiver", t.from_store_id == "S3" and t.to_store_id == "S1")
    check("transfer is net positive", t.net_benefit > 0, f"{t.net_benefit}")
    check("explanation is non-trivial", len(t.explanation) >= 4, f"{len(t.explanation)} lines")
    check("reason codes attached", len(t.reason_codes) >= 2)
    print(f"        {t.headline}")
check("alerts generated", len(result.alerts) >= 1)

print("9. LP matcher")
lp = CoordinatorAgent(cfg, matcher="lp").coordinate([starving, donor], sim_day=1)
check("LP produces a transfer", len(lp.transfers) >= 1)
if lp.transfers and result.transfers:
    check("LP and greedy agree on a single donor/receiver pair",
          lp.transfers[0].quantity == result.transfers[0].quantity,
          f"lp={lp.transfers[0].quantity} greedy={result.transfers[0].quantity}")
    check("LP output carries the same explanations",
          len(lp.transfers[0].explanation) >= 4)
try:
    CoordinatorAgent(cfg, matcher="nonsense")
    check("bad matcher name is rejected", False, "no error raised")
except ValueError:
    check("bad matcher name is rejected", True)

print()
print(f"{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
