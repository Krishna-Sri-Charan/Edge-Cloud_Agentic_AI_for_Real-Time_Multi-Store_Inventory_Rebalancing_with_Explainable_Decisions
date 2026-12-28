"""
Authentication, startup security checks, and request-size limiting for the cloud API.

* Per-store credentials: ``STORE_KEY_<store_id>`` (scoped strictly to that store).
* Administrator credential: ``ADMIN_API_KEY`` (required for ``/coordinate``,
  ``/reset``, and ``/api/v1/*`` read endpoints when configured or in production).
* Constant-time UTF-8 byte comparisons via ``secrets.compare_digest``.
* Credentials are never logged or echoed in HTTP error responses.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
from typing import Any, Callable, Dict, Optional, Sequence

from fastapi import Header, HTTPException, Request

from common.config import (
    DEFAULT_MAX_REQUEST_BODY_BYTES,
    admin_api_key,
    api_key,
    cors_allowed_origins,
    environment,
    max_request_body_bytes,
    store_api_keys,
)
from common.schemas import TransferRecommendation

logger = logging.getLogger("cloud_service.security")


# --------------------------------------------------------------------------- #
# Constant-time comparisons
# --------------------------------------------------------------------------- #
def safe_compare(provided: Optional[str], expected: Optional[str]) -> bool:
    """Constant-time UTF-8 comparison; safely returns False on empty/missing input."""
    if not provided or not expected:
        return False
    return secrets.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def match_store_id(presented_key: Optional[str], keys: Dict[str, str]) -> Optional[str]:
    """Compare presented_key against every configured store key without short-circuiting."""
    if not presented_key:
        return None
    matched: Optional[str] = None
    for store_id, secret in keys.items():
        if safe_compare(presented_key, secret):
            matched = store_id
    return matched


# --------------------------------------------------------------------------- #
# Startup validation
# --------------------------------------------------------------------------- #
def validate_security_config(
    store_ids: Sequence[str],
    *,
    max_body_default: int = DEFAULT_MAX_REQUEST_BODY_BYTES,
) -> str:
    """Validate environment security settings and emit warnings in development mode."""
    env = environment()
    keys = store_api_keys()
    admin_key = admin_api_key()
    legacy_key = api_key()

    # Validate CORS allowlist and body-size limit eagerly in all environments.
    cors_allowed_origins(env=env)
    max_request_body_bytes(max_body_default)

    # Enforce separation between ADMIN_API_KEY and STORE_KEY_* in all environments.
    if admin_key:
        for sid, secret in keys.items():
            if safe_compare(admin_key, secret):
                raise RuntimeError(
                    f"ADMIN_API_KEY must differ from STORE_KEY_{sid}"
                )

    # Check for reused secrets across distinct stores.
    store_items = sorted(keys.items())
    duplicate_pairs = []
    for idx, (sid_a, secret_a) in enumerate(store_items):
        for sid_b, secret_b in store_items[idx + 1:]:
            if safe_compare(secret_a, secret_b):
                duplicate_pairs.append((sid_a, sid_b))

    if env == "production":
        problems = []
        missing_stores = [f"STORE_KEY_{sid}" for sid in store_ids if sid not in keys]
        if missing_stores:
            problems.append(f"missing {', '.join(missing_stores)}")
        if not admin_key:
            problems.append("missing ADMIN_API_KEY")
        if legacy_key:
            problems.append("legacy API_KEY is set and must be removed in production")
        if duplicate_pairs:
            pair_labels = ", ".join(f"STORE_KEY_{a}/STORE_KEY_{b}" for a, b in duplicate_pairs)
            problems.append(f"duplicate store keys detected: {pair_labels}")
        if problems:
            raise RuntimeError(
                "Invalid production security configuration: " + "; ".join(problems)
            )
    else:
        if not keys:
            logger.warning(
                "SECURITY WARNING: no STORE_KEY_* configured — store endpoints are "
                "running unauthenticated (development mode only)."
            )
        if not admin_key:
            logger.warning(
                "SECURITY WARNING: ADMIN_API_KEY is not configured — admin endpoints "
                "(/api/v1/coordinate, /api/v1/reset) will return HTTP 503."
            )
        if legacy_key:
            logger.warning(
                "SECURITY WARNING: legacy API_KEY is deprecated and ignored; "
                "migrate to STORE_KEY_<id> and ADMIN_API_KEY."
            )
        if duplicate_pairs:
            pair_labels = ", ".join(f"STORE_KEY_{a}/STORE_KEY_{b}" for a, b in duplicate_pairs)
            logger.warning(
                "SECURITY WARNING: duplicate store credentials configured: %s",
                pair_labels,
            )

    return env


# --------------------------------------------------------------------------- #
# FastAPI authentication dependencies
# --------------------------------------------------------------------------- #
async def _extract_store_id_from_body(request: Request) -> Optional[str]:
    """Safely read body.store_id without breaking downstream Pydantic validation."""
    raw = await request.body()
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return None
    if isinstance(payload, dict) and isinstance(payload.get("store_id"), str):
        return payload["store_id"]
    return None


async def require_store_for_body(
    request: Request,
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    """Authorize edge write endpoints using STORE_KEY_<body.store_id> only."""
    env = environment()
    keys = store_api_keys()
    if not keys and env != "production":
        return

    matched = match_store_id(x_api_key, keys)
    if matched is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    claimed_store_id = await _extract_store_id_from_body(request)
    if claimed_store_id is not None and claimed_store_id != matched:
        raise HTTPException(status_code=401, detail="Invalid credential for this store")


def require_store_for_path(
    store_id: str,
    x_api_key: Optional[str] = Header(default=None),
) -> str:
    """Fail-closed store auth scoped strictly to STORE_KEY_<path.store_id>.

    * Fails closed with HTTP 503 whenever no STORE_KEY_* credentials are configured
      (in both development and production — never disables authentication).
    * Rejects missing credentials, wrong credentials, ADMIN_API_KEY, other-store
      keys, and unknown store IDs with HTTP 401 (never 403).
    """
    keys = store_api_keys()
    if not keys:
        raise HTTPException(
            status_code=503,
            detail="Store endpoint unavailable: STORE_KEY_* is not configured",
        )

    matched = match_store_id(x_api_key, keys)
    if matched is None or matched != store_id:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")
    return matched


async def require_store_or_admin_for_forecast(
    request: Request,
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    """Authorize POST /api/v1/forecast with matching STORE_KEY_<id> or ADMIN_API_KEY."""
    env = environment()
    keys = store_api_keys()
    admin_key = admin_api_key()
    if not keys and not admin_key and env != "production":
        return

    is_admin = safe_compare(x_api_key, admin_key)
    matched = match_store_id(x_api_key, keys)
    if is_admin:
        return
    if matched is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    claimed_store_id = await _extract_store_id_from_body(request)
    if claimed_store_id is not None and claimed_store_id != matched:
        raise HTTPException(status_code=401, detail="Invalid credential for this store")


def verify_transfer_donor(
    transfer_id: str,
    lookup_transfer: Callable[[str], Optional[TransferRecommendation]],
    x_api_key: Optional[str],
) -> None:
    """Authorize transfer dispatch confirmation for the donor store (from_store_id) only."""
    env = environment()
    keys = store_api_keys()
    if not keys and env != "production":
        return

    matched = match_store_id(x_api_key, keys)
    if matched is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    transfer = lookup_transfer(transfer_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
    if transfer.from_store_id != matched:
        raise HTTPException(status_code=401, detail="Invalid credential for this store")


def verify_transfer_receiver(
    transfer_id: str,
    lookup_transfer: Callable[[str], Optional[TransferRecommendation]],
    x_api_key: Optional[str],
) -> None:
    """Authorize transfer receipt confirmation for the receiving store (to_store_id) only."""
    env = environment()
    keys = store_api_keys()
    if not keys and env != "production":
        return

    matched = match_store_id(x_api_key, keys)
    if matched is None:
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")

    transfer = lookup_transfer(transfer_id)
    if transfer is None:
        raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
    if transfer.to_store_id != matched:
        raise HTTPException(status_code=401, detail="Invalid credential for this store")


def require_admin(x_api_key: Optional[str] = Header(default=None)) -> None:
    """Fail-closed administrator check for privileged write endpoints."""
    expected = admin_api_key()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Admin endpoint unavailable: ADMIN_API_KEY is not configured",
        )
    if not safe_compare(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")


def require_admin_read(x_api_key: Optional[str] = Header(default=None)) -> None:
    """Require ADMIN_API_KEY on commercial read endpoints when configured or in production."""
    expected = admin_api_key()
    env = environment()
    if not expected:
        if env == "production":
            raise HTTPException(
                status_code=503,
                detail="Read endpoint unavailable: ADMIN_API_KEY is not configured",
            )
        return
    if not safe_compare(x_api_key, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")


# --------------------------------------------------------------------------- #
# Pure ASGI request body size limiter
# --------------------------------------------------------------------------- #
async def _send_json_response(send: Callable[..., Any], status_code: int, detail: str) -> None:
    body = json.dumps({"detail": detail}).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status_code,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body, "more_body": False})


class RequestBodySizeLimitMiddleware:
    """Reject HTTP request bodies exceeding max_bytes with HTTP 413."""

    def __init__(self, app: Any, max_bytes: int = DEFAULT_MAX_REQUEST_BODY_BYTES) -> None:
        if max_bytes <= 0:
            raise ValueError(f"max_bytes must be > 0, got {max_bytes}")
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        # Fast rejection using Content-Length header when provided.
        headers = scope.get("headers") or []
        content_lengths = [v for k, v in headers if k.lower() == b"content-length"]
        if content_lengths:
            try:
                parsed_lengths = [int(v.decode("ascii").strip()) for v in content_lengths]
            except (ValueError, UnicodeDecodeError):
                await _send_json_response(send, 400, "Invalid Content-Length header")
                return
            if any(length < 0 for length in parsed_lengths) or len(set(parsed_lengths)) != 1:
                await _send_json_response(send, 400, "Invalid Content-Length header")
                return
            if parsed_lengths[0] > self.max_bytes:
                await _send_json_response(send, 413, "Request body too large")
                return

        # Stream and enforce limit even when Content-Length is omitted or spoofed.
        chunks = []
        total = 0
        more_body = True
        while more_body:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > self.max_bytes:
                await _send_json_response(send, 413, "Request body too large")
                return
            chunks.append(chunk)
            more_body = bool(message.get("more_body", False))

        full_body = b"".join(chunks)
        body_sent = False

        async def replay_receive() -> Dict[str, Any]:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {"type": "http.request", "body": full_body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive, send)


_STORE_TRANSFER_PATH_RE = re.compile(r"^/api/v1/transfers/[^/]+/(?:dispatched|received|ack)$")


class PreValidationStoreAuthMiddleware:
    """Reject unauthenticated POSTs to store/forecast JSON routes before FastAPI parses JSON.

    FastAPI attempts JSON body decoding before running route ``Depends(...)`` checks,
    which would otherwise leak HTTP 422 on malformed payloads sent without a valid key.
    Store-ID ownership binding still runs in the route dependencies.
    """

    def __init__(
        self,
        app: Any,
        *,
        store_only_paths: Sequence[str] = ("/api/v1/state", "/api/v1/sales"),
        store_or_admin_paths: Sequence[str] = ("/api/v1/forecast",),
    ) -> None:
        self.app = app
        self.store_only_paths = set(store_only_paths)
        self.store_or_admin_paths = set(store_or_admin_paths)

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        is_store_only = path in self.store_only_paths or bool(
            _STORE_TRANSFER_PATH_RE.fullmatch(path)
        )
        if not is_store_only and path not in self.store_or_admin_paths:
            await self.app(scope, receive, send)
            return

        env = environment()
        keys = store_api_keys()
        admin_key = admin_api_key()
        headers = scope.get("headers") or []
        presented: Optional[str] = None
        for k, v in headers:
            if k.lower() == b"x-api-key":
                presented = v.decode("latin-1")
                break

        if is_store_only:
            if not keys and env != "production":
                await self.app(scope, receive, send)
                return
            if match_store_id(presented, keys) is None:
                await _send_json_response(send, 401, "Invalid or missing X-API-Key header")
                return
        else:
            if not keys and not admin_key and env != "production":
                await self.app(scope, receive, send)
                return
            is_admin = safe_compare(presented, admin_key)
            matched = match_store_id(presented, keys)
            if not is_admin and matched is None:
                await _send_json_response(send, 401, "Invalid or missing X-API-Key header")
                return

        await self.app(scope, receive, send)


_ADMIN_APPROVAL_PATH_RE = re.compile(r"^/api/v1/transfers/[^/]+/(?:approve|reject)$")


class PreValidationAdminAuthMiddleware:
    """Enforce admin credentials on approval POST routes before FastAPI JSON parsing.

    Intentionally separate from ``PreValidationStoreAuthMiddleware``:
    * Never accepts ``STORE_KEY_*`` credentials.
    * Matches ``require_admin()`` exactly: fails closed with HTTP 503 when
      ``ADMIN_API_KEY`` is unset (in both development and production), returns
      HTTP 401 when the presented key is missing or invalid, and passes valid
      admin requests through so malformed JSON still yields HTTP 422.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if (
            scope.get("type") != "http"
            or scope.get("method") != "POST"
            or not _ADMIN_APPROVAL_PATH_RE.fullmatch(scope.get("path", ""))
        ):
            await self.app(scope, receive, send)
            return

        expected = admin_api_key()
        if not expected:
            await _send_json_response(
                send, 503, "Admin endpoint unavailable: ADMIN_API_KEY is not configured"
            )
            return

        headers = scope.get("headers") or []
        presented: Optional[str] = None
        for k, v in headers:
            if k.lower() == b"x-api-key":
                presented = v.decode("latin-1")
                break

        if not safe_compare(presented, expected):
            await _send_json_response(send, 401, "Invalid or missing X-API-Key header")
            return

        await self.app(scope, receive, send)
