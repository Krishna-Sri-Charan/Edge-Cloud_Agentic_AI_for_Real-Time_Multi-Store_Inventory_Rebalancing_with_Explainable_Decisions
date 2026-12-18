# Real-data validation: Kaggle Store Item Demand Forecasting Challenge

## 1. Is this dataset useful for this project?

Yes, for three things — and no for a fourth. Being clear about which is which matters,
because the null result below is one of the more interesting findings in the project.

**What it gives us**

1. **Real forecasting validation.** On real demand the model beats a 7-day moving
   average by **36.2%** MAE, against only 4.0% on synthetic data. Real retail has
   strong weekly and annual seasonality that a flat average cannot capture, so the ML
   component is worth considerably more here than the synthetic evaluation suggested.
2. **A measurable precondition for the whole approach.** Cross-store demand
   correlation is **0.818** in this dataset versus **0.154** in our synthetic data —
   which explains, quantitatively, when lateral rebalancing can and cannot help.
3. **A real-demand benefit figure.** With an unequal opening allocation, rebalancing
   cuts lost units by 36.3% and total cost by 20.9% on genuine customer demand.

**What it does not give us**

4. **Inventory levels.** The dataset contains sales only. No public retail dataset of
   this kind publishes stock positions — they are commercially sensitive. So the
   evaluation replays **real demand against simulated inventory dynamics**. State this
   plainly in any report: the customers are real, the warehouse is ours.

## 2. Obtaining the data

`train.csv` is **not** committed to this repository (~17 MB, and Kaggle's competition
rules discourage redistribution — every public mirror we checked holds notebooks but
not the data). Download it yourself:

1. Sign in at kaggle.com.
2. Open *Store Item Demand Forecasting Challenge* → **Data**.
3. **Accept the competition rules** — the download button is disabled until you do.
4. Save `train.csv` to `data/kaggle/train.csv`.

Cite as: Kaggle, "Store Item Demand Forecasting Challenge," 2018.
<https://www.kaggle.com/c/demand-forecasting-kernels-only>

## 3. Running the evaluation

```bash
python scripts/run_kaggle_evaluation.py
```

Five steps, about three minutes: ingest and clean, train on the history window only,
measure cross-store correlation, then replay the held-out days under two scenarios.
Results land in `reports/kaggle_balanced/` and `reports/kaggle_imbalanced/`.

## 4. Dataset properties

| Property | Value |
|---|---|
| Rows | 913,000 |
| Stores × items | 10 × 50 |
| Date range | 2013-01-01 to 2017-12-31 (1,826 days) |
| Coverage | 100% — no missing calendar days |
| Defects | none: no missing values, no duplicates, one zero-sales row |
| Mean daily sales | 52.3 units per store–item–day |

Exceptionally clean, which is unusual — the adapter's repair paths (duplicate
summation, gap filling, negative clipping) are exercised by the synthetic fixture in
`scripts/make_sample_external_csv.py` rather than by this file.

**Subset used.** Stores **2, 4 and 7** (about 67, 55 and 36 units per store–item–day),
chosen to span the demand range of the chain, plus the 15 busiest items — 82,170 rows.
Naming the stores explicitly rather than taking "the three busiest" keeps the reported
subset reproducible, and avoids selecting three similar stores.

**Split.** History 2013-01-01 to 2017-11-16 (1,781 days) for training; the final
45 days held out for evaluation. The trainer clips to the history window and reports
what it excluded — without that guard it would train on the very days it is judged on,
and the leak would be silent.

## 5. Results

### 5.1 Forecasting (validation on the last 21 days of history)

| Method | MAE | RMSE | sMAPE |
|---|---|---|---|
| **LightGBM** | **8.176** | **10.297** | **9.32%** |
| Same weekday last week | 11.049 | 13.768 | 12.85% |
| 7-day moving average | 12.817 | 16.088 | 14.50% |
| Yesterday's sales | 16.473 | 21.630 | 18.64% |

36.2% better than the strongest naive baseline. The top features are `lag_7` (0.546)
and `roll_mean_7` (0.192) — the model is leaning on the weekly cycle, exactly as a
retail forecaster should.

### 5.2 Scenario A — equal opening stock (neutral test)

| Metric | Baseline | Proposed | Change |
|---|---|---|---|
| Units lost | 2,928 | 2,928 | 0.0% |
| Fill rate | 98.10% | 98.10% | 0.00 pp |
| Transfers | 0 | **0** | — |

**Zero transfers, and this is a result rather than a failure.** Instrumenting the
coordinator shows that all 45 shortage events had **no store holding spare stock of
that product**: when one store ran short, all three did. The system raised
unresolved-shortage alerts recommending a supplier order, which is the correct
response — a transfer cannot fix a network-wide shortage.

### 5.3 Why: cross-store demand correlation

Daily demand for the same product, with store size normalised out:

| Dataset | Mean | Min | Max |
|---|---|---|---|
| Kaggle stores 2/4/7 | **0.818** | 0.769 | 0.864 |
| Synthetic (this project) | **0.154** | −0.056 | 0.394 |

These stores differ by a demand *multiplier* but move in near-lockstep, so surges hit
the whole chain simultaneously. Reproduce with:

```bash
python scripts/analyse_demand_correlation.py data/kaggle_sales.csv
python scripts/analyse_demand_correlation.py data/sales_history.csv
```

**This is the project's most transferable finding: lateral rebalancing pays only when
demand shocks are store-specific.** Correlation above roughly 0.7 predicts few
transfer opportunities from demand alone; below 0.3 predicts many. None of the four
surveyed papers states a condition under which their approach does not help.

### 5.4 Scenario B — unequal opening allocation (4 / 10 / 22 days of cover)

Highly correlated demand does not mean a chain is never imbalanced — it means the
imbalance comes from **allocation** rather than from divergent demand. Allocation
errors are ordinary in practice, so this scenario is realistic rather than contrived.

| Metric | Baseline | Proposed | Change |
|---|---|---|---|
| Units demanded | 153,860 | 153,860 | 0.0% |
| Units lost | 11,255 | 7,175 | **−36.3%** |
| Fill rate | 92.68% | 95.34% | **+2.66 pp** |
| Stockout line-days | 110 | 74 | −32.7% |
| Transfers | 0 | 51 (4,080 units) | — |
| Transfer cost | ₹0 | ₹18,870 | — |
| **Total cost** | **₹413,866** | **₹327,234** | **−20.9%** |

Per store: the understocked store rose 84.02% → 90.28%; the two donors were unchanged
at 98.43% and 100.00%. The −20.9% cost reduction on real demand is close to the −21.0%
measured on synthetic data.

## 6. How to present this

Lead with the conditional result, not an unconditional win:

> Rebalancing reduced total cost by 20.9% on real held-out demand when imbalance was
> store-specific, and correctly recommended no transfers when the whole network was
> short — a condition we quantify as cross-store demand correlation of 0.818.

That is a stronger and more defensible claim than a bare improvement figure, and the
correlation statistic gives a practitioner a way to decide in advance whether the
technique suits their chain.

## 7. Limitations

- Inventory dynamics are simulated; only demand is real (see §1.4).
- One dataset, three stores, fifteen items, 45 evaluation days.
- Scenario B's opening allocation is an assumption, stated as such, not observed data.
- Recorded sales in any real dataset are themselves censored — the original stores also
  ran out sometimes — so replayed demand is a lower bound on true demand.
