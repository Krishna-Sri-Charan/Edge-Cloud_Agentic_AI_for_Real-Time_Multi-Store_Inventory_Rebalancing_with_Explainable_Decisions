# Demo script for the viva

Two versions: a 3-minute safe one and a 10-minute full one. Rehearse the short one — projectors
and Wi-Fi fail, and `run_simulation` needs neither.

---

## A. The 3-minute version (no servers, cannot fail)

```bash
python -m simulation.run_simulation --days 45
```

Talk over it while it runs (~2 min):

> "Three stores, fifteen products, forty-five days. I run the same days twice against identical
> customer demand — once with only the normal weekly supplier order, once with my agents also
> moving stock between stores. Because demand is seeded per store, product and day, both runs face
> exactly the same customers, so any difference is caused by my system."

Then point at three numbers in the output table:

| Say this | Number |
|---|---|
| "Lost sales fall by over 40%." | Units lost 2,488 → 1,455 |
| "Service level rises about 3 points." | Fill rate 92.9% → 95.9% |
| "And it pays for itself — total cost is down 7% even after transfer costs." | ₹210,768 → ₹195,145 |

Finish by reading one explanation aloud from the bottom of the output. That single block —
forecast, cover, donor surplus, risk change, rupee benefit — is the contribution of the project in
eight sentences.

---

## B. The 10-minute version (live system)

### Before the examiners arrive

```bash
python -m simulation.generate_data      # once
python -m ml_models.train_forecaster    # once
```

Open five terminals plus a browser with `localhost:8501` and `localhost:8000/docs`.

### Minute 0–1 — the problem

Show `configs/config.yaml`. Point at the three stores:

> "S1 is my busiest store and I have deliberately opened it with only six days of stock. S3 is
> quiet and opens with twenty-two days. That is the imbalance a real chain has every week —
> and the classic response is to order more, which takes three days and costs money, while the
> stock is already sitting in the network."

### Minute 1–3 — start the system

```bash
uvicorn cloud_service.main:app --port 8000                  # terminal 1
python -m edge_service.main --store-id S1 --tick-seconds 2  # terminal 2
python -m edge_service.main --store-id S2 --tick-seconds 2  # terminal 3
python -m edge_service.main --store-id S3 --tick-seconds 2  # terminal 4
streamlit run dashboard/app.py                              # terminal 5
```

Point at the S1 terminal as its cover drops and lines turn `!!`. Then point at S3's terminal
printing `SHIP  80 x P01 -> S1`, and back at S1 printing `EXPECT` with the reason underneath.

> "Nothing was ordered. The stock already existed — it was in the wrong store."

### Minute 3–6 — the dashboard

Walk the screen top to bottom: KPI strip → alerts → the colour-coded inventory table (red
shortage, blue excess) → the forecast bar chart → the recommendations. Open one recommendation
expander and read the explanation.

> "Every number in that paragraph was computed by the agents. Nothing is generated text, so the
> explanation cannot contradict the decision."

### Minute 6–8 — under the hood

- `localhost:8000/docs` — show `POST /api/v1/state` and execute `GET /api/v1/snapshot` live.
- `agents/coordinator_agent.py` — show the cost/benefit gate. It is about ten readable lines.
- `GET /api/v1/rejected` — the transfers the system chose **not** to make, with reasons.

> "The system is auditable, not just explainable. It records what it declined and why."

### Minute 8–10 — evidence and honesty

Show `reports/cumulative_stockouts.png` — two curves separating — then
`reports/robustness_across_seeds.png`, where every one of 8 independent worlds shows a saving.
Then the validation table from training: the model beats a 7-day moving average by 4% MAE.

> "That margin is small, and I am not going to overstate it — demand here is Poisson, so much of
> the variance is irreducible. The forecast is a means to the decision; the decision is where the
> value is."

Close on limitations (censored demand, greedy rather than optimal matching, in-memory state).
Volunteering limitations before you are asked reads as command of the material.

---

## Questions you will be asked

**"Why not just order more stock at S1?"**
You should, and the system does — the weekly supplier order runs in both scenarios. But it takes
3 days to arrive and adds inventory to the chain. A transfer arrives in 1 day and uses stock that
is already paid for. The evaluation measures rebalancing *on top of* ordering, not instead of it.

**"What if the cloud goes down?"**
The store keeps selling — the edge owns its own ledger. It logs the failure and retries. Show the
`cloud unreachable` handling in `edge_service/main.py`. Recovery is free because edges report full
state, not deltas.

**"Is this really 'agentic'?"**
Each Store Agent perceives its own state, computes its own assessment and reports autonomously;
the Coordinator plans over their reports and acts. That is the sense-decide-act loop of an agent
system. It is not LLM-based, deliberately: the decisions are numeric, so an LLM would add cost,
latency and hallucination risk without improving the decision.

**"Why greedy and not linear programming?"**
I implemented both and measured the difference rather than guessing — `--matcher lp`. On an
8-store chain the LP saves 0.92% of total cost and 3.5% of lost units, at 1.5× the runtime; on
14 stores, 1.08% and 3.9% at 3.1×. On our 3-store demo they are identical, because with one donor
and one receiver per product greedy is already optimal.

Greedy is the default because a manager can re-derive any decision by hand, and that is worth more
than 1% when the goal is a system people trust. If the chain grew to fifty stores I would switch.

**"Which part of the system is actually doing the work?"**
Run the ablation — I measured it rather than guessing. Rebalancing gives −38.6% lost units over
the baseline; correcting censored demand adds another −18.3% on top of that. Show
`reports/ablation.png`: three bars, each shorter than the last.

**"Your forecast uses sales, but sales aren't demand when you're out of stock."**
Correct, and that was the sharpest flaw in the first version. A day that ends with an empty shelf
is flagged as censored and its figure is treated as a lower bound, then corrected upward from the
uncensored days. It matters most in the *supplier reorder* calculation: without it a store that
ran out reorders less, and runs out again. `ml_models/censoring.py`, and the ablation measures
what it is worth.

**"Would this work on real data?"**
It already does — `python -m simulation.adapt_dataset` ingests any CSV with a date, store, product
and quantity, and `--replay` evaluates against held-out real demand rather than my simulator. On
an ingested dataset with unequal opening stock it cut lost units by 90%. On the same dataset with
balanced opening stock it recommended zero transfers, which is the correct answer and worth
showing: it does not churn stock when there is nothing to fix.

The honest caveat is that recorded sales in any real dataset are themselves censored — the
original store also ran out sometimes — so replayed "demand" is a lower bound on true demand.

**"How do you know the improvement isn't just luck?"**
Two answers. First, both scenarios use demand seeded per (store, product, day), so
`units_demanded` is identical in both columns — check the table. Second, I repeated the whole
comparison in 8 independent worlds:

```bash
python -m simulation.run_experiments --seeds 8
```

Rebalancing won in **8 of 8**: lost sales down 37.6% on average (worst run 30.6%), total cost down
7.32% (worst run 5.56%). Show `reports/robustness_across_seeds.png` — every bar above zero. The
forecaster was trained on the seed-42 world, so all 8 are unseen data for it.
