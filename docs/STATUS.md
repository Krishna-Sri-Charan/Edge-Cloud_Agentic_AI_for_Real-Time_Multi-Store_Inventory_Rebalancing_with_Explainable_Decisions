# Project status and requirement traceability

Single source of truth for "what is actually done". Statuses are **IMPLEMENTED**,
**PARTIAL**, **MISSING** or **UNVERIFIED**. A row may only become IMPLEMENTED with
evidence (a command and its result). Baseline below was set by the architect's audit;
the first `/audit` run in Antigravity must independently confirm or correct every row.

## A. Original specification

| ID | Requirement | Status | Evidence / gap |
|---|---|---|---|
| FR1.1 | At least 3 stores, 10–20 products | IMPLEMENTED | 3 stores, 15 products in `configs/config.yaml` |
| FR1.2 | Seasonality, spikes, per-store/product baselines | IMPLEMENTED | `simulation/demand_model.py`; weekday pattern verified in `generate_data` output |
| FR1.3 | Inventory per store and product | IMPLEMENTED | `edge_service/local_state.py` |
| FR1.4 | API to push new sales events edge → cloud | IMPLEMENTED | `POST /api/v1/sales` (D2) performs idempotent batch upsert into `sales_events` keyed by `(store_id, product_id, sale_date)` with Phase 2 validation and per-store `STORE_KEY_<id>` auth (`require_store_for_body`); verified in `tests/test_sales_api.py` and `tests/test_security.py`. Live edge still uses `POST /api/v1/state` heartbeats |
| FR1.5 | API to fetch inventory and recommendations | IMPLEMENTED | `/api/v1/inventory`, `/recommendations`, `/snapshot` |
| FR2.1 | Gradient-boosted forecaster | IMPLEMENTED | LightGBM, MAE 5.327 vs 5.547 moving average |
| FR2.2 | Features incl. store/product one-hot or embeddings | PARTIAL | 19 features, but store/product indices enter as numbers; `CATEGORICAL_COLUMNS` declared, never used. Decision D5 |
| FR2.3 | Training script | IMPLEMENTED | `ml_models/train_forecaster.py` |
| FR2.4 | Inference endpoint: takes recent sales, returns forecasts | IMPLEMENTED | `POST /api/v1/forecast` reuses `StoreAgent.forecast_sales` (`decensor_sales` + `DemandForecaster`); exact match with internal forecast path verified in `tests/test_forecast_api.py` (`94 passed, 3 xfailed`; live probe `200 OK`, backend `lightgbm`) |
| FR3.1 | Store Agent per store | IMPLEMENTED | Hybrid architecture (D1): cloud runs `StoreAgent` with LightGBM for coordination; live edge (`edge_service/main.py`) runs `StoreAgent` every tick with `moving-average-fallback` forecaster for local alerts and offline visibility; verified in `tests/test_edge_resilience.py` |
| FR3.2 | Days of cover, shortage flag, excess flag | IMPLEMENTED | `agents/store_agent.py` |
| FR3.3 | Store Agent sends compact summary to coordinator | PARTIAL | Edge computes local fallback `StoreAgent` metrics/alerts every tick (D1) while continuing to send raw `StoreStateUpdate` so cloud recomputes authoritative LightGBM metrics |
| FR3.4 | Coordinator matches donors and receivers | IMPLEMENTED | `agents/coordinator_agent.py` (greedy and LP) |
| FR3.5 | Quantities from stock, horizon demand, safety stock, cost | IMPLEMENTED | Cost-benefit gate; verified in evaluation |
| FR3.6 | Output with from/to/product/qty/reason codes | IMPLEMENTED | `TransferRecommendation` |
| FR4.1 | Human-readable explanations per transfer | IMPLEMENTED | `agents/explainer.py` |
| FR4.2 | Model feature importance | PARTIAL | Global gain importance only; no per-prediction attribution. Acceptable under "and/or" |
| FR5.1 | Edge service as separate Python process | IMPLEMENTED | `edge_service/main.py` |
| FR5.2 | Edge applies received transfers to local inventory | IMPLEMENTED | `EdgeNode.apply_transfers` |
| FR5.3 | Cloud hosted on a free-tier platform | IMPLEMENTED | Render free tier (`https://inventory-rebalancing-cloud.onrender.com`, Singapore) connected to Neon Singapore PostgreSQL (`aws-ap-southeast-1`, Gate B TLS approximately `0.47 s`, PG `18.7`, Gate C `0002_transfer_approval`, Gate E detailed health ~`0.58 s` / `database_ok: true`). Previously confirmed live deployment was `050503a` (user-confirmed); `fd239a9` was subsequently pushed to `phase-1-test-foundation` and automatically deployed to Render (no separate manual runtime/API verification of `fd239a9` was performed). Evidence in `docs/deployment_runbook.md` (Phase 4 historical record in `docs/deployment_notes.md`) |
| FR5.4 | Configurable cloud URL | IMPLEMENTED | `CLOUD_URL` in `.env` |
| FR6.1 | Dashboard: inventory, forecast, alerts, transfers, explanations | IMPLEMENTED | Streamlit (`dashboard/app.py` + `dashboard/approval_client.py`); Phase 8/9 human approval cards, explanation-first ordering, secret redaction, timeout/error classification, Phase 10 stale/missing-store banner & DB health indicator, Phase 12B Gate F fixes (PR #11 `bf42c0f`: dark-theme status contrast, history-filter auto-selection, same-tier explainer wording, column widths), plus shortage-alert fallback correction (`fd239a9`: distinguishes `SHORTAGE`, partial reporting, `LOW`, and healthy/excess states). Verified in `tests/test_dashboard_approval.py`, `tests/test_observability.py`, and Gate F isolated local browser QA (`1440×900`, `1024×768`, `390×844`) |
| FR6.2 | Auto-refresh | IMPLEMENTED | Non-blocking `st.fragment(run_every=interval)` sidebar toggle (Phase 9) |
| FR7.1 | Baseline vs proposed evaluation with metrics and plots | IMPLEMENTED | `run_simulation.py`; results reproduced on Linux and Windows |
| FR7.2 | Robustness / ablation | IMPLEMENTED | `run_experiments.py`, `run_ablation.py`, `run_matcher_comparison.py` |
| NFR1 | Python 3.10+, CPU only | IMPLEMENTED | Run on 3.12 and 3.13 |
| NFR2 | Folder structure, README, requirements, `.env.example`, sample configs | IMPLEMENTED | Present |
| DEL1 | Dashboard screenshots | IMPLEMENTED | Six genuine redacted screenshots from isolated local `-RequireApproval` QA under `docs/screenshots/` (`01_overview_healthy.png` … `06_auth_error_redacted.png`); indexed in `docs/deployment_runbook.md` |
| DEL2 | Related-work notes (InvAgent etc.) | IMPLEMENTED | `docs/related_work.md`; four citations checked against arXiv |

## B. Quality gaps found by the architect's audit

| ID | Severity | Finding | Evidence |
|---|---|---|---|
| Q1 | High | **Resolved (Phase 2):** Unknown `product_id` in `POST /api/v1/state` (and `evaluate_store`) returns HTTP 422 naming the unknown IDs before mutating `StateStore`; `StoreAgent.evaluate_product` validates `product_id` before forecasting | `cloud_service/main.py`, `agents/store_agent.py`, `tests/test_known_defects.py`, `tests/test_validation.py` |
| Q2 | High | **Resolved (Phase 2):** `sim_day >= 0` enforced in `StoreStateUpdate` and `sim_day <= cloud.max_sim_day` (default `3650`, configurable in `configs/config.yaml`) enforced in `cloud_service/main.py`. Decreasing `sim_day` behavior intentionally left unchanged pending human approval of design proposal | `common/schemas.py`, `common/config.py`, `configs/config.yaml`, `cloud_service/main.py`, `tests/test_validation.py` |
| Q3 | Medium | **Resolved (Phase 2):** `recent_sales` values must be finite and `>= 0` (including custom `RequestValidationError` handler sanitizing `NaN`/`Infinity` so HTTP 422 never 500s), length capped at `MAX_RECENT_SALES_LENGTH = 365`, `products` non-empty, and `product_id`s unique within a payload | `common/schemas.py`, `cloud_service/main.py`, `tests/test_known_defects.py`, `tests/test_validation.py` |
| Q4 | Medium | **Resolved (Phase 6):** Replaced wildcard CORS (`*`) with validated `CORS_ORIGINS` allowlist (`common/config.py`, `cloud_service/main.py`); dev default `http://localhost:8501,http://127.0.0.1:8501`, prod empty allowlist unless configured, `*` rejected everywhere; `test_q4_cors_rejects_arbitrary_origin` passes without xfail | `common/config.py`, `cloud_service/main.py`, `tests/test_known_defects.py`, `tests/test_security.py` |
| Q5 | Medium | **Resolved (Phase 6):** Replaced shared `API_KEY` with per-store `STORE_KEY_<id>` and separate `ADMIN_API_KEY` using constant-time UTF-8 `secrets.compare_digest`; `/coordinate` and `/reset` fail closed (HTTP `503`) when `ADMIN_API_KEY` is unset; `ENVIRONMENT=production` refuses startup without all store keys and `ADMIN_API_KEY`; pure ASGI request-body size limit returns HTTP `413`; both Q5 strict xfails removed and passing | `cloud_service/security.py`, `cloud_service/main.py`, `common/config.py`, `tests/test_security.py`, `tests/test_known_defects.py` |
| Q6 | Medium | **Resolved (Phase 1):** Automated pytest suite (`40 passed, 10 xfailed`), FastAPI API tests, slow golden regression test, Ruff lint-only config, and multi-OS CI workflow added | `tests/`, `pyproject.toml`, `.github/workflows/ci.yml` |
| Q7 | Medium | **Resolved (Phase 1):** Dependencies pinned in `requirements.lock` (65 packages, Python 3.11 & 3.12 compatible); ranges preserved in `requirements.txt` and `deploy/requirements-cloud.txt` | `requirements.lock` (`pip check` passes) |
| Q8 | Medium | **Resolved (Phase 5 / Gate B–E):** `StateStoreProtocol` extracted; `SqlStateStore` (SQLAlchemy 2.0 Core + Alembic `0001_initial_cloud_state` → `0002_transfer_approval`) persists `cloud_runtime`, `store_state`, `store_metrics`, `transfers` (monotonic `seq`), `delivery_log` PK `(transfer_id, store_id)`, `coordination_runs`, and `sales_events` via `DATABASE_URL` (`InMemoryStateStore` remains default when unset). Verified on SQLite (`tests/test_state_store_persistence.py`, `tests/test_api.py`), CI PostgreSQL 16 (`.github/workflows/ci.yml`), and live Neon Singapore PostgreSQL `18.7` (Gate B TLS ~`0.47 s`, Gate C manual migration `0002_transfer_approval`, Gate E detailed health ~`0.58 s` with healthy DB backend) | `cloud_service/db.py`, `cloud_service/state_store.py`, `cloud_service/main.py`, `alembic/`, `docs/deployment_runbook.md` |
| Q9 | Low | **Resolved (Phase 2):** Replaced all 6 `datetime.utcnow()` calls with shared timezone-aware `utc_now()` (`datetime.now(timezone.utc)`); verified `/health` uptime subtraction and default timestamps are all UTC-aware with zero `utcnow` deprecation warnings | `common/schemas.py`, `cloud_service/state_store.py`, `cloud_service/main.py`, `tests/test_validation.py` |
| Q10 | Low | **Resolved (Phase 10):** Added stdlib-only structured logging (`common/logging_config.py`: JSON default in production / text in dev, `LOG_LEVEL`, `LOG_FORMAT`, secret redaction filter, `X-Request-ID` contextvar & ASGI middleware in `cloud_service/main.py`) and replaced all 43 runtime `print()` calls in `edge_service/main.py`, `edge_service/sources.py`, `agents/coordinator_agent.py`, and `ml_models/forecaster.py`; added admin-protected `GET /api/v1/health/detailed` (`OK \| STALE \| MISSING` per store, `last_coordination_day`, DB ping, pending approvals) and dashboard stale/missing-store banner | `common/logging_config.py`, `cloud_service/main.py`, `cloud_service/state_store.py`, `edge_service/`, `agents/coordinator_agent.py`, `ml_models/forecaster.py`, `dashboard/`, `tests/test_observability.py` |
| Q11 | Low | **Resolved (Phase 7):** Added `SalesSource` Protocol (`SimulatedSource`, `CsvReplaySource`) in `edge_service/sources.py`, selected via `edge.sales_source` / `--replay-csv` and clipping negative returns to 0; real POS integration remains out of scope. Verified in `tests/test_edge_resilience.py` | `edge_service/sources.py`, `edge_service/main.py`, `tests/test_edge_resilience.py` |
| Q13 | High | **Resolved (Phase 7):** Added durable per-store stdlib `sqlite3` ledger `EdgeLedgerStore` (`WAL`, `synchronous=FULL`, `PRAGMA quick_check`, `PRAGMA user_version = 1`, store-ID check, fail-loud corruption handling, atomic `BEGIN IMMEDIATE` tick/transfer commits, `applied_transfers` idempotency, and `outbox_events` replay queue for receipt confirmations & offline `POST /api/v1/sales` batches). In-process & subprocess restart recovery, rollback, corruption, offline outage/reconnection, retry/backoff, and multi-store isolation verified in `tests/test_edge_ledger.py` and `tests/test_edge_resilience.py` | `edge_service/ledger_store.py`, `edge_service/local_state.py`, `edge_service/main.py`, `tests/test_edge_ledger.py`, `tests/test_edge_resilience.py` |
| Q12 | Info | **Partial (Phase 11–15B):** Production Neon Singapore PostgreSQL (`aws-ap-southeast-1`, direct SSL, migrated manually to `0007_transfer_check_constraints` in Phase 13C) and separate staging Neon/Render environment (`inventory-rebalancing-staging` / `inventory-rebalancing-cloud-staging`, `configs/config.staging.yaml`, `require_approval=true`, all 10 Phase 15B scenarios passed 2026-12-27). Gate F local browser QA and `DEL1` screenshots complete (`docs/screenshots/`); Gate G 30-day soak **PASSED WITH EXCEPTION** (RSS growth `< 25%` `NOT VERIFIED`, `RSS_SAMPLES=0`). Live production Render config/DB was **not** reverified in Phase 15C. **Pending:** idle cold-start benchmark, RSS soak measurement, and formal production sign-off | `configs/config.staging.yaml`, `docs/deployment_runbook.md`, `docs/screenshots/`, `docs/deployment_notes.md`, `.github/workflows/ci.yml` |

## C. Phase progress

| Phase | Title | Tier | Status |
|---|---|---|---|
| 0 | Baseline and guardrails | 1 | done (`docs/baseline_pip_freeze.txt`, `/audit`) |
| 1 | Test foundation, CI, dependency pinning | 1 | done (`40 passed, 10 xfailed`; `33 passed, 0 failed`; `ruff check .` passed) |
| 2 | Correctness and input validation | 1 | done — awaiting decreasing-`sim_day` approval (`62 passed, 3 xfailed` non-slow + golden test exact match; `33 passed, 0 failed`; `ruff check .` passed) |
| 3 | Specification gap closure (forecast endpoint) | 1 | done (`94 passed, 3 xfailed`; `33 passed, 0 failed`; `ruff check .` passed; golden exact match) |
| 4 | Early provisional deployment | 1 | done — provisional (`docs/deployment_notes.md`; `33 passed, 0 failed`; `93 passed, 3 xfailed`; golden `1 passed`; Ruff clean; local `/health` `forecaster_trained: true`; retrain command skipped to preserve pre-existing `forecaster_meta.json` edit) |
| 5 | Persistent cloud state (and sales endpoint if D2 = yes) | 2 | done — SQLite verified; live PostgreSQL `NOT VERIFIED` (`107 passed, 1 skipped, 3 xfailed`; golden `1 passed`; `33 passed, 0 failed`; `ruff check .` passed; `pip check` clean) |
| 6 | Security | 2 | done — local verified; Render redeploy/Docker/CI `NOT VERIFIED` (`146 passed, 1 skipped, 0 xfailed` non-slow; golden `1 passed`; `33 passed, 0 failed`; `ruff check .` passed; `pip check` clean) |
| 7 | Edge resilience, durable edge ledger, architecture alignment | 2 | done — local verified; live Render outage/redeploy `NOT VERIFIED` (`165 passed, 0 failed, 1 skipped, 1 deselected` non-slow; golden `1 passed`; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed; `pip check` clean) |
| 8 | Human approval workflow (if D4 = yes) | 2 | done — local SQLite verified; live PostgreSQL/Render/Streamlit UI click-through `NOT VERIFIED` (`174 passed, 0 failed, 1 skipped, 1 deselected` non-slow; golden `1 passed`; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed; `pip check` clean) |
| 9 | Dashboard approval workflow and integration hardening | 2 | done — squash-merged PR #7 (`629eba6`); local verified; live browser/PostgreSQL/Render `NOT VERIFIED` (`183 passed, 0 failed, 1 skipped, 1 deselected` non-slow; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed) |
| 10 | Observability, health monitoring, and operational readiness | 2 | done — squash-merged PR #8 (`ce05448`); local verified; live PostgreSQL/Render/Docker/browser QA/soak `NOT VERIFIED` (`191 passed, 0 failed, 1 skipped, 1 deselected` non-slow; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed) |
| 11 | Reliability, CI PostgreSQL/Docker verification, and cross-tier traceability | 2 | done — squash-merged PR #9 (`2815164`); local post-merge verified (`193 passed, 0 failed, 2 skipped, 1 deselected` non-slow; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed) and all 6 GitHub Actions jobs `success` (run `51419746301`, incl. `postgres-integration` & `docker-smoke`) |
| 12A | Local Windows demo launcher, soak harness, runbook, and config hygiene | 2 | done — squash-merged PR #10 (`3fed470`); local verified (`scripts/run_local_demo.ps1` PS 5.1 AST OK; `scripts/run_soak_test.py` 8-day bounded smoke passed; `196 passed, 0 failed, 2 skipped, 1 deselected` non-slow; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed) |
| 12B | Live Render/PostgreSQL cutover, browser QA (`DEL1`), full 30-day soak, final QA | 1 | partial — Gates A–F **PASSED**, Gate G **PASSED WITH EXCEPTION** (RSS `< 25%` `NOT VERIFIED`, `RSS_SAMPLES=0`), Gate H docs merged (PR #12 `050503a`). Historical PR #11 squash-merge (`bf42c0f048c731a3bbb23bb8dc948bdc0c0272e6`): Ruff passed; `199 passed, 2 skipped, 1 deselected`; smoke `33 passed`; 45-day golden metrics matched exactly. At the time Gate H documentation was finalized, Render was deployed on `3fed470` (prior to later `050503a` / `fd239a9` updates) |
| 12B follow-up | Dashboard shortage-alert fallback and pytest `.env` isolation | 1 | done — committed directly to `phase-1-test-foundation` as `fd239a9a456e7bd6d2c3ef8054d2c958d8e6786d` (`fd239a9`; local/remote SHA parity verified). Dashboard Alerts fallback (`dashboard/app.py`, `dashboard/approval_client.py`) now distinguishes `SHORTAGE`, partial reporting, `LOW`, and healthy/excess states. Pytest `.env` isolation (`tests/conftest.py`) prevents local `.env` values from leaking into tests (`.env` untouched). Local validation: Ruff passed; non-slow pytest `200 passed, 2 skipped, 1 deselected`. GitHub Actions run `51770473473`: completed successfully, all 6 jobs passed (Windows Python 3.11/3.12, Ubuntu Python 3.11/3.12, Docker smoke, PostgreSQL integration). Overall Phase 12B remains `partial`; RSS memory-growth verification remains `NOT VERIFIED`. `fd239a9` was pushed to `phase-1-test-foundation` and automatically deployed to Render; no separate manual runtime/API verification was performed |
| 13B | Durable two-phase transfer accounting, exact-day coordination, delivery acks & offers | 2 | done — squash-merged into `phase-1-test-foundation` via PR #13 (`237811c402fef871519d5808a4af385e306db841` / `237811c4`). Added Alembic migrations `0003_transfer_dispatch_accounting` (nullable `shipped_qty`, `dispatched_at`, `received_qty`, `received_at`; `CANCELLED` status), `0004_store_metrics_by_day`, `0005_delivery_acknowledgements`, and `0006_delivery_offers`; two-phase cloud state machine with over-receipt reconciliation; donor/receiver auth separation; edge atomic `DISPATCH_CONFIRM` outbox and strict ack validation; and exact-day snapshot coordination. Legacy historical cloud rows retained with `NULL` accounting fields (no backfill) |
| 13C | Accounting KPIs, outbox v3 retry/quarantine, F-04/F-06 DB guards, PG16 CI verification & Neon `0007` | 2 | done — squash-merged via PR #13 (`237811c4`); docs closeout merged via PR #14 (`3a6fa67`); GitHub Actions run `51844322839` passed all 6 jobs (incl. `postgres-integration` on 4 isolated DBs, 6 PG tests, 0 skips). Added physical-accounting KPIs, edge SQLite `SCHEMA_VERSION = 3` retry/backoff/quarantine (`outbox_events`), fail-closed `0003` downgrade guard (F-06), `0007_transfer_check_constraints` (10 validated `CHECK` constraints, F-04), and PostgreSQL `alembic_version.version_num` `VARCHAR(64)` widening (`alembic/env.py`). Production Neon migrated manually (`DB_AUTO_MIGRATE=false`) to `0007_transfer_check_constraints` (`version_num VARCHAR(64)`, 10 validated constraints, all 3 required tables present). Render public & authenticated detailed health checks passed (`stores[].status=STALE` expected while edge agents remain frozen). **Production transfers remain FROZEN** |
| 14B | Offline edge SQLite backup & archive verification (2026-12-26) | 2 | done — consistent SQLite online-backup snapshots and raw `.db`/`-wal`/`-shm` sidecars archived outside OneDrive at `C:\EdgeCloud-Backups\Phase14B-20261226` with SHA-256 verification (`SHA256SUMS.txt`, `verification_report.md`). Read-only checks confirmed `integrity_check=ok`, `foreign_key_check=[]`, `user_version=1`, `sim_day=13`, quoted `"current_date"='2025-07-12'`, and `70` `applied_transfers` rows (`S1=18`, `S2=36`, `S3=16`; `39` distinct transfer IDs). *(Note: `verification_report.md` accidentally printed the unquoted SQLite keyword `current_date`; the actual `"current_date"` column was separately verified read-only as `'2025-07-12'` on all 3 snapshots.)* |
| 14C | Edge SQLite `v1 → v3` rehearsal & controlled upgrade (2026-12-26) | 2 | done — disposable rehearsal passed at `C:\EdgeCloud-Backups\Phase14C-Rehearsal-20261226` (`rehearsal_report.md`), then original `data/edge_S1.db`, `data/edge_S2.db`, and `data/edge_S3.db` were upgraded sequentially from `user_version=1` to `user_version=3` with exact row equality across all 6 tables (`70` `applied_transfers` / `39` distinct IDs), `DISPATCH_CONFIRM` CHECK constraint, v3 retry columns, and `ix_outbox_eligible`. Phase 14B archive re-verified unchanged |
| 14D | Edge startup-safety hardening (2026-12-26) | 2 | done — squash-merged via PR #15 (`5e3324e961d4984f3dfadad953b8109905d5502e` / `5e3324e`). Required explicit positive `--days`, required `--confirm-reset-ledger` before ledger reset, made edge `.env` loading opt-in (`--load-dotenv` / `load_dotenv=False`), and set dashboard `cloud_base_url(cfg, load_dotenv=True)`. Prior recorded validation: `ruff check .` passed; `pytest -m "not slow" -q` `279 passed, 6 skipped, 1 deselected, 3 warnings`; `scripts/smoke_test.py` `33 passed, 0 failed` |
| 14E | Fresh isolated three-store simulations (2026-12-26) | 2 | done — executed outside OneDrive: 1-day offline initialization (`C:\EdgeCloud-Simulations\Phase14E-ThreeStore-20261226`, preserved with 1 `SALES_BATCH` outbox row per store) and coordinated 15-day local SQLite simulation (`C:\EdgeCloud-Simulations\Phase14E-Coordinated15D-20261226`, independently audited: `19/19` exact `S3→S1` transfers / `966` units `RECEIVED`, `38/38` offers/acks, `122/122` HTTP `200`, `0` errors/warnings/secrets; uncheckpointed `4.1 MB` WAL noted from shutdown) |
| 15B | Isolated staging approval config & 10-scenario validation (2026-12-27) | 2 | done (staging only; **production NOT approved**) — PR #16 (`4159e19f2696127a47ee5da941e6a047c6f015ed` / `4159e19`) added `configs/config.staging.yaml` (`policy.require_approval: true`, `approval_expiry_days: 2`; exact 1-line diff vs `configs/config.yaml`). Validated on isolated Neon project `inventory-rebalancing-staging` (`0007_transfer_check_constraints`, not a branch with production history) and Render staging service `inventory-rebalancing-cloud-staging` (`DB_AUTO_MIGRATE=false`), plus local disposable SQLite ledgers for Scenarios 8/9. All 10 scenarios **PASS** (see Section E); **engineering/staging validation does not prove physical stock movement or authorize production cutover** |

Tier 1 = needed to satisfy the original specification and the project title.
Tier 2 = production hardening beyond the original specification.

## D. Stage 2B historical simulation closeout

- **Classification (verified + owner-attested):**
  - Phase 13C-37A provenance review verdict: **`SIMULATION-ONLY SUPPORTED`** (`configs/config.yaml` synthetic calendar `2025-07-12`, `SimulatedSource`, no ERP/WMS/POS/carrier integrations).
  - **Owner attestation:** Nobody executed real-world physical stock movements based on Stage 2B recommendations.
  - Stage 2B is classified as a **completed synthetic software simulation with documented pre-Phase 13B/13C accounting defects** — not a real-world inventory loss. Software records do not constitute verified physical movements.
- **Frozen cloud baseline (Neon, `0007_transfer_check_constraints`, `DB_AUTO_MIGRATE=false`):**
  - `39` unique transfer rows (`2,112` recommended units): **`31 RECEIVED`**, **`8 DISPATCHED`**.
  - Historical `shipped_qty`, `dispatched_at`, `received_qty`, and `received_at` remain **`NULL`** for all `39` rows.
  - `delivery_log`: `70` legacy rows (software delivery log only; does not prove physical deliveries). `delivery_acknowledgements`: `0`. `delivery_offers`: `0`. `store_metrics_by_day`: `0`.
  - Render public `/health` and authenticated `/api/v1/health/detailed` passed; `STALE` store status reflects frozen edge agents (not a migration or app failure).
- **Historical transfer reconciliation categories (all preserved unchanged):**
  - `22` matched `OUT`/`IN` pairs (`13 S3→S2`, `9 S1→S2`): **`1,001` units** (cloud `RECEIVED`).
  - `9` `S1→S2` quantity mismatches (`OUT=0`, `IN=recommended_qty`): **`612` units** (cloud `RECEIVED`; matches pre-13B software clamping/uncapped-excess defect documented in `docs/deployment_notes.md`, not real-world inventory loss).
  - `7` positive `OUT`-only transfers without receiver `IN` (`5 S2→S1`, `2 S3→S1`): **`454` units** (cloud `DISPATCHED`).
  - `1` zero-actual `OUT`-only transfer (`167be9ad28`, `S3→S1`, recommended `45`, actual `0`): cloud `DISPATCHED` (pre-13B lacked `CANCELLED`).
- **Software-ledger integrity vs. physical reconciliation:** Exact ID/row parity exists between cloud and edge software ledgers (`39` unique IDs, `70` rows), but physical inventory reconciliation was not performed and is not claimed.
- **Edge SQLite status & completed backup archive:**
  - Consistent offline backups of `data/edge_S1.db`, `data/edge_S2.db`, and `data/edge_S3.db` (plus raw `.db`/`-wal`/`-shm` sidecars) were **completed and SHA-256 verified** outside OneDrive at `C:\EdgeCloud-Backups\Phase14B-20261226` (Phase 14B, 2026-12-26).
  - Following a passing disposable rehearsal (`C:\EdgeCloud-Backups\Phase14C-Rehearsal-20261226`), the three original edge databases were upgraded sequentially from `user_version = 1` to **`user_version = 3`** with exact row equality across all 6 tables (`70` `applied_transfers` rows / `39` distinct transfer IDs; Phase 14C, 2026-12-26).
  - Neon backup branch **`pre-13c-migration-backup`** exists (parent: production) — retain untouched.
  - Retain the Phase 13C-36C reconciliation memo, Phase 13C-37A provenance report, Phase 14B archive, and Phase 14C rehearsal report.
- **Operational boundary:** Production transfers remain **FROZEN** and **NOT APPROVED** for unfreeze or cutover pending formal accounting disposition and explicit owner sign-off. Live production Render configuration and database state were **not** reverified in Phase 15C.

## E. Phase 15B isolated staging validation (2026-12-27)

> **Scope boundary:** All Phase 15B runs used synthetic inputs against the isolated staging Neon database (`inventory-rebalancing-staging`) and Render staging service (`inventory-rebalancing-cloud-staging`), plus disposable local SQLite ledgers outside OneDrive (`C:\EdgeCloud-Simulations\`). **Passing staging validation does not prove real-world physical stock movement and does not authorize production unfreeze or cutover.**

### Scenario outcomes (10/10 PASS)

| Scenario | Transfer / Scope | Outcome & Key Evidence |
|---|---|---|
| **1 — Full dispatch & receipt** | `250f9fb708` (Day 1, `S3→S1`, `P01`) | `5/5 PASS`; `PROPOSED → APPROVED → DISPATCHED → RECEIVED`, rec `80`, ship `80`, recv `80`, `reconciliation_discrepancy=false`, `discrepancy_qty=0`, both acks `200` |
| **2 — Partial dispatch** | `3617fdae4f` (Day 1, `S3→S1`, `P02`) | `8/8 PASS`; over-dispatch `81` rejected `422`; `RECEIVED`, rec `80`, ship `40`, recv `40`, `discrepancy_qty=0`, `dispatch_shortfall_units=40` |
| **3 — Zero dispatch / `CANCELLED`** | `35d68ae278` (Day 1, `S3→S1`, `P03`) | `8/8 PASS`; `CANCELLED`, ship `0`, recv `null`; receiver not offered; receipt `409`; exact `0` replay `200`; conflicting `1` replay `409` |
| **4 — Short receipt** | `5631605aee` (Day 5, `S3→S1`, `P05`) | `7/7 PASS`; omitted `received_qty` rejected `422` (no mutation); `RECEIVED`, ship `80`, recv `65`, `reconciliation_discrepancy=true`, `discrepancy_qty=-15` |
| **5 — Over-receipt discrepancy** | `65e5557365` (Day 5, `S3→S1`, `P06`) | `8/8 PASS`; **HTTP `200`** (owner-approved policy), `RECEIVED`, ship `80`, recv `85`, `reconciliation_discrepancy=true`, `discrepancy_qty=+5`; exact replay `200` (same `received_at`); conflict `80` replay `409` |
| **6 — Approval expiry boundary** | `08f8d8990d` (Day 1, `S3→S1`, `P04`, `expires_after_day=3`) | `7/7 PASS`; remained `PROPOSED` on Days 2 and 3; transitioned to `EXPIRED` on Day 4; `/approve` rejected `409` |
| **7A — Edge ledger restart recovery (staging-paired)** | `250f9fb708` (`edge_S1_restart_7a.db`) | `2/2 PASS`; restored `sim_day=0`, inventory, `in_transit=80`, `_has_applied_transfer=true`; replay caused zero double-apply |
| **7B — Cloud DB persistence across Render restart** | Render manual restart | **PASS**; `uptime_seconds` reset **`1013.4 → 136.0`** (`req=08353a27899a45578297e772614b228e`), proving new process start; Day-4 authenticated preflight in Phase 15B-3E verified `postgresql` healthy, `require_approval=true`, `approval_expiry_days=2`, exact 4 Day-4 transfers & KPIs preserved |
| **8 — Edge restart recovery (local pending outbox)** | `edge_S1_restart.db` (Phase 15B-3A) | `5/5 PASS`; `sim_day=1`, inventory (`P01=136`, `P02=118`), `applied_transfers` (`T8-OUT-001`, `T8-IN-001`), and pending `dispatch:T8-OUT-001` survived cleanly; replay caused zero double-debit/double-credit |
| **9 — Outbox retry & quarantine (local loopback mock)** | Phase 15B-3A disposable ledgers | `17/17 PASS` (`ruff` passed; focused pytest `37 passed, 1 warning`); `503`/network stop tick, `401` `auth_failure` stops tick & quarantines at attempt `8` (`30, 60, 120, 240, 480, 960, 1800s`), `409` continues, `404` on `DISPATCH_CONFIRM` continues, `400` immediate `permanent_http` quarantine & continues, valid events behind quarantine flush, `requeue_outbox_event()` resets and flushes |
| **10 — Multi-store exact-day accounting** | `c8a3f0bf5f` (Day 6, `S3→S1`, `P07`) & `ec52268ae4` (Day 6, `S2→S3`, `P08`) | `15/15 PASS`; duplicate `S1` Day-6 heartbeat created `0` extras; 3-way reconciliation verified across staging cloud + 3 disposable SQLite ledgers (`edge_S1_s10.db`, `edge_S2_s10.db`, `edge_S3_s10.db`): **`P07 = 80` units**, **`P08 = 60` units**, zero duplicate/unmatched rows |

- **Evidence files (outside repository):**
  - Phase 15B-3A: `C:\EdgeCloud-Simulations\Phase15B-3A-Local-20261227-pass\phase15b3a_evidence.json`
  - Phase 15B-3C-R2: `C:\EdgeCloud-Simulations\Phase15B-3C-Staging-20261227-R2\phase15b3c_evidence.json` (`56` HTTP reqs: `52×200`, `3×409`, `1×422`; `40/40` recorded assertions PASS)
  - Phase 15B-3E: `C:\EdgeCloud-Simulations\Phase15B-3E-Staging-20261227\phase15b3e_evidence.json` (`54` HTTP reqs: `52×200`, `1×409`, `1×422`; `42/42` assertions PASS)

### Final staging Day-6 KPI values (exact)
- `sim_day`: `6`
- `transfers_recommended`: `8`
- `transfers_approved`: `6`
- `units_transferred`: `480`
- `units_shipped`: `420`
- `units_received`: `410`
- `dispatch_shortfall_units`: `140`
- `receipt_discrepancy_units`: `20`
- `transfers_cancelled`: `1`
- `transfers_expired`: `1`
- `transfers_proposed`: `0`
- `pending_delivery_acks_count`: `0`

### Disposable Scenario 10 local outbox note
- Two queued local `DISPATCH_CONFIRM` events remain inside disposable Scenario 10 SQLite ledgers:
  - `edge_S2_s10.db`: `dedupe_key='dispatch:ec52268ae4'`, `attempts=0`, `quarantined_at=None`
  - `edge_S3_s10.db`: `dedupe_key='dispatch:c8a3f0bf5f'`, `attempts=0`, `quarantined_at=None`
  - `edge_S1_s10.db`: empty outbox (`[]`)
- These are **expected local test artifacts** produced because `EdgeNode.apply_transfers()` was invoked locally with `pending_deliveries=[]` after the corresponding cloud `/dispatched` and `/received` requests had already completed (`RECEIVED`, `pending_delivery_acks_count=0`). They are **not** production records and **not** failed cloud transfers.

## F. Open exceptions & deferred items
- **Gate G RSS memory growth (`< 25%`):** **`NOT VERIFIED`** (`RSS_SAMPLES=0`).
- **Idle cold-start latency benchmark:** **Outstanding** (post-restart probe uptimes are not idle cold-start measurements).
- **Donor `on_hand` cap (`D2`):** **Intentionally deferred** to preserve the golden regression baseline; requires a separate approved phase and re-baseline.
- **Production approval / cutover:** **NOT APPROVED.** Production `configs/config.yaml` retains `require_approval: false` (golden baseline) and live production Render configuration/DB state was **not** reverified in Phase 15C.
