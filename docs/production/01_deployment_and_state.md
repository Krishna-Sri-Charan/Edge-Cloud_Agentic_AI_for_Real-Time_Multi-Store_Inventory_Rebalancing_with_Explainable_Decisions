# Phases 1–2: Deployment and persistent state

---

# Phase 1 — Deploy the cloud service

**Goal.** Move the coordinator off `127.0.0.1` and onto a real host, so the edge nodes
talk to it over the internet.

**Why it matters.** Your project is titled *Edge–Cloud*. Until this is done, the
"cloud" is a second terminal window on the same laptop, and an examiner who asks to
see the distributed architecture has nothing to look at. This is the single highest-value
item in the whole roadmap and takes about half an hour, most of it waiting for a build.

**Prerequisites.** A GitHub account, a Render account (free, sign in with GitHub), and
a trained model at `ml_models/artifacts/forecaster.joblib`.

**Files touched.** None — `deploy/render.yaml`, `deploy/Dockerfile`,
`deploy/Procfile` and `deploy/requirements-cloud.txt` already exist.

## Step 1.1 — Push to GitHub

```powershell
git init
git add .
git commit -m "Edge-cloud agentic inventory rebalancing"
git branch -M main
git remote add origin https://github.com/<you>/<repo>.git
git push -u origin main
```

Two checks before pushing:

```powershell
git ls-files ml_models/artifacts/forecaster.joblib   # MUST print the path
git ls-files data/kaggle/train.csv                   # MUST print nothing
```

The first is the trained model. Without it the deployed service starts anyway and
silently falls back to a seasonal moving average — your demo would run on the fallback
forecaster and you would have no indication. The second is the Kaggle data, which must
stay out of the repository.

## Step 1.2 — Deploy

Render → **New +** → **Blueprint** → select your repository. It reads
`deploy/render.yaml` and configures itself.

If Blueprint misbehaves, use **New + → Web Service** and set it manually:

| Field | Value |
|---|---|
| Runtime | Python 3 |
| Build command | `pip install -r deploy/requirements-cloud.txt` |
| Start command | `uvicorn cloud_service.main:app --host 0.0.0.0 --port $PORT` |
| Health check path | `/health` |
| Instance type | Free |

Add an environment variable `API_KEY` with any string you choose. Build takes 3–5
minutes.

**Why a separate requirements file?** The root `requirements.txt` also installs
Streamlit, Matplotlib and the training stack, none of which the API imports. On a
constrained free-tier builder that is wasted time and a real chance of failure.

## Step 1.3 — Verify the deployment itself

Open `https://<your-app>.onrender.com/health`:

```json
{"status":"ok","uptime_seconds":12.4,"sim_day":0,
 "stores_reporting":[],"forecaster_trained":true}
```

**`forecaster_trained` must be `true`.** This is the check people skip. If it is
`false`, stop and fix the committed artifact before going further.

Then confirm `https://<your-app>.onrender.com/docs` renders the API page, and:

```bash
curl https://<your-app>.onrender.com/api/v1/config
```

should return your stores, products and policy thresholds.

## Step 1.4 — Point the edges at it

Edit `.env` in the project folder:

```
CLOUD_URL=https://<your-app>.onrender.com
API_KEY=<the same string you set on Render>
```

Use `.env` rather than a shell variable: it persists across terminals, and you would
otherwise have to set it in all four windows.

Then, each in its own terminal with `.venv\Scripts\activate` first:

```powershell
python -m edge_service.main --store-id S1 --tick-seconds 3
python -m edge_service.main --store-id S2 --tick-seconds 3
python -m edge_service.main --store-id S3 --tick-seconds 3
streamlit run dashboard/app.py
```

## Step 1.5 — Prove it is genuinely distributed

Optional but very hard to argue with in a viva: run one edge node on a **different
machine** — a friend's laptop, or a second device on your phone's hotspot. Clone the
repo there, set the same `.env`, and start `--store-id S3`. Now the chain spans two
physical devices and a hosted service.

## Verification checklist

- [ ] `/health` shows `forecaster_trained: true`
- [ ] `/health` lists all three stores under `stores_reporting` once edges are running
- [ ] The dashboard, pointed at the Render URL, shows live inventory
- [ ] A transfer appears and the receiving edge logs `EXPECT`
- [ ] Stopping the cloud (Render → Suspend) leaves the edges trading, logging
      "cloud unreachable"; resuming it recovers within one tick

That last one is worth rehearsing. It demonstrates the fault tolerance claim rather
than asserting it.

## Common failures

| Symptom | Cause |
|---|---|
| `forecaster_trained: false` | `.joblib` not committed |
| 401 on every edge tick | `API_KEY` differs between Render and `.env` |
| First tick logs "cloud unreachable" | Free instance waking from sleep (30–60 s). Not a bug — the edge retries |
| Build fails on LightGBM | Remove `lightgbm` from `deploy/requirements-cloud.txt`, uninstall it locally, re-run `train_forecaster` so it falls back to scikit-learn, and commit that artifact. The model must be loadable by whatever the server has |
| Ticks feel slow | Real network latency. Use `--tick-seconds 3` or higher |

## Definition of done

Three edge processes on your laptop, reporting to a public HTTPS URL, with the
dashboard rendering live data from that URL, and a screenshot of `/health` showing
`forecaster_trained: true` for your report.

---

# Phase 2 — Persistent state

**Goal.** Survive a cloud restart without losing transfer history.

**Why it matters.** `StateStore` holds everything in a Python dictionary. Render
restarts free instances routinely — on deploy, on idle timeout, on any crash. Live
state rebuilds within one tick because edges report full state, so the *system* keeps
working, but the transfer log, KPIs and cumulative loss counters are gone. In
production that history is the audit trail: it is the record of what the system
decided and why. Losing it is not acceptable.

**Prerequisites.** Phase 1.

**Files touched.**

| File | Change |
|---|---|
| `cloud_service/state_store.py` | Add a persistent implementation alongside the in-memory one |
| `cloud_service/main.py` | Choose the implementation at start-up |
| `configs/config.yaml` | New `cloud.storage` setting |
| `scripts/smoke_test.py` | Tests that survive a simulated restart |

## Step 2.1 — Start with SQLite, not Postgres

SQLite needs no server, no credentials, and no extra dependency — it is in the Python
standard library. Use it to get the interface right. Moving to Postgres later is a
change of connection string plus SQL dialect, once you already know exactly which
operations you need.

On Render's free tier the filesystem is **ephemeral**: a SQLite file is wiped on
redeploy. That is fine for development and for your demo. For genuine durability you
attach a persistent disk (paid) or move to a hosted Postgres. Say this plainly rather
than claiming durability you do not have.

## Step 2.2 — Define the schema

Three tables mirror what `StateStore` holds today:

```sql
CREATE TABLE IF NOT EXISTS store_state (
    store_id      TEXT PRIMARY KEY,
    sim_day       INTEGER NOT NULL,
    as_of_date    TEXT    NOT NULL,
    received_at   TEXT    NOT NULL,
    payload       TEXT    NOT NULL      -- the StoreStateUpdate as JSON
);

CREATE TABLE IF NOT EXISTS transfers (
    transfer_id   TEXT PRIMARY KEY,
    sim_day       INTEGER NOT NULL,
    created_at    TEXT    NOT NULL,
    from_store_id TEXT    NOT NULL,
    to_store_id   TEXT    NOT NULL,
    product_id    TEXT    NOT NULL,
    quantity      INTEGER NOT NULL,
    net_benefit   REAL    NOT NULL,
    status        TEXT    NOT NULL,
    payload       TEXT    NOT NULL      -- full TransferRecommendation as JSON
);

CREATE INDEX IF NOT EXISTS idx_transfers_day ON transfers(sim_day);

CREATE TABLE IF NOT EXISTS delivery_log (
    transfer_id   TEXT NOT NULL,
    store_id      TEXT NOT NULL,
    delivered_at  TEXT NOT NULL,
    PRIMARY KEY (transfer_id, store_id)
);
```

`delivery_log` replaces the in-memory `undelivered` dictionary and is the important
one. Today, each edge receives each transfer exactly once because the cloud pops it
off a list. If that list is lost in a restart, an edge could receive the same transfer
twice and apply it twice. The table makes "has this store already been told?" a
durable fact.

Storing the full object as JSON in `payload` alongside indexed columns is deliberate:
you get queryable fields for the dashboard without having to migrate the schema every
time a field is added to `TransferRecommendation`.

## Step 2.3 — Implement behind the same interface

```python
class SqliteStateStore:
    """Same public interface as StateStore, backed by a file."""

    def __init__(self, path: str = "data/cloud_state.db"):
        self._lock = threading.RLock()
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False because uvicorn serves on several threads;
        # the RLock above is what actually serialises access.
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.executescript(SCHEMA)
        self._db.commit()

    def record_state(self, update: StoreStateUpdate) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO store_state VALUES (?,?,?,?,?) "
                "ON CONFLICT(store_id) DO UPDATE SET "
                "  sim_day=excluded.sim_day, as_of_date=excluded.as_of_date,"
                "  received_at=excluded.received_at, payload=excluded.payload",
                (update.store_id, update.sim_day, str(update.as_of_date),
                 datetime.utcnow().isoformat(), update.model_dump_json()),
            )
            self._db.commit()

    def pop_transfers_for(self, store_id: str) -> List[TransferRecommendation]:
        """Transfers this store has not yet been told about — durably recorded."""
        with self._lock:
            rows = self._db.execute(
                "SELECT payload FROM transfers t "
                "WHERE (t.from_store_id = ? OR t.to_store_id = ?) "
                "  AND NOT EXISTS (SELECT 1 FROM delivery_log d "
                "                  WHERE d.transfer_id = t.transfer_id AND d.store_id = ?)",
                (store_id, store_id, store_id),
            ).fetchall()
            transfers = [TransferRecommendation.model_validate_json(r[0]) for r in rows]
            now = datetime.utcnow().isoformat()
            self._db.executemany(
                "INSERT OR IGNORE INTO delivery_log VALUES (?,?,?)",
                [(t.transfer_id, store_id, now) for t in transfers],
            )
            self._db.commit()
            return transfers
```

Implement the remaining methods the same way: `record_metrics`, `all_metrics`,
`register_result`, `mark_received`, `recent_transfers`, `kpis`, `reset`,
`stores_reporting`, `all_stores_reported_day`. Keep metrics in memory if you prefer —
they are recomputed every tick and are not an audit record.

## Step 2.4 — Select at start-up

```yaml
# configs/config.yaml
cloud:
  storage: "sqlite"        # "memory" | "sqlite"
  db_path: "data/cloud_state.db"
```

```python
# cloud_service/main.py
state = (
    SqliteStateStore(cfg.cloud.db_path)
    if getattr(cfg.cloud, "storage", "memory") == "sqlite"
    else StateStore()
)
```

Keeping `memory` as an option matters: your offline evaluation scripts run thousands
of coordination rounds and have no reason to touch a disk.

## Step 2.5 — Test that it actually persists

The test that matters is not "it writes rows" but "a restart changes nothing":

```python
store = SqliteStateStore("/tmp/test_state.db")
store.register_result(some_result)
first = store.pop_transfers_for("S1")

del store                                   # simulate a process restart
store = SqliteStateStore("/tmp/test_state.db")

again = store.pop_transfers_for("S1")
assert first and not again, "a restart must not re-deliver transfers"
assert len(store.recent_transfers()) == len(first), "history must survive"
```

Add this to `scripts/smoke_test.py` as section 10.

## Verification checklist

- [ ] Transfers written to the database appear in `/api/v1/transfers` after a restart
- [ ] `pop_transfers_for` never returns the same transfer twice to the same store,
      across a restart
- [ ] Offline evaluation scripts still run with `storage: memory`
- [ ] Smoke test passes, including the new restart test
- [ ] The database file is in `.gitignore`

## Common failures

| Symptom | Cause |
|---|---|
| `sqlite3.ProgrammingError: objects created in a thread` | Missing `check_same_thread=False` |
| `database is locked` | Concurrent writes without the lock, or a missing `commit()` |
| Transfers delivered twice after restart | `delivery_log` not written in the same transaction as the read |
| Database empty on Render after deploy | Ephemeral filesystem — expected on free tier; document it |

## Definition of done

The cloud can be restarted mid-demo and the dashboard's transfer history is intact,
with no transfer re-delivered to any edge.

## Moving to Postgres later

When you need real durability: add `psycopg[binary]`, change the connection, replace
`INSERT ... ON CONFLICT` (already Postgres-compatible syntax) and `?` placeholders
with `%s`. Because every query lives in one class, this is an afternoon, not a
rewrite — which is the whole reason for putting state behind an interface in the
first place.
