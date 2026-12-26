"""Phase 9 tests for dashboard approval workflow reliability, integration, and UI."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

import pytest
import requests
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
from common.config import ROOT_DIR
from common.schemas import CoordinationResult, TransferRecommendation, TransferStatus
from dashboard.approval_client import (
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    MAX_APPROVER_LENGTH,
    MAX_NOTE_LENGTH,
    STATUS_COLOURS,
    STATUS_TEXT_COLOUR,
    classify_fetch_error,
    dashboard_timeout_seconds,
    format_decided_at,
    format_recommendation_rows,
    format_transfer_history_rows,
    is_proposal_expired,
    next_history_status_filter,
    redact_secret,
    status_cell_style,
    submit_decision,
    summarize_shortage_fallback,
    validate_decision_inputs,
)

ADMIN_KEY = "phase9-secret-admin-key-xyz"
STORE_S1_KEY = "phase9-secret-s1-key-abc"


class _FakeHttpResponse:
    def __init__(
        self,
        status_code: int,
        json_body: Optional[dict] = None,
        *,
        reason: str = "",
        raise_json_error: bool = False,
    ) -> None:
        self.status_code = status_code
        self._json = json_body
        self.reason = reason
        self._raise_json_error = raise_json_error

    def json(self) -> dict:
        if self._raise_json_error or self._json is None:
            raise ValueError("No JSON body")
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def _sample_transfer(
    tid: str = "TX-101",
    *,
    sim_day: int = 2,
    status: str = "PROPOSED",
    expires_after_day: Optional[int] = 4,
    decided_by: Optional[str] = None,
    decided_at: Optional[str] = None,
    decision_note: Optional[str] = None,
) -> dict:
    return {
        "transfer_id": tid,
        "sim_day": sim_day,
        "from_store_id": "S3",
        "from_store_name": "Miyapur Suburban",
        "to_store_id": "S1",
        "to_store_name": "Kondapur City Centre",
        "product_id": "P01",
        "product_name": "Toned Milk 1L",
        "quantity": 40,
        "headline": f"Move 40 x Toned Milk 1L from S3 to S1 ({tid})",
        "explanation": ["S1 is below minimum cover.", "S3 has safe excess stock."],
        "reason_codes": ["RECEIVER_BELOW_MIN_COVER", "DONOR_EXCESS_COVER"],
        "expected_benefit": 1000.0,
        "transfer_cost": 230.0,
        "net_benefit": 770.0,
        "risk_before": "HIGH",
        "risk_after": "LOW",
        "donor_cover_before": 16.0,
        "donor_cover_after": 12.0,
        "receiver_cover_before": 2.0,
        "receiver_cover_after": 5.0,
        "status": status,
        "expires_after_day": expires_after_day,
        "decided_by": decided_by,
        "decided_at": decided_at,
        "decision_note": decision_note,
    }


def _sample_snapshot(
    *,
    sim_day: int = 2,
    pending: Optional[List[dict]] = None,
    transfers: Optional[List[dict]] = None,
    log: Optional[List[dict]] = None,
    kpis: Optional[dict] = None,
) -> dict:
    return {
        "sim_day": sim_day,
        "stores_reporting": ["S1", "S3"],
        "forecaster": "lightgbm",
        "metrics": [
            {
                "store_id": "S1",
                "store_name": "Kondapur City Centre",
                "product_id": "P01",
                "product_name": "Toned Milk 1L",
                "on_hand": 20,
                "in_transit": 0,
                "available": 20,
                "forecast_daily": [15.0, 16.0, 14.0],
                "forecast_horizon_total": 45.0,
                "avg_daily_demand": 15.0,
                "days_of_cover": 1.3,
                "safety_stock": 8.0,
                "shortage_qty": 40.0,
                "excess_qty": 0.0,
                "projected_stockout_day": 2,
                "status": "SHORTAGE",
                "stockout_risk": "HIGH",
            }
        ],
        "alerts": [],
        "pending_transfers": pending if pending is not None else [],
        "transfers": transfers if transfers is not None else [],
        "transfer_log": log if log is not None else [],
        "kpis": kpis
        if kpis is not None
        else {
            "total_units_on_hand": 20.0,
            "shortage_lines": 1.0,
            "excess_lines": 0.0,
            "avg_days_of_cover": 1.3,
            "units_lost_to_stockouts": 0.0,
            "net_benefit": 0.0,
            "transfers_proposed": float(len(pending or [])),
            "transfers_approved": 0.0,
            "transfers_rejected": 0.0,
            "transfers_expired": 0.0,
            "approval_rate": 0.0,
        },
    }


def _seed_cloud_proposal(tid: str, *, sim_day: int = 1, expires_after_day: int = 3) -> None:
    rec = TransferRecommendation(
        transfer_id=tid,
        created_at=datetime(2025, 7, 1, 12, 0, 0, tzinfo=timezone.utc),
        sim_day=sim_day,
        from_store_id="S3",
        from_store_name="Miyapur Suburban",
        to_store_id="S1",
        to_store_name="Kondapur City Centre",
        product_id="P01",
        product_name="Toned Milk 1L",
        quantity=25,
        expected_benefit=625.0,
        transfer_cost=177.5,
        net_benefit=447.5,
        headline=f"Move 25 x Toned Milk 1L from S3 to S1 ({tid})",
        explanation=["Receiver below min cover"],
        status=TransferStatus.PROPOSED,
        expires_after_day=expires_after_day,
    )
    cloud_main.state.register_result(CoordinationResult(sim_day=sim_day, transfers=[rec]))
    cloud_main.state.sim_day = sim_day


# --------------------------------------------------------------------------- #
# 1. Pure helper unit tests
# --------------------------------------------------------------------------- #
def test_validate_decision_inputs_and_redaction() -> None:
    payload, err = validate_decision_inputs("TX-1_a", "approve", "  alice  ", "  checked  ")
    assert err is None
    assert payload == {"approver": "alice", "note": "checked"}

    payload_blank_note, err2 = validate_decision_inputs("TX-1", "reject", "alice", "   ")
    assert err2 is None
    assert payload_blank_note == {"approver": "alice", "note": None}

    # Path-traversal or invalid IDs rejected before any network call.
    assert validate_decision_inputs("../reset", "approve", "alice", None)[0] is None
    assert validate_decision_inputs("TX 1", "approve", "alice", None)[0] is None
    assert validate_decision_inputs("TX-1", "delete", "alice", None)[0] is None
    assert validate_decision_inputs("TX-1", "approve", "   ", None)[0] is None
    assert validate_decision_inputs("TX-1", "approve", "a" * (MAX_APPROVER_LENGTH + 1), None)[0] is None
    assert validate_decision_inputs("TX-1", "approve", "alice", "n" * (MAX_NOTE_LENGTH + 1))[0] is None

    assert ADMIN_KEY not in redact_secret(f"error with key={ADMIN_KEY}", ADMIN_KEY)
    assert "***" in redact_secret(f"error with key={ADMIN_KEY}", ADMIN_KEY)
    assert redact_secret("plain text", "") == "plain text"


def test_timeout_expiry_and_formatting_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DASHBOARD_TIMEOUT_SECONDS", raising=False)
    assert dashboard_timeout_seconds() == DEFAULT_REQUEST_TIMEOUT_SECONDS
    monkeypatch.setenv("DASHBOARD_TIMEOUT_SECONDS", "45")
    assert dashboard_timeout_seconds() == 45.0
    monkeypatch.setenv("DASHBOARD_TIMEOUT_SECONDS", "invalid")
    assert dashboard_timeout_seconds() == DEFAULT_REQUEST_TIMEOUT_SECONDS
    monkeypatch.setenv("DASHBOARD_TIMEOUT_SECONDS", "-5")
    assert dashboard_timeout_seconds() == DEFAULT_REQUEST_TIMEOUT_SECONDS

    assert is_proposal_expired({"status": "PROPOSED", "expires_after_day": 3}, 4) is True
    assert is_proposal_expired({"status": "PROPOSED", "expires_after_day": 3}, 3) is False
    assert is_proposal_expired({"status": "APPROVED", "expires_after_day": 1}, 5) is False
    assert is_proposal_expired({"status": "PROPOSED", "expires_after_day": None}, 5) is False

    assert format_decided_at("2025-07-01T12:34:56+00:00") == "2025-07-01 12:34 UTC"
    assert format_decided_at(None) == "-"

    t = _sample_transfer(
        status="APPROVED",
        decided_by="alice",
        decided_at="2025-07-01T12:34:56+00:00",
        decision_note="verified",
    )
    rec_rows = format_recommendation_rows([t], "INR")
    assert rec_rows[0]["Status"] == "APPROVED"
    assert rec_rows[0]["Expires"] == "D4"

    hist_rows = format_transfer_history_rows([t])
    assert hist_rows[0]["Decided by"] == "alice"
    assert hist_rows[0]["Decided at"] == "2025-07-01 12:34 UTC"
    assert hist_rows[0]["Note"] == "verified"
    assert hist_rows[0]["Expires"] == "D4"


# --------------------------------------------------------------------------- #
# 2. submit_decision & classify_fetch_error HTTP outcome matrix
# --------------------------------------------------------------------------- #
def test_submit_decision_strict_2xx_and_error_classification() -> None:
    # Valid 200 approve response.
    res_ok = submit_decision(
        "http://cloud",
        "TX-1",
        "approve",
        ADMIN_KEY,
        "alice",
        "Looks good",
        http_post=lambda *_a, **_kw: _FakeHttpResponse(
            200,
            {
                "transfer_id": "TX-1",
                "status": "APPROVED",
                "decided_by": "alice",
                "decided_at": "2025-07-01T12:00:00+00:00",
                "decision_note": "Looks good",
            },
        ),
    )
    assert res_ok.ok is True
    assert res_ok.status == "APPROVED"
    assert res_ok.refresh_needed is True
    assert "Approved transfer TX-1" in res_ok.message

    # 200 non-JSON HTML proxy response MUST NOT report success.
    res_html = submit_decision(
        "http://cloud",
        "TX-1",
        "approve",
        ADMIN_KEY,
        "alice",
        None,
        http_post=lambda *_a, **_kw: _FakeHttpResponse(200, raise_json_error=True),
    )
    assert res_html.ok is False
    assert res_html.error_kind == "invalid_response"
    assert res_html.refresh_needed is True

    # 200 mismatched status MUST NOT report success.
    res_mismatch = submit_decision(
        "http://cloud",
        "TX-1",
        "approve",
        ADMIN_KEY,
        "alice",
        None,
        http_post=lambda *_a, **_kw: _FakeHttpResponse(
            200, {"transfer_id": "TX-1", "status": "REJECTED"}
        ),
    )
    assert res_mismatch.ok is False
    assert res_mismatch.error_kind == "invalid_response"

    # 200 mismatched transfer_id MUST NOT report success.
    res_bad_id = submit_decision(
        "http://cloud",
        "TX-1",
        "approve",
        ADMIN_KEY,
        "alice",
        None,
        http_post=lambda *_a, **_kw: _FakeHttpResponse(
            200, {"transfer_id": "TX-OTHER", "status": "APPROVED"}
        ),
    )
    assert res_bad_id.ok is False
    assert res_bad_id.error_kind == "invalid_response"
    assert res_bad_id.refresh_needed is True

    # Valid 200 reject response reports REJECTED.
    res_rej_ok = submit_decision(
        "http://cloud",
        "TX-1",
        "reject",
        ADMIN_KEY,
        "carol",
        "Supplier en route",
        http_post=lambda *_a, **_kw: _FakeHttpResponse(
            200,
            {
                "transfer_id": "TX-1",
                "status": "REJECTED",
                "decided_by": "carol",
                "decided_at": "2025-07-01T12:00:00+00:00",
                "decision_note": "Supplier en route",
            },
        ),
    )
    assert res_rej_ok.ok is True
    assert res_rej_ok.status == "REJECTED"
    assert res_rej_ok.decision_note == "Supplier en route"
    assert res_rej_ok.refresh_needed is True
    assert "Rejected transfer TX-1" in res_rej_ok.message

    # Error statuses: 401, 404, 409, 422, 503.
    cases = [
        (401, "auth", False),
        (404, "not_found", True),
        (409, "conflict", True),
        (422, "validation", False),
        (503, "unavailable", False),
    ]
    for code, expected_kind, expected_refresh in cases:
        res = submit_decision(
            "http://cloud",
            "TX-1",
            "approve",
            ADMIN_KEY,
            "alice",
            None,
            http_post=lambda *_a, _c=code, **_kw: _FakeHttpResponse(
                _c, {"detail": f"err echoing {ADMIN_KEY}"}
            ),
        )
        assert res.ok is False
        assert res.error_kind == expected_kind
        assert res.refresh_needed is expected_refresh
        assert ADMIN_KEY not in res.message

    # Timeout and ConnectionError.
    def _timeout(*_a, **_kw):
        raise requests.Timeout("timed out")

    res_to = submit_decision("http://cloud", "TX-1", "reject", ADMIN_KEY, "alice", None, http_post=_timeout)
    assert res_to.ok is False and res_to.error_kind == "timeout" and res_to.refresh_needed is False

    def _conn_err(*_a, **_kw):
        raise requests.ConnectionError("refused")

    res_ce = submit_decision("http://cloud", "TX-1", "reject", ADMIN_KEY, "alice", None, http_post=_conn_err)
    assert res_ce.ok is False and res_ce.error_kind == "unreachable" and res_ce.refresh_needed is False

    # Generic RequestException redacts key.
    def _req_err(*_a, **_kw):
        raise requests.RequestException(f"boom {ADMIN_KEY}")

    res_re = submit_decision("http://cloud", "TX-1", "approve", ADMIN_KEY, "alice", None, http_post=_req_err)
    assert res_re.ok is False and res_re.error_kind == "network" and ADMIN_KEY not in res_re.message


def test_classify_fetch_error_messages_and_redaction() -> None:
    resp_401 = _FakeHttpResponse(401, {"detail": "Unauthorized"})
    kind, msg = classify_fetch_error(
        requests.HTTPError("401", response=resp_401), "http://cloud", ADMIN_KEY
    )
    assert kind == "auth" and "401" in msg and ADMIN_KEY not in msg

    resp_503 = _FakeHttpResponse(503, {"detail": "Database temporarily unavailable"})
    kind_503, msg_503 = classify_fetch_error(
        requests.HTTPError("503", response=resp_503), "http://cloud", ADMIN_KEY
    )
    assert kind_503 == "unavailable" and "503" in msg_503

    assert classify_fetch_error(requests.Timeout("t"), "http://cloud")[0] == "timeout"
    assert classify_fetch_error(requests.ConnectionError("c"), "http://cloud")[0] == "unreachable"
    _, gen_msg = classify_fetch_error(RuntimeError(f"bad {ADMIN_KEY}"), "http://cloud", ADMIN_KEY)
    assert ADMIN_KEY not in gen_msg


# --------------------------------------------------------------------------- #
# 3. End-to-end integration against FastAPI TestClient
# --------------------------------------------------------------------------- #
def test_submit_decision_integration_with_cloud_api(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = "http://testserver"

    def _adapter(url: str, json=None, headers=None, timeout=None):
        path = url.replace(base, "")
        return client.post(path, json=json, headers=headers)

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("STORE_KEY_S1", STORE_S1_KEY)
    _seed_cloud_proposal("TX-APP", sim_day=1, expires_after_day=4)
    _seed_cloud_proposal("TX-REJ", sim_day=1, expires_after_day=4)
    _seed_cloud_proposal("TX-EXP", sim_day=1, expires_after_day=1)

    # Store key cannot approve.
    auth_fail = submit_decision(base, "TX-APP", "approve", STORE_S1_KEY, "s1", None, http_post=_adapter)
    assert auth_fail.ok is False and auth_fail.error_kind == "auth"
    assert STORE_S1_KEY not in auth_fail.message

    # Approve succeeds and updates snapshot.
    app_ok = submit_decision(base, "TX-APP", "approve", ADMIN_KEY, "alice", "Verified", http_post=_adapter)
    assert app_ok.ok is True and app_ok.status == "APPROVED"

    # Double-approve yields 409 conflict with refresh_needed=True.
    dup = submit_decision(base, "TX-APP", "approve", ADMIN_KEY, "bob", None, http_post=_adapter)
    assert dup.ok is False and dup.error_kind == "conflict" and dup.refresh_needed is True

    # Reject with note succeeds.
    rej_ok = submit_decision(base, "TX-REJ", "reject", ADMIN_KEY, "alice", "Truck en route", http_post=_adapter)
    assert rej_ok.ok is True and rej_ok.status == "REJECTED"

    # Expired proposal cannot be approved.
    cloud_main.state.sim_day = 3
    exp = submit_decision(base, "TX-EXP", "approve", ADMIN_KEY, "alice", None, http_post=_adapter)
    assert exp.ok is False and exp.error_kind == "conflict" and exp.refresh_needed is True

    # Unknown transfer yields 404 with refresh_needed=True.
    missing = submit_decision(base, "TX-MISSING", "approve", ADMIN_KEY, "alice", None, http_post=_adapter)
    assert missing.ok is False and missing.error_kind == "not_found" and missing.refresh_needed is True

    # Snapshot reflects all decisions accurately and no pending items remain.
    snap = client.get("/api/v1/snapshot", headers={"X-API-Key": ADMIN_KEY}).json()
    assert snap["pending_transfers"] == []
    by_id = {t["transfer_id"]: t for t in snap["transfer_log"]}
    assert by_id["TX-APP"]["status"] == "APPROVED"
    assert by_id["TX-APP"]["decided_by"] == "alice"
    assert by_id["TX-APP"]["decision_note"] == "Verified"
    assert by_id["TX-REJ"]["status"] == "REJECTED"
    assert by_id["TX-REJ"]["decision_note"] == "Truck en route"
    assert by_id["TX-EXP"]["status"] == "EXPIRED"

    # Unset ADMIN_API_KEY fails closed (503).
    _seed_cloud_proposal("TX-503", sim_day=3, expires_after_day=5)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    unavail = submit_decision(base, "TX-503", "approve", ADMIN_KEY, "alice", None, http_post=_adapter)
    assert unavail.ok is False and unavail.error_kind == "unavailable"


# --------------------------------------------------------------------------- #
# 4. Headless Streamlit AppTest UI verification
# --------------------------------------------------------------------------- #
def test_dashboard_apptest_approve_flow_flash_and_no_secret_leak(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    state: Dict[str, object] = {"approved": False, "post_calls": []}

    def _get(url, headers=None, timeout=None):
        if state["approved"]:
            return _FakeHttpResponse(
                200,
                _sample_snapshot(
                    pending=[],
                    log=[
                        _sample_transfer(
                            "TX-UI-1",
                            status="APPROVED",
                            decided_by="manager",
                            decided_at="2025-07-01T12:00:00+00:00",
                            decision_note="Approved after check",
                        )
                    ],
                ),
            )
        return _FakeHttpResponse(200, _sample_snapshot(pending=[_sample_transfer("TX-UI-1")]))

    def _post(url, json=None, headers=None, timeout=None):
        state["post_calls"].append({"url": url, "json": json, "headers": headers})
        state["approved"] = True
        return _FakeHttpResponse(
            200,
            {
                "transfer_id": "TX-UI-1",
                "status": "APPROVED",
                "decided_by": json["approver"],
                "decided_at": "2025-07-01T12:00:00+00:00",
                "decision_note": json["note"],
            },
        )

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")
    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(requests, "post", _post)

    import streamlit as st
    st.cache_data.clear()

    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()

    # Verify explanation bullets, cover metrics, and reason codes appear before decision controls.
    expander = next(ex for ex in at.expander if "TX-UI-1" in ex.label)
    expl_idx = next(i for i, m in enumerate(expander.markdown) if "S1 is below minimum cover." in m.value)
    assert expl_idx >= 0
    assert any("RECEIVER_BELOW_MIN_COVER" in c.value for c in expander.caption)
    assert any(m.label == "Receiver cover" for m in expander.metric)
    # Recursively walk expander children in rendered order (independent of container type names).
    child_order: List[str] = []

    def _walk_order(node) -> None:
        if node.type == "markdown" and "S1 is below minimum cover." in node.value:
            child_order.append("explanation")
        elif node.type == "caption" and "RECEIVER_BELOW_MIN_COVER" in node.value:
            child_order.append("reason_codes")
        elif node.type == "metric" and node.label == "Receiver cover":
            child_order.append("metrics")
        elif node.type == "text_input" and node.key == "note_TX-UI-1":
            child_order.append("note")
        elif node.type == "button" and node.key in {"approve_TX-UI-1", "reject_TX-UI-1"}:
            child_order.append("button")
        elif hasattr(node, "children") and isinstance(node.children, dict):
            for idx in sorted(node.children.keys()):
                _walk_order(node.children[idx])

    for idx in sorted(expander.children.keys()):
        _walk_order(expander.children[idx])
    assert "explanation" in child_order
    assert "metrics" in child_order
    assert "reason_codes" in child_order
    assert "note" in child_order
    assert "button" in child_order
    assert child_order.index("explanation") < child_order.index("metrics")
    assert child_order.index("metrics") < child_order.index("reason_codes")
    assert child_order.index("reason_codes") < child_order.index("note")
    assert child_order.index("note") < child_order.index("button")

    # Enter note and click Approve (non-blocking st.fragment does not hang AppTest).
    for ti in at.text_input:
        if ti.key == "note_TX-UI-1":
            ti.set_value("Approved after check")
    approve_btn = next(b for b in at.button if b.key == "approve_TX-UI-1")
    assert approve_btn.disabled is False
    approve_btn.click().run()

    assert len(state["post_calls"]) == 1
    assert state["post_calls"][0]["headers"]["X-API-Key"] == ADMIN_KEY
    assert state["post_calls"][0]["json"] == {
        "approver": "manager",
        "note": "Approved after check",
    }
    # Flash confirmation persists after rerun, approved card disappears, note key cleared.
    assert any("Approved transfer TX-UI-1" in s.value for s in at.success)
    assert not any(b.key == "approve_TX-UI-1" for b in at.button)
    assert "note_TX-UI-1" not in at.session_state
    # Transfer history displays APPROVED, approver identity, and decision note.
    assert len(at.dataframe) >= 1
    hist_df = at.dataframe[-1].value
    assert list(hist_df["Status"]) == ["APPROVED"]
    assert list(hist_df["Decided by"]) == ["manager"]
    assert list(hist_df["Note"]) == ["Approved after check"]

    all_text = " ".join(
        [m.value for m in at.markdown]
        + [s.value for s in at.success]
        + [e.value for e in at.error]
        + [w.value for w in at.warning]
    )
    assert ADMIN_KEY not in all_text


def test_dashboard_apptest_conflict_refresh_and_history_status_transition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    state: Dict[str, object] = {"get_calls": 0, "resolved": False}

    def _get(url, headers=None, timeout=None):
        if "/api/v1/health/detailed" in str(url):
            return _FakeHttpResponse(
                200,
                {
                    "status": "ok",
                    "stale_threshold_seconds": 60,
                    "database_ok": True,
                    "pending_approvals_count": 0 if state["resolved"] else 1,
                    "stores": [
                        {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 2.0},
                        {"store_id": "S2", "status": "OK", "last_seen_seconds_ago": 2.0},
                        {"store_id": "S3", "status": "OK", "last_seen_seconds_ago": 2.0},
                    ],
                },
            )
        state["get_calls"] += 1
        if not state["resolved"]:
            return _FakeHttpResponse(
                200,
                _sample_snapshot(
                    pending=[_sample_transfer("TX-TR-1", status="PROPOSED")],
                    log=[_sample_transfer("TX-TR-1", status="PROPOSED")],
                ),
            )
        return _FakeHttpResponse(
            200,
            _sample_snapshot(
                pending=[],
                log=[
                    _sample_transfer(
                        "TX-TR-1",
                        status="APPROVED",
                        decided_by="alice",
                        decided_at="2025-07-01T12:00:00+00:00",
                        decision_note="Done elsewhere",
                    )
                ],
            ),
        )

    def _post(url, json=None, headers=None, timeout=None):
        state["resolved"] = True
        return _FakeHttpResponse(409, {"detail": "Already approved"})

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")
    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(requests, "post", _post)

    import streamlit as st
    st.cache_data.clear()

    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    assert state["get_calls"] == 1
    assert list(at.session_state["history_status_filter"]) == ["PROPOSED"]
    assert any(b.key == "approve_TX-TR-1" for b in at.button)

    # 409 triggers fresh GET, transitions history filter PROPOSED -> APPROVED without error,
    # removes stale pending card, and keeps APPROVED history row visible.
    next(b for b in at.button if b.key == "approve_TX-TR-1").click().run()
    assert not at.exception
    assert state["get_calls"] >= 2
    assert any("HTTP 409" in w.value for w in at.warning)
    assert not any("Approved transfer TX-TR-1" in s.value for s in at.success)
    assert not any(b.key == "approve_TX-TR-1" for b in at.button)
    assert list(at.session_state["history_status_filter"]) == ["APPROVED"]
    hist_df = at.dataframe[-1].value
    assert list(hist_df["Status"]) == ["APPROVED"]
    assert list(hist_df["Decided by"]) == ["alice"]
    assert list(hist_df["Note"]) == ["Done elsewhere"]


def test_dashboard_apptest_blank_approver_and_fetch_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")

    import streamlit as st
    st.cache_data.clear()

    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeHttpResponse(200, _sample_snapshot(pending=[_sample_transfer("TX-BL")])),
    )
    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    approver_input = next(ti for ti in at.sidebar.text_input if ti.label == "Approver name")
    approver_input.set_value("   ").run()
    approve_btn = next(b for b in at.button if b.key == "approve_TX-BL")
    reject_btn = next(b for b in at.button if b.key == "reject_TX-BL")
    assert approve_btn.disabled is True
    assert reject_btn.disabled is True
    assert any("Approver name" in w.value for w in at.warning)

    # Timeout on snapshot fetch.
    st.cache_data.clear()

    def _timeout(*_a, **_kw):
        raise requests.Timeout("timed out")

    monkeypatch.setattr(requests, "get", _timeout)
    at_to = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at_to.run()
    assert any("Timed out" in e.value for e in at_to.error)

    # HTTP 503 on snapshot fetch.
    st.cache_data.clear()
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeHttpResponse(503, {"detail": "Database temporarily unavailable"}),
    )
    at_503 = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at_503.run()
    assert any("HTTP 503" in e.value for e in at_503.error)


def test_dashboard_apptest_expired_proposal_disables_approve_and_auth_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")

    import streamlit as st
    st.cache_data.clear()

    expired_t = _sample_transfer("TX-OLD", sim_day=1, status="PROPOSED", expires_after_day=1)
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeHttpResponse(200, _sample_snapshot(sim_day=4, pending=[expired_t])),
    )
    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    approve_btn = next(b for b in at.button if b.key == "approve_TX-OLD")
    reject_btn = next(b for b in at.button if b.key == "reject_TX-OLD")
    assert approve_btn.disabled is True
    assert reject_btn.disabled is False
    assert any("expired after day 1" in w.value for w in at.warning)

    # 409 conflict on Reject clears cache, refreshes, and shows warning (never success).
    st.cache_data.clear()
    monkeypatch.setattr(
        requests,
        "post",
        lambda *_a, **_kw: _FakeHttpResponse(409, {"detail": "Already decided"}),
    )
    at.button[next(i for i, b in enumerate(at.button) if b.key == "reject_TX-OLD")].click().run()
    assert any("HTTP 409" in w.value for w in at.warning)
    assert not any("Rejected transfer TX-OLD" in s.value for s in at.success)

    # 401 snapshot error displays clear message without leaking ADMIN_API_KEY.
    st.cache_data.clear()
    monkeypatch.setattr(
        requests,
        "get",
        lambda *_a, **_kw: _FakeHttpResponse(401, {"detail": "Invalid key"}),
    )
    at_401 = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at_401.run()
    assert any("HTTP 401" in e.value for e in at_401.error)
    assert all(ADMIN_KEY not in e.value for e in at_401.error)

    # Unreachable cloud shows clear error.
    st.cache_data.clear()

    def _unreachable(*_a, **_kw):
        raise requests.ConnectionError("refused")

    monkeypatch.setattr(requests, "get", _unreachable)
    at_down = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at_down.run()
    assert any("Cannot reach the cloud service" in e.value for e in at_down.error)


def _wcag_contrast(fg_hex: str, bg_hex: str) -> float:
    def _rel_lum(hex_colour: str) -> float:
        raw = hex_colour.lstrip("#")
        channels = []
        for idx in (0, 2, 4):
            val = int(raw[idx : idx + 2], 16) / 255.0
            channels.append(val / 12.92 if val <= 0.03928 else ((val + 0.055) / 1.055) ** 2.4)
        return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]

    l1, l2 = sorted((_rel_lum(fg_hex), _rel_lum(bg_hex)), reverse=True)
    return (l1 + 0.05) / (l2 + 0.05)


def test_status_cell_style_contrast_and_history_filter_helper() -> None:
    # Gate F Defect 1: paired light background + dark foreground stays readable in light & dark themes.
    for status, bg in STATUS_COLOURS.items():
        css = status_cell_style(status)
        assert f"background-color: {bg}" in css
        assert f"color: {STATUS_TEXT_COLOUR}" in css
        assert _wcag_contrast(STATUS_TEXT_COLOUR, bg) >= 7.0
    assert status_cell_style("UNKNOWN_STATUS") == ""

    # Gate F Defect 2: history filter auto-includes new statuses & forced decision status without
    # overriding intentional deselections of previously seen statuses.
    assert next_history_status_filter(["EXPIRED"], None, None) == ["EXPIRED"]
    assert next_history_status_filter(
        ["APPROVED", "EXPIRED"], ["EXPIRED"], ["EXPIRED"]
    ) == ["EXPIRED", "APPROVED"]
    assert next_history_status_filter(
        ["APPROVED", "EXPIRED"], ["APPROVED"], ["APPROVED", "EXPIRED"]
    ) == ["APPROVED"]
    assert next_history_status_filter(
        ["EXPIRED", "REJECTED"], ["EXPIRED"], ["EXPIRED", "REJECTED"], ensure_status="REJECTED"
    ) == ["EXPIRED", "REJECTED"]
    assert next_history_status_filter(["APPROVED"], ["PROPOSED"], ["PROPOSED"]) == ["APPROVED"]


def test_dashboard_apptest_history_filter_shows_new_decision_and_full_audit_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    long_note = (
        "Verified local synthetic stock count; approving after checking supplier lead time."
    )
    state: Dict[str, object] = {
        "pending": [
            _sample_transfer("TX-APP-1", status="PROPOSED"),
            _sample_transfer("TX-REJ-2", status="PROPOSED"),
        ],
        "log": [
            _sample_transfer("TX-EXP-0", sim_day=1, status="EXPIRED", expires_after_day=1),
        ],
    }

    def _get(url, headers=None, timeout=None):
        if "/api/v1/health/detailed" in str(url):
            return _FakeHttpResponse(
                200,
                {
                    "status": "ok",
                    "stale_threshold_seconds": 60,
                    "database_ok": True,
                    "pending_approvals_count": len(state["pending"]),
                    "stores": [
                        {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 2.0},
                        {"store_id": "S2", "status": "OK", "last_seen_seconds_ago": 2.0},
                        {"store_id": "S3", "status": "OK", "last_seen_seconds_ago": 2.0},
                    ],
                },
            )
        return _FakeHttpResponse(
            200,
            _sample_snapshot(
                pending=list(state["pending"]),
                log=list(state["log"]),
            ),
        )

    def _post(url, json=None, headers=None, timeout=None):
        is_approve = str(url).endswith("/approve")
        tid = "TX-APP-1" if is_approve else "TX-REJ-2"
        new_status = "APPROVED" if is_approve else "REJECTED"
        state["pending"] = [t for t in state["pending"] if t["transfer_id"] != tid]
        state["log"].insert(
            0,
            _sample_transfer(
                tid,
                status=new_status,
                decided_by=json["approver"],
                decided_at="2025-07-01T12:00:00+00:00",
                decision_note=json["note"],
            ),
        )
        return _FakeHttpResponse(
            200,
            {
                "transfer_id": tid,
                "status": new_status,
                "decided_by": json["approver"],
                "decided_at": "2025-07-01T12:00:00+00:00",
                "decision_note": json["note"],
            },
        )

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")
    monkeypatch.setattr(requests, "get", _get)
    monkeypatch.setattr(requests, "post", _post)

    import streamlit as st
    st.cache_data.clear()

    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    assert not at.exception
    # Initially only EXPIRED is in transfer_log (reproduces exact Gate F Defect 2 start state).
    assert list(at.session_state["history_status_filter"]) == ["EXPIRED"]

    # Approve TX-APP-1 with a long audit note -> APPROVED must become visible without hiding EXPIRED.
    next(ti for ti in at.text_input if ti.key == "note_TX-APP-1").set_value(long_note)
    next(b for b in at.button if b.key == "approve_TX-APP-1").click().run()
    assert not at.exception
    assert set(at.session_state["history_status_filter"]) == {"EXPIRED", "APPROVED"}
    hist_df = at.dataframe[-1].value
    assert list(hist_df["ID"]) == ["TX-APP-1", "TX-EXP-0"]
    assert hist_df.loc[hist_df["ID"] == "TX-APP-1", "Decided at"].iloc[0] == "2025-07-01 12:00 UTC"
    assert hist_df.loc[hist_df["ID"] == "TX-APP-1", "Note"].iloc[0] == long_note

    # Reject TX-REJ-2 -> REJECTED must also become discoverable immediately.
    next(ti for ti in at.text_input if ti.key == "note_TX-REJ-2").set_value("Supplier en route")
    next(b for b in at.button if b.key == "reject_TX-REJ-2").click().run()
    assert not at.exception
    assert set(at.session_state["history_status_filter"]) == {"EXPIRED", "APPROVED", "REJECTED"}
    hist_df2 = at.dataframe[-1].value
    assert list(hist_df2["ID"]) == ["TX-REJ-2", "TX-APP-1", "TX-EXP-0"]
    assert hist_df2.loc[hist_df2["ID"] == "TX-REJ-2", "Status"].iloc[0] == "REJECTED"
    assert hist_df2.loc[hist_df2["ID"] == "TX-REJ-2", "Note"].iloc[0] == "Supplier en route"


def _metric_row(
    store_id: str,
    product_id: str,
    *,
    status: str,
    stockout_risk: str = "LOW",
    shortage_qty: float = 0.0,
) -> dict:
    return {
        "store_id": store_id,
        "store_name": store_id,
        "product_id": product_id,
        "product_name": product_id,
        "on_hand": 50,
        "in_transit": 0,
        "available": 50,
        "forecast_daily": [10.0, 10.0, 10.0],
        "forecast_horizon_total": 30.0,
        "avg_daily_demand": 10.0,
        "days_of_cover": 2.0 if status == "SHORTAGE" else (5.0 if status == "LOW" else 10.0),
        "safety_stock": 8.0,
        "shortage_qty": shortage_qty,
        "excess_qty": 20.0 if status == "EXCESS" else 0.0,
        "projected_stockout_day": 2 if status == "SHORTAGE" else None,
        "status": status,
        "stockout_risk": stockout_risk,
    }


def test_shortage_fallback_helper_and_apptest_scenarios(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from streamlit.testing.v1 import AppTest

    misleading = "Every store is above its minimum cover"
    expected_stores = ["S1", "S2", "S3"]

    # 1. Partial reporting: only S1 reporting, 15 LOW rows, MEDIUM risk, shortage_qty > 0, no alerts.
    low_rows = [
        _metric_row("S1", f"P{i:02d}", status="LOW", stockout_risk="MEDIUM", shortage_qty=20.0)
        for i in range(1, 16)
    ]
    lvl, msg = summarize_shortage_fallback(low_rows, ["S1"], expected_stores)
    assert lvl == "info"
    assert "1/3" in msg
    assert "15" in msg and "LOW" in msg
    assert misleading not in msg

    # 2. Pre-coordination shortage: only S1 reporting, at least one SHORTAGE row, no alerts.
    shortage_rows = [
        _metric_row("S1", "P01", status="SHORTAGE", stockout_risk="HIGH", shortage_qty=40.0),
        _metric_row("S1", "P02", status="LOW", stockout_risk="MEDIUM", shortage_qty=15.0),
    ]
    lvl, msg = summarize_shortage_fallback(shortage_rows, ["S1"], expected_stores)
    assert lvl == "warning"
    assert "1 line is below minimum cover" in msg
    assert misleading not in msg

    # 3. Complete reporting with LOW rows (no SHORTAGE, no alerts).
    all_low_rows = [
        _metric_row("S1", "P01", status="LOW", stockout_risk="MEDIUM", shortage_qty=12.0),
        _metric_row("S2", "P01", status="HEALTHY", stockout_risk="LOW", shortage_qty=0.0),
        _metric_row("S3", "P01", status="EXCESS", stockout_risk="LOW", shortage_qty=0.0),
    ]
    lvl, msg = summarize_shortage_fallback(all_low_rows, expected_stores, expected_stores)
    assert lvl == "info"
    assert "below minimum cover" in msg
    assert "1 line is LOW" in msg
    assert misleading not in msg

    # 4. Complete healthy reporting: all 3 stores, only HEALTHY/EXCESS rows, no alerts.
    healthy_rows = [
        _metric_row("S1", "P01", status="HEALTHY", stockout_risk="LOW", shortage_qty=5.0),
        _metric_row("S2", "P01", status="HEALTHY", stockout_risk="LOW", shortage_qty=0.0),
        _metric_row("S3", "P01", status="EXCESS", stockout_risk="LOW", shortage_qty=0.0),
    ]
    lvl, msg = summarize_shortage_fallback(healthy_rows, expected_stores, expected_stores)
    assert lvl == "success"
    assert msg == "No shortage alerts. Every store is above its minimum cover."

    # Verify all four scenarios end-to-end through dashboard/app.py via AppTest.
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("CLOUD_URL", "http://mock-cloud")

    import streamlit as st

    scenarios = [
        ("partial_low", low_rows, ["S1"], "info"),
        ("pre_coord_shortage", shortage_rows, ["S1"], "warning"),
        ("complete_low", all_low_rows, expected_stores, "info"),
        ("complete_healthy", healthy_rows, expected_stores, "success"),
    ]
    for _name, rows, reporting, expected_level in scenarios:
        snap = _sample_snapshot(sim_day=1)
        snap["stores_reporting"] = reporting
        snap["metrics"] = rows
        snap["alerts"] = []
        st.cache_data.clear()
        monkeypatch.setattr(
            requests,
            "get",
            lambda url, _s=snap, **_kw: _FakeHttpResponse(
                200,
                {
                    "status": "ok",
                    "stale_threshold_seconds": 60,
                    "database_ok": True,
                    "pending_approvals_count": 0,
                    "stores": [
                        {"store_id": "S1", "status": "OK", "last_seen_seconds_ago": 1.0},
                        {"store_id": "S2", "status": "OK", "last_seen_seconds_ago": 1.0},
                        {"store_id": "S3", "status": "OK", "last_seen_seconds_ago": 1.0},
                    ],
                }
                if "/api/v1/health/detailed" in str(url)
                else _s,
            ),
        )
        at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
        at.run()
        assert not at.exception
        all_success = [s.value for s in at.success]
        all_info = [i.value for i in at.info]
        all_warning = [w.value for w in at.warning]
        if expected_level == "success":
            assert any(misleading in m for m in all_success)
        else:
            assert all(misleading not in m for m in all_success + all_info + all_warning)
            if expected_level == "warning":
                assert any("1 line is below minimum cover" in m for m in all_warning)
            elif _name == "partial_low":
                assert any("1/3" in m and "15 lines are LOW" in m for m in all_info)
            else:
                assert any("1 line is LOW" in m for m in all_info)


def test_dashboard_cloud_url_dotenv_and_shell_precedence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dashboard honors .env-only CLOUD_URL via load_dotenv=True while shell env wins."""
    import os
    import streamlit as st
    from streamlit.testing.v1 import AppTest

    import common.config as common_config

    snap = _sample_snapshot(sim_day=1)
    monkeypatch.setattr(
        requests,
        "get",
        lambda url, **_kw: _FakeHttpResponse(
            200,
            {
                "status": "ok",
                "stale_threshold_seconds": 60,
                "database_ok": True,
                "pending_approvals_count": 0,
                "stores": [],
            }
            if "/api/v1/health/detailed" in str(url)
            else snap,
        ),
    )

    def _fake_load_dotenv() -> None:
        os.environ.setdefault("CLOUD_URL", "https://dotenv-cloud.example")

    monkeypatch.setattr(common_config, "load_dotenv_if_present", _fake_load_dotenv)

    # 1. .env-only CLOUD_URL is honored before sidebar text_input renders.
    monkeypatch.delenv("CLOUD_URL", raising=False)
    st.cache_data.clear()
    at = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at.run()
    assert not at.exception
    url_input = next(ti for ti in at.sidebar.text_input if ti.label == "Cloud service URL")
    assert url_input.value == "https://dotenv-cloud.example"

    # 2. Shell-exported CLOUD_URL takes precedence over .env.
    monkeypatch.setenv("CLOUD_URL", "https://shell-cloud.example")
    st.cache_data.clear()
    at2 = AppTest.from_file(str(Path(ROOT_DIR) / "dashboard" / "app.py"), default_timeout=20)
    at2.run()
    assert not at2.exception
    url_input2 = next(ti for ti in at2.sidebar.text_input if ti.label == "Cloud service URL")
    assert url_input2.value == "https://shell-cloud.example"
