# Phases 3–4: Security and human approval

---

# Phase 3 — Per-store authentication

**Goal.** Give each store its own credential, and reject a store that reports state
for a store it is not.

**Why it matters.** Today there is one shared `API_KEY`. Any holder can post state as
any store. Since inventory decisions follow directly from reported state, a store that
reported a false shortage would pull stock from its neighbours — and the audit log
would show a legitimate-looking transfer. The current model also makes key rotation
all-or-nothing: change it and every store stops working at once.

**Prerequisites.** Phase 1 (you need a public endpoint before protecting it is
meaningful).

**Files touched.**

| File | Change |
|---|---|
| `common/config.py` | Load per-store keys from the environment |
| `cloud_service/main.py` | Replace `require_api_key` with a store-aware dependency |
| `edge_service/main.py` | Send that store's own key |
| `.env.example` | Document the new variables |

## Step 3.1 — Keys per store, from the environment

Never put credentials in `config.yaml` — it is committed. Use environment variables,
one per store:

```
STORE_KEY_S1=b7f3c1e9a24d8f60...
STORE_KEY_S2=4e91d7a0c65b38f2...
STORE_KEY_S3=9c2a5f81e703b46d...
```

Generate them properly:

```python
python -c "import secrets; print(secrets.token_hex(32))"
```

Loader:

```python
def store_api_keys() -> Dict[str, str]:
    """Map store_id -> secret, read from STORE_KEY_<id> environment variables."""
    load_dotenv_if_present()
    keys = {}
    for name, value in os.environ.items():
        if name.startswith("STORE_KEY_") and value.strip():
            keys[name[len("STORE_KEY_"):]] = value.strip()
    return keys
```

## Step 3.2 — Bind the credential to the claim

The important part is not checking that a key is valid — it is checking that the key
belongs to *the store named in the payload*:

```python
def authenticate_store(
    update: StoreStateUpdate,
    x_api_key: Optional[str] = Header(default=None),
) -> StoreStateUpdate:
    keys = store_api_keys()
    if not keys:
        return update                      # unauthenticated mode, local demo only

    expected = keys.get(update.store_id)
    if expected is None:
        raise HTTPException(403, f"No credential configured for store {update.store_id}")

    # Constant-time comparison: a plain != leaks key material through timing.
    if not x_api_key or not secrets.compare_digest(x_api_key, expected):
        raise HTTPException(401, "Invalid credential for this store")
    return update


@app.post("/api/v1/state", response_model=StateUpdateResponse)
def post_state(update: StoreStateUpdate = Depends(authenticate_store)):
    ...
```

`secrets.compare_digest` rather than `==` is not paranoia: string comparison exits at
the first differing byte, so response time leaks how much of a guessed key was
correct. It costs nothing to do correctly.

Note the fallback: with no `STORE_KEY_*` variables set, the service stays open. That
keeps the local demo frictionless. Log a warning at start-up so an unauthenticated
production deployment is never silent:

```python
if not store_api_keys():
    print("[cloud] WARNING: no STORE_KEY_* configured - running unauthenticated")
```

## Step 3.3 — Edge sends its own key

```python
key = os.getenv(f"STORE_KEY_{self.store_id}", "") or api_key()
if key:
    self.session.headers["X-API-Key"] = key
```

Each store's `.env` then carries only its own credential — which is the point. A
compromised store cannot impersonate another, and you can rotate one key without
touching the rest.

## Step 3.4 — Protect the write endpoints too

`/api/v1/coordinate` and `/api/v1/reset` change system state and currently accept the
shared key. Give them a separate admin credential (`ADMIN_API_KEY`); a store node has
no business forcing a coordination round or wiping history.

Read endpoints used by the dashboard can stay open for a demo. In production they
expose commercial data and should sit behind the admin credential or a session login.

## Verification checklist

- [ ] Correct key for the right store → 200
- [ ] Correct key but a different store's id in the payload → 401
- [ ] Missing header with keys configured → 401
- [ ] No keys configured → open, with a start-up warning
- [ ] `/api/v1/reset` rejects a store key, accepts the admin key
- [ ] Rotating one store's key leaves the other two working

Add these as smoke tests using FastAPI's `TestClient` — they are fast and they are
exactly the assertions a reviewer would want to see.

## Common failures

| Symptom | Cause |
|---|---|
| All stores 401 after adding keys | Edge still sends the old shared `API_KEY` |
| Works locally, fails on Render | Environment variables not set in the dashboard |
| Key visible in a screenshot | Never print the key in logs; log only the store id |

## Definition of done

Three distinct credentials, each working only for its own store, with the write
endpoints on a separate admin credential.

---

# Phase 4 — Human approval workflow

**Goal.** A recommendation does not move stock until a person approves it.

**Why it matters.** No retail chain lets software dispatch inventory unsupervised on
day one, and the papers in your literature survey say the same — Jannelli et al.
explicitly keep a human in the loop, and Flowr treats oversight as a design
requirement. Approval is also what makes your explanation layer *useful* rather than
decorative: the explanation exists so that the approver can make a decision. Without
an approver, nobody ever reads it.

**Prerequisites.** Phase 2 — approvals must survive a restart, or a manager's decision
disappears when Render recycles the instance.

**Files touched.**

| File | Change |
|---|---|
| `common/schemas.py` | Extend the `status` lifecycle, add approval metadata |
| `cloud_service/main.py` | Approve and reject endpoints; filter what edges receive |
| `edge_service/main.py` | Only ship APPROVED transfers |
| `dashboard/app.py` | Approve/reject controls |
| `configs/config.yaml` | `policy.require_approval` |

## Step 4.1 — Extend the lifecycle

Today: `PENDING → DISPATCHED → RECEIVED`. The field exists but nothing enforces it.

```
PROPOSED ──approve──► APPROVED ──► DISPATCHED ──► RECEIVED
    │
    └───reject───► REJECTED
    │
    └───expire───► EXPIRED        (nobody acted within the horizon)
```

`EXPIRED` matters more than it looks. A transfer proposed on the basis of Monday's
forecast is stale by Thursday — the shortage may have resolved or worsened. Add an
expiry (one or two ticks) so approving an old recommendation is impossible rather than
merely unwise.

```python
class TransferStatus(str, Enum):
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED  = "EXPIRED"
    DISPATCHED = "DISPATCHED"
    RECEIVED = "RECEIVED"


class TransferRecommendation(BaseModel):
    ...
    status: TransferStatus = TransferStatus.PROPOSED
    decided_by: Optional[str] = None
    decided_at: Optional[datetime] = None
    decision_note: Optional[str] = None
    expires_after_day: Optional[int] = None
```

`decision_note` is worth capturing. When a manager rejects a recommendation the system
thought was worth ₹1,630, the reason is information the system does not have — a
delivery already en route, a damaged pallet, a store closing early. Collected over
months, rejection notes are the best available guide to what your model is missing.

## Step 4.2 — Approval endpoints

```python
@app.post("/api/v1/transfers/{transfer_id}/approve")
def approve(transfer_id: str, decision: Decision, _=Depends(require_admin)):
    transfer = state.get_transfer(transfer_id)
    if transfer is None:
        raise HTTPException(404, "Unknown transfer")
    if transfer.status != TransferStatus.PROPOSED:
        raise HTTPException(409, f"Cannot approve a transfer in state {transfer.status}")
    if transfer.expires_after_day and state.sim_day > transfer.expires_after_day:
        state.set_status(transfer_id, TransferStatus.EXPIRED)
        raise HTTPException(409, "Recommendation has expired; wait for a fresh one")
    state.record_decision(transfer_id, TransferStatus.APPROVED,
                          decision.approver, decision.note)
    return {"transfer_id": transfer_id, "status": "APPROVED"}
```

The `409` on a non-`PROPOSED` transfer is the guard that matters: without it, two
managers clicking simultaneously both "approve" the same transfer, and the edge could
ship twice.

## Step 4.3 — Only approved transfers reach the edge

One line in `pop_transfers_for`:

```sql
AND t.status = 'APPROVED'
```

Everything else stays as it is. The edge never learns that rejected transfers existed,
which is correct — it is not the edge's decision.

## Step 4.4 — Make it optional

```yaml
policy:
  require_approval: false      # true in production; false for an unattended demo
```

When `false`, the coordinator writes transfers straight to `APPROVED`. Keep this
switch: your offline evaluation runs 45 simulated days with nobody watching, and a
demo where every transfer needs a click is a worse demo.

## Step 4.5 — Dashboard controls

In the recommendation expander, beneath the explanation:

```python
col1, col2 = st.columns(2)
if col1.button("Approve", key=f"ok_{t['transfer_id']}"):
    post(f"/api/v1/transfers/{t['transfer_id']}/approve",
         {"approver": approver_name, "note": note})
    st.rerun()
if col2.button("Reject", key=f"no_{t['transfer_id']}"):
    post(f"/api/v1/transfers/{t['transfer_id']}/reject",
         {"approver": approver_name, "note": note})
    st.rerun()
```

Put the buttons *after* the explanation, never before it. The ordering is the point:
the manager reads why, then decides. A one-line note field beside them costs nothing
and captures the reasoning above.

For the viva this is a strong moment — approve a transfer on screen and watch the
donor terminal print `SHIP` a few seconds later. It makes the whole loop visible in
one gesture.

## Step 4.6 — What to measure

Once approvals are collected, the approval rate becomes an evaluation metric in its
own right: the share of recommendations a human accepts. A system at 95% acceptance
is trusted; one at 40% is being second-guessed and the policy thresholds need
revisiting. Report it alongside cost and fill rate.

## Verification checklist

- [ ] A `PROPOSED` transfer is not delivered to any edge
- [ ] After approval it is delivered exactly once
- [ ] Approving twice returns 409, and the edge ships once
- [ ] A rejected transfer is never delivered and keeps its note
- [ ] A transfer past its expiry cannot be approved
- [ ] With `require_approval: false`, behaviour is unchanged from today
- [ ] Approvals survive a cloud restart (this is why Phase 2 comes first)

## Common failures

| Symptom | Cause |
|---|---|
| Edge ships a rejected transfer | Status filter missing from `pop_transfers_for` |
| Double dispatch | No state guard on the approve endpoint |
| Offline evaluation stalls | `require_approval` left `true` in the evaluation config |
| Buttons do nothing | Streamlit needs `st.rerun()` after the POST |

## Definition of done

No stock moves without a recorded decision, every decision carries an approver and a
timestamp, and the decision log survives a restart.
