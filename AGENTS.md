# AGENTS.md — Edge–Cloud Agentic Inventory Rebalancing

Read this file fully before any task. It overrides your defaults.

## What this project is

Multi-store retail inventory rebalancing. One **edge** process per store owns its
inventory ledger and reports state over HTTP to a **cloud** FastAPI service. The cloud
forecasts demand (LightGBM), runs a Store Agent per store (days of cover, safety stock,
status, risk) and one Coordinator Agent (donor/receiver matching with a cost-benefit
gate), and returns explained transfer recommendations. A Streamlit dashboard reads
`GET /api/v1/snapshot`. Explanations are deterministic templates built from the same
numbers that produced the decision. There is no LLM in the decision path.

This is an EXISTING, WORKING project (about 32 Python files, 33 passing smoke tests).
**Complete it. Do not rebuild it.**

## Layout

`common/` config + Pydantic schemas · `simulation/` demand model, data generation,
evaluation scripts · `ml_models/` features, training, inference, censoring ·
`agents/` store, coordinator, explainer · `cloud_service/` FastAPI + state store ·
`edge_service/` per-store loop + ledger · `dashboard/` Streamlit · `configs/config.yaml`
(single source of truth) · `deploy/` Docker/Render · `docs/` · `scripts/` ·
`docs/STATUS.md` (requirement tracker — keep it current).

## Commands

```
python scripts/smoke_test.py                      # must print "N passed, 0 failed"
python -m simulation.generate_data
python -m ml_models.train_forecaster
python -m simulation.run_simulation --days 45
uvicorn cloud_service.main:app --port 8000
python -m edge_service.main --store-id S1 --tick-seconds 2
streamlit run dashboard/app.py
```

Always run from the repository root with `python -m ...`.

## Golden numbers (regression gate)

With seed 42 and the shipped config these are reproducible on Linux and Windows:

- forecaster validation MAE **5.327** (LightGBM); `smoke_test.py` passes
- `run_simulation --days 45`: units lost **2,082 → 1,237**, fill rate **94.06% → 96.47%**,
  17 transfers / 809 units, total cost **₹80,860 → ₹63,858**

If a change moves any of these, STOP. Do not "fix" the test. Explain why it moved,
state whether the change is intended, and wait for the human to approve a re-baseline.
Any approved re-baseline requires re-running every evaluation and updating
`docs/` (report, paper, README tables) in the same phase.

## Non-negotiable rules

1. **Verify before you claim.** Never write "done", "fixed", "tested" or "passing"
   unless you ran the command in this session and can paste its output. If you could
   not run something (Docker, a cloud deploy), say "NOT VERIFIED" explicitly.
2. **Preserve working behaviour.** Prefer small edits to existing files over new
   modules. Do not rename public functions, endpoints or config keys without being asked.
3. **No placeholders.** No `pass`, `TODO`, stub endpoints, fake data or silent
   `except: pass`. If something is out of scope, say so in `docs/STATUS.md`.
4. **One phase at a time.** Work only on the phase you were given. Do not touch
   unrelated files. Surface adjacent problems in the report instead of fixing them.
5. **Tests with every change.** New behaviour needs a test. Bug fixes need a test that
   fails before the fix and passes after.
6. **Cross-platform.** The user develops on Windows 11. No hardcoded `/tmp` or `/home`
   paths, no bash-only steps in required workflows, use `pathlib` and `tempfile`.
7. **Determinism.** Never use Python's built-in `hash()` for seeding (randomised per
   process). Demand is seeded per (store, product, day) with CRC32 so both evaluation
   arms see identical customers. Do not break this.
8. **Security.** Never commit secrets, `.env`, API keys or the Kaggle dataset. Never log
   credentials. Compare secrets with `secrets.compare_digest`. Validate all external input.
9. **Fairness of evaluation.** Baseline and proposed arms must keep the same supplier
   replenishment policy. Rebalancing is measured as an addition to normal practice.
10. **Ask, don't guess, on the decisions below.**

## Decisions that are NOT yours to make (ask the human)

- D1 Whether the Store Agent's analysis moves to the edge (currently runs in the cloud).
- D2 Whether to add a discrete `POST /api/v1/sales` endpoint (currently sales travel
  inside the state heartbeat).
- D3 Database choice for persistence.
- D4 Whether a human-approval workflow is in scope.
- D5 Whether to approve changing how store/product indices enter the model (it will
  change the golden MAE and every published result).

## Known facts (do not re-discover, but do re-verify if you doubt them)

- `ReplayDemandModel` is used only by the offline `Scenario` evaluation. The live
  `EdgeNode` always builds the simulated `DemandModel`.
- `StateStore` is in-memory; a restart loses transfer history.
- Transfer `status` only moves PENDING → DISPATCHED → RECEIVED; nothing enforces approval.
- No public retail dataset publishes inventory levels; inventory is simulated even for
  real-demand replays. This is a methodological necessity, not a bug.
- `CATEGORICAL_COLUMNS` in `ml_models/features.py` is declared and saved but never
  passed to the model, so store/product indices are treated as numeric.

## Definition of done for any phase

Code merged on the phase branch · tests added and passing · golden numbers unchanged
(or re-baseline approved) · `docs/STATUS.md` updated with evidence · phase report
produced with `/phase-report`.
