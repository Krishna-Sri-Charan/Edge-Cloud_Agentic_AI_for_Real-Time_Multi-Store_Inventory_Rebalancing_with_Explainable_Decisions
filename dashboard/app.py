"""
Manager dashboard.

    streamlit run dashboard/app.py

It is a *thin client*: it holds no state and computes nothing. Every number on
screen comes from one call to GET /api/v1/snapshot on the cloud service. That
keeps the demo honest - what you see is exactly what the agents decided.

Layout
    KPI strip           service level and cost at a glance
    Alerts              shortages and overstocks needing attention
    Inventory           every store x product line, colour coded by status
    Forecast            the next N days for a selected line
    Recommendations     the transfers, each with its full explanation
    Transfer log        what has been dispatched so far
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

# Allow "streamlit run dashboard/app.py" from the repo root to import common/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.config import admin_api_key, cloud_base_url, load_config  # noqa: E402
from dashboard.approval_client import (  # noqa: E402
    MAX_APPROVER_LENGTH,
    MAX_NOTE_LENGTH,
    classify_fetch_error,
    dashboard_timeout_seconds,
    format_recommendation_rows,
    format_transfer_history_rows,
    is_proposal_expired,
    next_history_status_filter,
    status_cell_style,
    submit_decision,
    summarize_shortage_fallback,
    summarize_store_health,
)

st.set_page_config(
    page_title="Multi-Store Inventory Rebalancing",
    page_icon="::",
    layout="wide",
)

RISK_ICON = {"HIGH": "HIGH", "MEDIUM": "MED", "LOW": "LOW"}


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=2, show_spinner=False)
def fetch(url: str, path: str, key: str, timeout: float = 30.0):
    headers = {"X-API-Key": key} if key else {}
    response = requests.get(f"{url}{path}", headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


def try_fetch(url: str, path: str, key: str, timeout: float = 30.0):
    try:
        return fetch(url, path, key, timeout=timeout), None
    except Exception as exc:  # noqa: BLE001 - the UI must survive any failure
        return None, exc


def post_decision(url: str, transfer_id: str, action: str, key: str, approver: str, note: str):
    """Send an admin approval or rejection request and return (data, error_message)."""
    result = submit_decision(
        url,
        transfer_id,
        action,
        key,
        approver,
        note,
        timeout=dashboard_timeout_seconds(),
    )
    if result.ok:
        return {
            "transfer_id": result.transfer_id,
            "status": result.status,
            "decided_by": result.decided_by,
            "decided_at": result.decided_at,
            "decision_note": result.decision_note,
        }, None
    return None, result.message


def _handle_decision_click(
    url: str,
    transfer_id: str,
    action: str,
    key: str,
    approver: str,
    note: str,
) -> None:
    """Execute one decision action, record flash feedback, and refresh when needed.

    Note: duplicate/concurrent submissions are guarded authoritatively by the
    cloud's atomic ``WHERE status = 'PROPOSED'`` transition, which returns HTTP 409
    to any second request so no transfer can be approved or dispatched twice.
    """
    result = submit_decision(
        url,
        transfer_id,
        action,
        key,
        approver,
        note,
        timeout=dashboard_timeout_seconds(),
    )
    if result.ok:
        st.session_state["decision_feedback"] = ("success", result.message)
        if result.status:
            st.session_state["ensure_history_status"] = result.status
        st.session_state.pop(f"note_{transfer_id}", None)
        st.cache_data.clear()
        st.rerun()
    elif result.refresh_needed:
        st.session_state["decision_feedback"] = ("warning", result.message)
        st.cache_data.clear()
        st.rerun()
    else:
        st.error(result.message)


# --------------------------------------------------------------------------- #
# Sidebar
# --------------------------------------------------------------------------- #
cfg = load_config()
default_url = os.getenv("CLOUD_URL", cloud_base_url(cfg, load_dotenv=True))

st.sidebar.title("Controls")
cloud_url = st.sidebar.text_input("Cloud service URL", value=default_url).rstrip("/")
env_admin_key = admin_api_key()
key_override = st.sidebar.text_input(
    "Admin API key (override)",
    value="",
    type="password",
    help="Optional runtime override for ADMIN_API_KEY (never displayed or logged).",
)
effective_admin_key = key_override.strip() or env_admin_key
approver_name = st.sidebar.text_input(
    "Approver name",
    value=st.session_state.get("approver_name", "manager"),
    max_chars=MAX_APPROVER_LENGTH,
    help="Recorded in the transfer decision audit trail when approving or rejecting.",
).strip()
st.session_state["approver_name"] = approver_name
auto = st.sidebar.checkbox("Auto-refresh", value=True)
interval = st.sidebar.slider(
    "Refresh every (seconds)", 2, 30, int(cfg.dashboard.get("refresh_seconds", 5))
)
if st.sidebar.button("Refresh now"):
    st.cache_data.clear()

def _render_dashboard_body() -> None:
    snapshot, error = try_fetch(
        cloud_url, "/api/v1/snapshot", effective_admin_key, timeout=request_timeout
    )

    feedback = st.session_state.pop("decision_feedback", None)
    if isinstance(feedback, tuple) and len(feedback) == 2:
        level, message = feedback
        if level == "success":
            st.success(message)
        elif level == "warning":
            st.warning(message)
        else:
            st.error(message)

    if error is not None:
        _err_kind, err_msg = classify_fetch_error(error, cloud_url, effective_admin_key)
        st.error(err_msg)
        st.info(
            "Start it with:\n\n"
            "```bash\nuvicorn cloud_service.main:app --port 8000\n```\n\n"
            "then start at least one edge node:\n\n"
            "```bash\npython -m edge_service.main --store-id S1\n```"
        )
        return

    metrics = pd.DataFrame(snapshot.get("metrics", []))
    kpis = snapshot.get("kpis", {})
    currency = cfg.meta.get("currency", "INR")
    detailed_health, health_error = try_fetch(
        cloud_url, "/api/v1/health/detailed", effective_admin_key, timeout=request_timeout
    )

    pending_badge = ""
    if isinstance(detailed_health, dict):
        try:
            pending_count = max(0, int(detailed_health.get("pending_approvals_count", 0)))
        except (TypeError, ValueError):
            pending_count = 0
        if pending_count > 0:
            pending_badge = f"  |  pending approvals: {pending_count}"
    elif snapshot.get("pending_transfers"):
        pending_badge = f"  |  pending approvals: {len(snapshot['pending_transfers'])}"

    st.caption(
        f"Simulated day {snapshot.get('sim_day', 0)}  |  "
        f"stores reporting: {', '.join(snapshot.get('stores_reporting', [])) or 'none yet'}  |  "
        f"forecaster: {snapshot.get('forecaster', 'unknown')}{pending_badge}"
    )

    if isinstance(detailed_health, dict):
        if detailed_health.get("database_ok") is False:
            st.error("Cloud database health check failed. State updates may be unavailable.")
        stale_stores, missing_stores, health_banner = summarize_store_health(detailed_health)
        if health_banner:
            if missing_stores:
                st.error(health_banner)
            elif stale_stores:
                st.warning(health_banner)
    elif health_error is not None:
        st.caption("Detailed store health diagnostics unavailable from cloud.")

    if metrics.empty:
        st.warning("The cloud is running but no edge node has reported yet.")
        st.code("python -m edge_service.main --store-id S1", language="bash")
        return

    # ----------------------------------------------------------------------- #
    # KPI strip
    # ----------------------------------------------------------------------- #
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Units on hand", f"{kpis.get('total_units_on_hand', 0):,.0f}")
    c2.metric("Shortage lines", f"{kpis.get('shortage_lines', 0):.0f}")
    c3.metric("Excess lines", f"{kpis.get('excess_lines', 0):.0f}")
    c4.metric("Avg days of cover", f"{kpis.get('avg_days_of_cover', 0):.1f}")
    c5.metric("Units lost", f"{kpis.get('units_lost_to_stockouts', 0):,.0f}")
    c6.metric(f"Net benefit ({currency})", f"{kpis.get('net_benefit', 0):,.0f}")

    if (
        kpis.get("transfers_proposed", 0)
        or kpis.get("transfers_rejected", 0)
        or kpis.get("transfers_expired", 0)
    ):
        a1, a2, a3, a4 = st.columns(4)
        a1.metric("Pending approval", f"{kpis.get('transfers_proposed', 0):.0f}")
        a2.metric("Approved / executed", f"{kpis.get('transfers_approved', 0):.0f}")
        a3.metric(
            "Rejected / expired",
            f"{kpis.get('transfers_rejected', 0):.0f} / {kpis.get('transfers_expired', 0):.0f}",
        )
        a4.metric("Approval rate", f"{kpis.get('approval_rate', 0):.1f}%")

    # ----------------------------------------------------------------------- #
    # Alerts
    # ----------------------------------------------------------------------- #
    alerts = snapshot.get("alerts", [])
    critical = [a for a in alerts if a["level"] == "CRITICAL"]
    warnings = [a for a in alerts if a["level"] == "WARNING"]
    info = [a for a in alerts if a["level"] == "INFO"]

    st.subheader(f"Alerts ({len(critical)} critical, {len(warnings)} warning, {len(info)} overstock)")
    alert_cols = st.columns(2)
    with alert_cols[0]:
        for a in (critical + warnings)[:8]:
            (st.error if a["level"] == "CRITICAL" else st.warning)(a["message"])
        if not critical and not warnings:
            fallback_level, fallback_message = summarize_shortage_fallback(
                snapshot.get("metrics", []),
                snapshot.get("stores_reporting", []),
                cfg.store_ids,
            )
            if fallback_level == "warning":
                st.warning(fallback_message)
            elif fallback_level == "info":
                st.info(fallback_message)
            else:
                st.success(fallback_message)
    with alert_cols[1]:
        for a in info[:8]:
            st.info(a["message"])
        if not info:
            st.write("No overstock detected.")

    # ----------------------------------------------------------------------- #
    # Inventory table
    # ----------------------------------------------------------------------- #
    st.subheader("Inventory and forecast by store")

    store_filter = st.multiselect(
        "Stores", sorted(metrics["store_id"].unique()), default=sorted(metrics["store_id"].unique())
    )
    status_filter = st.multiselect(
        "Status",
        ["SHORTAGE", "LOW", "HEALTHY", "EXCESS"],
        default=["SHORTAGE", "LOW", "HEALTHY", "EXCESS"],
    )

    view = metrics[metrics["store_id"].isin(store_filter) & metrics["status"].isin(status_filter)].copy()
    table = view[
        [
            "store_id", "store_name", "product_id", "product_name", "on_hand", "in_transit",
            "avg_daily_demand", "forecast_horizon_total", "days_of_cover", "safety_stock",
            "shortage_qty", "excess_qty", "status", "stockout_risk",
        ]
    ].rename(
        columns={
            "store_id": "Store", "store_name": "Store name", "product_id": "SKU",
            "product_name": "Product", "on_hand": "On hand", "in_transit": "In transit",
            "avg_daily_demand": "Fcst/day", "forecast_horizon_total": "Fcst 7d",
            "days_of_cover": "Cover (d)", "safety_stock": "Safety", "shortage_qty": "Short by",
            "excess_qty": "Spare", "status": "Status", "stockout_risk": "Risk",
        }
    )

    def colour_status(row: pd.Series):
        style = status_cell_style(row["Status"])
        return [style] * len(row)

    st.dataframe(
        table.style.apply(colour_status, axis=1).format(
            {"Fcst/day": "{:.1f}", "Fcst 7d": "{:.0f}", "Cover (d)": "{:.1f}",
             "Safety": "{:.0f}", "Short by": "{:.0f}", "Spare": "{:.0f}"}
        ),
        width="stretch",
        height=340,
    )

    # ----------------------------------------------------------------------- #
    # Forecast chart
    # ----------------------------------------------------------------------- #
    st.subheader("Demand forecast")
    fc1, fc2 = st.columns(2)
    sel_store = fc1.selectbox("Store", sorted(metrics["store_id"].unique()))
    product_options = sorted(metrics[metrics["store_id"] == sel_store]["product_id"].unique())
    sel_product = fc2.selectbox("Product", product_options)

    row = metrics[(metrics["store_id"] == sel_store) & (metrics["product_id"] == sel_product)]
    if not row.empty:
        record = row.iloc[0]
        forecast = list(record["forecast_daily"])
        chart_df = pd.DataFrame(
            {
                "Day ahead": [f"D+{i + 1}" for i in range(len(forecast))],
                "Forecast demand": forecast,
            }
        ).set_index("Day ahead")
        left, right = st.columns([3, 1])
        left.bar_chart(chart_df, height=260)
        right.metric("On hand", int(record["on_hand"]))
        right.metric("Days of cover", f"{record['days_of_cover']:.1f}")
        right.metric("Risk", RISK_ICON.get(record["stockout_risk"], record["stockout_risk"]))
        # projected_stockout_day is None when the product is NOT forecast to run out.
        # Pandas turns that None into NaN, and bool(NaN) is True, so a plain truthiness
        # check passes NaN straight into int() and crashes. Test for missing explicitly.
        stockout_day = record["projected_stockout_day"]
        if pd.notna(stockout_day) and stockout_day:
            right.error(f"Runs out on day {int(stockout_day)}")
        else:
            right.success("No stockout forecast in this horizon")

    # ----------------------------------------------------------------------- #
    # Pending approvals (explainability-first human gate, Phase 8 / D4)
    # ----------------------------------------------------------------------- #
    pending_transfers = snapshot.get("pending_transfers", [])
    current_sim_day = int(snapshot.get("sim_day", 0))
    if pending_transfers:
        st.subheader(f"Pending approvals ({len(pending_transfers)})")
        st.caption(
            "Review each explanation before deciding. Decisions require ADMIN_API_KEY "
            "and are recorded permanently in the cloud audit trail."
        )
        if not approver_name:
            st.warning("Enter an Approver name in the sidebar to enable Approve/Reject buttons.")
        for t in pending_transfers:
            tid = t["transfer_id"]
            exp_day = t.get("expires_after_day")
            expired = is_proposal_expired(t, current_sim_day)
            exp_label = f" | expires after day {exp_day}" if exp_day is not None else ""
            badge = "[EXPIRED]" if expired else "[PROPOSED]"
            with st.expander(
                f"{badge} {t['headline']}  -  net benefit {t['net_benefit']:,.0f} {currency}{exp_label}",
                expanded=True,
            ):
                for line in t["explanation"]:
                    st.markdown(f"- {line}")
                m1, m2, m3 = st.columns(3)
                m1.metric(
                    "Receiver cover",
                    f"{t['receiver_cover_after']:.1f} d",
                    f"{t['receiver_cover_after'] - t['receiver_cover_before']:+.1f}",
                )
                m2.metric(
                    "Donor cover",
                    f"{t['donor_cover_after']:.1f} d",
                    f"{t['donor_cover_after'] - t['donor_cover_before']:+.1f}",
                    delta_color="inverse",
                )
                m3.metric(f"Transfer cost ({currency})", f"{t['transfer_cost']:,.0f}")
                st.caption("Reason codes: " + ", ".join(t["reason_codes"]))

                # Decision controls are intentionally placed AFTER the explanation text.
                st.divider()
                if expired:
                    st.warning(
                        f"This proposal expired after day {exp_day} (current day {current_sim_day}) "
                        "and cannot be approved. Wait for the next sweep or reject with a note."
                    )
                note = st.text_input(
                    "Decision note (optional)",
                    key=f"note_{tid}",
                    max_chars=MAX_NOTE_LENGTH,
                    placeholder="e.g. Verified shelf count / supplier truck already en route",
                )
                b1, b2 = st.columns(2)
                if b1.button(
                    "Approve",
                    key=f"approve_{tid}",
                    type="primary",
                    disabled=expired or not approver_name,
                ):
                    _handle_decision_click(
                        cloud_url, tid, "approve", effective_admin_key, approver_name, note
                    )
                if b2.button(
                    "Reject",
                    key=f"reject_{tid}",
                    disabled=not approver_name,
                ):
                    _handle_decision_click(
                        cloud_url, tid, "reject", effective_admin_key, approver_name, note
                    )

    # ----------------------------------------------------------------------- #
    # Recommendations with explanations
    # ----------------------------------------------------------------------- #
    st.subheader("Recommended transfers")
    transfers = snapshot.get("transfers", [])

    if not transfers:
        st.success("No transfers recommended in the latest round - the network is balanced.")
    else:
        summary = pd.DataFrame(format_recommendation_rows(transfers, currency))
        st.dataframe(summary, width="stretch", hide_index=True)

        st.markdown("**Why the system recommends each move**")
        for t in transfers:
            status_tag = f"[{t.get('status', 'APPROVED')}] "
            with st.expander(
                f"{status_tag}{t['headline']}  -  net benefit {t['net_benefit']:,.0f} {currency}"
            ):
                for line in t["explanation"]:
                    st.markdown(f"- {line}")
                m1, m2, m3 = st.columns(3)
                m1.metric("Receiver cover", f"{t['receiver_cover_after']:.1f} d",
                          f"{t['receiver_cover_after'] - t['receiver_cover_before']:+.1f}")
                m2.metric("Donor cover", f"{t['donor_cover_after']:.1f} d",
                          f"{t['donor_cover_after'] - t['donor_cover_before']:+.1f}",
                          delta_color="inverse")
                m3.metric(f"Transfer cost ({currency})", f"{t['transfer_cost']:,.0f}")
                st.caption("Reason codes: " + ", ".join(t["reason_codes"]))

    # ----------------------------------------------------------------------- #
    # Transfer log
    # ----------------------------------------------------------------------- #
    with st.expander("Transfer history"):
        log = snapshot.get("transfer_log", [])
        if log:
            st.caption(
                "Showing the latest 25 transfers from /api/v1/snapshot; "
                "query GET /api/v1/transfers?limit=N for full history."
            )
            available_statuses = sorted({str(t.get("status", "-")) for t in log})
            ensure_status = st.session_state.pop("ensure_history_status", None)
            if "history_status_filter" not in st.session_state:
                st.session_state["history_status_filter"] = list(available_statuses)
            else:
                st.session_state["history_status_filter"] = next_history_status_filter(
                    available_statuses,
                    list(st.session_state["history_status_filter"]),
                    list(st.session_state.get("_history_seen_statuses", [])),
                    ensure_status=ensure_status,
                )
            st.session_state["_history_seen_statuses"] = list(available_statuses)
            chosen_statuses = st.multiselect(
                "Filter history by status",
                available_statuses,
                key="history_status_filter",
            )
            filtered_log = [t for t in log if str(t.get("status", "-")) in chosen_statuses]
            if filtered_log:
                history_column_config = {
                    "Day": st.column_config.NumberColumn("Day", width=52),
                    "ID": st.column_config.TextColumn("ID", width=105),
                    "From": st.column_config.TextColumn("From", width=58),
                    "To": st.column_config.TextColumn("To", width=52),
                    "Product": st.column_config.TextColumn("Product", width=160),
                    "Qty": st.column_config.NumberColumn("Qty", width=55),
                    "Status": st.column_config.TextColumn("Status", width=90),
                    "Expires": st.column_config.TextColumn("Expires", width=68),
                    "Decided by": st.column_config.TextColumn("Decided by", width=100),
                    "Decided at": st.column_config.TextColumn("Decided at", width=170),
                    "Note": st.column_config.TextColumn("Note", width=280),
                }
                st.dataframe(
                    pd.DataFrame(format_transfer_history_rows(filtered_log)),
                    width="stretch",
                    hide_index=True,
                    column_config=history_column_config,
                )
            else:
                st.info("No transfers match the selected status filter.")
        else:
            st.write("Nothing dispatched yet.")

    st.caption(
        "Decisions are produced by the Store Agents and the Coordinator Agent in the cloud "
        "service. Explanations are generated from the same numbers shown in the table above."
    )


request_timeout = dashboard_timeout_seconds()
st.title("Edge-Cloud Agentic Inventory Rebalancing")

# Non-blocking auto-refresh via st.fragment (avoids blocking time.sleep during approvals).
if auto:
    st.fragment(run_every=interval)(_render_dashboard_body)()
else:
    _render_dashboard_body()
