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
| `CORS_ORIGINS` | Comma-separated allowlist (e.g., `http://localhost:8501,http://127.0.0.1:8501`), never `*` |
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

Save redacted screenshots under `docs/screenshots/` after testing at `1440×900` (plus narrow check):
1. `01_overview_healthy.png` — KPI strip, Alerts, Inventory table, zero secrets visible.
2. `02_forecast_and_alerts.png` — Demand forecast chart + shortage/overstock alerts.
3. `03_pending_approval_card.png` — Explanation bullets, cover metrics, and reason codes **above** decision controls (`require_approval: true`).
4. `04_approval_history_audit.png` — `APPROVED` / `REJECTED` rows with approver, UTC time, note, status filter, and 25-row snapshot cap caption.
5. `05_stale_store_banner.png` — `STALE` or `MISSING` banner naming affected store and heartbeat age.
6. `06_auth_error_redacted.png` — Wrong admin key HTTP `401` error banner with **zero** key characters visible.
