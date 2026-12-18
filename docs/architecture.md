# Architecture

## 1. Why edge–cloud at all?

A retail chain has a natural split of concerns:

* **What is physically true** — how many units are on the shelf, what sold today, what is on a
  truck. This is local to the store, changes continuously, and must keep working when the network
  does not.
* **What is globally optimal** — which store should give stock to which other store. This can only
  be decided by something that can see every store at once.

Putting both in one process would be simpler, and wrong: a store that loses connectivity would
stop selling. So the store keeps its own ledger (edge) and the coordination brain sits centrally
(cloud). If the cloud is unreachable the edge logs it, keeps trading, and retries on the next tick.

The split also mirrors the real deployment cost model: one small always-on cloud instance running
the model, and cheap in-store hardware doing nothing but bookkeeping.

## 2. Components

| Component | Location | File | Responsibility |
|---|---|---|---|
| Edge node | one process per store | `edge_service/main.py` | ingest sales, own inventory, report, apply transfers |
| Local ledger | edge | `edge_service/local_state.py` | stock, shipments, supplier order-up-to policy |
| Store Agent | cloud (logic reusable on edge) | `agents/store_agent.py` | days of cover, safety stock, status, risk |
| Coordinator Agent | cloud | `agents/coordinator_agent.py` | donor ⇄ receiver matching, cost/benefit gate |
| Explainer | cloud | `agents/explainer.py` | reason codes → English |
| Forecaster | cloud | `ml_models/forecaster.py` | 7-day recursive demand forecast |
| State store | cloud | `cloud_service/state_store.py` | latest state, metrics, transfer log, KPIs |
| API | cloud | `cloud_service/main.py` | REST surface |
| Dashboard | anywhere | `dashboard/app.py` | read-only view over `/api/v1/snapshot` |

The Store Agent lives in a shared `agents/` package rather than inside `cloud_service/`, so the
same class can be moved onto the edge later without touching its code. That is the standard
progression for this kind of system: start with a thin edge, push logic outward as edge hardware
allows.

## 3. The agent protocol

This is a **hierarchical multi-agent system**, not a negotiation. Store Agents report; the
Coordinator decides. There is no bargaining round, and that is intentional — stores in one chain
share an objective, so consensus protocols (needed between separate firms) would add latency and
failure modes for nothing.

```
Store Agent S1 ──┐
Store Agent S2 ──┼──► Coordinator ──► transfers ──► back to the affected stores
Store Agent S3 ──┘
```

**Store Agent state summary** (`ProductMetrics`), computed per store × product:

```
available        = on_hand + in_transit
avg_daily_demand = mean(forecast over the horizon)
days_of_cover    = available / avg_daily_demand
safety_stock     = z × σ(recent sales) × √(transfer lead time + min cover)
target_stock     = demand over target_days_of_cover + safety_stock
shortage_qty     = max(0, target_stock − available)
excess_qty       = max(0, available − (demand over donor_keep_days + safety_stock))
status           = SHORTAGE | LOW | HEALTHY | EXCESS
stockout_risk    = HIGH if available / (demand over reaction window + safety) < 0.6
                   MEDIUM if < 1.0, else LOW
```

`days_of_cover` is the pivot of the whole system. It is unit-free, comparable across products of
wildly different velocity, and immediately meaningful to a store manager — which is exactly what
you want a decision to be defensible on.

**Coordinator round** — see `docs/` in the README section "Rebalancing logic" for the algorithm;
the key structural points are:

* It runs **once per simulated day, only after every store has reported**. Partial views produce
  bad transfers.
* It counts in-transit units as available, so it never fixes the same shortage twice.
* Every rejected candidate is retained with its reason, which makes the system auditable rather
  than merely explainable.

## 3b. Where recorded sales are used as a demand proxy

There are exactly two, and both are corrected for censoring before use:

| Consumer | File | What goes wrong without the correction |
|---|---|---|
| Forecast input | `agents/store_agent.py` | a stockout depresses the forecast just as real demand rises |
| Supplier order-up-to level | `edge_service/local_state.py` | the store reorders **less** after running out, and runs out again |

The second is the damaging one and it was easy to miss, because the correction was first applied
only to the forecast and measured as having no effect. It had no effect because a store with zero
stock already has zero days of cover and is already flagged — the forecast was not the binding
constraint. The reorder level was. Ablating a component and finding it does nothing is a signal to
check *where* it was wired in, not only *whether* it works.

## 4. Data flow for one tick

```
edge: advance day
edge: receive arriving shipments        (supplier + transfers)
edge: serve customer demand             sold = min(demand, on_hand); lost = demand − sold
edge: weekly supplier review            order-up-to level based on 14-day average
edge → cloud: POST /api/v1/state        {on_hand, in_transit, last 28 days of sales}
cloud: forecast 7 days                  recursive LightGBM
cloud: Store Agent evaluation           ProductMetrics per line
cloud: if all stores reported today →   Coordinator round → transfers + alerts
cloud → edge: response                  {metrics, transfers_out, transfers_in}
edge: dispatch outgoing units now
edge: book incoming units as in-transit, arriving after the lead time
dashboard: GET /api/v1/snapshot         redraw
```

Each transfer is handed to each of its two stores exactly once (`StateStore.pop_transfers_for`),
so applying it to local stock can never double-count.

## 5. Failure behaviour

| Failure | Behaviour |
|---|---|
| Cloud down | Edge logs it, keeps selling, retries next tick. No data lost — the next report carries current state. |
| One edge down | Coordinator waits for it; no transfers are issued that day. Conservative by design. |
| Model artifact missing | Forecaster falls back to a seasonal moving average. |
| Every recent day censored | No clean signal to estimate from, so the data is left alone rather than guessed at. |
| Cloud restarts | In-memory state is lost; it rebuilds within one tick because edges report full state, not deltas. |
| Transfer exceeds actual stock | `dispatch()` ships only what is physically present and logs the shortfall. |

Reporting **full state rather than deltas** is what makes recovery free. It costs a few hundred
bytes per store per tick and removes an entire class of synchronisation bugs.

## 6. Scaling notes

Complexity per coordination round is O(products × receivers × donors); with 15 products and
3 stores that is trivial. At 500 stores the greedy matcher would need regional partitioning and
the in-memory store would need a real database — both are contained changes, which is the benefit
of keeping state behind one small interface.
