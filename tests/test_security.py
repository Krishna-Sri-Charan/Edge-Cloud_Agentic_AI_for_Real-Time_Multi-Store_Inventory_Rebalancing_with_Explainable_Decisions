"""Phase 6 security hardening tests: auth matrix, isolation, CORS, body limit, env checks."""

from __future__ import annotations

import asyncio
import logging
import secrets
from pathlib import Path
from typing import Callable

import pytest
from fastapi.testclient import TestClient

import cloud_service.main as cloud_main
import cloud_service.security as security_mod
import common.config as common_config
from common.schemas import TransferRecommendation
from edge_service.main import EdgeNode

S1_KEY = "s1-test-key-0123456789abcdef"
S2_KEY = "s2-test-key-fedcba9876543210"
S3_KEY = "s3-test-key-1111222233334444"
ADMIN_KEY = "admin-test-key-9999888877776666"
LEGACY_KEY = "legacy-shared-key-aaaaaaaa"
WRONG_KEY = "definitely-wrong-key"
ALL_SECRETS = (S1_KEY, S2_KEY, S3_KEY, ADMIN_KEY, LEGACY_KEY, WRONG_KEY)


def _configure_all_keys(monkeypatch: pytest.MonkeyPatch, env: str = "development") -> None:
    monkeypatch.setenv("ENVIRONMENT", env)
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("API_KEY", "")


def _seed_transfer(
    transfer_id: str = "TX-S3-S1",
    *,
    status: str = "APPROVED",
) -> TransferRecommendation:
    """Seed one S3 -> S1 transfer so ownership and approval checks are exercised."""
    from common.schemas import CoordinationResult, TransferStatus

    rec = TransferRecommendation(
        transfer_id=transfer_id,
        sim_day=1,
        from_store_id="S3",
        from_store_name="Miyapur Suburban",
        to_store_id="S1",
        to_store_name="Kondapur City Centre",
        product_id="P01",
        product_name="Toned Milk 1L",
        quantity=12,
        status=TransferStatus(status),
    )
    cloud_main.state.register_result(CoordinationResult(sim_day=1, transfers=[rec]))
    return rec


def _auth_header(case: str) -> dict[str, str]:
    if case == "none":
        return {}
    if case == "wrong":
        return {"X-API-Key": WRONG_KEY}
    if case == "store_s1":
        return {"X-API-Key": S1_KEY}
    if case == "other_store":
        return {"X-API-Key": S2_KEY}
    if case == "donor_s3":
        return {"X-API-Key": S3_KEY}
    if case == "admin":
        return {"X-API-Key": ADMIN_KEY}
    raise AssertionError(f"Unknown credential case: {case}")


def _sample_sales_payload(store_id: str = "S1") -> dict:
    return {
        "store_id": store_id,
        "events": [{"product_id": "P01", "date": "2025-07-01", "quantity": 12.0}],
    }


def _sample_forecast_payload(store_id: str = "S1") -> dict:
    return {
        "store_id": store_id,
        "product_id": "P01",
        "recent_sales": [10.0] * 14,
        "last_date": "2025-06-30",
        "horizon": 7,
    }


# --------------------------------------------------------------------------- #
# 1. Complete authentication matrix: 17 endpoints x 5 credential cases
# --------------------------------------------------------------------------- #
AUTH_MATRIX = [
    # Public operational endpoints
    ("GET", "/", {"none": 200, "wrong": 200, "store_s1": 200, "other_store": 200, "admin": 200}),
    ("GET", "/health", {"none": 200, "wrong": 200, "store_s1": 200, "other_store": 200, "admin": 200}),
    # Admin-protected commercial read endpoints
    ("GET", "/api/v1/health/detailed", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/config", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/inventory", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/metrics", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/forecasts", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/alerts", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/recommendations", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/transfers", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/rejected", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("GET", "/api/v1/snapshot", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    # Store-scoped read snapshot (strict least privilege: matching store key only; admin rejected)
    ("GET", "/api/v1/stores/S1/snapshot", {"none": 401, "wrong": 401, "store_s1": 200, "other_store": 401, "admin": 401}),
    # Store-scoped write endpoints (strict least privilege: admin rejected)
    ("POST", "/api/v1/state", {"none": 401, "wrong": 401, "store_s1": 200, "other_store": 401, "admin": 401}),
    ("POST", "/api/v1/sales", {"none": 401, "wrong": 401, "store_s1": 200, "other_store": 401, "admin": 401}),
    # Forecast accepts matching store key or admin key
    ("POST", "/api/v1/forecast", {"none": 401, "wrong": 401, "store_s1": 200, "other_store": 401, "admin": 200}),
    # Transfer dispatch confirmation accepts donor (S3) only; rejects receiver/other/admin
    (
        "POST",
        "/api/v1/transfers/TX-S3-S1/dispatched",
        {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "donor_s3": 200, "admin": 401},
    ),
    # Transfer receipt confirmation accepts receiver (S1) only; rejects donor/other/admin
    (
        "POST",
        "/api/v1/transfers/TX-S3-S1/received",
        {"none": 401, "wrong": 401, "store_s1": 200, "other_store": 401, "donor_s3": 401, "admin": 401},
    ),
    # Admin-only write endpoints
    ("POST", "/api/v1/coordinate", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    ("POST", "/api/v1/reset", {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "admin": 200}),
    (
        "POST",
        "/api/v1/transfers/TX-S3-S1/approve",
        {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "donor_s3": 401, "admin": 200},
    ),
    (
        "POST",
        "/api/v1/transfers/TX-S3-S1/reject",
        {"none": 401, "wrong": 401, "store_s1": 401, "other_store": 401, "donor_s3": 401, "admin": 200},
    ),
]


@pytest.mark.parametrize(("method", "path", "expected_by_case"), AUTH_MATRIX)
def test_endpoint_auth_matrix(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    method: str,
    path: str,
    expected_by_case: dict[str, int],
) -> None:
    _configure_all_keys(monkeypatch)
    caplog.set_level(logging.DEBUG)

    for case, expected_status in expected_by_case.items():
        cloud_main.state.reset()
        # Seed S1 state/metrics and one S3->S1 transfer so /coordinate, /dispatched, /received, and approval routes return 200.
        if path == "/api/v1/coordinate":
            client.post("/api/v1/state", json=make_state_payload("S1"), headers={"X-API-Key": S1_KEY})
        elif path == "/api/v1/transfers/TX-S3-S1/dispatched":
            _seed_transfer("TX-S3-S1", status="APPROVED")
        elif path == "/api/v1/transfers/TX-S3-S1/received":
            _seed_transfer("TX-S3-S1", status="APPROVED")
            cloud_main.state.record_dispatch("TX-S3-S1", 12)
        elif path in ("/api/v1/transfers/TX-S3-S1/approve", "/api/v1/transfers/TX-S3-S1/reject"):
            _seed_transfer("TX-S3-S1", status="PROPOSED")

        kwargs: dict = {"headers": _auth_header(case)}
        if path == "/api/v1/state":
            kwargs["json"] = make_state_payload("S1")
        elif path == "/api/v1/sales":
            kwargs["json"] = _sample_sales_payload("S1")
        elif path == "/api/v1/forecast":
            kwargs["json"] = _sample_forecast_payload("S1")
        elif path == "/api/v1/transfers/TX-S3-S1/dispatched":
            kwargs["json"] = {"shipped_qty": 12}
        elif path == "/api/v1/transfers/TX-S3-S1/received":
            kwargs["json"] = {"received_qty": 12}
        elif path in ("/api/v1/transfers/TX-S3-S1/approve", "/api/v1/transfers/TX-S3-S1/reject"):
            kwargs["json"] = {"approver": "alice", "note": "Reviewed explanation"}

        resp = client.request(method, path, **kwargs)
        assert resp.status_code == expected_status, (
            f"{method} {path} [{case}] expected {expected_status}, got {resp.status_code}: {resp.text}"
        )
        for secret in ALL_SECRETS:
            assert secret not in resp.text

    for secret in ALL_SECRETS:
        assert secret not in caplog.text


# --------------------------------------------------------------------------- #
# 2. Store isolation, rotation, auth-before-validation, partial config
# --------------------------------------------------------------------------- #
def test_store_key_rotation_leaves_other_stores_working(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_all_keys(monkeypatch)
    rotated = "s1-rotated-new-key-9999"
    monkeypatch.setenv("STORE_KEY_S1", rotated)

    assert (
        client.post("/api/v1/state", json=make_state_payload("S1"), headers={"X-API-Key": S1_KEY}).status_code
        == 401
    )
    assert (
        client.post("/api/v1/state", json=make_state_payload("S1"), headers={"X-API-Key": rotated}).status_code
        == 200
    )
    assert (
        client.post("/api/v1/state", json=make_state_payload("S2"), headers={"X-API-Key": S2_KEY}).status_code
        == 200
    )
    assert (
        client.post("/api/v1/state", json=make_state_payload("S3"), headers={"X-API-Key": S3_KEY}).status_code
        == 200
    )


def test_auth_runs_before_body_validation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_all_keys(monkeypatch)
    for path in ("/api/v1/state", "/api/v1/sales", "/api/v1/forecast"):
        # Unauthenticated malformed JSON must return 401 (not 422).
        unauth = client.post(path, content="{bad-json", headers={"Content-Type": "application/json"})
        assert unauth.status_code == 401
        # Authenticated malformed JSON still returns 422.
        authed = client.post(
            path,
            content="{bad-json",
            headers={"Content-Type": "application/json", "X-API-Key": S1_KEY},
        )
        assert authed.status_code == 422


def test_admin_approval_prevalidation_auth_matches_require_admin(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    approval_paths = (
        "/api/v1/transfers/TX-S3-S1/approve",
        "/api/v1/transfers/TX-S3-S1/reject",
    )

    # Even in development mode, unset ADMIN_API_KEY fails closed with 503 before JSON parsing.
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    for path in approval_paths:
        resp = client.post(path, content="{bad-json", headers={"Content-Type": "application/json"})
        assert resp.status_code == 503

    # With keys configured: missing key, wrong key, and STORE_KEY_S1 all return 401 before 422.
    _configure_all_keys(monkeypatch)
    for path in approval_paths:
        for headers in (
            {"Content-Type": "application/json"},
            {"Content-Type": "application/json", "X-API-Key": "wrong-key"},
            {"Content-Type": "application/json", "X-API-Key": S1_KEY},
        ):
            unauth = client.post(path, content="{bad-json", headers=headers)
            assert unauth.status_code == 401

        # Valid ADMIN_API_KEY passes through to FastAPI JSON parsing -> 422.
        authed = client.post(
            path,
            content="{bad-json",
            headers={"Content-Type": "application/json", "X-API-Key": ADMIN_KEY},
        )
        assert authed.status_code == 422


def test_unknown_store_id_with_valid_key_returns_401(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_all_keys(monkeypatch)
    resp = client.post(
        "/api/v1/state",
        json=make_state_payload("S99"),
        headers={"X-API-Key": S1_KEY},
    )
    assert resp.status_code == 401


def test_partial_store_key_config_returns_401_not_403(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    assert (
        client.post("/api/v1/state", json=make_state_payload("S1"), headers={"X-API-Key": S1_KEY}).status_code
        == 200
    )
    # Unconfigured S2 fails with 401 (never 403 leaking configured store IDs).
    assert (
        client.post("/api/v1/state", json=make_state_payload("S2"), headers={"X-API-Key": S1_KEY}).status_code
        == 401
    )
    assert client.post("/api/v1/state", json=make_state_payload("S2")).status_code == 401


def test_unknown_transfer_id_auth_and_404(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_all_keys(monkeypatch)
    assert client.post("/api/v1/transfers/no-such-id/received").status_code == 401
    assert (
        client.post(
            "/api/v1/transfers/no-such-id/received", headers={"X-API-Key": ADMIN_KEY}
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/api/v1/transfers/no-such-id/received", headers={"X-API-Key": S1_KEY}
        ).status_code
        == 404
    )


def test_legacy_api_key_rejected_when_store_keys_configured(
    client: TestClient,
    make_state_payload: Callable[..., dict],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _configure_all_keys(monkeypatch)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)
    legacy_hdr = {"X-API-Key": LEGACY_KEY}
    assert client.post("/api/v1/state", json=make_state_payload("S1"), headers=legacy_hdr).status_code == 401
    assert client.post("/api/v1/coordinate", headers=legacy_hdr).status_code == 401
    assert client.post("/api/v1/reset", headers=legacy_hdr).status_code == 401
    assert client.get("/api/v1/snapshot", headers=legacy_hdr).status_code == 401


# --------------------------------------------------------------------------- #
# 3. Constant-time comparison & malformed headers
# --------------------------------------------------------------------------- #
def test_constant_time_compare_digest_used_and_non_ascii_safe(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _configure_all_keys(monkeypatch)
    calls: list[tuple[bytes, bytes]] = []
    real_compare = secrets.compare_digest

    def _spy(a, b):
        calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(security_mod.secrets, "compare_digest", _spy)
    resp = client.post("/api/v1/reset", headers={"X-API-Key": ADMIN_KEY})
    assert resp.status_code == 200
    assert len(calls) >= 1

    # Non-ASCII latin-1 header value must return 401, never TypeError/500.
    from fastapi import HTTPException

    assert security_mod.safe_compare("café", ADMIN_KEY) is False
    assert security_mod.safe_compare("", ADMIN_KEY) is False
    assert security_mod.safe_compare(None, ADMIN_KEY) is False
    with pytest.raises(HTTPException) as exc_info:
        security_mod.require_admin(x_api_key="café")
    assert exc_info.value.status_code == 401


def test_whitespace_only_env_keys_treated_as_unset(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STORE_KEY_S1", "   ")
    monkeypatch.setenv("ADMIN_API_KEY", "   ")
    assert common_config.store_api_keys() == {}
    assert common_config.admin_api_key() == ""
    assert client.post("/api/v1/reset", headers={"X-API-Key": "   "}).status_code == 503


# --------------------------------------------------------------------------- #
# 4. Environment-specific startup enforcement & warnings
# --------------------------------------------------------------------------- #
def test_production_refuses_startup_when_credentials_missing_or_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    for sid in ("S1", "S2", "S3"):
        monkeypatch.delenv(f"STORE_KEY_{sid}", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("CORS_ORIGINS", raising=False)
    monkeypatch.setenv("API_KEY", "")
    monkeypatch.setenv("ENVIRONMENT", "production")

    with pytest.raises(RuntimeError) as exc_info:
        with TestClient(cloud_main.create_app()):
            pass
    msg = str(exc_info.value)
    assert "STORE_KEY_S1" in msg
    assert "STORE_KEY_S2" in msg
    assert "STORE_KEY_S3" in msg
    assert "ADMIN_API_KEY" in msg

    # Partial store keys still rejected and never leak configured secret.
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    with pytest.raises(RuntimeError) as exc_partial:
        security_mod.validate_security_config(["S1", "S2", "S3"])
    assert "STORE_KEY_S2" in str(exc_partial.value)
    assert "STORE_KEY_S3" in str(exc_partial.value)
    assert S1_KEY not in str(exc_partial.value)
    assert ADMIN_KEY not in str(exc_partial.value)

    # Admin key equal to store key rejected.
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("STORE_KEY_S3", S3_KEY)
    monkeypatch.setenv("ADMIN_API_KEY", S1_KEY)
    with pytest.raises(RuntimeError, match="ADMIN_API_KEY must differ"):
        security_mod.validate_security_config(["S1", "S2", "S3"])

    # Duplicate store keys rejected in production.
    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S1_KEY)
    with pytest.raises(RuntimeError, match="duplicate store keys"):
        security_mod.validate_security_config(["S1", "S2", "S3"])

    # Legacy API_KEY rejected in production (value never leaked).
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)
    with pytest.raises(RuntimeError) as exc_legacy:
        security_mod.validate_security_config(["S1", "S2", "S3"])
    assert "API_KEY" in str(exc_legacy.value)
    assert LEGACY_KEY not in str(exc_legacy.value)

    # Complete valid production config succeeds.
    monkeypatch.setenv("API_KEY", "")
    assert security_mod.validate_security_config(["S1", "S2", "S3"]) == "production"


def test_invalid_environment_value_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ENVIRONMENT", "staging")
    with pytest.raises(ValueError, match="Invalid ENVIRONMENT"):
        common_config.environment()


def test_development_mode_warns_prominently_without_keys(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    for sid in ("S1", "S2", "S3"):
        monkeypatch.delenv(f"STORE_KEY_{sid}", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.setenv("API_KEY", LEGACY_KEY)

    caplog.set_level(logging.WARNING, logger="cloud_service.security")
    assert security_mod.validate_security_config(["S1", "S2", "S3"]) == "development"
    assert "no STORE_KEY_* configured" in caplog.text
    assert "ADMIN_API_KEY is not configured" in caplog.text
    assert "legacy API_KEY is deprecated" in caplog.text
    assert LEGACY_KEY not in caplog.text


# --------------------------------------------------------------------------- #
# 5. CORS allowlist & preflight tests
# --------------------------------------------------------------------------- #
def test_cors_allowlist_and_preflight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("CORS_ORIGINS", raising=False)

    app_dev = cloud_main.create_app()
    with TestClient(app_dev) as tc:
        allowed = tc.options(
            "/api/v1/snapshot",
            headers={
                "Origin": "http://localhost:8501",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-API-Key",
            },
        )
        assert allowed.status_code == 200
        assert allowed.headers.get("access-control-allow-origin") == "http://localhost:8501"
        assert "x-api-key" in allowed.headers.get("access-control-allow-headers", "").lower()

        rejected = tc.options(
            "/api/v1/snapshot",
            headers={
                "Origin": "https://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert rejected.headers.get("access-control-allow-origin") is None

    # Wildcard CORS rejected everywhere.
    monkeypatch.setenv("CORS_ORIGINS", "*")
    with pytest.raises(ValueError, match="wildcard"):
        common_config.cors_allowed_origins(env="production")

    # Production with empty CORS_ORIGINS denies all cross-origin requests.
    monkeypatch.setenv("CORS_ORIGINS", "")
    assert common_config.cors_allowed_origins(env="production") == []
    _configure_all_keys(monkeypatch, env="production")
    app_prod = cloud_main.create_app()
    with TestClient(app_prod) as tc:
        prod_preflight = tc.options(
            "/api/v1/snapshot",
            headers={
                "Origin": "http://localhost:8501",
                "Access-Control-Request-Method": "GET",
            },
        )
        assert prod_preflight.headers.get("access-control-allow-origin") is None


# --------------------------------------------------------------------------- #
# 6. Request body size limit (boundary, oversized, chunked, CORS on 413)
# --------------------------------------------------------------------------- #
def test_request_body_size_limit_boundary_and_413(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    for sid in ("S1", "S2", "S3"):
        monkeypatch.delenv(f"STORE_KEY_{sid}", raising=False)
    monkeypatch.setenv("CORS_ORIGINS", "http://localhost:8501")
    limit = 256
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", str(limit))

    limited_app = cloud_main.create_app()
    with TestClient(limited_app) as tc:
        # Exact boundary passes middleware (fails JSON validation with 422, not 413).
        exact_body = b"{" + b" " * (limit - 2) + b"}"
        assert len(exact_body) == limit
        r_exact = tc.post(
            "/api/v1/forecast",
            content=exact_body,
            headers={"Content-Type": "application/json", "Origin": "http://localhost:8501"},
        )
        assert r_exact.status_code == 422

        # Limit + 1 rejected with HTTP 413 and still carries CORS header for allowed origin.
        over_body = b"{" + b" " * (limit - 1) + b"}"
        assert len(over_body) == limit + 1
        r_over = tc.post(
            "/api/v1/forecast",
            content=over_body,
            headers={"Content-Type": "application/json", "Origin": "http://localhost:8501"},
        )
        assert r_over.status_code == 413
        assert r_over.headers.get("access-control-allow-origin") == "http://localhost:8501"


def test_request_body_size_limit_chunked_and_invalid_content_length() -> None:
    called = False

    async def dummy_app(scope, receive, send):
        nonlocal called
        called = True
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            }
        )
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    middleware = security_mod.RequestBodySizeLimitMiddleware(dummy_app, max_bytes=10)

    async def _run(headers, chunks):
        sent = []
        idx = 0

        async def receive():
            nonlocal idx
            body = chunks[idx]
            idx += 1
            return {"type": "http.request", "body": body, "more_body": idx < len(chunks)}

        async def send(msg):
            sent.append(msg)

        await middleware({"type": "http", "headers": headers}, receive, send)
        return sent

    # Chunked without Content-Length exceeding max_bytes -> 413 without calling downstream.
    sent_413 = asyncio.run(_run([], [b"123456", b"78901"]))
    assert sent_413[0]["status"] == 413
    assert called is False

    # Invalid Content-Length -> 400.
    sent_400 = asyncio.run(_run([(b"content-length", b"not-an-int")], [b"1"]))
    assert sent_400[0]["status"] == 400
    assert called is False

    # Exact chunked boundary -> calls downstream and returns 200.
    sent_200 = asyncio.run(_run([], [b"12345", b"67890"]))
    assert sent_200[0]["status"] == 200
    assert called is True


def test_max_request_body_bytes_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("MAX_REQUEST_BODY_BYTES", "0")
    with pytest.raises(ValueError, match="> 0"):
        common_config.max_request_body_bytes()


# --------------------------------------------------------------------------- #
# 7. Edge & dashboard credential loading compatibility
# --------------------------------------------------------------------------- #
def test_edge_sends_only_its_own_store_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("STORE_KEY_S1", S1_KEY)
    monkeypatch.setenv("STORE_KEY_S2", S2_KEY)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)

    node_s1 = EdgeNode("S1", persist=False)
    node_s2 = EdgeNode("S2", persist=False)
    assert node_s1.session.headers["X-API-Key"] == S1_KEY
    assert node_s2.session.headers["X-API-Key"] == S2_KEY

    # Store without configured STORE_KEY_* must NOT fall back to legacy API_KEY.
    monkeypatch.delenv("STORE_KEY_S3", raising=False)
    node_s3 = EdgeNode("S3", persist=False)
    assert "X-API-Key" not in node_s3.session.headers
    node_s1.close()
    node_s2.close()
    node_s3.close()


def test_dashboard_uses_admin_api_key_not_legacy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common_config, "load_dotenv_if_present", lambda: None)
    monkeypatch.setenv("API_KEY", LEGACY_KEY)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    assert common_config.admin_api_key() == ""

    monkeypatch.setenv("ADMIN_API_KEY", ADMIN_KEY)
    assert common_config.admin_api_key() == ADMIN_KEY


def test_no_plain_api_key_equality_in_cloud_security_source() -> None:
    src = (Path(__file__).resolve().parent.parent / "cloud_service" / "security.py").read_text(
        encoding="utf-8"
    )
    assert "x_api_key ==" not in src
    assert "x_api_key !=" not in src
    assert "secrets.compare_digest" in src
