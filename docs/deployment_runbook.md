# Phase 12 Deployment & Operational Verification Runbook

This runbook covers the production-hardened Render + managed PostgreSQL cutover, manual migration procedure, rollback steps, browser QA / `DEL1` screenshot checklist, and Windows/cross-platform verification scripts.

> **Historical record:** [deployment_notes.md](deployment_notes.md) is preserved unchanged as the **Phase 4 provisional deployment record** (legacy `API_KEY`, ephemeral memory, open CORS).

---

## 1. Pre-Deployment Checklist (Render Dashboard)

Configure these environment variables before redeploying (never commit secret values):

| Variable | Value / Guidance |
|---|---|
| `ENVIRONMENT` | `production` |
| `CONFIG_PATH` | Production baseline: `configs/config.yaml` (`require_approval=false`; **not** approved to operate). Isolated staging: `configs/config.staging.yaml` (`require_approval=true`, `approval_expiry_days=2`) |
| `STORE_KEY_S1`, `STORE_KEY_S2`, `STORE_KEY_S3` | Distinct secrets (`python -c "import secrets; print(secrets.token_hex(32))"`) |
| `ADMIN_API_KEY` | Separate admin secret |
| `API_KEY` | **Remove completely** (production startup rejects legacy `API_KEY`) |
| `CORS_ORIGINS` | Leave empty for current production server-to-server Streamlit usage (denies browser cross-origin requests); use an explicit comma-separated allowlist if hosted browser access is needed (`http://localhost:8501,http://127.0.0.1:8501` are local-development examples only). Never `*` |
| `DATABASE_URL` | Managed PostgreSQL URL with `?sslmode=require` |
| `DB_AUTO_MIGRATE` | `false` *(keep `false`; run Alembic manually per D-P12-1)* |
| `DB_CONNECT_TIMEOUT` | `10` (seconds) |
| `MAX_REQUEST_BODY_BYTES` | `1048576` |
| `LOG_LEVEL` | `INFO` |
| `LOG_FORMAT` | `json` |
| `STALE_STORE_SECONDS` | `60` |

*Dashboard client:* retain `DASHBOARD_TIMEOUT_SECONDS=30.0` (D-P12-4) until live Render cold-start latency is measured.

---

## 2. Manual PostgreSQL Migration Procedure (D-P12-1)

Run Alembic against the target PostgreSQL database **before** sending production traffic (from a trusted shell; never echo `DATABASE_URL`):

**PowerShell:**
```powershell
$env:DATABASE_URL = "<paste-external-postgres-url-with-sslmode-require>"
.\.venv\Scripts\alembic.exe upgrade head
.\.venv\Scripts\alembic.exe current
Remove-Item Env:DATABASE_URL
```

**Bash:**
```bash
export DATABASE_URL="<paste-external-postgres-url-with-sslmode-require>"
alembic upgrade head
alembic current
unset DATABASE_URL
```

Expected current revision: **`0007_transfer_check_constraints (head)`** *(historical Phase 12B Gate C migrated to `0002_transfer_approval`; see Section 8 for the Phase 13C production state)*.

---

## 3. Post-Deploy Smoke Probes

```powershell
$base = "https://<your-render-service>.onrender.com"
# 1. Public health + X-Request-ID + forecaster check + cold-start timing
Measure-Command {
    $r = Invoke-WebRequest -Uri "$base/health" -TimeoutSec 60 -UseBasicParsing
    Write-Output "HTTP $($r.StatusCode) X-Request-ID=$($r.Headers['X-Request-ID'])"
    Write-Output $r.Content
}
# 2. Unauthenticated detailed health MUST return 401
try { Invoke-WebRequest "$base/api/v1/health/detailed" -UseBasicParsing } catch { $_.Exception.Response.StatusCode.value__ }
# 3. Authenticated detailed health MUST return 200 with database_ok=true
# (provide $env:ADMIN_API_KEY in session without printing it)
Invoke-RestMethod "$base/api/v1/health/detailed" -Headers @{ "X-API-Key" = $env:ADMIN_API_KEY }
```

Verify:
- `GET /health` returns HTTP `200`, `status: "ok"`, `forecaster_trained: true`, and `X-Request-ID`.
- Unauthenticated `GET /api/v1/health/detailed` returns HTTP `401`.
- Authenticated `GET /api/v1/health/detailed` returns `database_backend: "postgresql"` and `database_ok: true`.
- Record observed cold-start duration (decide afterward whether `DASHBOARD_TIMEOUT_SECONDS` needs raising above `30.0`).

---

## 4. Rollback Procedure

Trigger rollback if: startup crash, `/health` non-200 > 2 min, `database_ok: false`, or unexpected `401`/`503` on valid keys.

1. In Render dashboard, redeploy the previous known-good commit (`2815164` or prior Phase 11 commit).
2. Phase 12A introduces **no schema changes**. Application rollback does **not** authorize database schema rollback. **Production PostgreSQL must not be downgraded under the current policy** (see Section 8). In **isolated development/test databases only**, a manual `alembic downgrade -1` may be run after taking a verified backup; note the migration constraints below:
   - Downgrading past `0004_store_metrics_by_day`, `0005_delivery_acknowledgements`, or `0006_delivery_offers` irreversibly drops exact-day metric history, durable delivery acknowledgements, or delivery offer proofs.
   - Downgrading `0003_transfer_dispatch_accounting` refuses to run (`RuntimeError`) when any `CANCELLED` rows or non-NULL dispatch/receipt accounting fields exist; never rewrite `CANCELLED` rows or delete accounting history to force a downgrade.
   - Downgrading `0002_transfer_approval` irreversibly rewrites `APPROVED` rows to `PENDING` and drops human approval audit metadata.
3. Confirm `GET /health` returns HTTP `200`. Edge nodes keep trading safely against their local SQLite ledgers during any cloud outage/rollback.

---

## 5. Local Windows Demo & Soak Test

```powershell
# Isolated Windows PowerShell 5.1 local demo (OS temp dir, ephemeral keys, no retraining)
.\scripts\run_local_demo.ps1 -Days 30 -TickSeconds 2
# With approval workflow enabled (uses temp config copy; configs/config.yaml untouched)
.\scripts\run_local_demo.ps1 -Days 30 -TickSeconds 2 -RequireApproval

# Cross-platform 3-edge soak harness (reports simulated vs wall-clock duration)
.\.venv\Scripts\python.exe scripts\run_soak_test.py --days 30 --tick-seconds 0.5 --max-runtime-seconds 600
```

**Edge startup safety & non-OneDrive ledger storage (Phase 14D-3):**
- Direct CLI execution (`python -m edge_service.main`) **requires an explicit positive `--days <N>`**; omitting `--days` or passing `<= 0` exits with code `2` before opening any ledger or executing ticks.
- `--reset-ledger` **requires `--confirm-reset-ledger`**; missing confirmation exits with code `2` (or raises `ValueError` in `EdgeNode`) before opening, migrating, or deleting any database rows.
- `.env` is **not** loaded by default during edge startup or `cloud_base_url()` / `store_api_key()` resolution; pass `--load-dotenv` (CLI) or `load_dotenv=True` (API) to opt in explicitly.
- **OneDrive storage guidance:** On Windows, avoid running active simulation ledgers inside OneDrive-synchronized folders (`data/`). Set `EDGE_LEDGER_DIR` or pass `--ledger-path` pointing to a local non-synced directory (for example, `C:\EdgeCloud-Ledgers\run-01\edge_S1.db`). Do not move or overwrite historical `data/edge_S1.db`–`S3.db` ledgers.

---

## 6. Browser QA & `DEL1` Screenshot Checklist (Phase 12B)

Six genuine, redacted browser captures from the isolated local approval-enabled demo (`scripts/run_local_demo.ps1 -RequireApproval`, synthetic data only, zero secrets visible) are saved under `docs/screenshots/`:

1. [01_overview_healthy.png](screenshots/01_overview_healthy.png) — KPI strip, Alerts, healthy 3-store status, approval counts, zero secrets visible.
2. [02_forecast_and_alerts.png](screenshots/02_forecast_and_alerts.png) — Demand forecast 7-day bar chart and balanced transfer state (`1440×900`).
3. [03_pending_approval_card.png](screenshots/03_pending_approval_card.png) — Live `PROPOSED` transfer card with explanation bullets showing accurate same-tier wording (`"stockout risk remains high."`).
4. [04_approval_history_audit.png](screenshots/04_approval_history_audit.png) — `Transfer history` with `EXPIRED`/`RECEIVED` filter, approver `manager`, full UTC timestamp (`2026-12-24 11:58 UTC`), and full note (`Approved in Gate F retest`).
5. [05_stale_store_banner.png](screenshots/05_stale_store_banner.png) — Genuine `STALE` store warning banner naming affected stores, threshold (`60s`), and heartbeat age.
6. [06_auth_error_redacted.png](screenshots/06_auth_error_redacted.png) — Invalid admin key HTTP `401` error banner with masked password field and zero key characters exposed.

*(Supplementary Gate F retest captures — dark-theme contrast `07`/`07b` and live `REJECTED` history `08`/`08b` — remain retained externally outside the repository.)*

---

## 7. Phase 12B Verified Operational Evidence (2026-12-25)

### Gates A–C — Managed PostgreSQL & Manual Migration
- **Provider / region / mode:** Neon, Singapore (`aws-ap-southeast-1`), direct PostgreSQL connection with `sslmode=require`.
- **Gate B TLS verification (`PASSED`):** Client-side TLS confirmed (`bool(conn.pgconn.ssl_in_use) == True`, `psycopg 3.3.10`), connection time approximately `0.47 s`, PostgreSQL server version `18.7`. *(Zero credentials, URLs, or hostnames recorded.)*
- **Gate C manual migration (`PASSED`):** Executed manually with `DB_AUTO_MIGRATE=false`; Alembic revision `0002_transfer_approval (head)` verified.

### Gate E — Live Render Health, Auth & Persistence Probes
- **Authenticated detailed health:** `GET /api/v1/health/detailed` (admin key) responded in approximately `0.58 s` with PostgreSQL backend healthy (`database_backend: "postgresql"`, `database_ok: true`).
- **Post-restart public health:** `GET /health` returned HTTP `200` (`status: "ok"`) with observed `uptime_seconds` approximately `5.6 s` at the probe. **Note:** This is a post-restart probe uptime observation, **not** a measured cold-start duration after idle; `DASHBOARD_TIMEOUT_SECONDS=30.0` remains unchanged pending an idle cold-start measurement.
- *(Subsequent merged changes through PR #16 `4159e19` superseded the earlier Phase 12B Gate E commit state; live production Render commit/config parity was **not** reverified in Phase 15C.)*

### Gate F — Dashboard QA Remediation (PR #11)
- Four defects fixed in PR #11 (squash-merged at `bf42c0f048c731a3bbb23bb8dc948bdc0c0272e6`): dark-theme status contrast (`#111827` text on pastel tints), history-filter auto-selection with user-deselection preservation, same-tier explainer wording (`"stockout risk remains <tier>."`), and `Transfer history` column widths.
- Post-merge verification on `bf42c0f`: `ruff check .` passed; `pytest -m "not slow"` `199 passed, 2 skipped, 1 deselected`; `scripts/smoke_test.py` `33 passed, 0 failed`; `simulation.run_simulation --days 45` matched golden metrics exactly (MAE `5.33`, units lost `2,082 → 1,237`, fill `94.06% → 96.47%`, `17` transfers / `809` units, cost `₹80,860 → ₹63,858`).

### Gate G — Full 30-Day Local Soak (`PASSED WITH EXCEPTION`)
- Executed `scripts/run_soak_test.py --days 30 --tick-seconds 0.5 --max-runtime-seconds 600 --stale-store-seconds 4 --keep-workdir` (isolated local SQLite cloud + 3 edges).
- Verified: `30` simulated days in `112.28 s` wall clock (`< 600 s`), `0` unhandled errors, `0` HTTP `500`, `0` secret leaks, outbox queued (peak `1`) and drained (`0` pending), `0` duplicate applied transfers, concurrent approval `[200, 409]`, `STALE` detected, `S1` resumed day `5 → 30` without reset, SQLite integrity passed, 3 edge DBs `57,344` bytes each (`< 5 MB`), `157` valid / `0` invalid JSON log lines, supplemental `121/121` `X-Request-ID` coverage (`100%`), and `S1`/`S2`/`S3` days `1–30` with `0` resets.
- **Exception (`NOT VERIFIED`):** Memory RSS growth `< 25%` remains **`NOT VERIFIED`** because `Get-CimInstance` was blocked in the sandbox (`RSS_SAMPLES=0`).

---

## 8. Phase 13B/13C Production State, Stage 2B Closeout & Operational Freeze

- **Merged baseline:** PR #13 squash-merged to `phase-1-test-foundation` at `237811c402fef871519d5808a4af385e306db841` (`237811c4`); GitHub Actions run `51844322839` passed all 6 jobs (incl. PostgreSQL 16 integration on 4 isolated DBs, 6 tests, 0 skips).
- **Production Neon schema & health (verified):**
  - Alembic revision: **`0007_transfer_check_constraints`**; `alembic_version.version_num` is `VARCHAR(64)`.
  - Required tables present: `store_metrics_by_day` (`0` rows), `delivery_acknowledgements` (`0` rows), `delivery_offers` (`0` rows).
  - All `10` `transfers` `CHECK` constraints exist and are validated (`convalidated = true`).
  - Historical `transfers`: `39` unique rows (`31 RECEIVED`, `8 DISPATCHED`; `2,112` recommended units); all 4 historical accounting columns (`shipped_qty`, `dispatched_at`, `received_qty`, `received_at`) remain `NULL`. Legacy `delivery_log` holds `70` rows (software log only; not proof of physical delivery).
  - Render public `/health` and authenticated `/api/v1/health/detailed` passed with **`DB_AUTO_MIGRATE=false`**. Store freshness reported `STALE` because edge agents remained frozen — expected, not a migration or application failure.
- **Stage 2B simulation closeout (verified + owner-attested):**
  - Provenance verdict `SIMULATION-ONLY SUPPORTED` (Phase 13C-37A); owner confirmed nobody executed real-world stock movements based on Stage 2B recommendations.
  - Historical classifications preserved as-is: `22` matched `OUT`/`IN` pairs (`1,001` u), `9` `S1→S2` mismatches (`612` u; donor `OUT=0`, receiver `IN=recommended_qty`), `7` positive `OUT`-only without receiver `IN` (`454` u), and `1` zero-actual `OUT`-only (`167be9ad28`, `S3→S1`, rec `45`, actual `0`).
  - **Successful schema migration and health checks do NOT authorize production transfer operations to resume.**
- **Mandatory operational freeze rules:**
  - Keep **`DB_AUTO_MIGRATE=false`** in Render at all times.
  - **Do not** downgrade production PostgreSQL.
  - **Do not** rewrite, delete, or backfill the `39` historical `transfers` rows.
  - **Do not** approve, dispatch, receive, or cancel transfer `167be9ad28`.
  - **Do not** adjust `S2` by `612` units or invent receipts for the `7` positive `OUT`-only transfers (`454` units).
  - **Do not** start edge agents against the historical `data/edge_S1.db`, `data/edge_S2.db`, or `data/edge_S3.db` files (upgraded to `user_version=3` in Phase 14C; retained frozen as historical simulation records). Use fresh non-OneDrive ledger paths for new runs.
- **Evidence retention & completed edge backup/upgrade (Phases 14B–14C, 2026-12-26):**
  - Neon branch **`pre-13c-migration-backup`** exists (parent: production) — retain untouched.
  - Consistent offline backups of `data/edge_S1.db`, `data/edge_S2.db`, and `data/edge_S3.db` (plus raw `.db`/`-wal`/`-shm` sidecars) were **completed and SHA-256 verified** outside OneDrive at `C:\EdgeCloud-Backups\Phase14B-20261226` (`SHA256SUMS.txt`, `verification_report.md`). *(Note: `verification_report.md` printed the unquoted SQLite `current_date` keyword; quoted `"current_date"` was separately verified read-only as `'2025-07-12'` on all 3 snapshots.)*
  - Following a passing disposable rehearsal (`C:\EdgeCloud-Backups\Phase14C-Rehearsal-20261226`), the three original edge databases were upgraded sequentially from `user_version=1` to **`user_version=3`** with exact row equality across all 6 tables (`70` `applied_transfers` / `39` distinct IDs).
  - Edge startup-safety safeguards merged in PR #15 (`5e3324e`, Phase 14D): explicit positive `--days` required, `--reset-ledger` requires `--confirm-reset-ledger`, and `.env` loading is opt-in (`--load-dotenv` / `load_dotenv=False`).
  - Retain the Phase 13C-36C reconciliation memo, Phase 13C-37A provenance report, Phase 14B archive, and Phase 14C rehearsal report.
- **No unauthorized production operations:** Do **not** execute any production transfer, approval, dispatch, receipt, cancellation, or agent startup without separate explicit owner authorization. Do **not** rewrite, backfill, or balance-adjust historical Stage 2B records without formal disposition approval; zero-shipped `167be9ad28` must **not** be approved, dispatched, received, or cancelled, and the `612`-unit `S2` historical issue must **not** be adjusted without signed-off evidence.

---

## 9. Production vs. Staging Separation & Phase 15B Validation Boundary

- **Environment separation (strict):**
  - **Production** (`inventory-rebalancing-cloud`, Neon production database): `CONFIG_PATH=configs/config.yaml` (`policy.require_approval: false` as existing golden baseline), **`DB_AUTO_MIGRATE=false`**. Production agents and transfers remain **frozen** and **NOT APPROVED** for unfreeze/cutover pending formal sign-off. Live production Render configuration and database state were **not** reverified in Phase 15C.
  - **Staging** (`inventory-rebalancing-cloud-staging`, **independent** Neon project/database `inventory-rebalancing-staging` at `0007_transfer_check_constraints` — **not** a branch containing production historical data): `CONFIG_PATH=configs/config.staging.yaml` (`policy.require_approval: true`, `approval_expiry_days: 2`, merged in PR #16 `4159e19`), **`DB_AUTO_MIGRATE=false`**.
- **Operational guardrails:**
  - **Never** run `POST /api/v1/reset` mid-suite or against any database holding evidence to preserve.
  - **Staging validation is NOT production cutover instructions.** Passing all ten synthetic Phase 15B scenarios on staging (2026-12-27; redacted evidence under `C:\EdgeCloud-Simulations\Phase15B-3*`) verifies software lifecycle, accounting, auth, expiry, restart, and outbox-retry behavior only — it does **not** prove physical inventory movement and does **not** authorize autonomous production operation.
  - Two un-flushed `DISPATCH_CONFIRM` outbox rows (`dispatch:ec52268ae4` in `edge_S2_s10.db`, `dispatch:c8a3f0bf5f` in `edge_S3_s10.db`) are expected local disposable Scenario 10 test artifacts, not production records or failed cloud transfers.
- **Remaining performance & operational exceptions:**
  - Gate G memory RSS growth (`< 25%`): **`NOT VERIFIED`** (`RSS_SAMPLES=0`).
  - Idle cold-start latency benchmark: **Outstanding** (post-restart probe uptimes are not idle cold-start measurements).
  - Donor `on_hand` cap (`D2`): **Intentionally deferred** pending a separate approved re-baseline phase.
  - Production cutover & approval-policy decision: **Pending explicit owner sign-off.**

---

## 10. Fresh Day 1 Local Demo Launcher (`scripts/run_fresh_demo.ps1`)

Use `scripts/run_fresh_demo.ps1` whenever you want a clean local demonstration starting at **Day 1** without touching existing persistent ledgers (`data/edge_S1.db`–`S3.db`) or Neon.

### Normal Startup & Resume (Existing Behaviour Preserved)
Standard edge commands continue to resume their existing SQLite ledgers automatically:
```powershell
python -m edge_service.main --store-id S1 --days 10 --tick-seconds 2
python -m edge_service.main --store-id S2 --days 10 --tick-seconds 2
python -m edge_service.main --store-id S3 --days 10 --tick-seconds 2
```
*(Requires an explicit positive `--days` value; never deletes or resets existing ledgers unless both `--reset-ledger` and `--confirm-reset-ledger` are passed.)*

### Fresh Day 1 Demo Startup (Windows PowerShell 5.1)
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\run_fresh_demo.ps1
```
Optional flags: `-Days 45`, `-TickSeconds 2`, `-Port 8000`, `-DashboardPort 8501`, `-RunsRoot <path>`, `-NoDashboard`, `-DryRun`.

What the launcher enforces automatically:
- **Enforces `require_approval: true`** (refuses to start if overridden to a config with `require_approval: false`).
- **Checks port availability before creating any run directory** (`-Port` and `-DashboardPort`).
- Creates a unique run directory (`%TEMP%\edge_cloud_fresh_demos\run_<timestamp>_<hex>`) with brand-new `ledgers\edge_S1.db`, `edge_S2.db`, `edge_S3.db`, `logs\`, and redacted `run_manifest.json`. Previous demo runs are **never** auto-deleted.
- All three stores start from `configs/config.staging.yaml` initial inventory (`sim_day = 0` → advances to **Day 1** on the first tick).
- Loads **only** existing `ADMIN_API_KEY`, `STORE_KEY_S1`, `STORE_KEY_S2`, and `STORE_KEY_S3` from process env or `.env` without displaying values or generating new keys.
- Strips inherited routing, DB, secret, and tuning variables (including `DATABASE_URL`, `CLOUD_URL`, `CONFIG_PATH`, `ENVIRONMENT`, `API_KEY`, `DB_AUTO_MIGRATE`, `MAX_REQUEST_BODY_BYTES`, `STALE_STORE_SECONDS`, `DB_CONNECT_TIMEOUT`), sets `PYTHON_DOTENV_DISABLED=true` on every child process, uses **in-memory** cloud state (never Neon), and binds all components to `http://127.0.0.1:8000`.
- Monitors **both** cloud and dashboard for unexpected exits and disposes child handles/streams cleanly on startup failure.

### Dashboard Access & Human Approval Demonstration
- **Streamlit Dashboard:** `http://localhost:8501` (`ADMIN_API_KEY` is pre-injected into the dashboard process).
- **Cloud API Swagger UI:** `http://127.0.0.1:8000/docs`
- Once all three stores report on the same simulated day, review each `[PROPOSED]` card's deterministic explanation bullets and click **Approve** or **Reject** with your reviewer name and optional note.

### Clean Shutdown
Press **`Ctrl-C`** in the launcher PowerShell window. The launcher attempts graceful close with a bounded timeout (`2 s`), then terminates only launcher-owned child PIDs (`dashboard`, `S3`, `S2`, `S1`, `cloud`) and retains the unique demo run folder for inspection.

### Troubleshooting
- **Missing credential error:** Ensure `.env` (or your shell) defines `ADMIN_API_KEY`, `STORE_KEY_S1`, `STORE_KEY_S2`, and `STORE_KEY_S3`. The launcher refuses to generate replacement keys.
- **Approval disabled error:** Keep `-ConfigPath configs/config.staging.yaml` (or another config with `require_approval: true`).
- **Port `8000` or `8501` already in use:** Stop the existing local process or pass `-Port <free_port>` / `-DashboardPort <free_port>`. No empty run directory is created.
- **Cloud readiness timeout:** Inspect `logs\cloud.err.log` inside the printed run directory.
- **Protected artifacts & production freeze:** Never point this launcher at production Render or Neon resources. Production transfers remain frozen pending formal sign-off.
