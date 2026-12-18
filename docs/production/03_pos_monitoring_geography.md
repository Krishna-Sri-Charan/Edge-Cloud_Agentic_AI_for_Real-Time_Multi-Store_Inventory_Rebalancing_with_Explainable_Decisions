# Phases 5–7: POS integration, monitoring, geography

---

# Phase 5 — Point-of-sale integration

**Goal.** Replace simulated demand with real sales from the store's till system.

**Why it matters.** This is the phase that turns a simulation into a system. Every
other phase improves the machinery; this one changes what the machinery is fed. It is
also the largest, the riskiest, and the only phase that depends on something outside
your control — whether a retailer will give you access.

**Prerequisites.** Phases 1–4. Do not connect real data to a system that cannot
persist state, authenticate stores, or require approval.

**Files touched.**

| File | Change |
|---|---|
| `edge_service/sources.py` | *New* — a sales-source interface and implementations |
| `edge_service/local_state.py` | Take sales from a source instead of generating them |
| `edge_service/main.py` | Choose the source from configuration |
| `configs/config.yaml` | `edge.source` block |

## Step 5.1 — Put a seam where the demand comes from

Right now `LocalInventory.sell_one_day()` calls the demand model directly. That is the
seam. Define an interface and give it three implementations:

```python
class SalesSource(Protocol):
    def sales_for(self, store_id: str, day: date) -> Dict[str, int]:
        """Units sold per product_id on this date."""


class SimulatedSource:      # today's behaviour — keep it, the demo depends on it
    ...

class CsvReplaySource:      # the --replay path, reading a real historical file
    ...

class PosApiSource:         # production: poll the till system
    ...
```

Keeping all three matters. The simulator is what lets you run 45 days in 35 seconds
for the evaluation; you do not want to lose that capability by replacing it.

## Step 5.2 — What a POS feed actually looks like

Expect one of three shapes, roughly in order of how pleasant they are:

| Shape | Typical of | Notes |
|---|---|---|
| REST API with a date range | Modern cloud POS (Square, Shopify POS, Lightspeed) | Easiest. Poll every few minutes |
| Nightly CSV/SFTP export | Most Indian retail chains | Batch, once a day. Simplest to start with |
| Direct database read | Legacy in-store systems | Read-only credentials, and never on the production DB |

Start with the nightly export even if an API exists. It is a file, it is easy to
inspect, and if your parser is wrong you can see exactly why. Move to polling once
the mapping is proven.

## Step 5.3 — The four problems real feeds create

These are what actually consume the three to five days, not the HTTP call.

**Product code mapping.** The POS uses its own SKU codes, barcodes or PLU numbers.
You need a mapping table from POS code to your `product_id`, and a policy for codes
that appear in the feed but not in the table — log and skip, never guess. Expect this
mapping to be wrong for 5–10% of lines on first contact.

**Returns and voids.** Real feeds contain negative quantities, cancelled transactions
and price overrides. A return is not negative demand: the customer wanted the item,
bought it, and changed their mind. Clip at zero for forecasting purposes, but record
returns separately — a product with a high return rate has an inventory problem your
system will otherwise misread.

**Late-arriving data.** A till that was offline syncs at 2 a.m. and yesterday's totals
change after you have already forecast on them. Make ingestion idempotent — key on
`(store_id, product_id, date)` and upsert, never append — and re-read the previous two
days on every poll.

**Inventory drift.** This is the one that bites. Your ledger says 40 units; the shelf
has 34. Shrinkage, damage, miscounts and unrecorded transfers all cause it, and it
accumulates silently until your days-of-cover figures are fiction. You need periodic
reconciliation against a physical stock count:

```python
def reconcile(self, product_id: str, counted: int, counted_at: date) -> int:
    """Trust the physical count. Record the discrepancy - do not hide it."""
    expected = self.products[product_id].on_hand
    drift = counted - expected
    if drift:
        self.drift_log.append((counted_at, product_id, expected, counted, drift))
    self.products[product_id].on_hand = counted
    return drift
```

Track drift per product over time. A consistent negative drift is theft or breakage; a
consistent positive one means deliveries are not being booked. Either way the system
has told you something a sales report would not.

## Step 5.4 — Run in shadow mode first

Do not let the system move stock on its first day of real data. Run it alongside
existing practice, generating recommendations that nobody executes, and compare:

- What did the system recommend?
- What did the chain actually do?
- Where they differ, who was right in hindsight?

Two to four weeks of shadow running tells you whether your thresholds are sane before
any inventory moves. It is also, incidentally, the strongest possible evaluation
section for a paper — real recommendations against real outcomes.

## Verification checklist

- [ ] Yesterday's totals from the feed match the store's own sales report exactly
- [ ] Re-ingesting the same file changes nothing (idempotent)
- [ ] Unknown product codes are logged and skipped, never guessed
- [ ] Returns do not appear as negative demand in the forecast input
- [ ] A physical count reconciles and the drift is recorded
- [ ] The simulator still works for offline evaluation

## Definition of done

The edge trades on real sales, ingestion is idempotent, drift is measured, and the
system has run in shadow mode long enough to compare its recommendations against
actual practice.

---

# Phase 6 — Monitoring and alerting

**Goal.** Know that something is wrong before a manager tells you.

**Why it matters.** The most dangerous failure in this system is silent. If an edge
stops reporting, the coordinator simply waits for it — by design, it will not issue
transfers on a partial view. That is the correct behaviour and it is indistinguishable
from "no transfers were needed today". The system looks healthy while doing nothing.

**Prerequisites.** Phase 1.

## Step 6.1 — Detect the silent failure first

Before any dashboards or third-party tooling, add heartbeat staleness:

```python
@app.get("/api/v1/health/detailed")
def detailed_health():
    now = datetime.utcnow()
    stores = []
    for store_id in cfg.store_ids:
        update = state.latest_state.get(store_id)
        age = (now - update.sent_at).total_seconds() if update else None
        stores.append({
            "store_id": store_id,
            "last_seen_seconds_ago": age,
            "status": "MISSING" if age is None
                      else "STALE" if age > STALE_AFTER_SECONDS
                      else "OK",
        })
    unhealthy = [s for s in stores if s["status"] != "OK"]
    return {
        "status": "degraded" if unhealthy else "ok",
        "stores": stores,
        "last_coordination_day": state.last_coordinated_day,
    }
```

Then show it on the dashboard as a red banner. A manager who can see "S2 last reported
47 minutes ago" will act; one looking at a screen with no transfers will not.

## Step 6.2 — Structured logs

Replace `print()` with the standard library `logging` module, emitting JSON:

```python
logger.info("transfer_recommended", extra={
    "transfer_id": t.transfer_id, "from": t.from_store_id, "to": t.to_store_id,
    "product": t.product_id, "qty": t.quantity, "net_benefit": t.net_benefit,
})
```

Structured fields let you answer "how many transfers did S3 donate last month?"
without parsing prose. Never log credentials, and log the store id rather than the
key.

## Step 6.3 — The four things worth alerting on

Alert fatigue is real; keep the list short and each one actionable.

| Alert | Threshold | Action |
|---|---|---|
| Store not reporting | > 3 missed ticks | Check the edge process and its network |
| Coordination not running | > 1 day since last round | A store is missing, or the coordinator is erroring |
| Forecast fallback active | `forecaster_trained: false` | The model artifact failed to load |
| Approval backlog | > 10 pending, > 1 day old | Nobody is reviewing recommendations |

The last one is the interesting one. It is not a technical failure — it is a sign the
humans have stopped trusting or stopped noticing the system, which is how these
projects die in practice.

## Step 6.4 — Cheap tooling

For a free-tier deployment: **UptimeRobot** (free) pinging `/health` every five minutes
catches the instance being down, and has the side effect of keeping a free instance
awake. **Sentry** (free tier) captures unhandled exceptions with stack traces. Neither
needs infrastructure.

If you later want time-series metrics, expose a `/metrics` endpoint in Prometheus text
format — but do not build that until someone will actually look at the graphs.

## Definition of done

A missing edge node is visible on the dashboard within minutes and raises an alert
somewhere a human will see it.

---

# Phase 7 — Distance-aware transfer costs

**Goal.** Make transfer cost and lead time depend on which two stores are involved.

**Why it matters.** Today every transfer costs ₹90 plus ₹3.50 per unit and takes one
day, whether the stores are 2 km or 200 km apart. This distorts decisions in a
specific direction: the system will happily recommend a long-haul transfer that a real
chain would refuse, and it under-uses cheap transfers between neighbours. It is the
most obviously unrealistic assumption remaining in the model.

**Prerequisites.** None — this is purely a modelling improvement and can be done any
time.

**Files touched.**

| File | Change |
|---|---|
| `configs/config.yaml` | Store coordinates or an explicit distance matrix |
| `agents/coordinator_agent.py` | `_transfer_cost` takes the store pair |
| `agents/explainer.py` | Mention distance in the justification |
| `edge_service/main.py` | Pair-specific lead time |

## Step 7.1 — Express geography in the config

Either give each store coordinates and compute distances, or state the matrix
directly. The matrix is better: real transfer cost follows roads, existing delivery
routes and contracts, not straight lines.

```yaml
stores:
  - id: "S1"
    lat: 17.4615
    lon: 78.3520
transfer_network:
  default_cost_per_km: 1.20
  distances_km:
    S1-S2: 8
    S1-S3: 22
    S2-S3: 17
  lead_time_days:
    S1-S2: 1
    S1-S3: 2
    S2-S3: 1
```

## Step 7.2 — Use the pair in the cost function

```python
def _transfer_cost(self, qty: int, from_store: str, to_store: str) -> float:
    distance = self.network.distance(from_store, to_store)
    return (
        self.costs.transfer_fixed_cost
        + self.costs.transfer_cost_per_unit * qty
        + self.network.cost_per_km * distance
    )
```

The existing cost/benefit gate then does the rest with no further change: a distant
donor simply fails the test more often, and the coordinator prefers a nearer one
because its net benefit is higher. That is the payoff of having put a cost gate in
rather than a hard rule.

Longer lead times matter as much as cost. A two-day transfer arrives after a
three-day-cover shortage has already become a stockout, so pair-specific lead time
should feed the Store Agent's `safety_stock` and risk calculations too.

## Step 7.3 — Explain it

One extra sentence in the explanation:

> Miyapur Suburban is 22 km away, adding ₹26 to the transfer cost and one day to
> delivery; Gachibowli Express at 8 km had no spare stock of this product.

Saying which nearer option was considered and rejected is what makes the
recommendation credible to someone who knows the geography better than the system does.

## Step 7.4 — Re-measure everything

Changing the cost function changes every result in your report. Re-run:

```bash
python -m simulation.run_simulation --days 45
python -m simulation.run_experiments --seeds 8
python -m simulation.run_ablation --seeds 5
```

Expect fewer transfers and a smaller headline benefit — the previous numbers assumed
transfers were cheaper than they really are. **Report the new figures.** A smaller,
honest number from a more realistic model is worth more than a larger one from a model
you know to be wrong, and an examiner who spots the uniform-cost assumption will ask
about exactly this.

## Definition of done

Transfer cost and lead time vary by store pair, explanations mention distance, and
every published result has been regenerated under the new model.
