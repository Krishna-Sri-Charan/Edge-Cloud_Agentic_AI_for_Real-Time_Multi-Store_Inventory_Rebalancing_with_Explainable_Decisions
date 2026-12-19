# Phase 4 Deployment Notes — Provisional Render Deployment

This document records the actual Phase 4 provisional cloud deployment on Render, live verification results with the edge nodes and Streamlit dashboard, observed transfer-accounting limitations, fault-tolerance test results, and items that remain `NOT VERIFIED`.

> **Provisional scope:** Phase 4 uses a single shared `API_KEY`, ephemeral in-memory cloud state, and open CORS (`*`). Persistent cloud storage (Phase 5), per-store security hardening (Phase 6), durable edge ledgers (Phase 7), and Docker/final deployment verification (Phase 10) are intentionally out of scope here.

---

## 1. Render Deployment

Configuration sourced from `deploy/render.yaml` and live verification results:

| Setting | Value |
|---|---|
| Platform / runtime | Render free tier, native Python runtime (`runtime: python`) |
| Service name | `inventory-rebalancing-cloud` |
| Service URL | `https://inventory-rebalancing-cloud.onrender.com` |
| Region | `singapore` |
| Build command | `pip install -r deploy/requirements-cloud.txt` |
| Start command | `uvicorn cloud_service.main:app --host 0.0.0.0 --port $PORT` |
| Health check path | `/health` |
| Blueprint `PYTHON_VERSION` | `"3.11.9"` (actual live runtime string: `NOT VERIFIED`) |
| `CONFIG_PATH` | `configs/config.yaml` |
| `API_KEY` | Configured manually in Render dashboard (`sync: false`; value never recorded) |

### Cloud Service Verification

| Check | Observed Result |
|---|---|
| `GET /health` | HTTP `200`, `status=ok`, `forecaster_trained=true` (LightGBM forecaster loaded) |
| `GET /api/v1/config` | Returns 3 stores (`S1`, `S2`, `S3`) and 15 products (`P01`–`P15`) |
| `GET /docs` | Loads interactive OpenAPI docs |
| Unauthenticated `POST /api/v1/forecast` | HTTP `401` (confirms `API_KEY` enforcement is active) |
| Authenticated live `POST /api/v1/forecast` (HTTP `200`) | `NOT VERIFIED` |
| Render build logs and exact cold-start duration | `NOT VERIFIED` |
| Exact deployment date/time and live Python 3.11 differences | `NOT VERIFIED` |

---

## 2. Three-Store and Dashboard Integration

### Initial 1-Day Connectivity Check

- `S1`, `S2`, and `S3` each completed a 1-day edge run against `https://inventory-rebalancing-cloud.onrender.com` using `CLOUD_URL` and `API_KEY` (sent in the `X-API-Key` header via `requests.Session` in `edge_service/main.py`, lines 50–52).
- Cloud `GET /health` reported `sim_day=1` and `stores_reporting={S1,S2,S3}`.

### Dashboard Verification

- The Streamlit dashboard (`dashboard/app.py`) connected to `https://inventory-rebalancing-cloud.onrender.com` via `GET /api/v1/snapshot` (line 83).
- In provisional Phase 4, `GET /api/v1/snapshot` does not require `API_KEY` (`cloud_service/main.py`, lines 382–394).
- Snapshot KPIs and `transfer_log` reflected the live cloud run (detailed below).

### 10-Day Concurrent Three-Store Run

All three edge nodes (`S1`, `S2`, `S3`) completed a 10-day concurrent run against the deployed Render cloud. The table below distinguishes **transfer-out events** (`transfers_out`, which increments even when the physically shipped quantity is zero or less than recommended) and **physically shipped units** (`units_out`) from **recommended quantities** (booked by the receiver and aggregated by cloud KPIs):

| Metric | Transfer count | Units | Meaning |
|---|---:|---:|---|
| S1 edge summary | 18 | 490 | Transfer-out events; physically shipped units |
| S3 edge summary | 13 | 511 | Transfer-out events; physically shipped units |
| **Combined donor summaries** | **31** | **1,001** | Transfer-out events; physically shipped units |
| S2 edge summary | 31 | 1,613 | Transfers received/booked; recommended quantities |
| Cloud snapshot KPI | 31 | 1,613 | Registered recommendations |
| Snapshot transfer log | 25 | 1,178 | Latest 25 registered recommendations |

All 25 visible `transfer_log` records were marked `RECEIVED` (`S1` donor: 14 records / 782 recommended units; `S3` donor: 11 records / 396 recommended units). Because `transfers_out` increments per transfer instruction regardless of whether `shipped` equals the recommended quantity (or is `0`), matching transfer counts (`31 == 31`) do not imply that all 31 donor transfer-out events resulted in full or non-zero physical dispatches.

Observed discrepancies from the 10-day run:

- **Snapshot `transfer_log` vs. cloud KPI:** 6 records and 435 recommended units missing from `snapshot.transfer_log` (`31 - 25 = 6`; `1,613 - 1,178 = 435`).
- **Donor physically shipped units vs. receiver/cloud recommended units:** 612-unit gap (`1,613 - 1,001 = 612`) with matching event/recommendation counts (`31 == 31`). Even within the 25 visible `transfer_log` records alone, `S1` is listed as donor for 782 recommended units across 14 records, whereas `S1`'s cumulative total across all 18 transfer-out events is 490 physically shipped units (at least 292 units lower before accounting for `S1`'s 4 truncated older records).

---

## 3. Transfer-Accounting Observations (Known Limitations, Not Fixed)

The following are **documented observations and known limitations** established by read-only code inspection. **No fixes were implemented in Phase 4.**

1. **Snapshot exposes only the latest 25 transfer records**
   - `get_snapshot()` calls `state.recent_transfers(25)` (`cloud_service/main.py`, line 393; `cloud_service/state_store.py`, lines 122–124), slicing `list(self.transfer_log.values())[-25:][::-1]`.
   - `GET /api/v1/transfers` defaults to `limit=50` (`cloud_service/main.py`, lines 363–366), which does not truncate at 31 transfers.

2. **Cloud KPI aggregates all registered recommendations**
   - `StateStore.kpis()` computes `transfers_recommended = len(transfers)` and `units_transferred = sum(t.quantity for t in transfers)` across all entries in `self.transfer_log` (`cloud_service/state_store.py`, lines 134–150).
   - This sums **recommended** quantities rather than physically dispatched quantities, explaining both the 6-record / 435-unit gap against `snapshot.transfer_log` and the exact match with `S2`'s `units_in` (`1,613`).

3. **Donor actual dispatch quantities can differ from receiver/cloud recommended quantities**
   - On the donor side, `LocalInventory.dispatch()` clamps physical shipment to available shelf stock (`shipped = int(min(quantity, state.on_hand))`; `edge_service/local_state.py`, lines 105–114).
   - `EdgeNode.apply_transfers()` increments `self.units_out += shipped` while still incrementing `self.transfers_out += 1` (even when `shipped < transfer["quantity"]` or `shipped == 0`), and never reports `shipped` back to the cloud (`edge_service/main.py`, lines 103–109).
   - On the receiver side, `EdgeNode.apply_transfers()` schedules and counts the full recommended `transfer["quantity"]` (`self.units_in += transfer["quantity"]`) immediately upon receiving the instruction, independent of the donor's physical dispatch (`edge_service/main.py`, lines 111–116).
   - Receipt confirmation (`POST /api/v1/transfers/{transfer_id}/received`) carries no quantity and unconditionally sets `status = "RECEIVED"` (`cloud_service/main.py`, lines 369–373; `cloud_service/state_store.py`, lines 114–120).

4. **In-transit supplier stock can contribute to calculated donor excess**
   - `StoreAgent.evaluate_product()` computes `available = state.on_hand + state.in_transit` and `excess_qty = max(0.0, available - keep_stock)` without capping `excess_qty` at `state.on_hand` (`agents/store_agent.py`, lines 166–186).
   - `CoordinatorAgent.coordinate()` allocates from `budget[d.store_id] = d.excess_qty` (`agents/coordinator_agent.py`, line 256). Supplier orders placed on day 7 (`supplier.review_period_days: 7`, `lead_time_days: 3`, `order_up_to_days: 14` in `configs/config.yaml`, lines 134–138) enter `in_transit` before physically arriving, allowing an under-stocked store such as `S1` to be assigned donations it cannot physically fill on the shelf yet.

5. **Heartbeat-timing and state-staleness behavior**
   - Each edge `tick()` executes `advance_day()` → `receive_arrivals()` → `sell_one_day()` → `supplier_review()` → `push_state()` → `apply_transfers()` (`edge_service/main.py`, lines 123–153).
   - `post_state()` runs `maybe_coordinate(update.sim_day)` and then calls `state.pop_transfers_for(update.store_id)` (`cloud_service/main.py`, lines 215–224). `all_stores_reported_day()` checks `self.latest_state[sid].sim_day >= day` (`cloud_service/state_store.py`, lines 80–86), and `register_result()` queues each transfer in `self.undelivered` for both stores independently (`cloud_service/state_store.py`, lines 89–97).
   - Consequently, only the `POST /api/v1/state` call that triggers a coordination round can pop that round's transfers in the same response; the other stores receive their queued transfers on whichever subsequent `POST /api/v1/state` heartbeat next calls `pop_transfers_for()`. Because `sell_one_day()` (as well as `receive_arrivals()` and `supplier_review()`) executes before `push_state()`, a donor's physical `on_hand` when `dispatch()` runs may have changed since the state snapshot used by the Coordinator.
   - The exact delivery sequence and clamping contribution of heartbeat timing during the live 10-day run were not verified from raw edge logs (`NOT VERIFIED`).

6. **Incidental concurrency note (not implicated in the 10-day run)**
   - `maybe_coordinate()` (`cloud_service/main.py`, lines 148–164) checks `state.last_coordinated_day >= sim_day`, checks `all_stores_reported_day()`, runs `coordinator.coordinate()`, and calls `state.register_result()` in separate lock acquisitions rather than one atomic critical section. This could theoretically duplicate coordination under simultaneous heartbeats, but transfer counts matched exactly (`18 + 13 = 31 == 31 == 31`) in the 10-day run.

---

## 4. Fault-Tolerance Test (`S1` 100-Day Run)

Observed behavior during the live Render outage/resume test with a single edge node (`S1`):

- `S1` completed a 100-day simulation while configured to communicate with the Render cloud (`https://inventory-rebalancing-cloud.onrender.com`). Render was suspended during part of the run; during that outage, cloud-unreachable errors occurred and `S1` continued local trading and inventory processing without crashing or blocking on the network.
- `S1`'s offline tick counter (`offline_ticks`) reached `36`.
- Render was resumed successfully, and subsequent requests recovered.
- Final `GET /health` response reported: `status=ok`, `sim_day=100`, `stores_reporting={S1}`, `forecaster_trained=True`.

Note: Exact recovery latency in seconds and whether recovery completed within a single tick were not measured (`NOT VERIFIED`).

---

## 5. Limitations and Verification Checklist

### Architectural / Provisional Limitations

- **Ephemeral cloud state:** `StateStore` is in-memory (`cloud_service/state_store.py`); a service restart or spin-down clears all store state and transfer history (Phase 5 scope).
- **Non-persistent edge ledger:** `LocalInventory` is in-memory (`edge_service/local_state.py`); restarting an edge resets `sim_day` to `0` and stock to opening cover (Phase 7 scope).
- **Provisional security posture:** Single shared `API_KEY`, non-constant-time comparison (`x_api_key != expected` in `cloud_service/main.py`, line 110), `CORSMiddleware(allow_origins=["*"])`, and unauthenticated read endpoints including `GET /api/v1/snapshot` (Phase 6 scope).
- **Opaque edge HTTP error logging:** `EdgeNode.push_state()` logs only `exc.__class__.__name__` on failure (`edge_service/main.py`, lines 93–97), so HTTP `401` and `422` are logged as `cloud unreachable (HTTPError)` without status code or response detail.
- **Silent receipt-confirmation failure:** `EdgeNode._confirm_receipt()` catches `requests.RequestException` with `pass` (`edge_service/main.py`, lines 155–161).
- **Client request timeouts vs. Render cold starts:** `EdgeNode.push_state()` uses `timeout=15` (`edge_service/main.py`, line 88) and `dashboard/app.py` uses `timeout=10` (line 56), both shorter than Render's typical free-tier wake delay (~30 s noted in `deploy/render.yaml`).
- **One-way transfer accounting:** Known limitations documented in Section 3 above (not fixed in Phase 4).

### Verification Status and `NOT VERIFIED` Checklist

| Item | Status |
|---|---|
| Post-resume `forecaster_trained` value on `GET /health` after the 100-day run | `VERIFIED` (`forecaster_trained=True`) |
| Exact Render cold-start duration (seconds) | `NOT VERIFIED` |
| Exact suspension-recovery latency and single-tick recovery guarantee | `NOT VERIFIED` |
| Per-transfer physical dispatch reconciliation (all 31 transfers, including the 6 truncated records and split between `in_transit` excess vs. stale-state sales clamping) | `NOT VERIFIED` |
| Simultaneous 3-store outage and recovery behavior (fault-tolerance test ran `S1` only) | `NOT VERIFIED` |
| Raw `sim_day` and UTC timestamp alignment between live edge logs and live `transfer_log` JSON | `NOT VERIFIED` |
| Render build logs, exact live Python version string, and Python 3.11 vs. local differences | `NOT VERIFIED` |
| Authenticated live `POST /api/v1/forecast` returning HTTP `200` | `NOT VERIFIED` |
| Exact dates/timestamps of the Render deployment and 10-day / 100-day runs | `NOT VERIFIED` |
| `deploy/Dockerfile` build/run and `scripts/run_local_demo.sh` (Phase 10 scope) | `NOT VERIFIED` |
