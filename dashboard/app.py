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
import time
from pathlib import Path

import pandas as pd
import requests
import streamlit as st

# Allow "streamlit run dashboard/app.py" from the repo root to import common/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from common.config import admin_api_key, cloud_base_url, load_config  # noqa: E402

st.set_page_config(
    page_title="Multi-Store Inventory Rebalancing",
    page_icon="::",
    layout="wide",
)

STATUS_COLOURS = {
    "SHORTAGE": "#ffd6d6",
    "LOW": "#fff2cc",
    "HEALTHY": "#e8f5e9",
    "EXCESS": "#e3f0ff",
}
RISK_ICON = {"HIGH": "HIGH", "MEDIUM": "MED", "LOW": "LOW"}


# --------------------------------------------------------------------------- #
# Data access
# --------------------------------------------------------------------------- #
@st.cache_data(ttl=2, show_spinner=False)
def fetch(url: str, path: str, key: str):
    headers = {"X-API-Key": key} if key else {}
    response = requests.get(f"{url}{path}", headers=headers, timeout=10)
    response.raise_for_status()
    return response.json()


def try_fetch(url: str, path: str, key: str):
    try:
        return fetch(url, path, key), None
    except Exception as exc:  # noqa: BLE001 - the UI must survive any failure
        return None, exc


def post_decision(url: str, transfer_id: str, action: str, key: str, approver: str, note: str):
    """Send an admin approval or rejection request and return (data, error_message)."""
    headers = {"Content-Type": "application/json"}
    if key:
        headers["X-API-Key"] = key
    payload = {"approver": approver.strip(), "note": note.strip() or None}
    try:
        response = requests.post(
            f"{url}/api/v1/transfers/{transfer_id}/{action}",
            json=payload,
            headers=headers,
            timeout=10,
        )
        if 200 <= response.status_code < 300:
            return response.json(), None
        detail = ""
        try:
            body = response.json()
            if isinstance(body, dict) and "detail" in body:
                detail = str(body["detail"])
        except ValueError:
            detail = response.reason or ""
        return None, f"HTTP {response.status_code}: {detail}" if detail else f"HTTP {response.status_code}"
    except requests.RequestException as exc:
        return None, str(exc)


# --------------------------------------------------------------------------- #
# Sidebar
# --------------------------------------------------------------------------- #
cfg = load_config()
default_url = os.getenv("CLOUD_URL", cloud_base_url(cfg))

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
    help="Recorded in the transfer decision audit trail when approving or rejecting.",
).strip()
st.session_state["approver_name"] = approver_name
auto = st.sidebar.checkbox("Auto-refresh", value=True)
interval = st.sidebar.slider(
    "Refresh every (seconds)", 2, 30, int(cfg.dashboard.get("refresh_seconds", 5))
)
if st.sidebar.button("Refresh now"):
    st.cache_data.clear()

snapshot, error = try_fetch(cloud_url, "/api/v1/snapshot", effective_admin_key)

st.title("Edge-Cloud Agentic Inventory Rebalancing")

if error is not None:
    if (
        isinstance(error, requests.HTTPError)
        and error.response is not None
        and error.response.status_code == 401
    ):
        st.error(
            f"Authentication failed (HTTP 401) connecting to {cloud_url}. "
            "Set ADMIN_API_KEY in .env or enter it in the sidebar."
        )
    else:
        st.error(f"Cannot reach the cloud service at {cloud_url}\n\n{error}")
    st.info(
        "Start it with:\n\n"
        "```bash\nuvicorn cloud_service.main:app --port 8000\n```\n\n"
        "then start at least one edge node:\n\n"
        "```bash\npython -m edge_service.main --store-id S1\n```"
    )
    st.stop()

metrics = pd.DataFrame(snapshot.get("metrics", []))
kpis = snapshot.get("kpis", {})
currency = cfg.meta.get("currency", "INR")

st.caption(
    f"Simulated day {snapshot.get('sim_day', 0)}  |  "
    f"stores reporting: {', '.join(snapshot.get('stores_reporting', [])) or 'none yet'}  |  "
    f"forecaster: {snapshot.get('forecaster', 'unknown')}"
)

if metrics.empty:
    st.warning("The cloud is running but no edge node has reported yet.")
    st.code("python -m edge_service.main --store-id S1", language="bash")
    st.stop()

# --------------------------------------------------------------------------- #
# KPI strip
# --------------------------------------------------------------------------- #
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
    a3.metric("Rejected / expired", f"{kpis.get('transfers_rejected', 0):.0f} / {kpis.get('transfers_expired', 0):.0f}")
    a4.metric("Approval rate", f"{kpis.get('approval_rate', 0):.1f}%")

# --------------------------------------------------------------------------- #
# Alerts
# --------------------------------------------------------------------------- #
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
        st.success("No shortage alerts. Every store is above its minimum cover.")
with alert_cols[1]:
    for a in info[:8]:
        st.info(a["message"])
    if not info:
        st.write("No overstock detected.")

# --------------------------------------------------------------------------- #
# Inventory table
# --------------------------------------------------------------------------- #
st.subheader("Inventory and forecast by store")

store_filter = st.multiselect(
    "Stores", sorted(metrics["store_id"].unique()), default=sorted(metrics["store_id"].unique())
)
status_filter = st.multiselect(
    "Status", ["SHORTAGE", "LOW", "HEALTHY", "EXCESS"], default=["SHORTAGE", "LOW", "HEALTHY", "EXCESS"]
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
    colour = STATUS_COLOURS.get(row["Status"], "")
    return [f"background-color: {colour}"] * len(row)


st.dataframe(
    table.style.apply(colour_status, axis=1).format(
        {"Fcst/day": "{:.1f}", "Fcst 7d": "{:.0f}", "Cover (d)": "{:.1f}",
         "Safety": "{:.0f}", "Short by": "{:.0f}", "Spare": "{:.0f}"}
    ),
    width="stretch",
    height=340,
)

# --------------------------------------------------------------------------- #
# Forecast chart
# --------------------------------------------------------------------------- #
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

# --------------------------------------------------------------------------- #
# Pending approvals (explainability-first human gate, Phase 8 / D4)
# --------------------------------------------------------------------------- #
pending_transfers = snapshot.get("pending_transfers", [])
if pending_transfers:
    st.subheader(f"Pending approvals ({len(pending_transfers)})")
    st.caption(
        "Review each explanation before deciding. Decisions require ADMIN_API_KEY "
        "and are recorded permanently in the cloud audit trail."
    )
    for t in pending_transfers:
        tid = t["transfer_id"]
        exp_day = t.get("expires_after_day")
        exp_label = f" | expires after day {exp_day}" if exp_day is not None else ""
        with st.expander(
            f"[PROPOSED] {t['headline']}  -  net benefit {t['net_benefit']:,.0f} {currency}{exp_label}",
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
            note = st.text_input(
                "Decision note (optional)",
                key=f"note_{tid}",
                max_chars=500,
                placeholder="e.g. Verified shelf count / supplier truck already en route",
            )
            b1, b2 = st.columns(2)
            if b1.button("Approve", key=f"approve_{tid}", type="primary"):
                if not approver_name:
                    st.warning("Enter an Approver name in the sidebar before approving.")
                else:
                    _, err = post_decision(cloud_url, tid, "approve", effective_admin_key, approver_name, note)
                    if err:
                        st.error(f"Could not approve {tid}: {err}")
                    else:
                        st.cache_data.clear()
                        st.rerun()
            if b2.button("Reject", key=f"reject_{tid}"):
                if not approver_name:
                    st.warning("Enter an Approver name in the sidebar before rejecting.")
                else:
                    _, err = post_decision(cloud_url, tid, "reject", effective_admin_key, approver_name, note)
                    if err:
                        st.error(f"Could not reject {tid}: {err}")
                    else:
                        st.cache_data.clear()
                        st.rerun()

# --------------------------------------------------------------------------- #
# Recommendations with explanations
# --------------------------------------------------------------------------- #
st.subheader("Recommended transfers")
transfers = snapshot.get("transfers", [])

if not transfers:
    st.success("No transfers recommended in the latest round - the network is balanced.")
else:
    summary = pd.DataFrame(
        [
            {
                "From": t["from_store_name"],
                "To": t["to_store_name"],
                "Product": t["product_name"],
                "Qty": t["quantity"],
                "Risk": f"{t['risk_before']} -> {t['risk_after']}",
                f"Net benefit ({currency})": t["net_benefit"],
            }
            for t in transfers
        ]
    )
    st.dataframe(summary, width="stretch", hide_index=True)

    st.markdown("**Why the system recommends each move**")
    for t in transfers:
        with st.expander(f"{t['headline']}  -  net benefit {t['net_benefit']:,.0f} {currency}"):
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

# --------------------------------------------------------------------------- #
# Transfer log
# --------------------------------------------------------------------------- #
with st.expander("Transfer history"):
    log = snapshot.get("transfer_log", [])
    if log:
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "Day": t["sim_day"],
                        "From": t["from_store_id"],
                        "To": t["to_store_id"],
                        "Product": t["product_name"],
                        "Qty": t["quantity"],
                        "Status": t["status"],
                        "Decided by": t.get("decided_by") or "-",
                        "Note": t.get("decision_note") or "",
                    }
                    for t in log
                ]
            ),
            width="stretch",
            hide_index=True,
        )
    else:
        st.write("Nothing dispatched yet.")

st.caption(
    "Decisions are produced by the Store Agents and the Coordinator Agent in the cloud "
    "service. Explanations are generated from the same numbers shown in the table above."
)

# --------------------------------------------------------------------------- #
# Auto-refresh
# --------------------------------------------------------------------------- #
if auto:
    time.sleep(interval)
    st.cache_data.clear()
    st.rerun()
