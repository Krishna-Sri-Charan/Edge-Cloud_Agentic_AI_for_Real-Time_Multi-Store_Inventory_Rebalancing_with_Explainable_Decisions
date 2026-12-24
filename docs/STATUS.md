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
| FR5.3 | Cloud hosted on a free-tier platform | IMPLEMENTED | Provisional native Python deployment live on Render free tier (`https://inventory-rebalancing-cloud.onrender.com`): `GET /health` `200 OK` (`forecaster_trained=true`), unauthenticated `POST /api/v1/forecast` `401`, 10-day concurrent `S1`/`S2`/`S3` run + dashboard connected via `GET /api/v1/snapshot`, `S1` 100-day outage/resume (`offline_ticks=36`, final health `sim_day=100`, `stores_reporting={S1}`, `forecaster_trained=True`). Evidence & `NOT VERIFIED` items in `docs/deployment_notes.md`; hardening/Docker in Phases 5, 6, 10 |
| FR5.4 | Configurable cloud URL | IMPLEMENTED | `CLOUD_URL` in `.env` |
| FR6.1 | Dashboard: inventory, forecast, alerts, transfers, explanations | IMPLEMENTED | Streamlit (`dashboard/app.py` + `dashboard/approval_client.py`); includes Phase 8/9 human approval cards, explanation-first ordering, secret redaction, timeout/error classification, Phase 10 stale/missing-store banner & DB health indicator (`tests/test_dashboard_approval.py`, `tests/test_observability.py`); live browser visual QA `NOT VERIFIED` |
| FR6.2 | Auto-refresh | IMPLEMENTED | Non-blocking `st.fragment(run_every=interval)` sidebar toggle (Phase 9) |
| FR7.1 | Baseline vs proposed evaluation with metrics and plots | IMPLEMENTED | `run_simulation.py`; results reproduced on Linux and Windows |
| FR7.2 | Robustness / ablation | IMPLEMENTED | `run_experiments.py`, `run_ablation.py`, `run_matcher_comparison.py` |
| NFR1 | Python 3.10+, CPU only | IMPLEMENTED | Run on 3.12 and 3.13 |
| NFR2 | Folder structure, README, requirements, `.env.example`, sample configs | IMPLEMENTED | Present |
| DEL1 | Dashboard screenshots | MISSING | Description exists in `docs/demo_script.md`; no screenshots |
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
| Q8 | Medium | **Resolved (Phase 5):** `StateStoreProtocol` extracted; `SqlStateStore` (SQLAlchemy 2.0 Core + Alembic `0001_initial_cloud_state`) persists `cloud_runtime`, `store_state`, `store_metrics`, `transfers` (monotonic `seq`), `delivery_log` PK `(transfer_id, store_id)`, `coordination_runs`, and `sales_events` via `DATABASE_URL` (`InMemoryStateStore` remains default when unset). Restart durability, atomic delivery, concurrent `coordinate_once`, and HTTP 503 failure handling verified on SQLite (`tests/test_state_store_persistence.py`, `tests/test_api.py`); live PostgreSQL runtime `NOT VERIFIED` (`TEST_POSTGRES_URL` unset) | `cloud_service/db.py`, `cloud_service/state_store.py`, `cloud_service/main.py`, `alembic/` |
| Q9 | Low | **Resolved (Phase 2):** Replaced all 6 `datetime.utcnow()` calls with shared timezone-aware `utc_now()` (`datetime.now(timezone.utc)`); verified `/health` uptime subtraction and default timestamps are all UTC-aware with zero `utcnow` deprecation warnings | `common/schemas.py`, `cloud_service/state_store.py`, `cloud_service/main.py`, `tests/test_validation.py` |
| Q10 | Low | **Resolved (Phase 10):** Added stdlib-only structured logging (`common/logging_config.py`: JSON default in production / text in dev, `LOG_LEVEL`, `LOG_FORMAT`, secret redaction filter, `X-Request-ID` contextvar & ASGI middleware in `cloud_service/main.py`) and replaced all 43 runtime `print()` calls in `edge_service/main.py`, `edge_service/sources.py`, `agents/coordinator_agent.py`, and `ml_models/forecaster.py`; added admin-protected `GET /api/v1/health/detailed` (`OK \| STALE \| MISSING` per store, `last_coordination_day`, DB ping, pending approvals) and dashboard stale/missing-store banner | `common/logging_config.py`, `cloud_service/main.py`, `cloud_service/state_store.py`, `edge_service/`, `agents/coordinator_agent.py`, `ml_models/forecaster.py`, `dashboard/`, `tests/test_observability.py` |
| Q11 | Low | **Resolved (Phase 7):** Added `SalesSource` Protocol (`SimulatedSource`, `CsvReplaySource`) in `edge_service/sources.py`, selected via `edge.sales_source` / `--replay-csv` and clipping negative returns to 0; real POS integration remains out of scope. Verified in `tests/test_edge_resilience.py` | `edge_service/sources.py`, `edge_service/main.py`, `tests/test_edge_resilience.py` |
| Q13 | High | **Resolved (Phase 7):** Added durable per-store stdlib `sqlite3` ledger `EdgeLedgerStore` (`WAL`, `synchronous=FULL`, `PRAGMA quick_check`, `PRAGMA user_version = 1`, store-ID check, fail-loud corruption handling, atomic `BEGIN IMMEDIATE` tick/transfer commits, `applied_transfers` idempotency, and `outbox_events` replay queue for receipt confirmations & offline `POST /api/v1/sales` batches). In-process & subprocess restart recovery, rollback, corruption, offline outage/reconnection, retry/backoff, and multi-store isolation verified in `tests/test_edge_ledger.py` and `tests/test_edge_resilience.py` | `edge_service/ledger_store.py`, `edge_service/local_state.py`, `edge_service/main.py`, `tests/test_edge_ledger.py`, `tests/test_edge_resilience.py` |
| Q12 | Info | **Partial (Phase 4 / Phase 11 CI):** Native Python Render deployment executed and verified provisionally (`docs/deployment_notes.md`); PostgreSQL 16 integration (Alembic `upgrade head → downgrade -1 → upgrade head` + zero-skip persistence/approval tests) and Docker `/health` smoke CI verified in GitHub Actions run `51419746301` (`59231d3`, all 6 jobs `success`); live Render redeployment, browser QA, screenshots (`DEL1`), and `scripts/run_local_demo.sh` remain `NOT VERIFIED` and deferred to Phase 12 | `https://inventory-rebalancing-cloud.onrender.com`, `docs/deployment_notes.md`, `.github/workflows/ci.yml` |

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
| 12A | Local Windows demo launcher, soak harness, runbook, and config hygiene | 2 | done — local verified (`scripts/run_local_demo.ps1` PS 5.1 AST OK; `scripts/run_soak_test.py` 8-day bounded smoke passed; `196 passed, 0 failed, 2 skipped, 1 deselected` non-slow; `33 passed, 0 failed`; `run_simulation --days 45` exact match; `ruff check .` passed) |
| 12B | Live Render/PostgreSQL cutover, browser QA (`DEL1`), full 30-day soak, final QA | 1 | not started (`NOT VERIFIED`: live Render redeploy, managed Postgres, screenshots, 30-day soak) |

Tier 1 = needed to satisfy the original specification and the project title.
Tier 2 = production hardening beyond the original specification.
