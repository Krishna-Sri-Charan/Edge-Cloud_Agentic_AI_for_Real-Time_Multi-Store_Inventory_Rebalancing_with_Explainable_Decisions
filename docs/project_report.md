# Edge–Cloud Agentic AI for Real-Time Multi-Store Inventory Rebalancing with Explainable Decisions

**A Project Report submitted in partial fulfilment of the requirements for the award of the degree of Bachelor of Technology in Computer Science and Engineering**

> Replace this block with your department's title page: college name and logo, degree, branch, student names and roll numbers, guide's name and designation, academic year. Most departments supply a template — use theirs, not this one.

---

## Declaration

> Standard text: we declare that the work reported in this project is our own, carried out under the supervision of ⟨guide⟩, and has not been submitted elsewhere for any degree.

## Acknowledgement

> Guide, HOD, Principal, department, family. One page.

---

## Abstract

Retail chains lose sales at one store while identical stock sits unsold at another store a few kilometres away. The conventional response is to order more from the supplier, which takes days to arrive and adds inventory the chain already owns. This project presents an edge–cloud agentic AI system that instead **rebalances existing stock laterally between peer stores**, and explains every decision in language a store manager can act on.

The system places one autonomous edge service per store, which owns its inventory ledger, serves daily demand and reports a compact state summary to a central cloud coordinator. The cloud runs a LightGBM demand forecaster, a Store Agent that converts each store's raw state into days of cover, safety stock and stockout risk, and a Coordinator Agent that matches overstocked donor stores to at-risk receiver stores and sizes each transfer against an explicit cost–benefit test. Every recommendation carries machine-readable reason codes and a plain-English justification generated from the same arithmetic that produced the decision, so an explanation can never contradict the action it describes.

Evaluated over 45 simulated days across 3 stores and 15 products against identical seeded demand, rebalancing reduced units lost to stockouts by **40.6%** (2,082 to 1,237), raised the fill rate from **94.06% to 96.47%**, and lowered total operating cost by **21.0%** (₹80,860 to ₹63,858) after paying for 17 transfers. Repeating the experiment across 8 independent random worlds, the system improved on the baseline in **8 of 8 cases**, cutting lost sales by 35.3% on average. An ablation separates the contributions: lateral rebalancing accounts for a 38.6% reduction in lost units, and a censored-demand correction — which recognises that a day with an empty shelf records sales, not demand — adds a further 18.3%. The system was additionally validated on the Kaggle *Store Item Demand Forecasting Challenge* dataset (913,000 rows, 10 stores, 5 years), where the forecaster beat a moving-average baseline by **36.2%** and rebalancing reduced total cost by **20.9%** on held-out real demand when imbalance was store-specific - while correctly recommending zero transfers when the entire network was short, a condition quantified as cross-store demand correlation of 0.818.

**Keywords:** multi-agent systems, inventory rebalancing, demand forecasting, explainable AI, edge computing, retail supply chain

---

## Chapter 1 — Introduction

### 1.1 Background

Multi-store retail chains hold inventory at each outlet and replenish it from a central supplier on a periodic review cycle. Demand at each outlet varies with location, day of week, local events and promotions, so the stock allocated to a store at the start of a cycle rarely matches what that store turns out to need. The result is a chain that is simultaneously **out of stock in one place and overstocked in another** — losing margin twice over, once through unserved customers and once through capital tied up in goods that are not selling.

Lateral transshipment, the practice of moving stock sideways between outlets at the same level of the supply chain rather than ordering fresh stock from above, is well established in operations research. What has changed recently is the availability of cheap forecasting and agent-based coordination, which makes it practical to decide such transfers daily and automatically rather than by periodic manual review.

### 1.2 Problem statement

Design and implement a system that continuously monitors inventory and sales across multiple retail stores, forecasts short-term demand per store and product, detects shortage and overstock conditions, recommends stock transfers between stores, and justifies each recommendation in terms a non-technical manager can verify — deployable on commodity hardware with a single low-cost cloud instance.

### 1.3 Objectives

1. Simulate or ingest realistic multi-store retail sales with seasonality, noise and demand shocks.
2. Forecast short-term demand per store–product using a model trained on historical sales.
3. Implement a multi-agent architecture: a Store Agent per outlet and a central Coordinator Agent.
4. Recommend quantified store-to-store transfers subject to safety-stock and cost constraints.
5. Generate deterministic, human-readable explanations for every recommendation.
6. Deploy the system in an edge–cloud configuration with autonomous, fault-tolerant edge nodes.
7. Provide a real-time dashboard for inventory, forecasts, alerts, recommendations and reasons.
8. Quantify the benefit against a conventional replenishment baseline, with repeated trials.

### 1.4 Scope and limitations

The system covers lateral rebalancing between peer stores at a single echelon. It does not optimise supplier ordering, pricing, assortment or logistics routing; conventional periodic-review supplier replenishment is retained and runs in both the baseline and the proposed system, so the evaluation measures what rebalancing adds **on top of** normal practice rather than in place of it.

The default dataset is synthetic. This is a deliberate choice for reproducibility, and the system also supports ingesting real retail data (Chapter 7.6). Costs are modelled with linear holding, stockout and transfer terms; the transfer network is uniform, without a distance matrix.

### 1.5 Organisation of the report

Chapter 2 surveys related work. Chapter 3 analyses the existing and proposed systems and states requirements. Chapter 4 presents the design. Chapter 5 describes implementation. Chapter 6 covers testing. Chapter 7 presents results. Chapter 8 concludes.

---

## Chapter 2 — Literature Survey

### 2.1 InvAgent: LLM-based multi-agent inventory management

Quan and Liu (2024) propose InvAgent, which assigns one large-language-model agent to each stage of a multi-echelon supply chain — supplier, manufacturer, distributor, retailer — with a proxy that collects state, requests an action from each stage and steps the environment. The system's claimed strengths are zero-shot decision-making without task-specific training, and chain-of-thought output as a source of interpretability, contrasted against reinforcement-learning baselines that perform well but are opaque.

**Relation to this work.** InvAgent coordinates *vertically*: how much each stage orders from the stage above. This project coordinates *horizontally*: how stock already inside the network moves between peers. The decisions are complementary — a store can be correctly supplied by head office and still be out of stock while a nearby store holds three weeks of cover.

### 2.2 Agentic LLMs for supply chain consensus

Jannelli, Schöpf, Bickel, Netland and Brintrup (2024) address consensus between *self-interested parties* — separate firms that must agree on order quantities and delivery times — proposing LLM-agent frameworks for automated consensus-seeking, validated on a bullwhip-effect inventory case with lower global costs than traditional restocking policies. The authors state plainly that LLM agent outputs remain inconsistent and insufficiently explainable for unsupervised real-world deployment, so a human remains in the loop.

**Relation to this work.** Stores in one chain share a single objective, so there is nothing to negotiate and a single coordinator with full visibility is both simpler and better. This project also takes the authors' stated limitation seriously and inverts the approach to explanation: rather than asking a model to narrate its reasoning, explanations are generated from the same arithmetic that produced the decision.

### 2.3 Agentic AI for retail supply chain operations

Bandara, Gore, Shetty et al. (2026) present Flowr, which decomposes end-to-end supermarket workflows — forecasting, procurement, supplier coordination, replenishment — into specialised agents with defined cognitive roles, validated with a real supermarket chain, and stresses human oversight and explainability as design requirements.

**Relation to this work.** Flowr is enterprise-scale and spans the whole workflow. This project takes one narrow slice — the lateral rebalancing decision — and implements it end to end on student hardware, including the edge–cloud split that Flowr assumes as existing infrastructure.

### 2.4 Agentic AI framework for smart replenishment

Syed, Jan, Ali, Akarma, Ali and Mastoi (2025) propose autonomous agents that monitor inventory across retail categories and initiate purchase actions, positioned against interpretable RL ordering and multi-agent RL replenishment.

**Relation to this work.** That framework replenishes *from suppliers*. This project treats supplier replenishment as the baseline every retailer already operates, and measures what rebalancing adds on top of it.

### 2.5 Comparative positioning

| Dimension | InvAgent | Jannelli et al. | Flowr | Syed et al. | **This project** |
|---|---|---|---|---|---|
| Decision | vertical ordering | inter-firm consensus | whole workflow | supplier replenishment | **lateral store-to-store transfer** |
| Agents | LLM per stage | LLM negotiators | role-specialised LLMs | LLM agents | **rule + ML agents, hierarchical** |
| Explanation | chain-of-thought | chain-of-thought | oversight layer | agent traces | **deterministic templates over computed metrics** |
| Deployment | simulation | simulation | enterprise | framework | **edge–cloud, laptop + free tier** |
| Inference cost | LLM API per decision | LLM API per decision | enterprise | LLM API | **none** |

### 2.6 Research gap

Existing agentic inventory work concentrates on vertical ordering decisions, relies on LLM reasoning traces for interpretability, and assumes centralised execution. This leaves three gaps addressed here: lateral rebalancing as the decision under study; explanations that are provably consistent with the decision because both derive from the same computation; and an edge–cloud split in which stores retain autonomy during network failure.

---

## Chapter 3 — System Analysis

### 3.1 Existing system

Conventional periodic-review replenishment: each store independently computes an order-up-to level from its recent average sales and orders the difference from the supplier once per review cycle. Limitations:

1. **Stock already owned by the chain is not reachable.** A shortage can only be answered by a new supplier order.
2. **Supplier lead time.** A stockout detected today is not relieved for several days.
3. **No cross-store visibility.** No store knows another is overstocked.
4. **Censored demand.** Recorded sales on a stockout day understate demand, so a store that ran out reorders *less* and runs out again.
5. **No explanation.** Reorder quantities appear without justification.

### 3.2 Proposed system

An edge–cloud multi-agent system that retains supplier replenishment and adds a daily lateral rebalancing decision. Each store runs an autonomous edge service; a cloud coordinator forecasts demand, classifies every store–product line, matches donors to receivers, applies a cost–benefit test, and returns explained transfer recommendations. A dashboard presents inventory, forecasts, alerts and reasons.

### 3.3 Feasibility study

**Technical.** Pure Python, CPU only, no GPU. All libraries are open source. Verified reproducible on both Linux and Windows.

**Economic.** No paid services. The cloud service runs on a free-tier instance; explanations are template-generated, so there is no per-decision inference cost.

**Operational.** Recommendations are advisory. A manager sees the quantity, the reason and the expected saving before acting.

### 3.4 Requirements

**Functional.** Ingest sales and inventory per store; forecast N days of demand per store–product; compute days of cover, safety stock and stockout risk; detect shortage and overstock; recommend transfers with quantities; explain each recommendation; expose REST APIs; render a real-time dashboard; run an evaluation comparing baseline and proposed.

**Non-functional.** Coordination round under 100 ms; edge nodes must continue trading if the cloud is unreachable; deterministic and reproducible given a fixed seed; explanations must contain no value the system did not compute.

**Hardware.** Any laptop, 4 GB RAM, no GPU; one free-tier cloud instance.

**Software.** Python 3.10+, FastAPI, Uvicorn, Pydantic, pandas, NumPy, scikit-learn, LightGBM, SciPy, Streamlit, Matplotlib, PyYAML.

---

## Chapter 4 — System Design

### 4.1 Architecture

```
        EDGE (one process per store)                    CLOUD (free-tier instance)
  ┌──────────────────────────────────────┐        ┌──────────────────────────────────┐
  │  edge_service/main.py --store-id S1  │        │  cloud_service/main.py (FastAPI) │
  │   • ingests daily sales              │  POST  │   1. DemandForecaster            │
  │   • owns inventory + shipments       │ ─────► │   2. StoreAgent per store        │
  │   • weekly supplier review           │ /state │   3. CoordinatorAgent            │
  │   • applies transfers received       │ ◄───── │   4. Explainer                   │
  │  ... S2, S3 identical                │ trans- │      StateStore (in-memory)      │
  └──────────────────────────────────────┘  fers  └──────────────────────────────────┘
                                                            ▲ GET /snapshot
                                         dashboard/app.py (Streamlit) ─┘
```

### 4.2 Rationale for the edge–cloud split

Two concerns separate naturally. What is *physically true* — units on the shelf, today's sales — is local, changes continuously and must survive network loss. What is *globally optimal* — which store should give stock to which — requires seeing every store at once. Combining them would mean a store that loses connectivity stops trading. Here the store keeps its own ledger and the coordination brain sits centrally; if the cloud is unreachable the edge logs it, keeps selling and retries next tick.

### 4.3 Agent protocol

A **hierarchical** multi-agent system, not a negotiation: Store Agents report, the Coordinator decides. Stores in one chain share an objective, so bargaining protocols would add latency and failure modes for no gain.

Store Agent state summary, per store × product:

```
available        = on_hand + in_transit
avg_daily_demand = mean(forecast over horizon)
days_of_cover    = available / avg_daily_demand
safety_stock     = z × σ(recent sales) × √(transfer lead time + min cover)
target_stock     = demand over target_days_of_cover + safety_stock
shortage_qty     = max(0, target_stock − available)
excess_qty       = max(0, available − (demand over donor_keep_days + safety_stock))
status           = SHORTAGE | LOW | HEALTHY | EXCESS
stockout_risk    = HIGH if available/(demand over reaction window + safety) < 0.6
                   MEDIUM if < 1.0, else LOW
```

Days of cover is the pivot of the design: unit-free, comparable across fast- and slow-moving products, and immediately meaningful to a manager — which is what makes a decision defensible.

### 4.4 Coordinator algorithm

```
for each product:
    receivers ← stores with status SHORTAGE, sorted by lowest days of cover
    donors    ← stores with status EXCESS,   sorted by largest spare stock
    for each (donor, receiver) candidate pair:
        qty ← min(receiver shortage, donor spare, max_transfer_qty)
        if qty < min_transfer_qty: reject and record why
        benefit ← P(stockout) × stockout_penalty × units that will be used
        cost    ← transfer_fixed_cost + per_unit_cost × qty
        if benefit ≤ cost: reject and record why
        emit transfer with reason codes and explanation
        decrement donor budget and receiver need
    any residual shortage → UNRESOLVED_SHORTAGE alert (raise a supplier order)
```

Candidate pair generation is pluggable: the default greedy ordering, or a transportation linear program (Chapter 7.5). Everything downstream — the size rule, the cost gate, the explanation — is identical either way, so the two strategies are compared on allocation decisions alone.

### 4.5 Explainability design

Three layers, all deterministic:

1. **Reason codes** — a fixed enumeration (`RECEIVER_BELOW_MIN_COVER`, `DONOR_EXCESS_COVER`, `TRANSFER_NET_BENEFIT_POSITIVE`, `RISK_REDUCED`, `QTY_CAPPED_BY_POLICY`, `BENEFIT_BELOW_COST`, `NO_DONOR_AVAILABLE`). Machine-readable, auditable, testable.
2. **Template sentences** — each code rendered with the actual numbers that triggered it.
3. **Model attribution** — one sentence naming the features the forecast leans on most, from the model's gain-based importance.

No language model is involved. Explanations are therefore free to produce, deterministic, and structurally incapable of citing a number the system did not compute.

### 4.6 Data flow, one tick (= one simulated day)

1. Edge receives arriving shipments (supplier and transfers).
2. Edge serves demand: `sold = min(demand, on_hand)`, `lost = demand − sold`.
3. Edge runs the weekly supplier order-up-to review.
4. Edge POSTs state: on-hand, in-transit, last 28 days of sales, stockout flags.
5. Cloud forecasts 7 days ahead and runs the Store Agent evaluation.
6. When **all** stores have reported for that day, the Coordinator runs.
7. Cloud returns metrics plus transfers to ship or expect.
8. Edge dispatches outgoing units and books incoming units as in-transit.
9. Dashboard polls `/api/v1/snapshot` and redraws.

Reporting **full state rather than deltas** makes crash recovery free: a restarted cloud rebuilds within one tick.

---

## Chapter 5 — Implementation

### 5.1 Module structure

| Module | Responsibility |
|---|---|
| `configs/config.yaml` | single source of truth: stores, products, policy, costs |
| `common/config.py`, `common/schemas.py` | typed configuration; Pydantic contracts shared by all services |
| `simulation/demand_model.py` | seeded synthetic demand: weekday seasonality, trend, noise, spikes, scripted events |
| `simulation/generate_data.py` | writes the historical sales dataset |
| `simulation/adapt_dataset.py` | ingests a real retail CSV: validate, clean, generate config |
| `simulation/replay_model.py` | serves real held-out demand in place of the simulator |
| `ml_models/features.py` | feature engineering shared by training and inference |
| `ml_models/train_forecaster.py` | trains and validates the forecaster |
| `ml_models/forecaster.py` | recursive multi-day inference, with a moving-average fallback |
| `ml_models/censoring.py` | demand unconstraining for stockout days |
| `agents/store_agent.py` | per-store evaluation |
| `agents/coordinator_agent.py` | donor–receiver matching, cost–benefit gate, greedy and LP |
| `agents/explainer.py` | reason codes to English |
| `cloud_service/` | FastAPI app and thread-safe in-memory state |
| `edge_service/` | per-store loop, local ledger, supplier policy, cloud client |
| `dashboard/app.py` | Streamlit UI |

### 5.2 Demand forecasting

Forecasting is framed as **tabular regression**: features describing the recent past predict units sold tomorrow. Features are lags 1–7 and 14, rolling mean/standard deviation/maximum over 7 and 14 days, day-of-week, weekend flag, day-of-month, month, week-of-year, and store and product indices — 19 in total. Every feature is computed with a one-day shift, so a row describing day *t* contains only information available at the end of day *t*−1; there is no leakage.

Multi-day forecasts are produced **recursively**: predict day 1, append the prediction to the history, predict day 2, and so on, so one trained model serves any horizon. Validation uses a 21-day time-based holdout, never a random split.

LightGBM is used where available, with automatic fallback to scikit-learn's `HistGradientBoostingRegressor`; gradient-boosted trees outperform small neural networks on tabular retail data of this size, train in seconds on CPU, and expose feature importances that are reused for explanation.

### 5.3 Censored demand correction

A store records *sales*, not *demand*. On a day the shelf ran empty the two differ, and the recorded figure is a lower bound. Uncorrected, this is a feedback loop: the low figure depresses both the forecast and the order-up-to level, so the store reorders **less** after running out and runs out again.

Any day ending with zero stock is flagged as censored — an empty shelf is observable in a real store, unlike the lost units themselves — and its figure is replaced with `max(recorded, typical_demand × weekday_factor × uplift)`, where "typical" is computed from uncensored days only. The correction is applied in **both** places recorded sales serve as a demand proxy: the forecast input and the supplier reorder level. It adjusts only upward and only on days that actually ran out, so it cannot invent demand on a normal day.

### 5.4 Cost model

Parameters are derived rather than assumed:

| Parameter | Value | Derivation |
|---|---|---|
| Holding cost | ₹0.10 / unit / day | retail carrying cost 25% of value per year; average unit ₹145 → 145 × 0.25 / 365 |
| Stockout penalty | ₹25 / unit | gross margin ≈ 20% of ₹145 ≈ ₹29, taken conservatively |
| Transfer fixed cost | ₹90 / dispatch | handling and paperwork per lane |
| Transfer variable cost | ₹3.50 / unit | picking, packing, freight |

### 5.5 Fault tolerance

| Failure | Behaviour |
|---|---|
| Cloud unreachable | Edge logs it, keeps selling, retries next tick |
| One edge down | Coordinator waits; no transfers that day (conservative by design) |
| Model artifact missing | Forecaster falls back to a seasonal moving average |
| Cloud restarts | State rebuilds within one tick, because edges report full state |
| Transfer exceeds actual stock | Only what is physically present is shipped, and the shortfall is logged |

---

## Chapter 6 — Testing

### 6.1 Strategy

An automated suite (`scripts/smoke_test.py`) exercises every layer in seconds and is run before every demonstration. **33 checks, all passing**, on both Linux and Windows.

### 6.2 Test cases

| # | Layer | Test | Expected | Result |
|---|---|---|---|---|
| 1 | Config | Loads; thresholds correctly ordered | min < target ≤ donor-keep < excess | Pass |
| 2 | Demand model | Same seed, separate processes | Identical demand | Pass |
| 3 | Features | Inference row width matches training | 19 features | Pass |
| 4 | Censoring | Uncensored data unchanged | Input returned as-is | Pass |
| 5 | Censoring | Censored day raised | Corrected > recorded | Pass |
| 6 | Censoring | Never lowers a value | All corrected ≥ recorded | Pass |
| 7 | Censoring | All-censored input | Left alone (no clean signal) | Pass |
| 8 | Forecaster | Horizon length and sign | 7 non-negative values | Pass |
| 9 | Store Agent | Low stock | Flagged SHORTAGE | Pass |
| 10 | Store Agent | High stock | Flagged EXCESS | Pass |
| 11 | Adapter | Malformed dates and duplicates detected | Counts correct | Pass |
| 12 | Adapter | Cleaning | Duplicates summed, negatives clipped, gaps filled | Pass |
| 13 | Coordinator | Donor and receiver present | Transfer donor → receiver | Pass |
| 14 | Coordinator | Cost–benefit gate | Net benefit > 0 | Pass |
| 15 | Explainer | Explanation completeness | ≥ 4 sentences, ≥ 2 reason codes | Pass |
| 16 | LP matcher | Single-pair instance | LP and greedy agree | Pass |

### 6.3 Integration and cross-platform testing

The full pipeline was verified from a clean checkout — no data, no model, no reports — on Linux and independently on Windows 11 with Python 3.13. Both produced identical figures: forecaster MAE 5.327, lost units 2,082 → 1,237, total cost ₹80,860 → ₹63,858. Reproducibility across machines is a property of the seeded design, not a coincidence.

Two defects found during testing are worth recording because they were silent rather than loud. First, the demand model originally seeded its generator with Python's built-in `hash()`, which is randomised per process; every run produced different demand while appearing to work. It was replaced with CRC32. Second, the dashboard used a truthiness check on an optional field; pandas converts `None` to `NaN`, and `bool(NaN)` is `True` in Python, so the missing value passed the guard and crashed the conversion. Of 45 live product lines, 17 would have triggered it.

---

## Chapter 7 — Results and Analysis

### 7.1 Forecasting accuracy

21-day time-based holdout, 945 validation rows:

| Method | MAE | RMSE | sMAPE |
|---|---|---|---|
| **LightGBM (proposed)** | **5.327** | **8.195** | **35.46%** |
| 7-day moving average | 5.547 | 8.371 | 37.52% |
| Same weekday last week | 6.724 | 10.557 | 45.16% |
| Yesterday's sales | 7.128 | 11.082 | 47.02% |

The model beats every naive baseline, but the margin over a 7-day moving average is only **4.0%**. This is the honest result and is reported as such: with Poisson-distributed demand a large part of the variance is irreducible noise. The model earns its place by capturing the weekday pattern and reacting to demand shocks that a flat average smooths away, and the forecast is a means to the decision, not the contribution itself.

### 7.2 Primary evaluation

45 days, 3 stores, 15 products, identical seeded demand in both scenarios:

| Metric | Baseline | Proposed | Change |
|---|---|---|---|
| Units demanded | 35,050 | 35,050 | 0.0% |
| Units sold | 32,968 | 33,813 | +2.6% |
| Units lost to stockouts | 2,082 | 1,237 | **−40.6%** |
| Fill rate | 94.06% | 96.47% | **+2.41 pp** |
| Stockout line-days | 91 | 62 | −31.9% |
| Closing stock (units) | 8,839 | 8,818 | −0.2% |
| Holding cost | ₹28,810 | ₹28,571 | −0.8% |
| Stockout cost | ₹52,050 | ₹30,925 | −40.6% |
| Transfers executed | 0 | 17 | — |
| Units transferred | 0 | 809 | — |
| Transfer cost | ₹0 | ₹4,362 | — |
| **Total cost** | **₹80,860** | **₹63,858** | **−21.0%** |

Identical `units demanded` in both columns is the fairness check: both scenarios faced byte-identical customers, so the difference is attributable to the rebalancing decisions alone.

**Per-store analysis.**

| Store | Baseline fill rate | Proposed fill rate | Change |
|---|---|---|---|
| S1 Kondapur City Centre (busy, understocked) | 90.00% | 95.04% | +5.04 pp |
| S2 Gachibowli Express | 96.66% | 96.66% | 0.00 pp |
| S3 Miyapur Suburban (quiet, overstocked) | 99.76% | 99.76% | 0.00 pp |

The entire gain accrues at the store that was in difficulty, while donors gave up 809 units without any deterioration in their own service. This is the intended behaviour: the system moves stock that was not needed where it sat.

### 7.3 Robustness across independent trials

A single run proves little under random demand, so the comparison was repeated in 8 independent worlds (seeds 101–108). The forecaster was **not** retrained per world — it was trained on the seed-42 history — so every trial is unseen data for it.

| Metric | Mean | Std dev | Min | Max | Worlds improved |
|---|---|---|---|---|---|
| Lost units reduced | 35.30% | 4.83 | 29.84% | 42.70% | **8 / 8** |
| Fill rate gained | +2.13 pp | 0.26 | +1.65 pp | +2.41 pp | **8 / 8** |
| Total cost reduced | 17.74% | 2.83 | 13.88% | 22.04% | **8 / 8** |
| Transfers executed | 17.25 | 1.83 | 16 | 21 | — |

### 7.4 Ablation: contribution of each component

Three arms on identical demand, averaged over 5 independent worlds:

| Arm | Units lost | Fill rate | Transfers | Total cost |
|---|---|---|---|---|
| A — baseline, supplier replenishment only | 2,668.6 | 92.32% | 0.0 | ₹91,268 |
| B — + agentic rebalancing | 1,639.6 | 95.28% | 17.0 | ₹70,908 |
| C — + censored demand correction | **1,340.0** | **96.14%** | 17.2 | **₹66,314** |

Rebalancing accounts for most of the gain (B vs A: −38.6% lost units, −22.3% cost). The censored-demand correction adds a further −18.3% lost units and −6.5% cost (C vs B), improving on B in 5 of 5 worlds.

A note on method that generalises: the correction initially measured as having **no effect**, because it had been applied only to the forecast. A store with zero stock already has zero days of cover and is already flagged, so the forecast was not the binding constraint — the supplier order-up-to level was. Applying the correction there too produced the result above. An ablation that shows a component doing nothing is a signal to check *where* it is wired in, not only *whether* it works.

### 7.5 Greedy matching versus the linear-programming optimum

The Coordinator's greedy rule is a heuristic. Rather than assert it is near-optimal, the same allocation was implemented as a transportation linear program and measured:

| Chain size | LP vs greedy: units lost | Total cost | Coordination time |
|---|---|---|---|
| 8 stores, 3 worlds | −3.5% | −0.92% | 1.5× slower |
| 14 stores, 2 worlds | −3.9% | −1.08% | 3.1× slower |

On the 3-store configuration the two are **identical**, because with one donor and one receiver per product greedy is optimal by construction — which is why the comparison must be run on a wider chain to carry information. The LP is genuinely better by roughly 1% of total cost, and the gap widens slowly with chain size while its runtime cost grows faster. Greedy remains the default because a manager can re-derive any decision by hand, which is worth more than 1% when the objective is a system people will trust.

The LP is an LP *relaxation*: the true objective includes a fixed cost per dispatched lane, which is binary and would make the problem a mixed integer program. Both matchers apply the fixed cost afterwards through the same cost–benefit gate.

### 7.6 Validation on real retail data

The system was validated on the Kaggle *Store Item Demand Forecasting Challenge* dataset:
913,000 rows, 10 stores x 50 items, 1 January 2013 to 31 December 2017, 100% calendar
coverage with no missing values or duplicates. Stores 2, 4 and 7 were selected to span the
demand range of the chain (approximately 67, 55 and 36 units per store-item-day), together
with the 15 busiest items - 82,170 rows. The forecaster was trained on the history window
only (1,781 days to 16 November 2017); the final 45 days were held back and **replayed** as
real demand.

An important scoping note: the dataset contains sales but **no inventory levels**, as no
public retail dataset of this kind publishes stock positions. The evaluation therefore
replays real demand against simulated inventory dynamics - the customers are real, the
warehouse is modelled.

#### 7.6.1 Forecasting on real demand

| Method | MAE | RMSE | sMAPE |
|---|---|---|---|
| **LightGBM (proposed)** | **8.176** | **10.297** | **9.32%** |
| Same weekday last week | 11.049 | 13.768 | 12.85% |
| 7-day moving average | 12.817 | 16.088 | 14.50% |
| Yesterday's sales | 16.473 | 21.630 | 18.64% |

The model beats the strongest naive baseline by **36.2%** on real data, against only 4.0% on
synthetic data. Real retail carries strong weekly and annual seasonality that a flat average
cannot represent; the top features are `lag_7` (importance 0.546) and `roll_mean_7` (0.192),
confirming the model is exploiting the weekly cycle. The machine learning component is
therefore worth substantially more on real demand than the synthetic evaluation indicated.

#### 7.6.2 Scenario A - equal opening stock

| Metric | Baseline | Proposed | Change |
|---|---|---|---|
| Units lost | 2,928 | 2,928 | 0.0% |
| Fill rate | 98.10% | 98.10% | 0.00 pp |
| Transfers | 0 | **0** | - |

The system recommended **no transfers at all**. Instrumenting the Coordinator established the
cause: all 45 shortage events occurred when **no store held spare stock of that product**.
When one store ran short, all three did. The system raised unresolved-shortage alerts
recommending a supplier order, which is the correct response - a lateral transfer cannot
resolve a network-wide shortage.

#### 7.6.3 Why: cross-store demand correlation

Correlation of daily demand between stores for the same product, with store size normalised
out so the statistic measures the *shape* of demand rather than its scale:

| Dataset | Mean | Min | Max | Pairs |
|---|---|---|---|---|
| Kaggle stores 2 / 4 / 7 | **0.818** | 0.769 | 0.864 | 45 |
| Synthetic (this project) | **0.154** | -0.056 | 0.394 | 45 |

These stores differ by a demand *multiplier* but move in near-lockstep, so surges reach the
whole chain simultaneously and there is never a donor. This yields the study's most
transferable finding: **lateral rebalancing pays only when demand shocks are store-specific.**
Correlation above roughly 0.7 predicts few transfer opportunities arising from demand alone;
below 0.3 predicts many. The statistic is reproducible with
`python scripts/analyse_demand_correlation.py <dataset>`, giving a practitioner a way to
decide in advance whether the technique suits their chain.

#### 7.6.4 Scenario B - unequal opening allocation

Highly correlated demand does not mean a chain is never imbalanced; it means imbalance arises
from **allocation** rather than from divergent demand. Allocation error is ordinary in
practice, so this scenario is realistic rather than contrived. Opening cover was set to
4 / 10 / 22 days across the three stores, with demand unchanged.

| Metric | Baseline | Proposed | Change |
|---|---|---|---|
| Units demanded | 153,860 | 153,860 | 0.0% |
| Units lost | 11,255 | 7,175 | **-36.3%** |
| Fill rate | 92.68% | 95.34% | **+2.66 pp** |
| Stockout line-days | 110 | 74 | -32.7% |
| Transfers | 0 | 51 (4,080 units) | - |
| Transfer cost | Rs 0 | Rs 18,870 | - |
| **Total cost** | **Rs 413,866** | **Rs 327,234** | **-20.9%** |

The understocked store improved from 84.02% to 90.28% fill rate while the two donors were
unchanged at 98.43% and 100.00% - the same signature observed on synthetic data. The 20.9%
cost reduction on real demand is close to the 21.0% measured in Section 7.2, which is
evidence that the synthetic evaluation was not flattering the system.

#### 7.6.5 How this result should be stated

The conditional form is both more accurate and stronger than an unqualified improvement:

> Rebalancing reduced total cost by 20.9% on real held-out demand when imbalance was
> store-specific, and correctly recommended no transfers when the whole network was short -
> a condition quantified as cross-store demand correlation of 0.818.

None of the four surveyed works states a condition under which its approach does not help.

### 7.7 Sample explanation output

A verbatim recommendation from the primary evaluation:

> **Move 80 × Toned Milk 1L from Miyapur Suburban to Kondapur City Centre** (net benefit ₹1,630)
>
> - Kondapur City Centre is forecast to sell 276 units of Toned Milk 1L in the next 7 days but holds only 110 units (2.8 days of cover).
> - At the current forecast it runs out on day 3, losing about 166 units of demand over the horizon.
> - Miyapur Suburban holds 277 units against a forecast of 109 units (17.8 days of cover), which is 117 units more than it needs to stay safe.
> - Moving 80 units raises cover at Kondapur City Centre from 2.8 to 4.8 days and reduces stockout risk from high to medium.
> - After the transfer Miyapur Suburban still has 12.6 days of cover, so it is not put at risk.
> - Expected saving from avoided stockouts is about ₹2,000 against a transfer cost of ₹370, a net gain of ₹1,630.
> - The requested 117 units were capped at 80 by the per-transfer limit of 80 units.
> - The demand forecast for this product is driven mainly by the 14-day average of sales, the 7-day average of sales and the day of the week.

Every quantity in that text is one the system computed. No language model produced any part of it.

### 7.8 Performance

A coordination round over 45 store–product lines takes **1.02 ms** with greedy matching. The full 45-day evaluation of both scenarios runs in about 35 seconds on a laptop CPU. Training takes roughly 10 seconds.

---

## Chapter 8 — Conclusion and Future Work

### 8.1 Conclusion

This project delivered an edge–cloud agentic AI system for lateral inventory rebalancing across multiple retail stores, with deterministic explanations for every decision. Measured against a conventional replenishment baseline on identical demand, it reduced units lost to stockouts by 40.6%, raised the fill rate by 2.41 percentage points and lowered total cost by 21.0%, with the improvement reproduced in 8 of 8 independent trials. An ablation attributes the gain between the two mechanisms, and the benefit was confirmed on replayed held-out demand from an ingested external dataset.

The distinguishing property is that explanations are generated from the same arithmetic as the decisions, so a recommendation and its justification cannot disagree — addressing the explainability limitation that the surveyed LLM-agent literature explicitly acknowledges.

### 8.2 Limitations

- The primary evaluation uses synthetic demand; real-data validation (Section 7.6) rests on a single dataset, three stores, fifteen items and 45 evaluation days.
- No public retail dataset publishes inventory levels, so stock dynamics are simulated in every evaluation. Real inventory data would permit calibration of opening cover and lead times but could not replace simulation: observed stock is the outcome of the decisions actually taken, so a counterfactual policy cannot be evaluated against it.
- Scenario B's opening allocation (Section 7.6.4) is a stated assumption rather than observed data.
- The benefit is conditional on cross-store demand independence, which the Kaggle chain does not exhibit (correlation 0.818). Whether typical real chains fall above or below the threshold is untested beyond this one dataset.
- The censored-demand correction is a simple unconstraining rule; EM on a censored likelihood or survival-based estimation would be stronger.
- A stockout is detected as "ended the day with zero stock", which misses a shelf that emptied at 4 pm and was refilled overnight.
- Cloud state is held in memory; a restart loses transfer history, though live state rebuilds within one tick.
- Transfer cost and lead time are uniform; real chains have a distance matrix.
- Security is limited to a shared API key with no per-store access control.

### 8.3 Future work

1. Validation on the M5 / Walmart dataset, whose ten stores span three US states and are therefore likely to show lower cross-store demand correlation than the Kaggle chain — the direct test of the precondition identified in Section 7.6.3.
2. Censored-demand correction by EM or survival estimation.
3. Mixed-integer formulation capturing the fixed dispatch cost exactly, with regional partitioning for large chains.
4. Distance-aware transfer costs and vehicle routing.
5. Persistent cloud storage and per-store authentication.
6. Product substitution effects, where a stockout displaces demand onto a similar item rather than losing it.

---

## References

1. Y. Quan and Z. Liu, "InvAgent: A Large Language Model based Multi-Agent System for Inventory Management in Supply Chains," arXiv:2407.11384, 2024. Presented at AAAI 2025 Workshop on Advancing LLM-Based Multi-Agent Collaboration.
2. V. Jannelli, S. Schöpf, M. Bickel, T. Netland and A. Brintrup, "Agentic LLMs in the Supply Chain: Towards Autonomous Multi-Agent Consensus-Seeking," arXiv:2411.10184, 2024; *International Journal of Production Research*, 2025.
3. E. Bandara, R. Gore, S. Shetty et al., "Flowr — Scaling Up Retail Supply Chain Operations Through Agentic AI in Large Scale Supermarket Chains," arXiv:2604.05987, 2026.
4. T. A. Syed, S. Jan, G. Ali, A. Akarma, A. Ali and Q. Mastoi, "Agentic AI Framework for Smart Inventory Replenishment," arXiv:2511.23366, 2025; International Conference on Business and Digital Technology, Bahrain, 2025.
5. G. Ke et al., "LightGBM: A Highly Efficient Gradient Boosting Decision Tree," *Advances in Neural Information Processing Systems 30*, 2017.

> Format these to your department's required citation style (IEEE is most common). Verify each reference against its source before submission.

---

## Appendix A — Running the system

```bash
python -m venv .venv && .venv\Scripts\activate      # Windows
pip install -r requirements.txt
python scripts/smoke_test.py                        # 33 checks
python -m simulation.generate_data
python -m ml_models.train_forecaster
python -m simulation.run_simulation --days 45
python -m simulation.run_experiments --seeds 8
python -m simulation.run_ablation --seeds 5
python -m simulation.run_matcher_comparison --stores 8 --seeds 3
```

Live demonstration: `uvicorn cloud_service.main:app --port 8000`, one `python -m edge_service.main --store-id Sn` per store, and `streamlit run dashboard/app.py`.

## Appendix B — Figures to include

| File | Suggested caption |
|---|---|
| `reports/cumulative_stockouts.png` | Fig. 7.1 Cumulative lost demand, baseline vs proposed |
| `reports/network_inventory.png` | Fig. 7.2 Total network inventory over time |
| `reports/cost_breakdown.png` | Fig. 7.3 Cost breakdown by category |
| `reports/fill_rate_by_store.png` | Fig. 7.4 Service level per store |
| `reports/robustness_across_seeds.png` | Fig. 7.5 Outcome across 8 independent worlds |
| `reports/ablation.png` | Fig. 7.6 Contribution of each component |
| Dashboard screenshot | Fig. 5.1 Manager dashboard with explanations |
| Terminal screenshot | Fig. 5.2 Edge nodes dispatching and receiving transfers |
