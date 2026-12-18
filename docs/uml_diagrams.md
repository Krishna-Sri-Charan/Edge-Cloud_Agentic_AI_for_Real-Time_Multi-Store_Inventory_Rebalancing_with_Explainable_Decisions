# UML diagrams

Nine diagrams, all drawn from the code as it exists today (class names, method names,
endpoints and thresholds were read from the source, not remembered). Nothing here
describes a planned feature.

**How to view them.** GitHub renders Mermaid blocks automatically. In VS Code, install
the extension *Markdown Preview Mermaid Support*. For your report, paste a block into
<https://mermaid.live> and export it as PNG or SVG.

| # | Diagram | Answers the question |
|---|---|---|
| 1 | Use case | Who uses the system, and for what? |
| 2 | Component | What are the parts, and what runs where? |
| 3 | Class: cloud side | How are the agents and services related? |
| 4 | Class: edge and simulation | How does a store and the evaluation harness work? |
| 5 | Class: data contracts | What messages pass between the parts? |
| 6 | Sequence | What happens in one daily tick? |
| 7 | Activity | How does the Coordinator decide a transfer? |
| 8 | State: transfer | What life does a transfer have? |
| 9 | State: stock status | When does a product count as short or in excess? |

---

## 1. Use case diagram

Shows the four kinds of user and what each can do. The dotted arrows are UML
relationships between use cases: **include** means "always does this as part of it",
**extend** means "sometimes adds this, under a condition".

```mermaid
flowchart LR
    SM["Store Manager<br/>(browser)"]:::actor
    EN["Edge Node<br/>(one per store)"]:::actor
    OP["Operator<br/>(API client)"]:::actor
    DEV["Developer<br/>(offline scripts)"]:::actor

    subgraph SYS["Edge-Cloud Inventory Rebalancing System"]
        UC1(["View inventory and days of cover"])
        UC2(["View demand forecast"])
        UC3(["View shortage and overstock alerts"])
        UC4(["View recommended transfers with explanation"])
        UC5(["View transfer history"])

        UC6(["Report state and receive transfers"])
        UC7(["Confirm transfer receipt"])
        UC8(["Keep trading if cloud is unreachable"])

        UC9(["Evaluate stock health"])
        UC10(["Forecast demand"])
        UC11(["Coordinate transfers"])
        UC12(["Generate explanation"])

        UC13(["Force a coordination round"])
        UC14(["Reset cloud state"])

        UC15(["Generate data and train forecaster"])
        UC16(["Run baseline vs rebalancing evaluation"])
    end

    SM --- UC1
    SM --- UC2
    SM --- UC3
    SM --- UC4
    SM --- UC5
    EN --- UC6
    EN --- UC7
    EN --- UC8
    OP --- UC13
    OP --- UC14
    DEV --- UC15
    DEV --- UC16

    UC6 -.->|"include"| UC9
    UC9 -.->|"include"| UC10
    UC11 -.->|"extend: only when every store has reported"| UC6
    UC11 -.->|"include"| UC12
    UC13 -.->|"include"| UC11

    classDef actor fill:#fff3cd,stroke:#b8860b,stroke-width:2px
```

---

## 2. Component diagram

The big picture. Three groups run as separate things: the **edge** (one process per
store), the **cloud** (one FastAPI service) and the **dashboard**. The only way they
talk is HTTP, drawn as labelled arrows. The offline pipeline on the left builds the
files the live system needs.

One thing to notice: the Store Agent logic currently runs **inside the cloud service**,
not at the edge. The edge sends raw state and gets the computed metrics back.

```mermaid
flowchart LR
    subgraph OFFLINE["Offline pipeline"]
        GEN["generate_data.py"]
        TRAIN["train_forecaster.py"]
        EVAL["run_simulation.py<br/>(Scenario: baseline vs proposed)"]
    end

    CFG[("configs/config.yaml")]
    HIST[("data/sales_history.csv")]
    MODEL[("forecaster.joblib")]

    subgraph EDGE["EDGE: one process per store"]
        EN["EdgeNode<br/>main.py"]
        LI["LocalInventory<br/>local_state.py"]
        DM["DemandModel<br/>simulated daily sales"]
    end

    subgraph CLOUD["CLOUD: FastAPI service"]
        API["REST API<br/>main.py"]
        SS["StateStore<br/>in memory"]
        SA["StoreAgent<br/>one per store"]
        FC["DemandForecaster"]
        CA["CoordinatorAgent"]
        EX["Explainer"]
    end

    DASH["Dashboard<br/>Streamlit app.py"]

    GEN --> HIST
    HIST --> TRAIN
    TRAIN --> MODEL
    MODEL -->|"loaded at start-up"| FC
    HIST -->|"warm-start history"| EN

    EN --- LI
    LI -->|"daily demand"| DM

    EN -->|"POST /api/v1/state"| API
    API -->|"metrics and transfers"| EN
    EN -->|"POST /api/v1/transfers/ID/received"| API

    API --> SS
    API --> SA
    SA --> FC
    API --> CA
    CA --> EX

    DASH -->|"GET /api/v1/snapshot"| API

    EVAL -.->|"in-process, no HTTP"| LI
    EVAL -.->|"in-process, no HTTP"| SA
    EVAL -.->|"in-process, no HTTP"| CA
    HIST --> EVAL

    CFG -.-> EDGE
    CFG -.-> CLOUD
```

---

## 3. Class diagram: cloud side

The classes that make decisions. `CloudService` is the FastAPI app (a module of
functions rather than a class, shown with `<<FastAPI app>>`). It builds one
`StoreAgent` per store plus a single `CoordinatorAgent`, and they share one
`DemandForecaster`. `censoring` is a module of helper functions used by both the
Store Agent and the edge ledger.

```mermaid
classDiagram
    direction LR

    class CloudService {
        <<FastAPI app>>
        +post_state(update) StateUpdateResponse
        +get_snapshot() Snapshot
        +force_coordinate() CoordinationResult
        +mark_received(transfer_id)
        -evaluate_store(update)
        -maybe_coordinate(sim_day)
    }

    class StateStore {
        +latest_state
        +latest_metrics
        +last_result
        +transfer_log
        +undelivered
        +last_coordinated_day
        +record_state(update)
        +record_metrics(store_id, metrics)
        +all_metrics()
        +all_stores_reported_day(expected_stores, day)
        +register_result(result)
        +pop_transfers_for(store_id)
        +mark_received(transfer_id)
        +kpis()
    }

    class StoreAgent {
        +store_id
        +store_name
        +evaluate_product(state, as_of, forecast) ProductMetrics
        +evaluate_all(states, as_of)
        +cover_if(metrics, delta_units)
        +risk_if(metrics, delta_units)
    }

    class CoordinatorAgent {
        +matcher
        +coordinate(metrics, sim_day, as_of) CoordinationResult
        -_split_roles(metrics)
        -_candidate_pairs(receivers, donors)
        -_plan_lp(receivers, donors)
        -_expected_benefit(receiver, qty)
        -_transfer_cost(qty)
        -_status_alerts(metrics)
    }

    class Explainer {
        +horizon
        +top_features
        +explain_transfer(donor, receiver, qty, reason_codes, benefit, cost, ...) List
        +headline(donor, receiver, qty)
        +unresolved_shortage(m)
    }

    class DemandForecaster {
        +model
        +backend
        +store_map
        +product_map
        +meta
        +load(path, store_ids, product_ids) DemandForecaster
        +forecast(store_id, product_id, recent_sales, last_date, horizon) List
        +top_features(k)
        +describe()
    }

    class censoring {
        <<module>>
        +decensor_sales(sales, censored, uplift, window, weekday_of_last)
        +censoring_rate(censored)
    }

    CloudService --> StateStore : holds one
    CloudService --> "1..*" StoreAgent : one per store
    CloudService --> CoordinatorAgent : holds one
    CloudService --> DemandForecaster : loads at start-up
    CloudService --> Explainer : creates
    StoreAgent --> DemandForecaster : forecast()
    StoreAgent ..> censoring : corrects stockout days
    CoordinatorAgent --> Explainer : explains each transfer
```

**Reading tip.** `CoordinatorAgent` has two private ways to propose pairs:
`_candidate_pairs` (greedy order, the default) and `_plan_lp` (linear programme, chosen
with `matcher="lp"`). Everything after the pairing step is shared.

---

## 4. Class diagram: edge and simulation

The store side. `EdgeNode` owns a `LocalInventory`, which holds one
`ProductLocalState` per product and a list of in-flight `Shipment`s. The sales come
from a demand model.

`Scenario` (in `run_simulation.py`) is the offline harness: it builds the same
`LocalInventory`, `StoreAgent` and `CoordinatorAgent` objects in one process, with no
HTTP, so baseline and proposed runs can be compared quickly.

```mermaid
classDiagram
    direction TB

    class EdgeNode {
        +store_id
        +cloud_url
        +tick()
        +push_state()
        +apply_transfers(response)
        +run(days, tick_seconds)
    }

    class LocalInventory {
        +store_id
        +sim_day
        +current_date
        +advance_day()
        +receive_arrivals()
        +sell_one_day()
        +supplier_review()
        +schedule(product_id, quantity, lead_time, source, reference)
        +dispatch(product_id, quantity)
        +to_product_states(window)
    }

    class ProductLocalState {
        <<dataclass>>
        +product_id
        +on_hand
        +recent_sales
        +censored_days
        +units_lost_today
        +units_sold_total
        +units_lost_total
        +stockout_days
    }

    class Shipment {
        <<dataclass>>
        +arrival_day
        +product_id
        +quantity
        +source
        +reference
    }

    class DemandModel {
        +realised_demand(store_id, product_id, day)
        +expected_demand(store_id, product_id, day)
        +mean_daily_demand(store_id, product_id)
        +initial_stock(store_id, product_id)
    }

    class ReplayDemandModel {
        +realised_demand(store_id, product_id, day)
        +mean_daily_demand(store_id, product_id)
        +initial_stock(store_id, product_id)
        +coverage(stores, products, start, days)
        +describe()
    }

    class Scenario {
        +name
        +rebalancing
        +matcher
        +run(days)
        +results()
        +per_store()
    }

    class CloudService {
        <<FastAPI app>>
    }

    class StoreAgent
    class CoordinatorAgent

    class censoring {
        <<module>>
        +decensor_sales(...)
    }

    EdgeNode *-- LocalInventory : owns
    EdgeNode ..> DemandModel : creates
    EdgeNode ..> CloudService : HTTP POST state
    LocalInventory *-- "1..*" ProductLocalState : one per product
    LocalInventory *-- "0..*" Shipment : in transit
    LocalInventory --> DemandModel : realised_demand()
    LocalInventory ..> censoring : corrects stockout days in supplier_review()

    Scenario *-- "1..*" LocalInventory : one per store
    Scenario *-- "1..*" StoreAgent : one per store
    Scenario *-- CoordinatorAgent
    Scenario --> DemandModel : default
    Scenario --> ReplayDemandModel : with --replay

    note for ReplayDemandModel "Same methods as DemandModel (duck-typed, no shared base class). Only Scenario can use it. The live EdgeNode always builds DemandModel."
```

---

## 5. Class diagram: data contracts

Every message in the system is a Pydantic model in `common/schemas.py`, so edge, cloud
and dashboard cannot disagree about a field name. The stereotype shows where each one
travels. Only the main fields are listed.

```mermaid
classDiagram
    direction LR

    class StoreStateUpdate {
        <<request>>
        +store_id
        +sim_day
        +as_of_date
        +sent_at
    }

    class ProductState {
        +product_id
        +on_hand
        +in_transit
        +recent_sales List~float~
        +censored_days List~bool~
        +units_lost_yesterday
    }

    class ProductMetrics {
        +store_id
        +product_id
        +available
        +forecast_daily List~float~
        +avg_daily_demand
        +days_of_cover
        +safety_stock
        +shortage_qty
        +excess_qty
        +projected_stockout_day
        +expected_lost_units
        +status
        +stockout_risk
        +censoring_rate
    }

    class TransferRecommendation {
        +transfer_id
        +from_store_id
        +to_store_id
        +product_id
        +quantity
        +reason_codes
        +explanation List~str~
        +expected_benefit
        +transfer_cost
        +net_benefit
        +risk_before
        +risk_after
        +status
    }

    class Alert {
        +level
        +kind
        +store_id
        +product_id
        +message
        +days_of_cover
    }

    class CoordinationResult {
        <<internal>>
        +sim_day
        +rejected
    }

    class StateUpdateResponse {
        <<response>>
        +accepted
        +sim_day
        +message
    }

    class Snapshot {
        <<dashboard>>
        +sim_day
        +stores_reporting
        +forecaster
        +kpis
    }

    class StockStatus {
        <<enumeration>>
        SHORTAGE
        LOW
        HEALTHY
        EXCESS
    }

    class RiskLevel {
        <<enumeration>>
        HIGH
        MEDIUM
        LOW
    }

    class ReasonCode {
        <<enumeration>>
        RECEIVER_BELOW_MIN_COVER
        DONOR_EXCESS_COVER
        TRANSFER_NET_BENEFIT_POSITIVE
        RISK_REDUCED
        QTY_CAPPED_BY_POLICY
        BENEFIT_BELOW_COST
    }

    StoreStateUpdate "1" *-- "1..*" ProductState : products

    CoordinationResult o-- ProductMetrics : metrics
    CoordinationResult o-- TransferRecommendation : transfers
    CoordinationResult o-- Alert : alerts

    StateUpdateResponse o-- ProductMetrics : metrics
    StateUpdateResponse o-- TransferRecommendation : transfers_out and in

    Snapshot o-- ProductMetrics : metrics
    Snapshot o-- TransferRecommendation : transfers and log
    Snapshot o-- Alert : alerts

    ProductMetrics ..> StockStatus
    ProductMetrics ..> RiskLevel
    TransferRecommendation ..> ReasonCode
    TransferRecommendation ..> RiskLevel
```

`ReasonCode` is shortened above; the full enum also has `RECEIVER_PROJECTED_STOCKOUT`,
`RECEIVER_DEMAND_SPIKE`, `DONOR_SAFE_AFTER_TRANSFER` and `NO_DONOR_AVAILABLE`.

---

## 6. Sequence diagram: one daily tick

The most useful diagram for a viva. It follows one store through one simulated day,
in the exact order of `EdgeNode.tick()` and the `POST /api/v1/state` handler. Time runs
top to bottom.

Two points to notice. The Coordinator only runs once **every** store has reported for
the day (the `alt` block), so S1's request may trigger it or may not, depending on
whether S2 and S3 have already reported. And if the cloud is unreachable, the edge
keeps trading and simply retries next tick.

```mermaid
sequenceDiagram
    autonumber
    participant E as EdgeNode
    participant L as LocalInventory
    participant C as CloudService
    participant S as StateStore
    participant A as StoreAgent
    participant F as DemandForecaster
    participant K as CoordinatorAgent
    participant X as Explainer

    E->>L: advance_day()
    E->>L: receive_arrivals()
    Note right of L: supplier and transfer shipments land
    opt a transfer shipment arrived
        E->>C: POST /api/v1/transfers/ID/received
    end
    E->>L: sell_one_day()
    E->>L: supplier_review()
    E->>L: to_product_states(window)
    L-->>E: list of ProductState

    E->>C: POST /api/v1/state (StoreStateUpdate)
    C->>S: record_state(update)
    C->>A: evaluate_all(products, as_of_date)
    loop each product
        A->>A: decensor_sales(recent_sales) when enabled in config
        A->>F: forecast(store, product, sales, date, horizon)
        F-->>A: forecast_daily
    end
    A-->>C: list of ProductMetrics
    C->>S: record_metrics(store_id, metrics)

    alt every store has reported today and coordination has not run yet
        C->>S: all_metrics()
        C->>K: coordinate(all_metrics, sim_day)
        K->>X: explain_transfer(...) for each transfer
        X-->>K: explanation sentences
        K-->>C: CoordinationResult
        C->>S: register_result(result)
    else already coordinated today, or other stores still pending
        Note over C: no coordination in this call
    end

    C->>S: pop_transfers_for(store_id)
    S-->>C: transfers not yet delivered to this store
    C-->>E: StateUpdateResponse (metrics, transfers_out, transfers_in)

    E->>L: dispatch(product_id, quantity) for each transfer out
    E->>L: schedule(product_id, quantity, lead_time, "transfer") for each transfer in

    Note over E,C: If the cloud is unreachable, push_state() returns None. The store keeps trading and retries next tick.
```

---

## 7. Activity diagram: the Coordinator's decision

The logic inside `CoordinatorAgent.coordinate()`, for one round. Read top to bottom.
The two diamonds marked with a rejection are the "gates": a candidate transfer that
fails either one is not recommended but **is recorded** with its reason, so the system
can show what it considered and declined.

```mermaid
flowchart TD
    START(["Start: all stores' ProductMetrics for the day"]) --> GROUP["Group the metrics by product"]
    GROUP --> NEXTP{"Another product to process?"}

    NEXTP -- "yes" --> SPLIT["_split_roles<br/>receivers = status SHORTAGE, most urgent first<br/>donors = status EXCESS, largest spare first"]
    SPLIT --> PAIRS["_candidate_pairs<br/>greedy order, or _plan_lp when matcher is lp"]
    PAIRS --> NEXTC{"Another donor and receiver pair?"}

    NEXTC -- "yes" --> USABLE{"Receiver still needs stock, donor still has spare,<br/>and they are different stores?"}
    USABLE -- "no" --> NEXTC
    USABLE -- "yes" --> SIZE["qty = min of receiver need, donor spare, and max_transfer_qty"]

    SIZE --> MINQ{"qty is at least min_transfer_qty?"}
    MINQ -- "no" --> REJ1["Record in rejected list"]
    REJ1 --> NEXTC

    MINQ -- "yes" --> MONEY["benefit = _expected_benefit<br/>cost = _transfer_cost"]
    MONEY --> GATE{"benefit is above cost?"}
    GATE -- "no" --> REJ2["Record in rejected list"]
    REJ2 --> NEXTC

    GATE -- "yes" --> BUILD["Work out risk and cover after the move<br/>Attach reason codes<br/>Explainer.explain_transfer builds the sentences"]
    BUILD --> EMIT["Create TransferRecommendation<br/>reduce donor spare and receiver need"]
    EMIT --> NEXTC

    NEXTC -- "no" --> LEFT{"Any receiver still short by at least min_transfer_qty?"}
    LEFT -- "yes" --> ALERT["Raise UNRESOLVED_SHORTAGE alert for each such receiver<br/>advice: order from the supplier"]
    LEFT -- "no" --> NEXTP
    ALERT --> NEXTP

    NEXTP -- "no" --> STATUS["_status_alerts<br/>SHORTAGE and OVERSTOCK alerts"]
    STATUS --> SORT["Sort transfers by net_benefit, highest first"]
    SORT --> DONE(["Return CoordinationResult<br/>transfers, alerts, rejected"])
```

---

## 8. State diagram: life of a transfer

A `TransferRecommendation` has a `status` field that starts as `PENDING`. The code
moves it through exactly three values, no more. Note that `DISPATCHED` is set when the
cloud first hands the transfer to an edge node, not when the goods physically leave.

```mermaid
stateDiagram-v2
    [*] --> PENDING : Coordinator creates it and register_result() stores it
    PENDING --> DISPATCHED : pop_transfers_for() hands it to an edge node
    DISPATCHED --> RECEIVED : receiving store calls POST transfers/ID/received
    RECEIVED --> [*]

    note right of PENDING
        Default value of the status field
    end note
    note right of RECEIVED
        mark_received() sets this without
        checking the previous state
    end note
```

There is no approval step yet: a transfer goes from `PENDING` to delivery automatically.
(Adding one is Phase 4 of the production roadmap.)

---

## 9. State diagram: stock status of a product line

`StoreAgent.evaluate_product()` gives every store-and-product pair one of four statuses,
decided only by **days of cover** (stock divided by forecast daily demand). Moving right
means more cover. The numbers are the current values in `configs/config.yaml`.

Only two statuses matter to the Coordinator: `SHORTAGE` lines become **receivers** and
`EXCESS` lines become **donors**. `LOW` and `HEALTHY` take no part in a transfer.

```mermaid
stateDiagram-v2
    direction LR

    SHORTAGE --> LOW : cover reaches 3.0 days
    LOW --> SHORTAGE : cover falls below 3.0
    LOW --> HEALTHY : cover reaches 7.0 days
    HEALTHY --> LOW : cover falls below 7.0
    HEALTHY --> EXCESS : cover above 11.0 and spare stock at least 5 units
    EXCESS --> HEALTHY : cover at or below 11.0, or spare stock under 5

    note right of SHORTAGE
        Receiver
    end note
    note left of EXCESS
        Donor
    end note
```

The thresholds are `min_days_of_cover` (3.0), `target_days_of_cover` (7.0),
`excess_days_of_cover` (11.0) and `min_transfer_qty` (5). A line can also jump across
bands in one step, for example when a large supplier delivery lands.
