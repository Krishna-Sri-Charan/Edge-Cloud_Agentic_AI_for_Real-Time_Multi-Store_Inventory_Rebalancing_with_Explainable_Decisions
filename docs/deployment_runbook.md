# Phase 12 Deployment & Operational Verification Runbook

This runbook covers the production-hardened Render + managed PostgreSQL cutover, manual migration procedure, rollback steps, browser QA / `DEL1` screenshot checklist, and Windows/cross-platform verification scripts.

> **Historical record:** [deployment_notes.md](deployment_notes.md) is preserved unchanged as the **Phase 4 provisional deployment record** (legacy `API_KEY`, ephemeral memory, open CORS).

---

## 1. Pre-Deployment Checklist (Render Dashboard)

Configure these environment variables before redeploying (never commit secret values):

| Variable | Value / Guidance |
|---|---|
| `ENVIRONMENT` | `production` |
| `CONFIG_PATH` | `configs/config.yaml` |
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

Expected current revision: `0002_transfer_approval (head)`.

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
2. Phase 12A introduces **no schema changes**; if rolling back a future schema migration, run `alembic downgrade -1` manually.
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
- **Pending PR #11 redeployment:** Production Render has **not** yet been redeployed with PR #11 (`bf42c0f048c731a3bbb23bb8dc948bdc0c0272e6`); production remains on the previously deployed commit `3fed470` until a separately authorized redeployment.

### Gate F — Dashboard QA Remediation (PR #11)
- Four defects fixed in PR #11 (squash-merged at `bf42c0f048c731a3bbb23bb8dc948bdc0c0272e6`): dark-theme status contrast (`#111827` text on pastel tints), history-filter auto-selection with user-deselection preservation, same-tier explainer wording (`"stockout risk remains <tier>."`), and `Transfer history` column widths.
- Post-merge verification on `bf42c0f`: `ruff check .` passed; `pytest -m "not slow"` `199 passed, 2 skipped, 1 deselected`; `scripts/smoke_test.py` `33 passed, 0 failed`; `simulation.run_simulation --days 45` matched golden metrics exactly (MAE `5.33`, units lost `2,082 → 1,237`, fill `94.06% → 96.47%`, `17` transfers / `809` units, cost `₹80,860 → ₹63,858`).

### Gate G — Full 30-Day Local Soak (`PASSED WITH EXCEPTION`)
- Executed `scripts/run_soak_test.py --days 30 --tick-seconds 0.5 --max-runtime-seconds 600 --stale-store-seconds 4 --keep-workdir` (isolated local SQLite cloud + 3 edges).
- Verified: `30` simulated days in `112.28 s` wall clock (`< 600 s`), `0` unhandled errors, `0` HTTP `500`, `0` secret leaks, outbox queued (peak `1`) and drained (`0` pending), `0` duplicate applied transfers, concurrent approval `[200, 409]`, `STALE` detected, `S1` resumed day `5 → 30` without reset, SQLite integrity passed, 3 edge DBs `57,344` bytes each (`< 5 MB`), `157` valid / `0` invalid JSON log lines, supplemental `121/121` `X-Request-ID` coverage (`100%`), and `S1`/`S2`/`S3` days `1–30` with `0` resets.
- **Exception (`NOT VERIFIED`):** Memory RSS growth `< 25%` remains **`NOT VERIFIED`** because `Get-CimInstance` was blocked in the sandbox (`RSS_SAMPLES=0`).
