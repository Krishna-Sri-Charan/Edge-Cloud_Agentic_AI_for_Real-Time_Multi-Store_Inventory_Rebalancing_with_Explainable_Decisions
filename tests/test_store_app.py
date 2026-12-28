"""Phase 19 Stage 4 tests: reusable Store Operations Dashboard (read-only AppTest & guards)."""

from __future__ import annotations

import ast
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List

import pytest
from streamlit.proto.TextInput_pb2 import TextInput as TextInputProto
from streamlit.testing.v1 import AppTest

import common.config as common_config
import dashboard.store_client as store_client
from common.schemas import (
    Alert,
    DeliveryStage,
    ProductMetrics,
    StockStatus,
    StoreDeliveryState,
    StoreHealthStatus,
    StoreReconciliationEntry,
    StoreSnapshot,
    TransferRecommendation,
    TransferStatus,
)

STORE_APP_PATH = Path(__file__).resolve().parent.parent / "dashboard" / "store_app.py"
S1_KEY = "s1-ui-secret-key-012345"
S2_KEY = "s2-ui-secret-key-654321"
ADMIN_KEY = "admin-ui-secret-999999"


def _make_snapshot(store_id: str = "S1", *, empty: bool = False) -> StoreSnapshot:
    now = datetime(2025, 7, 6, 12, 0, tzinfo=timezone.utc)
    names = {
        "S1": "Kondapur City Centre",
        "S2": "Gachibowli Express",
        "S3": "Miyapur Suburban",
    }
    if empty:
        return StoreSnapshot(
            generated_at=now,
            store_id=store_id,
            store_name=names[store_id],
            sim_day=0,
            store_sim_day=None,
            last_seen_at=None,
            status=StoreHealthStatus.MISSING,
            currency="INR",
            metrics=[],
            alerts=[],
            outgoing_transfers=[],
            incoming_transfers=[],
            delivery_states=[],
            reconciliation=[],
            kpis={},
        )

    other = "S2" if store_id == "S1" else "S1"
    tx_out = TransferRecommendation(
        transfer_id=f"TX-{store_id}-OUT",
        created_at=now,
        sim_day=5,
        from_store_id=store_id,
        from_store_name=names[store_id],
        to_store_id=other,
        to_store_name=names[other],
        product_id="P02",
        product_name="Brown Bread 400g",
        quantity=30,
        status=TransferStatus.DISPATCHED,
        shipped_qty=25,
        dispatched_at=now,
    )
    tx_in = TransferRecommendation(
        transfer_id=f"TX-{store_id}-IN",
        created_at=now,
        sim_day=6,
        from_store_id="S3" if store_id != "S3" else "S2",
        from_store_name="Miyapur Suburban" if store_id != "S3" else "Gachibowli Express",
        to_store_id=store_id,
        to_store_name=names[store_id],
        product_id="P01",
        product_name="Toned Milk 1L",
        quantity=80,
        status=TransferStatus.RECEIVED,
        shipped_qty=80,
        dispatched_at=now,
        received_qty=72,
        received_at=now,
        decided_by="manager",
        decided_at=now,
    )
    recon = [
        StoreReconciliationEntry(
            transfer_id=tx_in.transfer_id,
            sim_day=6,
            direction="IN",
            counterparty_store_id=tx_in.from_store_id,
            counterparty_store_name=tx_in.from_store_name,
            product_id="P01",
            product_name="Toned Milk 1L",
            status=TransferStatus.RECEIVED,
            recommended_qty=80,
            shipped_qty=80,
            received_qty=72,
            shortfall_qty=0,
            discrepancy_qty=-8,
            reconciliation_discrepancy=True,
            reconciliation_status="SHORT",
            dispatched_at=now,
            received_at=now,
        ),
        StoreReconciliationEntry(
            transfer_id=tx_out.transfer_id,
            sim_day=5,
            direction="OUT",
            counterparty_store_id=tx_out.to_store_id,
            counterparty_store_name=tx_out.to_store_name,
            product_id="P02",
            product_name="Brown Bread 400g",
            status=TransferStatus.DISPATCHED,
            recommended_qty=30,
            shipped_qty=25,
            received_qty=None,
            shortfall_qty=5,
            discrepancy_qty=None,
            reconciliation_discrepancy=False,
            reconciliation_status="IN_TRANSIT",
            dispatched_at=now,
        ),
    ]
    return StoreSnapshot(
        generated_at=now,
        store_id=store_id,
        store_name=names[store_id],
        sim_day=6,
        store_sim_day=6,
        last_seen_at=now,
        status=StoreHealthStatus.OK,
        currency="INR",
        metrics=[
            ProductMetrics(
                store_id=store_id,
                store_name=names[store_id],
                product_id="P01",
                product_name="Toned Milk 1L",
                on_hand=20,
                in_transit=10,
                available=30,
                avg_daily_demand=15.0,
                forecast_horizon_total=105.0,
                days_of_cover=2.0,
                safety_stock=8.0,
                shortage_qty=75.0,
                excess_qty=0.0,
                projected_stockout_day=2,
                status=StockStatus.SHORTAGE,
                stockout_risk="HIGH",
            )
        ],
        alerts=[
            Alert(
                level="CRITICAL",
                kind="SHORTAGE",
                store_id=store_id,
                product_id="P01",
                message=f"{store_id} milk below min cover",
                days_of_cover=2.0,
            )
        ],
        outgoing_transfers=[tx_out],
        incoming_transfers=[tx_in],
        delivery_states=[
            StoreDeliveryState(
                transfer_id=tx_in.transfer_id,
                stage=DeliveryStage.RECEIVER_IN,
                delivery_id=f"{tx_in.transfer_id}:{store_id}:RECEIVER_IN",
                offered_at=now,
                acknowledged_at=now,
            )
        ],
        reconciliation=recon,
        kpis={
            "total_units_on_hand": 20.0,
            "total_units_in_transit": 10.0,
            "shortage_lines": 1.0,
            "low_lines": 0.0,
            "excess_lines": 0.0,
            "avg_days_of_cover": 2.0,
            "pending_outgoing_dispatch": 0.0,
            "pending_incoming_receipt": 0.0,
            "cancelled_outgoing_count": 0.0,
            "dispatch_shortfall_units": 5.0,
            "receipt_discrepancy_units": 8.0,
            "pending_delivery_acks_count": 0.0,
        },
    )


def _all_rendered_text(at: AppTest) -> str:
    parts: List[str] = []
    for elem_list in (at.title, at.subheader, at.caption, at.info, at.success, at.warning, at.error, at.markdown):
        parts.extend(str(e.value) for e in elem_list)
    for m in at.metric:
        parts.append(f"{m.label}={m.value}")
    for df in at.dataframe:
        parts.append(df.value.to_string())
    return "\n".join(parts)


def _clear_store_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    for sid in ("S1", "S2", "S3"):
        monkeypatch.delenv(f"STORE_KEY_{sid}", raising=False)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("API_KEY", "legacy-should-never-be-used")


def test_store_app_load_refresh_reconciliation_and_no_secret_exposure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_store_env(monkeypatch)
    calls: List[tuple[str, str]] = []

    def fake_fetch(url, store_id, store_key, **_kwargs):
        calls.append((store_id, store_key))
        return store_client.StoreSnapshotResult(
            ok=True,
            store_id=store_id,
            snapshot=_make_snapshot(store_id),
            status_code=200,
        )

    monkeypatch.setattr(store_client, "fetch_store_snapshot", fake_fetch)
    at = AppTest.from_file(str(STORE_APP_PATH)).run()
    assert not at.exception
    # No automatic fetch on initial load without explicit click.
    assert calls == []
    # Only password-masked key input, no write buttons.
    key_input = next(t for t in at.text_input if t.key == "store_key_input")
    assert key_input.proto.type == TextInputProto.PASSWORD
    button_labels = [b.label for b in at.button]
    assert button_labels == ["Refresh now", "Log out"]

    at.text_input(key="store_key_input").set_value(S1_KEY).run()
    at.button[0].click().run()
    assert not at.exception
    assert calls == [("S1", S1_KEY)]

    rendered = _all_rendered_text(at)
    assert "S1 — Kondapur City Centre" in rendered
    assert "TX-S1-OUT" in rendered
    assert "TX-S1-IN" in rendered
    assert "SHORT" in rendered
    assert "-8" in rendered
    assert "Edge Agent" in rendered
    assert "Decision recorded (current status: RECEIVED)" in rendered
    assert "Decision: RECEIVED" not in rendered
    assert "Last refreshed:" in rendered
    assert S1_KEY not in rendered
    assert ADMIN_KEY not in rendered


def test_store_app_failed_fetch_and_limit_change_clear_metadata_without_autofetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_store_env(monkeypatch)
    calls: List[tuple[str, int]] = []
    mode: Dict[str, str] = {"next": "ok"}

    def fake_fetch(_url, store_id, _key, *, limit=50, **_kwargs):
        calls.append((store_id, limit))
        if mode["next"] == "ok":
            return store_client.StoreSnapshotResult(
                ok=True, store_id=store_id, snapshot=_make_snapshot(store_id), status_code=200
            )
        return store_client.StoreSnapshotResult(
            ok=False,
            store_id=store_id,
            error_kind="unavailable",
            message="Store snapshot endpoint unavailable (HTTP 503).",
            status_code=503,
        )

    monkeypatch.setattr(store_client, "fetch_store_snapshot", fake_fetch)
    at = AppTest.from_file(str(STORE_APP_PATH)).run()
    at.text_input(key="store_key_input").set_value(S1_KEY).run()
    at.button[0].click().run()
    assert not at.exception
    assert calls == [("S1", 50)]
    assert "TX-S1-IN" in _all_rendered_text(at)

    # F2: changing snapshot_limit invalidates cached snapshot WITHOUT auto-fetching.
    at.number_input(key="store_limit_input").set_value(20).run()
    assert not at.exception
    assert calls == [("S1", 50)]
    assert "TX-S1-IN" not in _all_rendered_text(at)
    assert "store_snapshot_data" not in at.session_state
    assert "store_last_refreshed_at" not in at.session_state
    assert "store_auth_limit" not in at.session_state

    # Explicit Refresh now fetches with the new limit=20.
    at.button[0].click().run()
    assert calls == [("S1", 50), ("S1", 20)]
    assert "TX-S1-IN" in _all_rendered_text(at)

    # F2: failed fetch clears ALL store auth metadata while keeping store selection for retry.
    mode["next"] = "fail"
    at.button[0].click().run()
    assert not at.exception
    for cleared_key in (
        "store_snapshot_data",
        "store_last_refreshed_at",
        "store_auth_store_id",
        "store_auth_cloud_url",
        "store_auth_fingerprint",
        "store_auth_limit",
    ):
        assert cleared_key not in at.session_state
    assert at.selectbox(key="store_selector").value == "S1"
    assert "HTTP 503" in _all_rendered_text(at)

    # Retry succeeds once backend recovers.
    mode["next"] = "ok"
    at.button[0].click().run()
    assert calls == [("S1", 50), ("S1", 20), ("S1", 20), ("S1", 20)]
    assert "TX-S1-IN" in _all_rendered_text(at)


def test_store_app_store_switch_and_logout_clear_session_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_store_env(monkeypatch)

    def fake_fetch(_url, store_id, store_key, **_kwargs):
        if store_id == "S1" and store_key == S1_KEY:
            return store_client.StoreSnapshotResult(ok=True, store_id="S1", snapshot=_make_snapshot("S1"), status_code=200)
        if store_id == "S2" and store_key == S2_KEY:
            return store_client.StoreSnapshotResult(ok=True, store_id="S2", snapshot=_make_snapshot("S2"), status_code=200)
        if store_id == "S3" and store_key == "s3-ui-secret-key-112233":
            return store_client.StoreSnapshotResult(ok=True, store_id="S3", snapshot=_make_snapshot("S3"), status_code=200)
        return store_client.StoreSnapshotResult(
            ok=False,
            store_id=store_id,
            error_kind="auth",
            message=f"Authentication failed for store {store_id} (HTTP 401).",
            status_code=401,
        )

    monkeypatch.setattr(store_client, "fetch_store_snapshot", fake_fetch)
    at = AppTest.from_file(str(STORE_APP_PATH)).run()
    at.text_input(key="store_key_input").set_value(S1_KEY).run()
    at.button[0].click().run()
    assert "TX-S1-IN" in _all_rendered_text(at)

    # Switching store to S2 wipes S1 snapshot and clears credential input.
    at.selectbox(key="store_selector").set_value("S2").run()
    assert not at.exception
    rendered_after_switch = _all_rendered_text(at)
    assert "TX-S1-IN" not in rendered_after_switch
    assert "TX-S1-OUT" not in rendered_after_switch
    assert at.text_input(key="store_key_input").value == ""

    # Authenticate as S2 -> sees only S2 data.
    at.text_input(key="store_key_input").set_value(S2_KEY).run()
    at.button[0].click().run()
    rendered_s2 = _all_rendered_text(at)
    assert "TX-S2-IN" in rendered_s2
    assert "TX-S1-IN" not in rendered_s2
    assert S2_KEY not in rendered_s2

    # Switch to S3 -> wipes S2 data, then authenticates as S3.
    at.selectbox(key="store_selector").set_value("S3").run()
    assert "TX-S2-IN" not in _all_rendered_text(at)
    at.text_input(key="store_key_input").set_value("s3-ui-secret-key-112233").run()
    at.button[0].click().run()
    rendered_s3 = _all_rendered_text(at)
    assert "TX-S3-IN" in rendered_s3
    assert "TX-S2-IN" not in rendered_s3
    assert "s3-ui-secret-key-112233" not in rendered_s3

    # Log out clears snapshot and key input.
    at.button[1].click().run()
    assert not at.exception
    assert "TX-S3-IN" not in _all_rendered_text(at)
    assert at.text_input(key="store_key_input").value == ""


def test_store_app_empty_state_and_error_clears_stale_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_store_env(monkeypatch)
    mode: Dict[str, str] = {"next": "empty"}

    def fake_fetch(_url, store_id, _key, **_kwargs):
        if mode["next"] == "empty":
            return store_client.StoreSnapshotResult(
                ok=True, store_id=store_id, snapshot=_make_snapshot(store_id, empty=True), status_code=200
            )
        if mode["next"] == "ok":
            return store_client.StoreSnapshotResult(
                ok=True, store_id=store_id, snapshot=_make_snapshot(store_id), status_code=200
            )
        return store_client.StoreSnapshotResult(
            ok=False,
            store_id=store_id,
            error_kind="unreachable",
            message="Cannot reach the cloud service at http://127.0.0.1:8000.",
        )

    monkeypatch.setattr(store_client, "fetch_store_snapshot", fake_fetch)
    at = AppTest.from_file(str(STORE_APP_PATH)).run()
    at.text_input(key="store_key_input").set_value(S1_KEY).run()
    at.button[0].click().run()
    empty_text = _all_rendered_text(at)
    assert "No inventory metrics have been reported" in empty_text
    assert "No outgoing transfers recorded" in empty_text
    assert "No incoming transfers recorded" in empty_text
    assert "No reconciliation records available" in empty_text

    mode["next"] = "ok"
    at.button[0].click().run()
    assert "TX-S1-IN" in _all_rendered_text(at)

    # Backend outage clears stale snapshot instead of displaying outdated data as current.
    mode["next"] = "error"
    at.button[0].click().run()
    err_text = _all_rendered_text(at)
    assert "Cannot reach the cloud service" in err_text
    assert "TX-S1-IN" not in err_text
    assert S1_KEY not in err_text


def test_store_app_static_read_only_and_isolation_guards() -> None:
    source = STORE_APP_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source)

    imported = set()
    attr_calls = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
        elif isinstance(node, ast.Attribute):
            attr_calls.add(node.attr)

    # No direct HTTP client library or write methods.
    assert "requests" not in imported
    for forbidden_method in ("post", "put", "patch", "delete"):
        assert forbidden_method not in attr_calls

    # No forbidden endpoint strings or privileged credential names.
    for forbidden_str in (
        "/api/v1/state",
        "/dispatched",
        "/received",
        "/approve",
        "/reject",
        "/coordinate",
        "/reset",
        "ADMIN_API_KEY",
        "admin_api_key",
        "store_api_keys",
        "API_KEY\"",
    ):
        assert forbidden_str not in source
