# Production roadmap — overview

These guides take the project from a working academic prototype to something that
could run a real retail chain. They are ordered by dependency: each phase makes the
next one possible, and doing them out of order creates rework.

**You do not need all of this for your degree.** Phase 1 alone closes the gap between
your project title and your evidence. Phases 2–7 are what you would do if the project
continued past submission — and describing them accurately is itself good "future
work" material for your report and viva.

## The phases

| # | Phase | What it fixes | Effort | Guide |
|---|---|---|---|---|
| 1 | Deploy the cloud | "Edge–cloud" becomes real, not architectural | ~30 min | [01](01_deployment_and_state.md) |
| 2 | Persistent state | A cloud restart loses transfer history | ~1 day | [01](01_deployment_and_state.md) |
| 3 | Per-store authentication | One shared key; any store can impersonate another | ~1 day | [02](02_security_and_approval.md) |
| 4 | Human approval workflow | No chain lets software move stock unsupervised | ~2 days | [02](02_security_and_approval.md) |
| 5 | POS integration | Real sales instead of simulated demand | 3–5 days | [03](03_pos_monitoring_geography.md) |
| 6 | Monitoring & alerting | Nobody knows when an edge stops reporting | ~2 days | [03](03_pos_monitoring_geography.md) |
| 7 | Distance-aware costs | Transfer cost is uniform; real chains have geography | ~2 days | [03](03_pos_monitoring_geography.md) |

## Why this order

```
Phase 1 (deploy)
   ├── Phase 2 (persistence)  — pointless before there is a server that restarts
   │      └── Phase 4 (approval) — approvals must survive a restart
   ├── Phase 3 (auth)         — needs a public endpoint to protect
   └── Phase 6 (monitoring)   — needs something to monitor
Phase 5 (POS)                 — independent, but the largest and riskiest
Phase 7 (geography)           — independent, purely a modelling improvement
```

Phase 5 is the one that turns this from a simulation into a system. It is also the
only phase that depends on something outside your control: whether a retailer will
give you access to their point-of-sale data.

## How to use these guides

Each phase follows the same shape:

- **Goal** — one sentence on what changes
- **Why it matters** — the failure it prevents
- **Prerequisites** — what must be done first
- **Files touched** — so you can estimate the blast radius
- **Steps** — the actual work, with commands and code
- **Verification** — how you know it worked, not just that it ran
- **Common failures** — what goes wrong and what the error looks like
- **Definition of done** — the checklist before you move on

**About the code in these guides.** The snippets are starting points written against
your current codebase, not drop-in patches. Read them, adapt them, and run the smoke
test after every change:

```bash
python scripts/smoke_test.py     # must stay at 33 passed, 0 failed
```

If a change breaks a test, the test is usually right. Add new tests as you add
behaviour — a phase is not done until its behaviour is covered.

## The one design property that makes this feasible

Every phase below is a contained change, because the prototype was built with the
seams already in place:

| Phase | Why it is contained |
|---|---|
| 2 | All state sits behind `StateStore`; swap the class, nothing else changes |
| 3 | Authentication is one FastAPI dependency, `require_api_key` |
| 4 | Transfers already carry a `status` field that nothing yet enforces |
| 5 | The edge's sales source is one method, `LocalInventory.sell_one_day` |
| 7 | Transfer cost is one method, `CoordinatorAgent._transfer_cost` |

If you find yourself editing ten files for one phase, stop and re-read the guide —
you have probably missed the seam.

## Before you start any phase

```bash
git checkout -b phase-N-short-name
python scripts/smoke_test.py
```

Work on a branch. Every phase here is reversible if you can get back to `main`.
