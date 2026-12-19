# Edge–Cloud Agentic AI for Real-Time Multi-Store Inventory Rebalancing with Explainable Decisions

A final-year B.Tech project that keeps a chain of retail stores in balance. Instead of every
store ordering independently from a supplier, the system watches all stores together, forecasts
what each one will sell, and moves stock **from the store that has too much to the store that is
about to run out** — explaining every decision in plain English.

Everything runs on a laptop plus one free-tier cloud instance. No GPU, no paid services, no real
company data.

---

## 1. What it does

| Capability | How |
|---|---|
| Multi-store inventory tracking | One edge service per store owns its own stock ledger |
| Short-term demand forecasting | LightGBM on lag + rolling + calendar features (falls back to scikit-learn) |
| Shortage / overstock detection | Store Agent computes days of cover, safety stock, stockout risk |
| Stock rebalancing | Coordinator Agent matches donor stores to receiver stores |
| Explainable decisions | Rule-based templates over the computed metrics + model feature importance |
| Edge–cloud deployment | REST between per-store edge nodes and one cloud coordinator |
| Real-time dashboard | Streamlit, auto-refreshing, shows inventory, forecasts, alerts, transfers, reasons |
| Evaluation | Same days simulated twice — with and without rebalancing — on identical demand |

### Headline result (45 simulated days, 3 stores, 15 products)

| Metric | Baseline (supplier only) | Proposed (with rebalancing) | Change |
|---|---|---|---|
| Units lost to stockouts | 2,082 | 1,237 | **−40.6%** |
| Fill rate | 94.06% | 96.47% | **+2.41 pp** |
| Stockout line-days | 91 | 62 | −31.9% |
| Holding cost | ₹28,810 | ₹28,571 | −0.8% |
| Stockout cost | ₹52,050 | ₹30,925 | −40.6% |
| Transfer cost | ₹0 | ₹4,362 | — |
| **Total cost** | **₹80,860** | **₹63,858** | **−21.0%** |

17 transfers moved 809 units. Reproduce it with `python -m simulation.run_simulation`.
Both columns include the censored-demand correction, so the baseline gets every non-agent
improvement too — the table measures rebalancing alone.

Repeated across **8 independent random worlds** (`python -m simulation.run_experiments`), none of
which the forecaster was trained on:

| Metric | Mean | Std dev | Worst run | Best run | Runs improved |
|---|---|---|---|---|---|
| Lost units reduced | 35.3% | 4.8 | 29.8% | 42.7% | **8 / 8** |
| Fill rate gained | +2.13 pp | 0.26 | +1.65 pp | +2.41 pp | **8 / 8** |
| Total cost reduced | 17.7% | 2.8 | 13.9% | 22.0% | **8 / 8** |

Winning in every world, not just the one in the report, is the claim worth making.

And an **ablation** (`python -m simulation.run_ablation`) separating what each part contributes,
averaged over 5 more worlds:

| Arm | Units lost | Fill rate | Total cost |
|---|---|---|---|
| A — baseline, supplier only | 2,669 | 92.32% | ₹91,268 |
| B — + agentic rebalancing | 1,640 | 95.28% | ₹70,908 |
| C — + censored demand correction | **1,340** | **96.14%** | **₹66,314** |

Rebalancing does most of the work (B vs A: −38.6% lost units), and correcting censored demand
adds a further −18.3% on top (C vs B, in 5 of 5 worlds).

---

## 2. Architecture

```
        EDGE (laptop, one process per store)                CLOUD (free-tier instance)
  ┌──────────────────────────────────────────┐        ┌──────────────────────────────────┐
  │  edge_service/main.py   --store-id S1    │        │  cloud_service/main.py (FastAPI) │
  │   • simulates/ingests daily sales        │        │                                  │
  │   • owns local inventory + shipments     │  POST  │   1. DemandForecaster            │
  │   • weekly supplier order-up-to review   │ ─────► │        (LightGBM, recursive)     │
  │   • builds StoreStateUpdate              │ /state │   2. StoreAgent per store        │
  │                                          │        │        days of cover, safety     │
  │  edge_service/main.py   --store-id S2    │ ◄───── │        stock, status, risk       │
  │  edge_service/main.py   --store-id S3    │ trans- │   3. CoordinatorAgent            │
  │   • applies transfers it receives        │  fers  │        donor ⇄ receiver matching │
  └──────────────────────────────────────────┘        │        cost/benefit gate         │
                                                      │   4. Explainer                   │
        DASHBOARD                                     │        reason codes → sentences  │
  ┌──────────────────────────────┐   GET /snapshot    │                                  │
  │  dashboard/app.py (Streamlit)│ ◄───────────────── │  StateStore (in-memory)          │
  └──────────────────────────────┘                    └──────────────────────────────────┘
```

**Data flow, one tick (= one simulated day):**

1. Edge receives arriving shipments → serves customer demand → runs supplier review.
2. Edge `POST /api/v1/state` with on-hand stock, in-transit units and the last 28 days of sales.
3. Cloud forecasts 7 days ahead, the Store Agent classifies every line, and once **all** stores
   have reported for that day the Coordinator Agent runs.
4. Cloud returns this store's metrics plus any transfers it must ship or expect.
5. Edge ships units out immediately and books incoming units as in-transit.
6. Dashboard polls `/api/v1/snapshot` and redraws.

Full detail in [`docs/architecture.md`](docs/architecture.md).

---

## 3. Quick start

```bash
git clone <your-repo>  &&  cd <repo>
python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Run these four commands **in order** the first time:

```bash
# 1. create 180 days of synthetic sales history  (~1 s)
python -m simulation.generate_data

# 2. train the demand forecaster                 (~10 s, CPU only)
python -m ml_models.train_forecaster

# 3. the evaluation that goes in your report      (~35 s)
python -m simulation.run_simulation --days 45

# 3b. repeat it across 8 random worlds            (~5 min)
python -m simulation.run_experiments --seeds 8

# 3c. ablation: what does each component add?     (~4 min)
python -m simulation.run_ablation --seeds 5

# 4. the live demo (four terminals, see below)
```

Steps 1–3 need no servers at all. If you only have five minutes before a viva, step 3 alone
tells the whole story.

### The live demo (four terminals)

```bash
# terminal 1 — cloud
uvicorn cloud_service.main:app --reload --port 8000

# terminal 2, 3, 4 — one per store
python -m edge_service.main --store-id S1
python -m edge_service.main --store-id S2
python -m edge_service.main --store-id S3

# terminal 5 — dashboard
streamlit run dashboard/app.py
```

Open <http://localhost:8501> for the dashboard and <http://localhost:8000/docs> for the
auto-generated API documentation.

On Linux/macOS `./scripts/run_local_demo.sh` starts all five for you. **On Windows there is no
launcher script** — open five separate terminals (Command Prompt, PowerShell or the VS Code
terminal) and run one command in each, activating the virtual environment first in every one:

```
.venv\Scripts\activate
```

That is all the script does anyway, so you lose nothing but convenience. Everything else in this
project is pure Python and runs identically on Windows, macOS and Linux.

Speed the demo up with `--tick-seconds 1 --days 30` on each edge node (30 days in 30 seconds).

---

## 4. Repository layout

```
.
├── configs/config.yaml          ← ONE config file drives everything
├── common/
│   ├── config.py                typed loader for config.yaml + .env
│   └── schemas.py               Pydantic contracts shared by edge, cloud, dashboard
├── simulation/
│   ├── demand_model.py          seeded demand: seasonality, spikes, scripted events
│   ├── generate_data.py         step 1 — writes data/sales_history.csv
│   ├── adapt_dataset.py         ingest a real retail CSV (validate, clean, configure)
│   ├── replay_model.py          serve real held-out demand instead of synthetic
│   ├── run_simulation.py        step 3 — baseline vs proposed, metrics + plots
│   ├── run_experiments.py       step 3b — repeats step 3 across random seeds
│   ├── run_ablation.py          step 3c — what each component contributes
│   └── run_matcher_comparison.py  greedy vs LP optimum, on a wider chain
├── ml_models/
│   ├── features.py              feature engineering shared by train and inference
│   ├── censoring.py             demand unconstraining for stockout days
│   ├── train_forecaster.py      step 2 — trains and validates the model
│   ├── forecaster.py            inference wrapper, recursive multi-day forecasting
│   └── artifacts/               saved model + metrics + feature importance
├── agents/
│   ├── store_agent.py           per-store evaluation (days of cover, risk, excess)
│   ├── coordinator_agent.py     donor ⇄ receiver matching and cost/benefit gate
│   └── explainer.py             reason codes → manager-readable sentences
├── cloud_service/
│   ├── main.py                  FastAPI app
│   └── state_store.py           thread-safe in-memory state
├── edge_service/
│   ├── main.py                  per-store loop and cloud client
│   └── local_state.py           local ledger, shipments, supplier policy
├── dashboard/app.py             Streamlit UI
├── deploy/                      Dockerfile, render.yaml, Procfile, deploy guide
├── docs/                        architecture, related work, demo script, report, paper
│   └── production/              phase-by-phase guide to a production version
├── reports/                     generated results (CSV + PNG)
└── scripts/
    ├── run_local_demo.sh        starts cloud + 3 edges + dashboard
    ├── make_sample_external_csv.py  messy fixture for testing the adapter
    └── smoke_test.py            29 checks across every layer
```

---

## 4b. Using a real dataset

The synthetic simulator is fine for developing the logic, but "validated on data we
generated ourselves" is a weak sentence in a report. The whole pipeline can run on a real
retail dataset without any code change.

```bash
# 1. ingest - map your column names onto the canonical four
python -m simulation.adapt_dataset --csv path/to/train.csv \
    --date-col date --store-col store --product-col item --units-col sales \
    --max-stores 3 --max-products 15 --holdout-days 45

# 2. train on the earlier portion only
python -m ml_models.train_forecaster --config configs/config.real.yaml \
    --data data/real_sales_history.csv --out ml_models/artifacts/forecaster_real.joblib

# 3. evaluate by REPLAYING the held-out days
python -m simulation.run_simulation --config configs/config.real.yaml \
    --data data/real_sales_history.csv --model ml_models/artifacts/forecaster_real.joblib \
    --replay --days 45
```

Suitable public datasets: Kaggle *Store Item Demand Forecasting* (10 stores × 50 items ×
5 years, the closest fit), *Rossmann Store Sales*, *M5 / Walmart*, or your own POS export.
Any CSV with a date, a store, a product and a quantity will do.

**This project has been validated on the Kaggle set.** Put `train.csv` in
`data/kaggle/` and run `python scripts/run_kaggle_evaluation.py` for the whole
evaluation in one command. Results, method and interpretation:
[`docs/kaggle_dataset.md`](docs/kaggle_dataset.md). Headline: the forecaster beats a
moving average by 36.2% on real demand, and rebalancing cuts total cost by 20.9% when
imbalance is store-specific — while correctly recommending nothing when the whole
network is short, a condition quantified as cross-store demand correlation of 0.818.

**What the adapter handles** — it validates first and prints a data quality report (date
range, coverage, duplicates, share of zero-sales days), then repairs what can safely be
repaired: duplicate store-product-day rows summed, missing calendar days filled, negative
quantities (returns) clipped, unparseable rows dropped. It then writes a config whose
stores and products are discovered from the data rather than hand-written. Two of its
warnings matter: below 90% coverage the filled zeros may really be store closures rather
than zero demand, and above 40% zero-sales rows you have intermittent demand, where
gradient boosting on lags is the wrong tool and Croston or TSB is the right one.

To try the ingest path without downloading anything:

```bash
python scripts/make_sample_external_csv.py
python -m simulation.adapt_dataset --csv data/external_sample.csv \
    --date-col Date --store-col StoreNbr --product-col ItemNbr --units-col UnitsSold
```

That fixture deliberately contains US-format date strings, integer ids, duplicates,
returns as negatives, unparseable dates, 4% missing days and columns to ignore.

**What `--replay` means.** Instead of inventing demand, the simulation serves what the
dataset says was actually sold on each held-out day (`simulation/replay_model.py`). The
forecaster is trained only on the earlier portion, so nothing it saw in training is reused
at evaluation. Two results from the fixture above are worth reporting together:

| Opening stock | Units lost (base → proposed) | Fill rate | Transfers | Total cost |
|---|---|---|---|---|
| Equal, 10 days everywhere | 255 → 255 | 99.60% → 99.60% | **0** | no change |
| Unequal, 5 / 10 / 20 days | 2,204 → **214** | 96.54% → **99.66%** | 28 | **−38.9%** |

The first row is not a failure, it is the more reassuring result: when the network is
already balanced the system recommends nothing and moves no stock. A rebalancer that
churns inventory when there is nothing to fix would be worse than useless. The second row
is the case it exists for.

One caveat to state rather than let an examiner find: recorded sales in a real dataset are
themselves censored, because the original store also ran out sometimes. "Replaying real
demand" really means replaying real *recorded sales*, which are a lower bound on demand —
the same issue `ml_models/censoring.py` addresses.

---

## 5. Configuration

Everything is in `configs/config.yaml`. The knobs you are most likely to turn:

| Setting | Meaning | Effect if you raise it |
|---|---|---|
| `policy.min_days_of_cover` | below this a store is in SHORTAGE | more transfers, more cost |
| `policy.target_days_of_cover` | what a transfer aims to restore | larger transfers |
| `policy.excess_days_of_cover` | above this a store may donate | fewer donors, fewer transfers |
| `policy.donor_keep_days_of_cover` | a donor never ships below this | protects donors, smaller transfers |
| `policy.service_level_z` | 1.65 ≈ 95% service level | bigger safety stock |
| `costs.stockout_penalty_per_unit` | value of one lost sale | more transfers pass the benefit test |
| `costs.transfer_fixed_cost` | cost of dispatching one line | fewer, larger transfers |
| `supplier.order_up_to_days` | normal replenishment target | changes the baseline too |

**Adding stores or products** — add an entry under `stores:` or `products:` and re-run steps 1–3.
Nothing else needs to change; every service reads the same file. Then start one more edge process
with the new `--store-id`.

`.env` overrides two things at runtime:

```
CLOUD_URL=http://127.0.0.1:8000    # edge and dashboard both read this
API_KEY=                           # empty = no auth (local demo)
```

Set `API_KEY` to any string and every edge request must carry the same value in the `X-API-Key`
header; the edge service does this automatically.

---

## 6. How the pieces work

### Demand forecasting

Forecasting is framed as tabular regression: features describing the recent past → units sold
tomorrow. Features are 8 lags (1–7 and 14 days), rolling mean/std/max over 7 and 14 days,
day-of-week, weekend flag, day-of-month, month, week-of-year, and store/product indices.
A 7-day forecast is produced **recursively** — predict day 1, append it to the history, predict
day 2, and so on — so one model serves any horizon.

Validation is a 21-day time-based holdout (never a random split). Measured on it:

| Method | MAE | RMSE | sMAPE |
|---|---|---|---|
| **LightGBM (ours)** | **5.33** | **8.20** | **35.5%** |
| 7-day moving average | 5.55 | 8.37 | 37.5% |
| Same weekday last week | 6.72 | 10.56 | 45.2% |
| Yesterday | 7.13 | 11.08 | 47.0% |

The margin over a moving average is modest, and that is the honest result: with Poisson demand
much of the variance is irreducible noise. The model earns its place by handling the weekday
pattern and demand shocks that a flat average smooths away. Report the comparison table — a
model presented without a baseline is not evidence.

If no trained model file exists, `DemandForecaster` silently falls back to a seasonal moving
average so the system still runs. A demo should never crash because a file is missing.

### Censored demand (`ml_models/censoring.py`)

A store records *sales*, not *demand*. On a day the shelf ran empty the two differ: ten customers
wanted it, four bought it, the books show four. Left uncorrected this is not a small error, it is
a feedback loop — the low figure drags down both the forecast and the weekly order-up-to level, so
the store reorders **less** after running out, and runs out again.

The system flags any day that ended with zero stock as censored (an empty shelf is observable in a
real store, unlike the lost units themselves) and replaces that day's figure with
`max(recorded, typical_demand × weekday_factor × uplift)`, where "typical" comes only from
uncensored days. The correction is applied in **both** places recorded sales are used as a demand
proxy: the forecast input and the supplier reorder level. It only ever adjusts upward, and only on
days that actually ran out, so it cannot invent demand on a normal day.

Measured contribution (ablation, 5 worlds): −18.3% lost units and −6.5% total cost on top of
rebalancing, in 5 of 5 worlds. Turn it off with `forecasting.decensor_enabled: false` and re-run
the ablation to see it for yourself.

The `forecasting.decensor_uplift` parameter is a genuine trade-off, not a free win — higher values
buy service level with holding cost:

| uplift | Units lost | Fill rate | Holding cost | Stockout cost | Total cost |
|---|---|---|---|---|---|
| off | 1,743 | 94.98% | ₹25,481 | ₹43,583 | ₹73,415 |
| 1.00 | 1,438 | 95.87% | ₹28,027 | ₹35,942 | ₹68,255 |
| 1.10 | 1,397 | 95.98% | ₹28,328 | ₹34,933 | ₹67,570 |
| **1.15** (default) | 1,384 | 96.02% | ₹28,472 | ₹34,608 | ₹67,387 |
| 1.30 | 1,341 | 96.14% | ₹28,896 | ₹33,517 | **₹66,736** |

(Mean of 3 worlds, seeds 201–203, with rebalancing on in every row.)

Note that cost is still falling at 1.30, so 1.15 is **not** the cost optimum at these parameters —
it is a deliberately conservative default. The correction estimates demand that was never
observed, and over-estimating it inflates inventory permanently, so buying the last fraction of a
percent of fill rate with an aggressive uplift is a poor bet on real data where the estimate is
noisier than it is here. Whether a higher value pays depends entirely on the ratio of
`stockout_penalty_per_unit` to `holding_cost_per_unit_per_day`; if you change those, re-run this
sweep rather than keeping 1.15 on trust.

### Rebalancing logic

For each product the Coordinator:

1. Splits stores into **receivers** (`days_of_cover < min_days_of_cover`) and **donors**
   (`days_of_cover > excess_days_of_cover`).
2. Sorts receivers by urgency (lowest cover first) and donors by spare capacity.
3. Greedily matches them, sizing each move as
   `min(receiver shortage, donor spare, max_transfer_qty)`.
4. Applies a **cost/benefit gate** — a transfer is recommended only if
   `P(stockout) × penalty × units that actually get used  >  fixed cost + per-unit cost × qty`.
5. Records anything rejected, with the reason, so the dashboard can show what was considered and
   declined.

Greedy matching rather than a transportation LP is a deliberate choice, and the cost of that
choice is **measured, not assumed** (`python -m simulation.run_matcher_comparison`). The same
allocation solved as a linear program, on chains wide enough for the choice to matter:

| Chain | LP vs greedy: units lost | Total cost | Coordination time |
|---|---|---|---|
| 8 stores, 3 worlds | −3.5% | −0.92% | 1.5× slower |
| 14 stores, 2 worlds | −3.9% | −1.08% | 3.1× slower |

So the LP is genuinely better, by about 1% of total cost, and the gap widens slowly with chain
size while its runtime cost grows faster. At three stores the two are *identical*, because there
is usually one donor and one receiver per product and greedy is then optimal by construction —
which is why the comparison has to be run on a wider chain to mean anything.

Greedy remains the default because a store manager can re-derive any decision by hand, which
matters more than 1% when the goal is a system people will trust. Run
`--matcher lp` to use the LP instead; both produce identical explanations, since only the
allocation step differs.

Because the edge reports `in_transit` units and the Store Agent counts them as available, a
shortage is never "fixed" twice while the first shipment is still on the road.

### Explainability

Three layers, all deterministic:

1. **Reason codes** — a fixed enum (`RECEIVER_BELOW_MIN_COVER`, `DONOR_EXCESS_COVER`,
   `TRANSFER_NET_BENEFIT_POSITIVE`, `RISK_REDUCED`, `QTY_CAPPED_BY_POLICY`, …). Machine-readable
   and testable.
2. **Template sentences** — each code rendered with the actual numbers that triggered it.
3. **Model attribution** — one sentence naming the features the forecast leans on most, taken
   from LightGBM's gain-based importance.

A real recommendation from the run above:

> Move 80 × Instant Noodles 4pk from Miyapur Suburban to Kondapur City Centre
>
> - Kondapur City Centre is forecast to sell 274 units of Instant Noodles 4pk in the next 7 days but holds only 117 units (3.0 days of cover).
> - At the current forecast it runs out on day 4, losing about 157 units of demand over the horizon.
> - Miyapur Suburban holds 260 units against a forecast of 109 units (16.8 days of cover), which is 86 units more than it needs to stay safe.
> - Moving 80 units raises cover at Kondapur City Centre from 3.0 to 5.0 days and reduces stockout risk from medium to low.
> - After the transfer Miyapur Suburban still has 11.6 days of cover, so it is not put at risk.
> - Expected saving from avoided stockouts is about 2000 INR against a transfer cost of 370 INR, a net gain of 1630 INR.
> - The requested 86 units were capped at 80 by the per-transfer limit of 80 units.
> - The demand forecast for this product is driven mainly by the 14-day average of sales, the 7-day average of sales and the day of the week.

Note that no number in that text is generated by a language model — every value is one the system
computed. That is the point: explanations that cannot drift from the decision they describe.

---

## 7. API reference

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | liveness, sim day, which stores are reporting |
| GET | `/api/v1/config` | stores, products, thresholds (for the dashboard) |
| POST | `/api/v1/state` | **edge heartbeat**; returns metrics + transfers for that store |
| POST | `/api/v1/sales` | ingest daily sales events (idempotent upsert keyed by store, product, date) |
| POST | `/api/v1/coordinate` | force a coordination round now |
| GET | `/api/v1/inventory` | current stock per store and product |
| GET | `/api/v1/metrics` | full Store Agent output |
| POST | `/api/v1/forecast` | stateless demand forecast from recent sales and optional stockout flags |
| GET | `/api/v1/forecasts` | forecast curves, filterable by store/product |
| GET | `/api/v1/alerts` | shortage and overstock alerts |
| GET | `/api/v1/recommendations` | transfers from the latest round |
| GET | `/api/v1/transfers` | full transfer history |
| GET | `/api/v1/rejected` | transfers considered and declined, with reasons |
| GET | `/api/v1/snapshot` | everything the dashboard needs, one call |
| POST | `/api/v1/reset` | clear cloud state between demo runs |

Interactive docs at `/docs`.

---

## 8. Deploying the cloud service (free tier)

The cloud service is a plain FastAPI app with no database, so any free Python host works.
Ready-made files are in [`deploy/`](deploy/README.md):

| File | Use |
|---|---|
| `deploy/render.yaml` | Render blueprint — New + → Blueprint → pick the repo |
| `deploy/Procfile` | Railway / Heroku start command |
| `deploy/Dockerfile` | any container host, or `docker run` locally |

Whichever you pick, the start command is the same:

```
uvicorn cloud_service.main:app --host 0.0.0.0 --port $PORT
```

Commit `ml_models/artifacts/forecaster.joblib` first (`git add -f`, it is a few hundred KB) so the
deployed service has a trained model. Without it the service still starts and uses the
moving-average fallback — `/health` tells you which it is using.

Then, on your laptop, point the edges at it:

```bash
export CLOUD_URL=https://your-service.onrender.com
python -m edge_service.main --store-id S1
```

Free instances sleep when idle; the first request after a nap can take ~30 s. The edge service
already handles that — it logs "cloud unreachable", keeps trading locally, and retries next tick.

---

## 9. Evaluation and reports

```bash
python -m simulation.run_simulation --days 45
```

Writes to `reports/`:

| File | Contents |
|---|---|
| `comparison_summary.csv` | the headline table |
| `per_store_results.csv` | fill rate and cost per store |
| `daily_baseline.csv`, `daily_proposed.csv` | day-by-day demand, losses, stock |
| `transfer_log.csv` | every transfer with its full explanation |
| `cumulative_stockouts.png` | the key chart — the two curves separating |
| `network_inventory.png` | total stock over time |
| `cost_breakdown.png` | holding vs stockout vs transfer cost |
| `fill_rate_by_store.png` | service level per store |
| `robustness_by_seed.csv`, `robustness_across_seeds.png` | the 8-world repeat |
| `ablation_by_seed.csv`, `ablation_summary.csv`, `ablation.png` | what each component contributes |

The comparison is fair because demand is seeded per (store, product, day), so both scenarios face
byte-identical customers. Verify it yourself: `units_demanded` is the same in both columns.

### Robustness across random worlds

```bash
python -m simulation.run_experiments --seeds 8 --days 45
```

One run proves nothing on its own — with random demand, either scenario could win by luck. This
repeats the whole comparison in 8 independent worlds (seeds 101–108) and reports the spread. The
forecaster is **not** retrained per seed: it was trained on the seed-42 history, so every one of
these worlds is unseen data for it, which makes the test harder rather than easier.

Result: rebalancing won in **8 of 8** worlds, cutting lost sales by 37.6% on average
(worst case 30.6%) and total cost by 7.32% (worst case 5.56%). Adds
`robustness_by_seed.csv`, `robustness_summary.csv` and `robustness_across_seeds.png` to `reports/`.

The script also re-checks fairness in every world and prints a warning if the two scenarios ever
saw different demand. Report the mean and spread, not the single best run — an examiner who asks
"how do you know that wasn't luck?" is asking for exactly this table.

---

## 10. Troubleshooting

| Symptom | Fix |
|---|---|
| `data/sales_history.csv not found` | run `python -m simulation.generate_data` |
| `[forecaster] No model … using fallback` | run `python -m ml_models.train_forecaster` |
| Edge logs "cloud unreachable" | is uvicorn running? does `CLOUD_URL` match? try `curl $CLOUD_URL/health` |
| Dashboard says "no edge node has reported" | start at least one edge service |
| No transfers ever appear | the Coordinator waits until **every** store has reported; start all three |
| `ModuleNotFoundError: common` | run commands from the repo root, using `python -m ...` |
| LightGBM will not install | skip it — the trainer falls back to scikit-learn automatically |

---

## 11. Relation to existing work

See [`docs/related_work.md`](docs/related_work.md) for the full discussion. In brief: InvAgent
(Quan & Liu, 2024) and the consensus-seeking framework of Jannelli et al. (2024) apply LLM agents
to *multi-echelon ordering*; Flowr (Bandara et al., 2026) and the agentic replenishment framework
of Syed et al. (2025) automate retail supply-chain workflows. This project differs on three
points: it targets **lateral transfers between peer stores** rather than upstream ordering, it
runs an **edge–cloud split** rather than a single centralised process, and its explanations are
**deterministic templates over computed metrics** rather than LLM chain-of-thought, so a
recommendation and its justification can never disagree.

---

## 12. Limitations and future work

Worth saying out loud in the viva — examiners ask.

- The default demo data is synthetic. Real datasets are supported end to end (section 4b), but
  the headline numbers in this README come from the simulator; re-run them on your dataset before
  quoting them as validation.
- Greedy matching is the default; the LP is implemented (`--matcher lp`) and measured at about
  1% better on total cost. Neither handles the fixed dispatch cost exactly — that makes the true
  problem a mixed integer program, and both apply the fixed cost as a post-hoc filter.
- Cloud state is in memory; a restart loses history. Swapping `StateStore` for SQLite touches one file.
- Transfer lead time and cost are uniform; real chains have a distance matrix.
- The censored-demand correction is the simple unconstraining rule described above. Stronger
  methods exist (EM on a censored likelihood, Kaplan-Meier style survival estimates) and would be
  the natural next step.
- A stockout is detected as "ended the day with zero stock", which misses a shelf that emptied at
  4pm and was refilled overnight. Real point-of-sale data with timestamps would sharpen this.
- No authentication beyond a shared API key, and no per-store access control.
