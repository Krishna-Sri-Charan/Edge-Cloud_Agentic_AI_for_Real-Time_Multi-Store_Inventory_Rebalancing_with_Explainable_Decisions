"""
Store Operations Dashboard — strictly read-only multi-store interface.

    streamlit run dashboard/store_app.py --server.port 8502

One reusable application serves every store configured in ``configs/config.yaml``
(S1, S2, S3). Operators select their store identity and authenticate using ONLY
that store's own ``STORE_KEY_<store_id>`` credential.

All data flows through ``dashboard.store_client.fetch_store_snapshot``
(``GET /api/v1/stores/{store_id}/snapshot``). This dashboard contains zero write
controls: dispatch, receipt application, and delivery acknowledgement remain the
responsibility of the autonomous Edge Agent.
"""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
import streamlit as st

# Allow "streamlit run dashboard/store_app.py" from the repo root to import common/ and dashboard/.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.config import cloud_base_url, load_config  # noqa: E402
from common.schemas import StoreHealthStatus, StoreSnapshot, TransferStatus  # noqa: E402
from dashboard.approval_client import (  # noqa: E402
    STATUS_TEXT_COLOUR,
    status_cell_style,
)
from dashboard.store_client import (  # noqa: E402
    DEFAULT_SNAPSHOT_LIMIT,
    MAX_SNAPSHOT_LIMIT,
    MIN_SNAPSHOT_LIMIT,
    cache_key_fingerprint,
    fetch_store_snapshot,
    format_delivery_state_rows,
    format_incoming_transfer_rows,
    format_inventory_rows,
    format_outgoing_transfer_rows,
    format_reconciliation_rows,
    resolve_store_api_key,
)

st.set_page_config(
    page_title="Store Operations Dashboard",
    page_icon="::",
    layout="wide",
)

RECON_COLOURS: Dict[str, str] = {
    "EXACT": "#e8f5e9",
    "SHORT": "#ffd6d6",
    "OVER": "#e3f0ff",
    "CANCELLED": "#f3e5f5",
    "LEGACY": "#eceff1",
    "IN_TRANSIT": "#e1f5fe",
    "AWAITING_DISPATCH": "#fff2cc",
    "PROPOSED": "#f5f5f5",
    "REJECTED": "#fce4ec",
    "EXPIRED": "#fff3e0",
}

_SESSION_DATA_KEYS: Tuple[str, ...] = (
    "store_auth_store_id",
    "store_auth_cloud_url",
    "store_auth_fingerprint",
    "store_auth_limit",
    "store_snapshot_data",
    "store_last_refreshed_at",
    "store_last_error",
    "store_last_error_kind",
    "store_inv_search",
    "store_inv_status",
    "store_out_status",
    "store_in_status",
    "store_recon_direction",
    "store_recon_result",
    "store_recon_only_disc",
)


# --------------------------------------------------------------------------- #
# Pure presentation helpers
# --------------------------------------------------------------------------- #
def _recon_cell_style(result: object) -> str:
    colour = RECON_COLOURS.get(str(result).upper(), "")
    if not colour:
        return ""
    return f"background-color: {colour}; color: {STATUS_TEXT_COLOUR}"


def _format_timestamp(dt: Optional[datetime]) -> str:
    if dt is None:
        return "Never reported"
    normalized = (
        dt.astimezone(timezone.utc) if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    )
    return normalized.strftime("%Y-%m-%d %H:%M UTC")


def _format_qty(value: object) -> str:
    if value is None or pd.isna(value):
        return "-"
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return str(value)


def _format_signed_qty(value: object) -> str:
    if value is None or pd.isna(value):
        return "-"
    try:
        return f"{int(value):+,}"
    except (TypeError, ValueError):
        return str(value)


def _enrich_transfer_rows(
    base_rows: List[Dict[str, object]],
    snapshot: StoreSnapshot,
    direction: str,
) -> List[Dict[str, object]]:
    """Attach derived reconciliation fields from ``snapshot.reconciliation`` to transfer rows."""
    recon_map = {
        r.transfer_id: r for r in snapshot.reconciliation if r.direction == direction
    }
    enriched: List[Dict[str, object]] = []
    for row in base_rows:
        tid = str(row.get("ID", ""))
        rec = recon_map.get(tid)
        item = dict(row)
        item["Shipped"] = _format_qty(item.get("Shipped"))
        item["Received"] = _format_qty(item.get("Received"))
        item["Recommended"] = _format_qty(item.get("Recommended"))
        if rec is not None:
            item["Shortfall"] = _format_qty(rec.shortfall_qty)
            item["Discrepancy"] = _format_signed_qty(rec.discrepancy_qty)
            item["Reconciliation"] = rec.reconciliation_status
        else:
            item["Shortfall"] = "-"
            item["Discrepancy"] = "-"
            item["Reconciliation"] = "-"
        enriched.append(item)
    return enriched


def _build_activity_rows(snapshot: StoreSnapshot) -> List[Dict[str, str]]:
    """Build a chronological, store-scoped activity feed strictly from snapshot fields."""
    events: List[Tuple[datetime, Dict[str, str]]] = []

    def _add(ts: Optional[datetime], actor: str, event: str, transfer_id: str, detail: str) -> None:
        if ts is None:
            return
        normalized = (
            ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
        )
        events.append(
            (
                normalized,
                {
                    "Time (UTC)": normalized.strftime("%Y-%m-%d %H:%M UTC"),
                    "Source": actor,
                    "Event": event,
                    "Transfer ID": transfer_id,
                    "Details": detail,
                },
            )
        )

    for direction, transfers in (
        ("OUT", snapshot.outgoing_transfers),
        ("IN", snapshot.incoming_transfers),
    ):
        for t in transfers:
            route = (
                f"{t.from_store_id} -> {t.to_store_id}"
            )
            item_label = f"{t.product_name or t.product_id} ({route}, qty {t.quantity:,})"
            _add(t.created_at, "Cloud Coordinator", f"Transfer recorded ({direction})", t.transfer_id, item_label)
            if t.decided_at is not None:
                who = t.decided_by or "Manager"
                if t.status in (TransferStatus.APPROVED, TransferStatus.REJECTED):
                    decision_label = f"Decision: {t.status.value}"
                else:
                    decision_label = f"Decision recorded (current status: {t.status.value})"
                _add(
                    t.decided_at,
                    "Manager Decision",
                    decision_label,
                    t.transfer_id,
                    f"Decided by {who} ({item_label})",
                )
            if t.dispatched_at is not None:
                shipped_text = _format_qty(t.shipped_qty)
                label = "Cancelled (0 shipped)" if t.shipped_qty == 0 else f"Dispatched ({shipped_text} units)"
                _add(t.dispatched_at, "Edge Agent (Donor)", label, t.transfer_id, item_label)
            if t.received_at is not None:
                recv_text = _format_qty(t.received_qty)
                _add(
                    t.received_at,
                    "Edge Agent (Receiver)",
                    f"Received ({recv_text} units)",
                    t.transfer_id,
                    item_label,
                )

    for d in snapshot.delivery_states:
        _add(
            d.offered_at,
            "Cloud Coordinator",
            f"Delivery offered ({d.stage.value})",
            d.transfer_id,
            f"ID {d.delivery_id}",
        )
        _add(
            d.acknowledged_at,
            "Edge Agent",
            f"Delivery acknowledged ({d.stage.value})",
            d.transfer_id,
            f"ID {d.delivery_id}",
        )

    events.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _ts, row in events]


def _clear_store_session_data(*, clear_credential_input: bool = False) -> None:
    for key in _SESSION_DATA_KEYS:
        st.session_state.pop(key, None)
    if clear_credential_input:
        st.session_state.pop("store_key_input", None)


def _perform_fetch(
    *,
    cloud_url: str,
    store_id: str,
    store_key: str,
    limit: int,
    allowed_store_ids: List[str],
) -> None:
    """Execute one read-only snapshot fetch and never retain stale data on failure."""
    result = fetch_store_snapshot(
        cloud_url,
        store_id,
        store_key,
        limit=limit,
        allowed_store_ids=allowed_store_ids,
    )
    if result.ok and result.snapshot is not None:
        st.session_state["store_auth_store_id"] = store_id
        st.session_state["store_auth_cloud_url"] = cloud_url.rstrip("/")
        st.session_state["store_auth_fingerprint"] = cache_key_fingerprint(store_key)
        st.session_state["store_auth_limit"] = limit
        st.session_state["store_snapshot_data"] = result.snapshot
        st.session_state["store_last_refreshed_at"] = datetime.now(timezone.utc)
        st.session_state.pop("store_last_error", None)
        st.session_state.pop("store_last_error_kind", None)
    else:
        for key in (
            "store_snapshot_data",
            "store_last_refreshed_at",
            "store_auth_store_id",
            "store_auth_cloud_url",
            "store_auth_fingerprint",
            "store_auth_limit",
        ):
            st.session_state.pop(key, None)
        st.session_state["store_last_error"] = result.message
        st.session_state["store_last_error_kind"] = result.error_kind or "error"


# --------------------------------------------------------------------------- #
# Session cleanup before widget instantiation (prevents cross-store leakage)
# --------------------------------------------------------------------------- #
if st.session_state.pop("_reset_store_auth", False):
    _clear_store_session_data(clear_credential_input=True)

cfg = load_config()
store_options = {s.id: f"{s.id} — {s.name}" for s in cfg.stores}
allowed_store_ids = list(store_options.keys())
default_url = os.getenv("CLOUD_URL", cloud_base_url(cfg, load_dotenv=False))

# --------------------------------------------------------------------------- #
# Sidebar: store selection & masked per-store authentication
# --------------------------------------------------------------------------- #
st.sidebar.title("Store Access")
selected_store_id = st.sidebar.selectbox(
    "Store",
    options=allowed_store_ids,
    format_func=lambda sid: store_options.get(sid, sid),
    key="store_selector",
)

# Clear all cached/session data immediately if the selected store changes.
prev_store_id = st.session_state.get("store_selected_last")
if prev_store_id is not None and prev_store_id != selected_store_id:
    st.session_state["store_selected_last"] = selected_store_id
    st.session_state["_reset_store_auth"] = True
    st.rerun()
st.session_state["store_selected_last"] = selected_store_id

cloud_url = st.sidebar.text_input(
    "Cloud service URL",
    value=default_url,
    key="store_cloud_url_input",
).strip().rstrip("/")

key_input = st.sidebar.text_input(
    "Store API key",
    value="",
    type="password",
    key="store_key_input",
    help=f"Enter the credential assigned to {selected_store_id}. Never displayed or logged.",
)
effective_store_key = resolve_store_api_key(selected_store_id, override_key=key_input)

snapshot_limit = int(
    st.sidebar.number_input(
        "Transfer history limit (per direction)",
        min_value=MIN_SNAPSHOT_LIMIT,
        max_value=MAX_SNAPSHOT_LIMIT,
        value=DEFAULT_SNAPSHOT_LIMIT,
        step=10,
        key="store_limit_input",
    )
)

# Invalidate displayed snapshot if store, URL, credential fingerprint, or limit changes.
active_fp = cache_key_fingerprint(effective_store_key)
if st.session_state.get("store_snapshot_data") is not None:
    if (
        st.session_state.get("store_auth_store_id") != selected_store_id
        or st.session_state.get("store_auth_cloud_url") != cloud_url
        or st.session_state.get("store_auth_fingerprint") != active_fp
        or st.session_state.get("store_auth_limit") != snapshot_limit
    ):
        _clear_store_session_data(clear_credential_input=False)

b_load, b_logout = st.sidebar.columns(2)
if b_load.button("Refresh now", type="primary", use_container_width=True):
    _perform_fetch(
        cloud_url=cloud_url,
        store_id=selected_store_id,
        store_key=effective_store_key,
        limit=snapshot_limit,
        allowed_store_ids=allowed_store_ids,
    )
    st.rerun()

if b_logout.button("Log out", use_container_width=True):
    st.session_state["_reset_store_auth"] = True
    st.rerun()

# --------------------------------------------------------------------------- #
# Main header & read-only guard banner
# --------------------------------------------------------------------------- #
st.title(f"Store Operations — {store_options.get(selected_store_id, selected_store_id)}")
st.caption(
    "Read-only monitoring view  |  Autonomous Edge Agents execute dispatch, receipt "
    "application, and delivery acknowledgement."
)

error_msg = st.session_state.get("store_last_error")
snapshot: Optional[StoreSnapshot] = st.session_state.get("store_snapshot_data")

if error_msg:
    st.error(error_msg)

if snapshot is None:
    if not effective_store_key:
        st.info(
            f"Select your store and enter the API key for **{selected_store_id}** in the sidebar, "
            "then click **Refresh now** to load your store snapshot."
        )
    elif not error_msg:
        st.info(
            f"Ready to load read-only data for **{store_options.get(selected_store_id, selected_store_id)}**. "
            "Click **Refresh now** in the sidebar."
        )
    st.stop()

# Defensive render-time isolation check: never display mismatched store data.
if snapshot.store_id != selected_store_id:
    _clear_store_session_data(clear_credential_input=False)
    st.error("Session store mismatch detected; cleared displayed data for safety.")
    st.stop()

last_refreshed: Optional[datetime] = st.session_state.get("store_last_refreshed_at")
refreshed_label = (
    last_refreshed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    if isinstance(last_refreshed, datetime)
    else "-"
)

# --------------------------------------------------------------------------- #
# A. Store overview
# --------------------------------------------------------------------------- #
status_value = snapshot.status.value
if snapshot.status == StoreHealthStatus.OK:
    st.success(
        f"Authenticated store: **{snapshot.store_id} — {snapshot.store_name}**  |  "
        f"Reporting status: **{status_value}**  |  "
        f"Last seen: **{_format_timestamp(snapshot.last_seen_at)}**  |  "
        f"Last refreshed: **{refreshed_label}**"
    )
elif snapshot.status == StoreHealthStatus.STALE:
    st.warning(
        f"Authenticated store: **{snapshot.store_id} — {snapshot.store_name}**  |  "
        f"Reporting status: **{status_value}**  |  "
        f"Last seen: **{_format_timestamp(snapshot.last_seen_at)}**  |  "
        f"Last refreshed: **{refreshed_label}**"
    )
else:
    st.info(
        f"Authenticated store: **{snapshot.store_id} — {snapshot.store_name}**  |  "
        f"Reporting status: **{status_value}** (no heartbeat received yet)  |  "
        f"Last refreshed: **{refreshed_label}**"
    )

kpis = snapshot.kpis or {}
day_caption = f"Network day {snapshot.sim_day}"
if snapshot.store_sim_day is not None and snapshot.store_sim_day != snapshot.sim_day:
    day_caption += f"  |  Store last reported day {snapshot.store_sim_day}"
st.caption(day_caption)

c1, c2, c3, c4, c5, c6 = st.columns(6)
c1.metric("Units on hand", f"{kpis.get('total_units_on_hand', 0):,.0f}")
c2.metric("In transit", f"{kpis.get('total_units_in_transit', 0):,.0f}")
c3.metric("Shortage lines", f"{kpis.get('shortage_lines', 0):.0f}")
c4.metric("Low lines", f"{kpis.get('low_lines', 0):.0f}")
c5.metric("Excess lines", f"{kpis.get('excess_lines', 0):.0f}")
c6.metric("Avg days of cover", f"{kpis.get('avg_days_of_cover', 0):.1f}")

m1, m2, m3, m4, m5, m6 = st.columns(6)
m1.metric("Outgoing awaiting dispatch", f"{kpis.get('pending_outgoing_dispatch', 0):.0f}")
m2.metric("Incoming awaiting receipt", f"{kpis.get('pending_incoming_receipt', 0):.0f}")
m3.metric("Cancelled outgoing", f"{kpis.get('cancelled_outgoing_count', 0):.0f}")
m4.metric("Dispatch shortfall", f"{kpis.get('dispatch_shortfall_units', 0):,.0f}")
m5.metric("Receipt discrepancy (abs)", f"{kpis.get('receipt_discrepancy_units', 0):,.0f}")
m6.metric("Pending Edge acks", f"{kpis.get('pending_delivery_acks_count', 0):.0f}")

if snapshot.alerts:
    st.subheader(f"Store Alerts ({len(snapshot.alerts)})")
    for alert in snapshot.alerts:
        if alert.level == "CRITICAL":
            st.error(alert.message)
        elif alert.level == "WARNING":
            st.warning(alert.message)
        else:
            st.info(alert.message)

# --------------------------------------------------------------------------- #
# B. Inventory
# --------------------------------------------------------------------------- #
st.subheader("Inventory")
inv_rows = format_inventory_rows(snapshot)
if not inv_rows:
    st.info("No inventory metrics have been reported for this store yet.")
else:
    inv_df = pd.DataFrame(inv_rows)
    fc1, fc2 = st.columns([2, 2])
    search_text = fc1.text_input(
        "Search SKU or product",
        value="",
        key="store_inv_search",
        placeholder="e.g. Milk or P01",
    ).strip().lower()
    available_statuses = sorted(inv_df["Status"].astype(str).unique().tolist())
    chosen_statuses = fc2.multiselect(
        "Filter by status",
        options=available_statuses,
        default=available_statuses,
        key="store_inv_status",
    )

    filtered = inv_df[inv_df["Status"].isin(chosen_statuses)].copy()
    if search_text:
        mask = (
            filtered["SKU"].astype(str).str.lower().str.contains(search_text, regex=False)
            | filtered["Product"].astype(str).str.lower().str.contains(search_text, regex=False)
        )
        filtered = filtered[mask]

    if filtered.empty:
        st.info("No inventory lines match your current filter.")
    else:
        filtered["Stockout day"] = filtered["Stockout day"].apply(
            lambda v: f"D{int(v)}" if pd.notna(v) and v else "-"
        )

        def _colour_inv(row: pd.Series):
            style = status_cell_style(row["Status"])
            return [style] * len(row)

        st.dataframe(
            filtered.style.apply(_colour_inv, axis=1).format(
                {
                    "On hand": "{:,.0f}",
                    "In transit": "{:,.0f}",
                    "Fcst/day": "{:.1f}",
                    "Fcst 7d": "{:,.0f}",
                    "Cover (d)": "{:.1f}",
                    "Safety": "{:,.0f}",
                    "Short by": "{:,.0f}",
                    "Spare": "{:,.0f}",
                }
            ),
            use_container_width=True,
            hide_index=True,
            height=340,
        )

# --------------------------------------------------------------------------- #
# C. Outgoing & D. Incoming Transfers
# --------------------------------------------------------------------------- #
st.subheader("Transfers")
tab_out, tab_in, tab_recon, tab_delivery = st.tabs(
    ["Outgoing Transfers", "Incoming Transfers", "Reconciliation", "Delivery & Activity"]
)

with tab_out:
    st.caption(
        "Transfers originating from this store (read-only). "
        "Dispatch execution is performed autonomously by the Edge Agent."
    )
    out_rows = _enrich_transfer_rows(
        format_outgoing_transfer_rows(snapshot), snapshot, direction="OUT"
    )
    if not out_rows:
        st.info("No outgoing transfers recorded for this store.")
    else:
        out_df = pd.DataFrame(out_rows)
        out_statuses = sorted(out_df["Status"].astype(str).unique().tolist())
        sel_out = st.multiselect(
            "Filter outgoing by status",
            options=out_statuses,
            default=out_statuses,
            key="store_out_status",
        )
        out_view = out_df[out_df["Status"].isin(sel_out)].copy()
        if out_view.empty:
            st.info("No outgoing transfers match the selected status filter.")
        else:
            def _colour_out(row: pd.Series):
                style = _recon_cell_style(row["Reconciliation"])
                return [style] * len(row)

            st.dataframe(
                out_view.style.apply(_colour_out, axis=1),
                use_container_width=True,
                hide_index=True,
            )

with tab_in:
    st.caption(
        "Transfers destined for this store (read-only). "
        "Receipt application is performed autonomously by the Edge Agent."
    )
    in_rows = _enrich_transfer_rows(
        format_incoming_transfer_rows(snapshot), snapshot, direction="IN"
    )
    if not in_rows:
        st.info("No incoming transfers recorded for this store.")
    else:
        in_df = pd.DataFrame(in_rows)
        in_statuses = sorted(in_df["Status"].astype(str).unique().tolist())
        sel_in = st.multiselect(
            "Filter incoming by status",
            options=in_statuses,
            default=in_statuses,
            key="store_in_status",
        )
        in_view = in_df[in_df["Status"].isin(sel_in)].copy()
        if in_view.empty:
            st.info("No incoming transfers match the selected status filter.")
        else:
            def _colour_in(row: pd.Series):
                style = _recon_cell_style(row["Reconciliation"])
                return [style] * len(row)

            st.dataframe(
                in_view.style.apply(_colour_in, axis=1),
                use_container_width=True,
                hide_index=True,
            )

# --------------------------------------------------------------------------- #
# E. Reconciliation
# --------------------------------------------------------------------------- #
with tab_recon:
    st.caption(
        "Derived from recorded shipped and received quantities. "
        "Signed discrepancy = Received − Shipped; Shortfall = max(0, Recommended − Shipped)."
    )
    recon_rows = format_reconciliation_rows(snapshot)
    if not recon_rows:
        st.info("No reconciliation records available for this store yet.")
    else:
        recon_df = pd.DataFrame(recon_rows)
        counts = recon_df["Result"].value_counts().to_dict()
        rc1, rc2, rc3, rc4, rc5, rc6 = st.columns(6)
        rc1.metric("EXACT", int(counts.get("EXACT", 0)))
        rc2.metric("SHORT", int(counts.get("SHORT", 0)))
        rc3.metric("OVER", int(counts.get("OVER", 0)))
        rc4.metric("CANCELLED", int(counts.get("CANCELLED", 0)))
        rc5.metric("IN_TRANSIT", int(counts.get("IN_TRANSIT", 0)))
        rc6.metric("LEGACY", int(counts.get("LEGACY", 0)))

        rf1, rf2, rf3 = st.columns([1, 2, 1])
        dir_filter = rf1.multiselect(
            "Direction",
            options=["OUT", "IN"],
            default=["OUT", "IN"],
            key="store_recon_direction",
        )
        res_options = sorted(recon_df["Result"].astype(str).unique().tolist())
        res_filter = rf2.multiselect(
            "Reconciliation result",
            options=res_options,
            default=res_options,
            key="store_recon_result",
        )
        only_disc = rf3.checkbox(
            "Discrepancies only (SHORT / OVER)",
            value=False,
            key="store_recon_only_disc",
        )

        r_view = recon_df[
            recon_df["Direction"].isin(dir_filter) & recon_df["Result"].isin(res_filter)
        ].copy()
        if only_disc:
            r_view = r_view[r_view["Result"].isin(["SHORT", "OVER"])]

        if r_view.empty:
            st.info("No reconciliation entries match your filter.")
        else:
            r_view["Recommended"] = r_view["Recommended"].apply(_format_qty)
            r_view["Shipped"] = r_view["Shipped"].apply(_format_qty)
            r_view["Received"] = r_view["Received"].apply(_format_qty)
            r_view["Shortfall"] = r_view["Shortfall"].apply(_format_qty)
            r_view["Discrepancy"] = r_view["Discrepancy"].apply(_format_signed_qty)

            def _colour_recon(row: pd.Series):
                style = _recon_cell_style(row["Result"])
                return [style] * len(row)

            st.dataframe(
                r_view.style.apply(_colour_recon, axis=1),
                use_container_width=True,
                hide_index=True,
            )

# --------------------------------------------------------------------------- #
# F. Delivery States & Store Activity
# --------------------------------------------------------------------------- #
with tab_delivery:
    st.info(
        "Delivery acknowledgements below are recorded automatically by the Edge Agent "
        "after durable local processing. They are distinct from human store-operator "
        "confirmation and cannot be triggered from this read-only dashboard."
    )
    st.markdown("**Edge Agent Delivery States**")
    delivery_rows = format_delivery_state_rows(snapshot)
    if not delivery_rows:
        st.info("No delivery offer or acknowledgement records for this store yet.")
    else:
        st.dataframe(pd.DataFrame(delivery_rows), use_container_width=True, hide_index=True)

    st.markdown("**Store Activity Timeline**")
    activity_rows = _build_activity_rows(snapshot)
    if not activity_rows:
        st.info("No activity timeline entries recorded for this store yet.")
    else:
        st.dataframe(pd.DataFrame(activity_rows), use_container_width=True, hide_index=True)
