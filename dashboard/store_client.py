"""
Strictly read-only pure-Python client for the Phase 19 Store Snapshot API.

Calls ONLY ``GET /api/v1/stores/{store_id}/snapshot?limit={limit}`` using the
selected store's own ``STORE_KEY_<store_id>`` credential. Kept completely free
of Streamlit imports so validation, schema verification, error handling, and
secret redaction are directly unit- and integration-testable with pytest.

Security invariants
-------------------
* Never reads or falls back to ``ADMIN_API_KEY``, legacy ``API_KEY``, or any
  other store's credential.
* Never loads ``.env`` implicitly.
* Rejects credential-bearing base URLs (embedded ``user:pass@host``).
* Never exposes API-key values, auth headers, or credential-bearing URLs in
  returned messages or formatted rows.
* Contains zero write methods (no dispatch, receipt, ack, approval, rejection,
  or state-mutation requests).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import requests
from pydantic import ValidationError

from common.config import store_api_key
from common.logging_config import redact_sensitive_text
from common.schemas import StoreSnapshot, TransferRecommendation
from dashboard.approval_client import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    dashboard_timeout_seconds,
    redact_secret,
)

DEFAULT_SNAPSHOT_LIMIT = 50
MIN_SNAPSHOT_LIMIT = 1
MAX_SNAPSHOT_LIMIT = 500
_SAFE_STORE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_DETAIL_LENGTH = 240


@dataclass(frozen=True)
class StoreSnapshotResult:
    """Structured outcome of a read-only ``GET /api/v1/stores/{store_id}/snapshot`` call."""

    ok: bool
    store_id: str
    snapshot: Optional[StoreSnapshot] = None
    error_kind: Optional[str] = None
    message: str = ""
    status_code: Optional[int] = None


def _safe_text(text: object, secret: str = "", limit: int = _MAX_DETAIL_LENGTH) -> str:
    """Redact API keys, auth headers, and URL credentials from untrusted text."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    cleaned = redact_secret(cleaned, secret)
    extra = (secret.strip(),) if secret and secret.strip() else ()
    cleaned = redact_sensitive_text(cleaned, extra_secrets=extra)
    return cleaned[:limit]


def _safe_base_url_for_display(raw_url: str, secret: str = "") -> str:
    """Return scheme://host[:port]/path without userinfo, query, or fragment."""
    cleaned = (raw_url or "").strip()
    try:
        parsed = urlsplit(cleaned)
        if parsed.scheme and parsed.hostname:
            port = f":{parsed.port}" if parsed.port is not None else ""
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            path = parsed.path.rstrip("/")
            return _safe_text(f"{parsed.scheme}://{host}{port}{path}", secret, limit=200)
    except ValueError:
        pass
    return _safe_text(cleaned, secret, limit=200) or "<invalid-url>"


def validate_base_url(raw_url: str) -> Tuple[Optional[str], Optional[str]]:
    """Validate an HTTP(S) base URL and reject embedded credentials or query strings."""
    cleaned = (raw_url or "").strip().rstrip("/")
    if not cleaned:
        return None, "Cloud service URL is required."
    try:
        parsed = urlsplit(cleaned)
    except ValueError:
        return None, "Cloud service URL is invalid."
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return None, "Cloud service URL must use http:// or https:// with a valid host."
    if parsed.username is not None or parsed.password is not None:
        return None, "Cloud service URL must not contain embedded credentials."
    if parsed.query or parsed.fragment:
        return None, "Cloud service URL must not contain query parameters or fragments."
    # Trigger port validation eagerly so malformed ports fail cleanly before HTTP I/O.
    try:
        _ = parsed.port
    except ValueError:
        return None, "Cloud service URL contains an invalid port."
    return cleaned, None


def validate_store_id(
    store_id: str,
    *,
    allowed_store_ids: Optional[Sequence[str]] = None,
) -> Tuple[Optional[str], Optional[str]]:
    """Validate an explicitly selected store identifier before building request URLs."""
    sid = (store_id or "").strip()
    if not sid or not _SAFE_STORE_ID_RE.fullmatch(sid):
        return None, "Invalid store ID format."
    if allowed_store_ids is not None and sid not in set(allowed_store_ids):
        return None, f"Unsupported store ID '{sid}'."
    return sid, None


def resolve_store_api_key(store_id: str, override_key: str = "") -> str:
    """Resolve ONLY ``STORE_KEY_<store_id>`` (or explicit override).

    Never reads ``ADMIN_API_KEY``, legacy ``API_KEY``, other stores' keys, or ``.env``.
    """
    explicit = (override_key or "").strip()
    if explicit:
        return explicit
    sid, err = validate_store_id(store_id)
    if err is not None or sid is None:
        return ""
    return store_api_key(sid, load_dotenv=False)


def cache_key_fingerprint(store_key: str) -> str:
    """Return a short non-reversible SHA-256 prefix for cache keying without raw keys."""
    token = (store_key or "").strip()
    if not token:
        return ""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _extract_error_detail(response: requests.Response, secret: str = "") -> str:
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict) and "detail" in body:
            raw_detail = body["detail"]
            detail = raw_detail if isinstance(raw_detail, str) else str(raw_detail)
    except ValueError:
        detail = response.reason or ""
    return _safe_text(detail, secret)


def classify_store_http_error(
    status_code: int,
    store_id: str,
    detail: str = "",
    secret: str = "",
) -> Tuple[str, str]:
    """Return ``(error_kind, safe_user_message)`` for a store snapshot HTTP failure."""
    safe_detail = _safe_text(detail, secret)
    suffix = f" ({safe_detail})" if safe_detail else ""
    sid = _safe_text(store_id, secret, limit=32) or "selected store"

    if status_code == 401:
        return (
            "auth",
            f"Authentication failed for store {sid} (HTTP 401){suffix}. "
            f"Verify STORE_KEY_{sid} matches the selected store (ADMIN_API_KEY is not accepted).",
        )
    if status_code == 404:
        return (
            "not_found",
            f"Store '{sid}' snapshot not found (HTTP 404){suffix}. "
            "Verify the selected store ID and cloud service URL.",
        )
    if status_code == 422:
        return (
            "validation",
            f"Invalid store snapshot request for {sid} (HTTP 422){suffix}. "
            f"Check that limit is between {MIN_SNAPSHOT_LIMIT} and {MAX_SNAPSHOT_LIMIT}.",
        )
    if status_code == 503:
        return (
            "unavailable",
            f"Store snapshot endpoint unavailable for {sid} (HTTP 503){suffix}. "
            "Ensure STORE_KEY_* credentials are configured and the cloud database is reachable.",
        )
    return (
        "http_error",
        f"Cloud returned HTTP {status_code} for store {sid}{suffix}.",
    )


def fetch_store_snapshot(
    url: str,
    store_id: str,
    store_key: str,
    *,
    limit: int = DEFAULT_SNAPSHOT_LIMIT,
    allowed_store_ids: Optional[Sequence[str]] = None,
    timeout: Optional[float] = None,
    http_get: Optional[Callable[..., requests.Response]] = None,
) -> StoreSnapshotResult:
    """Fetch and strictly validate ``GET /api/v1/stores/{store_id}/snapshot``.

    Never falls back to ``ADMIN_API_KEY``, legacy ``API_KEY``, or other stores'
    credentials, and never includes credentials or credential-bearing URLs in
    any returned message.
    """
    token = (store_key or "").strip()

    sid, sid_err = validate_store_id(store_id, allowed_store_ids=allowed_store_ids)
    if sid_err is not None or sid is None:
        return StoreSnapshotResult(
            ok=False,
            store_id=_safe_text(store_id, token, limit=32),
            error_kind="validation",
            message=sid_err or "Invalid store ID.",
        )

    base_url, url_err = validate_base_url(url)
    if url_err is not None or base_url is None:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="validation",
            message=url_err or "Invalid cloud service URL.",
        )

    if isinstance(limit, bool) or not isinstance(limit, int) or not (MIN_SNAPSHOT_LIMIT <= limit <= MAX_SNAPSHOT_LIMIT):
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="validation",
            message=f"Snapshot limit must be an integer between {MIN_SNAPSHOT_LIMIT} and {MAX_SNAPSHOT_LIMIT}.",
        )

    if not token:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="missing_key",
            message=f"Enter the API key for store {sid} (STORE_KEY_{sid}) to load its snapshot.",
        )

    safe_url = _safe_base_url_for_display(base_url, token)
    endpoint = f"{base_url}/api/v1/stores/{sid}/snapshot"
    req_timeout = float(timeout) if timeout is not None else dashboard_timeout_seconds(DEFAULT_REQUEST_TIMEOUT_SECONDS)
    if req_timeout <= 0:
        req_timeout = DEFAULT_REQUEST_TIMEOUT_SECONDS
    get_fn = http_get if http_get is not None else requests.get

    try:
        response = get_fn(
            endpoint,
            params={"limit": limit},
            headers={"X-API-Key": token},
            timeout=req_timeout,
        )
    except requests.Timeout:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="timeout",
            message=(
                f"Timed out waiting for store {sid} snapshot from {safe_url} "
                f"after {req_timeout:.0f}s. Retry in a moment."
            ),
        )
    except requests.ConnectionError:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="unreachable",
            message=f"Cannot reach the cloud service at {safe_url}. Confirm it is running and reachable.",
        )
    except requests.RequestException as exc:
        safe_exc = _safe_text(exc, token, limit=200)
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="network",
            message=f"Network error loading store {sid} snapshot from {safe_url}: {safe_exc}",
        )

    code = int(response.status_code)
    if not (200 <= code < 300):
        detail = _extract_error_detail(response, token)
        kind, msg = classify_store_http_error(code, sid, detail, token)
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind=kind,
            message=msg,
            status_code=code,
        )

    try:
        raw_body = response.json()
    except ValueError:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="invalid_response",
            message=(
                f"Unexpected non-JSON response (HTTP {code}) loading store {sid} snapshot "
                f"from {safe_url}."
            ),
            status_code=code,
        )

    if not isinstance(raw_body, dict):
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="invalid_response",
            message=f"Unexpected snapshot payload format (HTTP {code}) for store {sid}.",
            status_code=code,
        )

    try:
        snapshot = StoreSnapshot.model_validate(raw_body)
    except ValidationError:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="invalid_response",
            message=f"Cloud returned a malformed StoreSnapshot payload (HTTP {code}) for store {sid}.",
            status_code=code,
        )

    if snapshot.store_id != sid:
        return StoreSnapshotResult(
            ok=False,
            store_id=sid,
            error_kind="invalid_response",
            message=(
                f"Cloud response store mismatch: requested '{sid}', "
                f"received '{_safe_text(snapshot.store_id, token, limit=32) or 'missing'}'."
            ),
            status_code=code,
        )

    return StoreSnapshotResult(
        ok=True,
        store_id=sid,
        snapshot=snapshot,
        status_code=code,
    )


# --------------------------------------------------------------------------- #
# Read-only presentation helpers for future Store Operations UI
# --------------------------------------------------------------------------- #
def _format_utc(dt: Optional[datetime]) -> str:
    if dt is None:
        return "-"
    normalized = dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return normalized.strftime("%Y-%m-%d %H:%M UTC")


def format_inventory_rows(snapshot: StoreSnapshot) -> List[Dict[str, object]]:
    """Build display rows for the authenticated store's SKU inventory table."""
    return [
        {
            "SKU": m.product_id,
            "Product": m.product_name or m.product_id,
            "On hand": m.on_hand,
            "In transit": m.in_transit,
            "Fcst/day": m.avg_daily_demand,
            "Fcst 7d": m.forecast_horizon_total,
            "Cover (d)": m.days_of_cover,
            "Safety": m.safety_stock,
            "Short by": m.shortage_qty,
            "Spare": m.excess_qty,
            "Status": m.status.value,
            "Risk": m.stockout_risk.value,
            "Stockout day": m.projected_stockout_day,
        }
        for m in snapshot.metrics
    ]


def _format_transfer_rows(
    transfers: Sequence[TransferRecommendation],
    *,
    direction: str,
) -> List[Dict[str, object]]:
    is_out = direction == "OUT"
    rows: List[Dict[str, object]] = []
    for t in transfers:
        counterparty = (
            t.to_store_name or t.to_store_id
            if is_out
            else t.from_store_name or t.from_store_id
        )
        rows.append(
            {
                "Day": t.sim_day,
                "ID": t.transfer_id,
                "To" if is_out else "From": counterparty,
                "Product": t.product_name or t.product_id,
                "Recommended": t.quantity,
                "Shipped": t.shipped_qty,
                "Received": t.received_qty,
                "Status": t.status.value,
                "Expires": f"D{t.expires_after_day}" if t.expires_after_day is not None else "-",
                "Dispatched at": _format_utc(t.dispatched_at),
                "Received at": _format_utc(t.received_at),
            }
        )
    return rows


def format_outgoing_transfer_rows(snapshot: StoreSnapshot) -> List[Dict[str, object]]:
    """Build display rows for outgoing transfers (store as donor)."""
    return _format_transfer_rows(snapshot.outgoing_transfers, direction="OUT")


def format_incoming_transfer_rows(snapshot: StoreSnapshot) -> List[Dict[str, object]]:
    """Build display rows for incoming transfers (store as recipient)."""
    return _format_transfer_rows(snapshot.incoming_transfers, direction="IN")


def format_reconciliation_rows(snapshot: StoreSnapshot) -> List[Dict[str, object]]:
    """Build display rows for the store's derived reconciliation/discrepancy view."""
    return [
        {
            "Day": r.sim_day,
            "ID": r.transfer_id,
            "Direction": r.direction,
            "Counterparty": r.counterparty_store_name or r.counterparty_store_id,
            "Product": r.product_name or r.product_id,
            "Status": r.status.value,
            "Recommended": r.recommended_qty,
            "Shipped": r.shipped_qty,
            "Received": r.received_qty,
            "Shortfall": r.shortfall_qty,
            "Discrepancy": r.discrepancy_qty,
            "Result": r.reconciliation_status,
            "Dispatched at": _format_utc(r.dispatched_at),
            "Received at": _format_utc(r.received_at),
        }
        for r in snapshot.reconciliation
    ]


def format_delivery_state_rows(snapshot: StoreSnapshot) -> List[Dict[str, object]]:
    """Build read-only display rows for the store's delivery offers and acknowledgements."""
    return [
        {
            "Transfer ID": d.transfer_id,
            "Stage": d.stage.value,
            "Delivery ID": d.delivery_id,
            "Offered at": _format_utc(d.offered_at),
            "Acknowledged at": _format_utc(d.acknowledged_at),
            "State": "ACKNOWLEDGED" if d.acknowledged_at is not None else "PENDING_ACK",
        }
        for d in snapshot.delivery_states
    ]
