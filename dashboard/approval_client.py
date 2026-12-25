"""
Pure-Python helpers for the Streamlit dashboard approval workflow (Phase 9).

Kept free of Streamlit imports so validation, error classification, secret
redaction, response verification, and table formatting are directly unit- and
integration-testable with pytest.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

import requests

DEFAULT_REQUEST_TIMEOUT_SECONDS = 30.0
MAX_APPROVER_LENGTH = 120
MAX_NOTE_LENGTH = 500
ACTION_TARGET_STATUS: Dict[str, str] = {
    "approve": "APPROVED",
    "reject": "REJECTED",
}
STATUS_COLOURS: Dict[str, str] = {
    "SHORTAGE": "#ffd6d6",
    "LOW": "#fff2cc",
    "HEALTHY": "#e8f5e9",
    "EXCESS": "#e3f0ff",
}
STATUS_TEXT_COLOUR = "#111827"
_SAFE_TRANSFER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def status_cell_style(status: object) -> str:
    """Return theme-safe inline CSS pairing light status tints with dark text."""
    colour = STATUS_COLOURS.get(str(status), "")
    if not colour:
        return ""
    return f"background-color: {colour}; color: {STATUS_TEXT_COLOUR}"


def next_history_status_filter(
    available_statuses: List[str],
    current_selection: Optional[List[str]],
    seen_statuses: Optional[List[str]],
    *,
    ensure_status: Optional[str] = None,
) -> List[str]:
    """
    Compute the next ``history_status_filter`` selection cleanly.

    * Initializes to all available statuses on first render.
    * Removes statuses no longer present in ``available_statuses``.
    * Auto-includes newly appearing statuses (not in ``seen_statuses``) so
      transitions like ``EXPIRED`` -> ``EXPIRED + APPROVED/RECEIVED`` stay visible
      without undoing intentional user deselections of already-seen statuses.
    * Always ensures ``ensure_status`` (e.g. a just-submitted Approve/Reject
      status) is selected when present in ``available_statuses``.
    * Falls back to all available statuses if every prior selection vanished.
    """
    if current_selection is None:
        return list(available_statuses)

    available_set = set(available_statuses)
    seen_set = set(seen_statuses or [])
    existing = [str(s) for s in current_selection]
    removed = [s for s in existing if s not in available_set]
    next_selection = [s for s in existing if s in available_set]

    for status in available_statuses:
        if status not in seen_set and status not in next_selection:
            next_selection.append(status)

    if ensure_status and ensure_status in available_set and ensure_status not in next_selection:
        next_selection.append(ensure_status)

    if removed and not next_selection:
        return list(available_statuses)
    return next_selection


@dataclass(frozen=True)
class DecisionResult:
    """Structured outcome of an approve/reject API call."""

    ok: bool
    transfer_id: str
    status: Optional[str] = None
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    decision_note: Optional[str] = None
    error_kind: Optional[str] = None
    message: str = ""
    status_code: Optional[int] = None
    refresh_needed: bool = False


def dashboard_timeout_seconds(default: float = DEFAULT_REQUEST_TIMEOUT_SECONDS) -> float:
    """Read optional DASHBOARD_TIMEOUT_SECONDS env override (must be positive)."""
    raw = os.getenv("DASHBOARD_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return float(default)
    try:
        value = float(raw)
    except ValueError:
        return float(default)
    return value if value > 0 else float(default)


def redact_secret(text: str, secret: str = "") -> str:
    """Remove any accidental occurrence of an API key from displayed messages."""
    cleaned = str(text or "")
    token = (secret or "").strip()
    if token and token in cleaned:
        cleaned = cleaned.replace(token, "***")
    return cleaned


def _extract_error_detail(response: requests.Response, secret: str = "") -> str:
    detail = ""
    try:
        body = response.json()
        if isinstance(body, dict) and "detail" in body:
            raw_detail = body["detail"]
            detail = raw_detail if isinstance(raw_detail, str) else str(raw_detail)
    except ValueError:
        detail = response.reason or ""
    return redact_secret(detail.strip(), secret)[:240]


def validate_decision_inputs(
    transfer_id: str,
    action: str,
    approver: str,
    note: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Optional[str]]], Optional[str]]:
    """Validate transfer_id, action, approver, and optional note before network I/O."""
    tid = (transfer_id or "").strip()
    if not _SAFE_TRANSFER_ID_RE.fullmatch(tid):
        return None, "Invalid transfer ID format."

    normalized_action = (action or "").strip().lower()
    if normalized_action not in ACTION_TARGET_STATUS:
        return None, f"Unsupported decision action '{action}'."

    cleaned_approver = (approver or "").strip()
    if not cleaned_approver:
        return None, "Enter an Approver name in the sidebar before submitting a decision."
    if len(cleaned_approver) > MAX_APPROVER_LENGTH:
        return None, f"Approver name must be at most {MAX_APPROVER_LENGTH} characters."

    cleaned_note: Optional[str] = None
    if note is not None:
        stripped = note.strip()
        if len(stripped) > MAX_NOTE_LENGTH:
            return None, f"Decision note must be at most {MAX_NOTE_LENGTH} characters."
        cleaned_note = stripped or None

    return {"approver": cleaned_approver, "note": cleaned_note}, None


def is_proposal_expired(transfer: Dict[str, object], current_sim_day: int) -> bool:
    """Return True when a PROPOSED transfer has passed its expires_after_day."""
    status = str(transfer.get("status", "")).upper()
    if status != "PROPOSED":
        return False
    expiry = transfer.get("expires_after_day")
    if expiry is None:
        return False
    try:
        return int(current_sim_day) > int(expiry)
    except (TypeError, ValueError):
        return False


def classify_http_error(
    status_code: int,
    detail: str = "",
    secret: str = "",
) -> Tuple[str, str, bool]:
    """Return ``(error_kind, user_message, refresh_needed)`` for an HTTP error."""
    safe_detail = redact_secret(detail.strip(), secret)
    suffix = f" ({safe_detail})" if safe_detail else ""

    if status_code == 401:
        return (
            "auth",
            f"Authentication failed (HTTP 401){suffix}. "
            "Verify ADMIN_API_KEY in .env or enter the valid key in the sidebar.",
            False,
        )
    if status_code == 404:
        return (
            "not_found",
            f"Transfer not found (HTTP 404){suffix}. "
            "The cloud state may have reset; refreshing view.",
            True,
        )
    if status_code == 409:
        return (
            "conflict",
            f"Decision rejected (HTTP 409){suffix}. "
            "This transfer may already be decided or expired; refreshing view.",
            True,
        )
    if status_code == 422:
        return (
            "validation",
            f"Invalid decision request (HTTP 422){suffix}. Check approver name and note.",
            False,
        )
    if status_code == 503:
        return (
            "unavailable",
            f"Cloud service unavailable (HTTP 503){suffix}. "
            "Ensure ADMIN_API_KEY is configured and the cloud database is reachable.",
            False,
        )
    return (
        "http_error",
        f"Cloud returned HTTP {status_code}{suffix}.",
        False,
    )


def classify_fetch_error(exc: Exception, url: str, secret: str = "") -> Tuple[str, str]:
    """Return ``(error_kind, safe_user_message)`` for a snapshot GET failure."""
    if isinstance(exc, requests.HTTPError) and exc.response is not None:
        code = exc.response.status_code
        detail = _extract_error_detail(exc.response, secret)
        kind, msg, _ = classify_http_error(code, detail, secret)
        if code == 401:
            return kind, (
                f"Authentication failed (HTTP 401) connecting to {url}. "
                "Set ADMIN_API_KEY in .env or enter it in the sidebar."
            )
        return kind, f"Error from cloud service at {url}: {msg}"
    if isinstance(exc, requests.Timeout):
        return (
            "timeout",
            f"Timed out waiting for the cloud service at {url}. "
            "If hosted on a free tier, it may be waking up; wait a moment and retry.",
        )
    if isinstance(exc, requests.ConnectionError):
        return (
            "unreachable",
            f"Cannot reach the cloud service at {url}. Confirm it is running and reachable.",
        )
    safe = redact_secret(str(exc), secret)[:240]
    return "error", f"Failed to load data from {url}: {safe}"


def submit_decision(
    url: str,
    transfer_id: str,
    action: str,
    key: str,
    approver: str,
    note: Optional[str] = None,
    *,
    timeout: float = DEFAULT_REQUEST_TIMEOUT_SECONDS,
    http_post: Optional[Callable[..., requests.Response]] = None,
) -> DecisionResult:
    """
    Submit an admin approve/reject decision and strictly verify the response.

    Never returns ``ok=True`` unless the cloud replies 2xx JSON containing both
    the matching ``transfer_id`` and the expected target status (``APPROVED``
    or ``REJECTED``). Never includes ``key`` in any returned message.
    """
    tid = (transfer_id or "").strip()
    normalized_action = (action or "").strip().lower()

    payload, validation_error = validate_decision_inputs(tid, normalized_action, approver, note)
    if validation_error is not None or payload is None:
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="validation",
            message=validation_error or "Invalid decision input.",
            refresh_needed=False,
        )

    expected_status = ACTION_TARGET_STATUS[normalized_action]
    headers = {"Content-Type": "application/json"}
    token = (key or "").strip()
    if token:
        headers["X-API-Key"] = token

    post_fn = http_post if http_post is not None else requests.post
    endpoint = f"{url.rstrip('/')}/api/v1/transfers/{tid}/{normalized_action}"

    try:
        response = post_fn(endpoint, json=payload, headers=headers, timeout=timeout)
    except requests.Timeout:
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="timeout",
            message=(
                f"Request timed out after {timeout:.0f}s while submitting {normalized_action} "
                f"for {tid}. Refresh to check whether the cloud recorded the decision before retrying."
            ),
            refresh_needed=False,
        )
    except requests.ConnectionError:
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="unreachable",
            message=(
                f"Cloud service is unreachable; could not {normalized_action} {tid}. "
                "The recommendation remains pending until connectivity returns."
            ),
            refresh_needed=False,
        )
    except requests.RequestException as exc:
        safe_exc = redact_secret(str(exc), token)[:200]
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="network",
            message=f"Network error while submitting {normalized_action} for {tid}: {safe_exc}",
            refresh_needed=False,
        )

    code = int(response.status_code)
    if not (200 <= code < 300):
        detail = _extract_error_detail(response, token)
        kind, msg, refresh_needed = classify_http_error(code, detail, token)
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind=kind,
            message=msg,
            status_code=code,
            refresh_needed=refresh_needed,
        )

    # Guard against proxy/HTML 200 pages or mismatched payloads claiming false success.
    try:
        body = response.json()
    except ValueError:
        body = None

    if not isinstance(body, dict):
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="invalid_response",
            message=(
                f"Unexpected non-JSON response (HTTP {code}) for {tid}. "
                "Refreshed status must be checked before assuming the decision succeeded."
            ),
            status_code=code,
            refresh_needed=True,
        )

    resp_tid = str(body.get("transfer_id", ""))
    resp_status = str(body.get("status", "")).upper()
    if resp_tid != tid or resp_status != expected_status:
        return DecisionResult(
            ok=False,
            transfer_id=tid,
            error_kind="invalid_response",
            message=(
                f"Cloud response mismatch for {tid}: expected status {expected_status}, "
                f"received '{resp_status or 'missing'}' for '{resp_tid or 'missing'}'."
            ),
            status_code=code,
            refresh_needed=True,
        )

    decided_by = redact_secret(str(body.get("decided_by") or payload["approver"] or ""), token)
    decided_at = body.get("decided_at")
    raw_note = body.get("decision_note")
    decision_note = redact_secret(str(raw_note), token) if raw_note is not None else None
    verb = "Approved" if expected_status == "APPROVED" else "Rejected"
    return DecisionResult(
        ok=True,
        transfer_id=tid,
        status=resp_status,
        decided_by=decided_by or None,
        decided_at=str(decided_at) if decided_at is not None else None,
        decision_note=decision_note,
        message=f"{verb} transfer {tid} (decided by {decided_by}).",
        status_code=code,
        refresh_needed=True,
    )


def format_decided_at(raw: object) -> str:
    """Format an ISO UTC timestamp cleanly for dashboard tables."""
    if not raw:
        return "-"
    text = str(raw)
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return text


def format_recommendation_rows(transfers: List[dict], currency: str) -> List[dict]:
    """Build summary table rows for the latest coordination round."""
    rows: List[dict] = []
    for t in transfers:
        expiry = t.get("expires_after_day")
        rows.append(
            {
                "ID": t.get("transfer_id", "-"),
                "From": t.get("from_store_name", t.get("from_store_id", "")),
                "To": t.get("to_store_name", t.get("to_store_id", "")),
                "Product": t.get("product_name", t.get("product_id", "")),
                "Qty": t.get("quantity", 0),
                "Status": t.get("status", "-"),
                "Risk": f"{t.get('risk_before', '-')} -> {t.get('risk_after', '-')}",
                f"Net benefit ({currency})": t.get("net_benefit", 0),
                "Expires": f"D{expiry}" if expiry is not None else "-",
            }
        )
    return rows


def format_transfer_history_rows(transfers: List[dict]) -> List[dict]:
    """Build audit-ready rows for the transfer history table."""
    rows: List[dict] = []
    for t in transfers:
        expiry = t.get("expires_after_day")
        rows.append(
            {
                "Day": t.get("sim_day", 0),
                "ID": t.get("transfer_id", "-"),
                "From": t.get("from_store_id", ""),
                "To": t.get("to_store_id", ""),
                "Product": t.get("product_name", t.get("product_id", "")),
                "Qty": t.get("quantity", 0),
                "Status": t.get("status", "-"),
                "Expires": f"D{expiry}" if expiry is not None else "-",
                "Decided by": t.get("decided_by") or "-",
                "Decided at": format_decided_at(t.get("decided_at")),
                "Note": t.get("decision_note") or "",
            }
        )
    return rows


def summarize_store_health(
    health_payload: Optional[dict],
) -> Tuple[List[dict], List[dict], str]:
    """
    Classify stale and missing stores from ``GET /api/v1/health/detailed``.

    Returns ``(stale_entries, missing_entries, banner_message)``. When all
    configured stores are healthy (or payload is unavailable), returns empty
    lists and an empty message.
    """
    if not isinstance(health_payload, dict):
        return [], [], ""

    stores = health_payload.get("stores")
    if not isinstance(stores, list):
        return [], [], ""

    stale: List[dict] = []
    missing: List[dict] = []
    parts: List[str] = []
    for entry in stores:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status", "")).upper()
        sid = str(entry.get("store_id", "?"))
        if status == "MISSING":
            missing.append(entry)
            parts.append(f"{sid} (MISSING)")
        elif status == "STALE":
            stale.append(entry)
            age = entry.get("last_seen_seconds_ago")
            try:
                age_label = f"{float(age):.0f}s ago" if age is not None else "stale"
            except (TypeError, ValueError):
                age_label = "stale"
            parts.append(f"{sid} (STALE, last seen {age_label})")

    if not parts:
        return [], [], ""

    threshold = health_payload.get("stale_threshold_seconds")
    threshold_note = f" (threshold: {threshold}s)" if threshold is not None else ""
    message = (
        f"Store heartbeat alert{threshold_note}: {', '.join(parts)}. "
        "Coordination waits for every configured store to report."
    )
    return stale, missing, message


def summarize_shortage_fallback(
    metrics_rows: Optional[List[dict]],
    stores_reporting: Optional[List[str]],
    expected_store_ids: Optional[List[str]],
) -> Tuple[str, str]:
    """
    Build ``(level, message)`` for the Alerts panel when no CRITICAL/WARNING
    coordination alerts are present.

    Priority:
    1. Any ``status == "SHORTAGE"`` row -> ``warning`` (never conflate ``shortage_qty > 0``).
    2. Fewer than all configured stores reporting -> ``info`` with ``reported/expected``
       count and ``LOW`` line count when nonzero.
    3. Any ``status == "LOW"`` row -> ``info`` noting zero lines below minimum cover and
       the count below target cover.
    4. Fully reporting network with no ``SHORTAGE``/``LOW`` rows -> ``success``.
    """
    rows = metrics_rows or []
    reporting_set = {str(sid) for sid in (stores_reporting or []) if str(sid).strip()}
    expected_set = {str(sid) for sid in (expected_store_ids or []) if str(sid).strip()}

    shortage_count = sum(
        1
        for row in rows
        if isinstance(row, dict) and str(row.get("status", "")).upper() == "SHORTAGE"
    )
    low_count = sum(
        1
        for row in rows
        if isinstance(row, dict) and str(row.get("status", "")).upper() == "LOW"
    )

    if shortage_count > 0:
        line_word = "line is" if shortage_count == 1 else "lines are"
        return (
            "warning",
            f"{shortage_count} {line_word} below minimum cover; "
            "coordination alerts may be awaiting full network reporting.",
        )

    if expected_set and (expected_set - reporting_set):
        reported_count = len(expected_set & reporting_set)
        base = (
            f"No shortage alerts yet; waiting for all configured stores to report "
            f"({reported_count}/{len(expected_set)})."
        )
        if low_count > 0:
            line_word = "line is" if low_count == 1 else "lines are"
            return "info", f"{base} {low_count} {line_word} LOW (below target cover)."
        return "info", base

    if low_count > 0:
        line_word = "line is" if low_count == 1 else "lines are"
        return (
            "info",
            f"No lines below minimum cover; {low_count} {line_word} LOW (below target cover).",
        )

    return "success", "No shortage alerts. Every store is above its minimum cover."
