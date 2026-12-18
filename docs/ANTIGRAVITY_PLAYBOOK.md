# Antigravity playbook: completing the project

**Roles.** Antigravity writes and runs code. I act as architect: I write the
instructions, review what it reports, and track progress against the requirements.
I cannot see inside Antigravity, so the loop depends on you pasting its reports back to
me (section 8). **Nothing is marked done without command output as evidence.**

---

## 1. What this project is

**Title.** Edge–Cloud Agentic AI for Real-Time Multi-Store Inventory Rebalancing with
Explainable Decisions (B.Tech final-year project, PRC-1 deck `PRC-1_B_111_.pptx`).

**Vision.** A chain loses sales at one store while another holds spare stock of the same
product. Instead of only ordering from suppliers, the system moves stock *between* stores
and explains every move in plain language.

**How it works.** One edge process per store owns the inventory ledger and POSTs full
state each tick to a cloud FastAPI service. The cloud forecasts 7 days of demand
(LightGBM, recursive), a Store Agent computes days of cover, safety stock, status and
risk, and one Coordinator Agent matches donors to receivers behind a cost-benefit gate.
Explanations are templates over the same computed numbers, so they cannot contradict the
decision. A Streamlit dashboard reads `GET /api/v1/snapshot`.

**Decisions already made (keep them):**

| Decision | Why |
|---|---|
| Rule + ML agents, not LLM agents | Decisions are numeric; an LLM adds cost, latency and hallucination risk |
| Template explanations | Deterministic, free, cannot cite a number the system didn't compute |
| Supplier replenishment runs in both arms | Measures what rebalancing adds on top of normal practice |
| Seeded per (store, product, day) with CRC32 | Identical customers in both arms; reproducible across machines. Python `hash()` is randomised per process and silently broke this once |
| Holding cost ₹0.10/unit/day | Derived (145 × 25% / 365). The first value (₹0.60) was about 6× too high |
| Inventory is simulated even on real data | No public dataset publishes stock, and observed stock is the outcome of the retailer's own decisions, so it cannot support a counterfactual comparison |
| Greedy matching by default, LP optional | LP measured about 1% cheaper at 8–14 stores for 1.5–3.1× runtime |

**Headline results (reproduced on Linux and on your Windows machine):** synthetic data,
45 days: lost units 2,082 → 1,237 (−40.6%), cost ₹80,860 → ₹63,858 (−21.0%), 8 of 8
independent seeds improved. Real Kaggle demand: forecaster 36.2% better than a moving
average; rebalancing −20.9% cost when imbalance is store-specific, and zero transfers when
the whole chain is short (cross-store correlation 0.818). These are **golden numbers**
that guard every phase.

---

## 2. Verified baseline

What I actually ran in this session:

| Check | Result |
|---|---|
| `python scripts/smoke_test.py` | **33 passed, 0 failed** |
| Python files / lines | 32 files, 5,412 lines |
| `TODO`/`FIXME`/stub markers in source | none found |
| `POST /api/v1/state` with an unknown product id | **HTTP 500** (should be 4xx) |
| `sim_day` = 1,000,000,000 and −3 | both **accepted** (HTTP 200) |
| Negative sales, duplicate product lines, empty `products`, 50,000-element `recent_sales` | all **accepted** |
| `POST /api/v1/reset` with no `API_KEY` set | **HTTP 200** (open) |
| CORS preflight from an arbitrary origin | `allow-origin: *` |
| `POST` endpoint that takes recent sales and returns a forecast | **does not exist** |
| Edge persistence | **none**: restart resets stock and day counter |
| Dependency pinning | **none** (`>=` only); no lockfile |
| Test framework / CI / linter | **none** (smoke test is a script) |

**Not verified, and I won't pretend otherwise:** the Docker build, the Render deploy,
`run_local_demo.sh` on a clean machine, and the UML diagrams as rendered images (syntax
was checked, not appearance). Full list with IDs: `docs/STATUS.md` (sections A and B).

---

## 3. Where the project stands against the original specification

Of 29 requirement rows in `docs/STATUS.md`: **21 implemented, 5 partial, 3 missing.**

**Missing**
- FR2.4 inference endpoint that accepts recent sales and returns forecasts
- FR5.3 cloud hosted on a free-tier platform (never deployed)
- DEL1 dashboard screenshots (a description exists in `docs/demo_script.md`, no images)

**Partial**
- FR1.4 discrete "push sales events" API (sales travel inside the state heartbeat)
- FR2.2 store/product encoding (indices fed as numbers; `CATEGORICAL_COLUMNS` unused)
- FR3.1 / FR3.3 Store Agent runs in the cloud, but the deck draws "Local Analysis" at the edge
- FR4.2 global feature importance only (acceptable under "and/or")

---

## 4. Decisions I need from you before the affected phase

Answer these in your reply. Antigravity is instructed not to decide them itself.

| ID | Question | My recommendation |
|---|---|---|
| **D1** | Move Store Agent analysis to the edge? | **Hybrid.** Keep ML forecast and coordination in the cloud. Run the existing `StoreAgent` at the edge with the moving-average fallback forecaster for local alerts and cloud-outage operation. This matches the deck, costs little, and gives the edge something real to do offline. |
| **D2** | Add `POST /api/v1/sales`? | **Yes, after persistence.** It satisfies the literal spec, and a sales table lets the cloud forecast from its own history. |
| **D3** | Database | **SQLAlchemy 2.0**, SQLite locally, Postgres when hosted (`DATABASE_URL`). Free-tier disks are ephemeral, so SQLite alone is not durable once deployed. |
| **D4** | Human approval in scope? | **Yes**, behind `policy.require_approval` (default false so evaluation and demos stay unattended). The surveyed papers all treat oversight as a requirement. |
| **D5** | Pass store/product as categoricals to LightGBM? | **Try it as an experiment in the last phase.** Accept only if validation MAE improves and downstream results don't degrade. It changes every golden number, so it must not happen mid-project. |

---

## 5. Opening the project in Antigravity (Windows)

1. **Move the folder out of OneDrive**, for example to `C:\dev\inventory-rebalancing`.
   OneDrive syncing a virtual environment of thousands of files is slow and causes file-lock
   errors. This is a recommendation, not a requirement.
2. Unzip `inventory-rebalancing-v6.zip` there. It adds `AGENTS.md`,
   `.agents/workflows/`, `docs/STATUS.md` and this playbook to the project.
3. In a terminal there, create a baseline commit so every phase can be diffed and reverted:
   ```
   git init
   git add .
   git commit -m "Baseline before Antigravity phases"
   git checkout -b phase-0-baseline
   ```
4. Launch Antigravity and sign in. In the setup wizard choose the **Review-driven**
   policy (the agent asks before acting) rather than fully agent-driven. Terminal commands
   it proposes are worth reading.
5. **File → Open Folder** and select the project root.
6. Create the environment in Antigravity's integrated terminal:
   ```
   python -m venv .venv
   .venv\Scripts\activate
   pip install -r requirements.txt
   python scripts/smoke_test.py
   ```
   You should see `33 passed, 0 failed`. If not, stop and tell me.
7. Switch to the **Agent Manager** (`Ctrl+E` toggles Agent Manager and Editor). Start a new
   conversation, set the mode to **Planning**, and ask:
   > Which rule files did you load, and what are the five decisions you must not make yourself?

   A correct answer quotes `AGENTS.md` and lists D1–D5. If it doesn't, the rules did not
   load. Check that `AGENTS.md` is in the project root, then retry. Also type `/` and
   confirm `audit`, `verify` and `phase-report` appear.

**Working conventions.** One **new conversation per phase**. **Planning mode** every time.
**Read the Implementation Plan artifact before approving it** and comment on anything you
didn't ask for. One git branch per phase. Commit only after `/verify` is fully green.

> Antigravity changes quickly. Its docs currently default to `.agents/` (plural) and still
> accept `.agent/`. If a menu label or path differs on your version, tell me what you see.

---

## 6. Roadmap

Tier 1 completes the original specification. Tier 2 is production hardening beyond it.
Effort figures are rough guesses for planning, not commitments.

| Phase | Title | Tier | Effort | Needs |
|---|---|---|---|---|
| 0 | Baseline and guardrails | 1 | 1 hour | none |
| 1 | Test foundation, CI, pinning | 1 | 0.5–1 day | GitHub repo |
| 2 | Correctness and input validation | 1 | 0.5 day | none |
| 3 | Forecast inference endpoint | 1 | 0.5 day | none |
| 4 | Early provisional deployment | 1 | 0.5 day | **you:** Render account |
| 5 | Persistent cloud state | 2 | 1 day | D2, D3 |
| 6 | Security | 2 | 1 day | none |
| 7 | Edge resilience and durable ledger | 2 | 1.5 days | D1 |
| 8 | Human approval workflow | 2 | 1.5 days | D4 |
| 9 | Observability and dashboard | 2 | 1 day | none |
| 10 | Final deployment and verification | 1 | 1 day | **you:** Docker, Render |
| 11 | Experiment, re-baseline, docs, QA | 1 | 1 day | D5 |

**Why this order.** Phase 1 comes first because nothing should change without a safety
net. Validation (2) precedes deployment because a public endpoint that 500s on bad input
is a liability. Deployment appears twice on purpose: a provisional one early (4) surfaces
hosting surprises while they are cheap, and a final one (10) proves the hardened system.
The model experiment is last because it changes every golden number.

### Phase 0: Baseline and guardrails

**Objective.** Get Antigravity's independent view of the repository, with no source edits.

```
Read AGENTS.md and docs/STATUS.md. Run the /audit workflow. Do not modify any file
except to create docs/baseline_pip_freeze.txt containing `pip freeze` output.
Then compare your findings with docs/STATUS.md and list every row where you disagree
with its status, with file and line evidence. Also list anything in the repository that
AGENTS.md or STATUS.md describes incorrectly.
```

**Done when:** you have its disagreement list. **Send it to me.** Where it disagrees with
my audit, one of us is wrong and we find out which before building on either.

### Phase 1: Test foundation, CI, dependency pinning

**Files.** new `tests/`, `pyproject.toml`, `requirements.lock`, `.github/workflows/ci.yml`.

```
Phase 1. Goal: a real safety net. Change no production code.

1. Create tests/ with pytest modules mirroring the sections of scripts/smoke_test.py
   (config, demand model, features, censoring, forecaster, store agent, adapter,
   coordinator, LP matcher, explainer). Keep scripts/smoke_test.py working unchanged.
2. Add API tests using FastAPI TestClient covering every endpoint's happy path and
   auth behaviour.
3. For each of the defects Q1-Q5 in docs/STATUS.md, add a test asserting the CORRECT
   behaviour and mark it @pytest.mark.xfail(strict=True) with the Q-number in the reason.
   They document known bugs now and will force us to remove the marker when fixed.
4. Add a golden regression test (marked slow) asserting the golden numbers in AGENTS.md.
5. Add pyproject.toml with pytest config and ruff in LINT-ONLY mode. Do not reformat
   existing files.
6. Pin dependencies: generate requirements.lock from the currently working environment;
   leave version ranges in requirements.txt and deploy/requirements-cloud.txt.
7. Add .github/workflows/ci.yml: ubuntu and windows, Python 3.11 and 3.12, install from
   the lockfile, run ruff, pytest, and the smoke test.

Then run /verify and /phase-report. Report any test that fails for reasons other than
the strict xfails, and Python 3.11 compatibility specifically (render.yaml targets 3.11).
```

**Done when:** pytest green locally, strict xfails correspond exactly to Q1–Q5, golden
test passes. CI green after you push to GitHub (your action).

### Phase 2: Correctness and input validation

**Files.** `common/schemas.py`, `cloud_service/main.py`, `agents/store_agent.py`.

```
Phase 2. Fix Q1, Q2, Q3 and Q9 from docs/STATUS.md. Change behaviour only as listed.

- Unknown product_id must produce HTTP 422 naming the unknown ids, never 500.
- Add bounds: sim_day >= 0 with a sane configurable maximum; recent_sales items >= 0 and
  finite, list length capped (propose a number and justify it); products non-empty;
  product ids unique within one payload.
- IMPORTANT: do NOT reject a decreasing sim_day outright. Edge processes restart at
  day 0 during demos, so strict monotonicity would break them. Propose a safe design
  (for example, treating it as a new session) and WAIT for my approval before
  implementing that part.
- Replace datetime.utcnow with timezone-aware datetime.now(timezone.utc) everywhere,
  and check every comparison for naive/aware mixing.
- Remove the xfail markers for the defects you fixed; the tests must now pass.

Run /verify and /phase-report. Golden numbers must be unchanged.
```

**Done when:** Q1–Q3, Q9 tests pass without xfail, golden numbers identical.

### Phase 3: Forecast inference endpoint (FR2.4)

```
Phase 3. Implement the missing original requirement FR2.4: an inference endpoint that
takes recent sales and returns forecasts.

POST /api/v1/forecast with {store_id, product_id, recent_sales, last_date, horizon,
censored_days (optional)} returning dates, forecast values and the model backend used.
Reuse DemandForecaster and the existing censoring correction; do not duplicate logic.
Apply the same validation standards as Phase 2, with horizon bounded 1..30. Add OpenAPI
examples, tests, and a README API-table row.

Test requirement: for identical inputs the endpoint must return exactly the same numbers
as the Store Agent's internal forecast path. Run /verify and /phase-report.
```

### Phase 4: Early provisional deployment

**Objective.** Learn what hosting breaks, while it is cheap. This is explicitly *provisional*:
shared API key, ephemeral state.

**You do:** push to GitHub, create a Render account, deploy the Blueprint from
`deploy/render.yaml`, set `API_KEY`. Then:

```
Phase 4. I have deployed the cloud service at <URL> with API_KEY set. Do not change
production code unless something is broken.
1. Verify /health returns forecaster_trained true. If false, find out why and fix it.
2. Run one edge node against the live URL via .env and confirm a full tick round-trips.
3. Run all three edges and the dashboard against the live URL for 10 simulated days.
4. Test the documented fault tolerance: suspend the service, confirm edges log
   "cloud unreachable" and keep trading, resume, confirm recovery within one tick.
5. Record every surprise (cold-start delay, build problems, Python 3.11 differences).
Write docs/deployment_notes.md. Mark anything you could not verify as NOT VERIFIED.
```

### Phase 5: Persistent cloud state (needs D2, D3)

```
Phase 5. Replace in-memory transfer/state storage with a database. Decision D3 =
<your answer>.

Extract a StateStore interface (Protocol) from cloud_service/state_store.py. Keep the
in-memory implementation as the default for offline evaluation scripts so they stay
fast. Add a SQLAlchemy 2.0 implementation selected by DATABASE_URL, with an initial
Alembic migration. Tables: store_state, transfers, delivery_log (primary key
(transfer_id, store_id)). delivery_log must make "has this store been told?" durable so a
restart can never re-deliver a transfer.

Tests required: transfers and history survive a restart; pop_transfers_for never returns
the same transfer twice to one store even across a restart; two threads calling it
concurrently cannot both receive the same transfer.
If D2 = yes: add POST /api/v1/sales, idempotent upsert keyed (store_id, product_id, date).

Golden numbers must be unchanged. Run /verify and /phase-report.
```

### Phase 6: Security

```
Phase 6. Replace the single shared API key. Details in docs/production/02_security_and_approval.md,
Phase 3 section, but verify them against the code rather than trusting them.

- Per-store keys from STORE_KEY_<id> environment variables; a store's key must be valid
  only for that store's id in the payload (a valid key with a different store_id is 401).
- Separate ADMIN_API_KEY for /coordinate, /reset and any approval endpoints.
- Use secrets.compare_digest. Never log keys.
- CORS origins from an environment allowlist, not "*".
- Request body size limit.
- ENVIRONMENT=production must refuse to start if no keys are configured; local demo mode
  stays open but prints a prominent warning.
- Optional protection of read endpoints, with the dashboard sending a key.

Tests: an auth matrix covering every endpoint x {no key, wrong key, store key, other
store's key, admin key}. Remove the xfails for Q4 and Q5. Run /verify and /phase-report.
```

### Phase 7: Edge resilience and durable ledger (needs D1)

```
Phase 7. Decision D1 = <your answer>. Fix Q13 and Q11.

1. Durable edge ledger: persist LocalInventory (on-hand, shipments, sales window, day
   counter) to a local SQLite file per store, and resume on restart. A restarted edge
   must continue where it stopped, not reset to opening stock.
2. Introduce a SalesSource interface with SimulatedSource (current behaviour) and
   CsvReplaySource (reads data/<file>.csv), selected by config. Real POS integration is
   OUT OF SCOPE; do not build it.
3. Request timeouts from config and retry with exponential backoff plus jitter.
4. If D1 = hybrid: run the existing StoreAgent at the edge with the moving-average
   fallback forecaster; log local alerts; keep operating when the cloud is unreachable.

Tests: kill and restart an edge mid-run and assert state continuity; simulate cloud
outage and assert trading continues. Golden numbers must be unchanged for the offline
evaluation. Run /verify and /phase-report.
```

### Phase 8: Human approval workflow (needs D4)

Specification: `docs/production/02_security_and_approval.md`, Phase 4 section.

```
Phase 8. Decision D4 = <your answer>. Implement the approval lifecycle
PROPOSED -> APPROVED -> DISPATCHED -> RECEIVED, with REJECTED and EXPIRED, behind
policy.require_approval (default false, so evaluation and demos are unchanged).

Requirements: approve and reject endpoints (admin key); 409 if the transfer is not
PROPOSED (prevents double approval); approval after expiry is impossible; only APPROVED
transfers are delivered to edges; decided_by, decided_at and decision_note recorded and
persisted; dashboard approve/reject buttons placed AFTER the explanation text.

Tests: PROPOSED never reaches an edge; approve twice returns 409; expired cannot be
approved; require_approval=false reproduces today's behaviour exactly (golden numbers
unchanged). Run /verify and /phase-report.
```

### Phase 9: Observability and dashboard completion

```
Phase 9.
1. Replace print() in cloud_service, edge_service and agents with the logging module
   (JSON format, configurable level, request ids). Never log credentials.
2. Add GET /api/v1/health/detailed with per-store last-seen age and status
   OK / STALE / MISSING, and last coordination day. Show a red banner on the dashboard
   when any store is stale or missing.
3. Dashboard: handle empty, loading and error states cleanly. Evaluate replacing the
   blocking time.sleep + st.rerun auto-refresh with a non-blocking approach supported by
   the installed Streamlit version; justify the choice.
4. Use the browser tool to run the full system and capture screenshots into
   docs/screenshots/: KPI strip, alerts, inventory table, forecast, an open
   recommendation with explanation, and the stale-store banner.

Run /verify and /phase-report. I will personally inspect every screenshot, so do not
describe a screenshot you did not actually capture.
```

### Phase 10: Final deployment and hardening verification

**You do:** install Docker Desktop (needed for the build check), redeploy to Render with
the Phase 5–6 configuration and a hosted Postgres.

```
Phase 10. Prove the hardened system, not the early one.
1. Build deploy/Dockerfile locally and run it; confirm /health and a full edge round trip.
   If Docker is unavailable say NOT VERIFIED; do not assume.
2. Add docker-compose.yml running cloud, three edges and the dashboard, so Windows users
   need no bash launcher. Verify with `docker compose up`.
3. Against the live deployment: restart the service and prove transfer history survives;
   prove a wrong store key is rejected; prove production mode refuses to start unkeyed.
4. Run a 30-simulated-day soak with three edges; record memory growth and error counts.
5. Update deploy/README.md with the exact steps that worked, including every surprise.
```

### Phase 11: Experiment, re-baseline, documentation, final QA (needs D5)

```
Phase 11.
1. Experiment (D5): pass dow, store_idx and product_idx to LightGBM as categoricals.
   Report validation MAE, the full run_simulation results and the 8-seed robustness
   results, before and after. Recommend ACCEPT or REJECT with numbers. Do not accept it
   unless validation MAE improves and downstream metrics do not degrade.
2. If accepted and approved: update the golden numbers in AGENTS.md and the golden test.
3. Re-run EVERY evaluation (run_simulation, run_experiments, run_ablation,
   run_matcher_comparison, and the Kaggle evaluation if data/kaggle/train.csv exists)
   and update every table in README.md, docs/project_report.md, docs/research_paper.md
   and docs/kaggle_dataset.md so no stale number remains. Grep for old numbers to prove it.
4. Update docs/architecture.md and docs/uml_diagrams.md to match the final code, and
   validate every Mermaid block parses.
5. Run the full final QA gate in docs/ANTIGRAVITY_PLAYBOOK.md section 9, and report each
   item as PASS / FAIL / NOT VERIFIED with evidence.
```

---

## 7. Out of scope, and why

| Item | Reason |
|---|---|
| Real POS integration | Requires a retailer to grant access to their systems. `SalesSource` leaves the seam in place. |
| Real inventory datasets | None are publicly available at useful scale; counterfactual evaluation needs simulated stock regardless |
| Multi-tenant accounts, user management | Not in the original specification |
| Horizontal scaling | In-memory evaluation path and a single-worker free tier; the database phase makes it *possible*, not *done* |

---

## 8. Review protocol (how to report back to me)

After every phase, paste three things:

1. the **/phase-report** output
2. `git diff --stat`
3. the **/verify** table

I review for: scope creep (files changed that the phase didn't need); claims without
command output; any golden-number drift; new placeholders or swallowed exceptions;
tests that were weakened rather than code fixed; and whether `docs/STATUS.md` was updated
honestly. If anything looks wrong I'll tell you exactly what to send back to Antigravity.

---

## 9. Final QA gate: what must be true before anyone says "complete"

Each line needs evidence. Anything unevidenced is reported as NOT VERIFIED, and the
project is not called production-ready while any critical line is open.

**Specification**
- [ ] Every Tier 1 row in `docs/STATUS.md` is IMPLEMENTED with evidence
- [ ] FR2.4 endpoint exists and matches the internal forecast path exactly
- [ ] Cloud runs on a hosted platform and a real edge round trip is recorded

**Correctness and robustness**
- [ ] Zero strict-xfail tests remain; every Q-item is fixed or explicitly accepted
- [ ] Invalid input never yields HTTP 500
- [ ] Edge restart resumes state; cloud restart loses no history and re-delivers nothing

**Security**
- [ ] Auth matrix test passes; production mode refuses to start unkeyed
- [ ] No secrets, `.env` or dataset files in git history (`git log --all -p` checked)
- [ ] CORS restricted; request size limited

**Quality**
- [ ] pytest, ruff and the smoke test green in CI on Linux and Windows
- [ ] Golden numbers match, or a re-baseline was approved and all docs updated
- [ ] Dependencies pinned; clean-checkout install works from the lockfile
- [ ] Docker image builds and runs

**Documentation**
- [ ] README, report, paper, UML and demo script match the final code
- [ ] Screenshots captured from the running system
- [ ] `docs/STATUS.md` is accurate and every row has evidence

**Honest residual risks to state, not hide:** free-tier hosting sleeps and is not
production hosting; the system is validated at 3 stores and 15 products; real-data results
rest on one dataset with simulated inventory; the benefit is conditional on cross-store
demand independence, measured on one dataset only.
