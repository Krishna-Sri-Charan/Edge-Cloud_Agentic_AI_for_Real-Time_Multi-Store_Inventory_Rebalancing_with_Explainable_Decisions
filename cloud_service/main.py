"""
Cloud service - the central brain.

Run locally:
    uvicorn cloud_service.main:app --reload --port 8000

Deployed (free tier):
    uvicorn cloud_service.main:app --host 0.0.0.0 --port $PORT

Responsibilities
----------------
* receive state updates from every edge node (POST /api/v1/state)
* run the demand forecasting model
* run the Store Agent evaluation and the Coordinator Agent
* hand transfer recommendations back to the edge nodes
* serve everything the dashboard needs (GET /api/v1/snapshot)

Interactive API docs are generated automatically at /docs - open that during
the viva, it is the quickest way to show the API surface.
"""

from __future__ import annotations

import logging
import math
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from agents.coordinator_agent import CoordinatorAgent
from agents.explainer import Explainer
from agents.store_agent import StoreAgent
from cloud_service.security import (
    PreValidationAdminAuthMiddleware,
    PreValidationStoreAuthMiddleware,
    RequestBodySizeLimitMiddleware,
    require_admin,
    require_admin_read,
    require_store_for_body,
    require_store_for_path,
    require_store_or_admin_for_forecast,
    validate_security_config,
    verify_transfer_donor,
    verify_transfer_receiver,
)
from cloud_service.state_store import StateStoreProtocol, build_state_store
from common.config import (
    cors_allowed_origins,
    database_url,
    db_auto_migrate,
    db_connect_timeout,
    load_config,
    log_format,
    log_level,
    max_request_body_bytes,
    stale_store_seconds,
)
from common.logging_config import (
    REQUEST_ID_HEADER,
    configure_logging,
    normalize_request_id,
    reset_request_id,
    set_request_id,
)
from common.schemas import (
    Alert,
    CoordinationResult,
    DecisionRequest,
    DecisionResponse,
    DeliveryAckRequest,
    DeliveryAckResponse,
    DeliveryStage,
    DetailedHealthResponse,
    DispatchRequest,
    DispatchResponse,
    ForecastRequest,
    ForecastResponse,
    PendingDelivery,
    ProductMetrics,
    ReceiptRequest,
    ReceiptResponse,
    SalesIngestRequest,
    SalesIngestResponse,
    Snapshot,
    StateUpdateResponse,
    StoreHealthEntry,
    StoreHealthStatus,
    StoreReconciliationEntry,
    StoreSnapshot,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
    utc_now,
)
from ml_models.forecaster import DemandForecaster

logger = logging.getLogger("cloud_service.main")

# --------------------------------------------------------------------------- #
# Start-up: load config + model once, reuse for every request
# --------------------------------------------------------------------------- #
cfg = load_config()
forecaster = DemandForecaster.load(store_ids=cfg.store_ids, product_ids=cfg.product_ids)
explainer = Explainer(
    horizon_days=cfg.policy.forecast_horizon_days,
    top_features=forecaster.top_features(3),
)
coordinator = CoordinatorAgent(cfg, explainer=explainer)
store_agents = {s.id: StoreAgent(cfg, s.id, forecaster) for s in cfg.stores}
state: StateStoreProtocol = build_state_store(
    database_url(),
    auto_migrate=db_auto_migrate(cfg.cloud.auto_migrate),
    connect_timeout=db_connect_timeout(cfg.cloud.db_connect_timeout_seconds),
)


def _sanitize_non_finite(value):
    """Replace NaN/Infinity floats with strings so 422 JSON responses never 500."""
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    if isinstance(value, dict):
        return {k: _sanitize_non_finite(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_non_finite(v) for v in value]
    if isinstance(value, tuple):
        return [_sanitize_non_finite(v) for v in value]
    return value


def require_transfer_donor(
    transfer_id: str,
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    """Authorize transfer dispatch confirmation against current state store."""
    verify_transfer_donor(transfer_id, state.get_transfer, x_api_key)


def require_transfer_receiver(
    transfer_id: str,
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    """Authorize transfer receipt confirmation against current state store."""
    verify_transfer_receiver(transfer_id, state.get_transfer, x_api_key)


class RequestIDMiddleware:
    """Attach/echo X-Request-ID and emit one structured HTTP request log line."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = None
        for key, value in scope.get("headers") or ():
            if key.lower() == b"x-request-id":
                incoming = value.decode("latin-1", errors="ignore")
                break

        request_id = normalize_request_id(incoming)
        token = set_request_id(request_id)
        started = time.perf_counter()
        status_code = 500

        async def send_with_request_id(message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                headers = list(message.get("headers") or [])
                headers = [h for h in headers if h[0].lower() != b"x-request-id"]
                headers.append((REQUEST_ID_HEADER.encode("latin-1"), request_id.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            duration_ms = round((time.perf_counter() - started) * 1000.0, 2)
            method = scope.get("method", "")
            path = scope.get("path", "")
            logger.info(
                "%s %s -> %d (%.2f ms)",
                method,
                path,
                status_code,
                duration_ms,
                extra={
                    "event": "http_request",
                    "request_id": request_id,
                    "fields": {
                        "method": method,
                        "path": path,
                        "status_code": status_code,
                        "duration_ms": duration_ms,
                    },
                },
            )
            reset_request_id(token)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    configure_logging(
        level=log_level(cfg.cloud.log_level),
        log_format=log_format(),
        service_name="cloud_service",
    )
    validate_security_config(
        cfg.store_ids,
        max_body_default=cfg.cloud.max_request_body_bytes,
    )
    backend, db_ok = state.database_health()
    logger.info(
        "Cloud service started (forecaster=%s, db=%s, db_ok=%s)",
        forecaster.backend,
        backend,
        db_ok,
        extra={
            "event": "service_started",
            "fields": {
                "forecaster": forecaster.backend,
                "forecaster_trained": forecaster.is_trained,
                "database_backend": backend,
                "database_ok": db_ok,
                "stores": cfg.store_ids,
            },
        },
    )
    try:
        yield
    finally:
        state.close()


def create_app() -> FastAPI:
    """Build and configure the FastAPI application instance."""
    application = FastAPI(
        title=cfg.meta.get("project_name", "Inventory Rebalancing Cloud"),
        version="1.0.0",
        description=(
            "Cloud coordinator for edge-cloud agentic inventory rebalancing. "
            "Edge nodes POST their state; the coordinator returns explainable transfers."
        ),
        lifespan=lifespan,
    )

    # Reject unauthenticated store/forecast POSTs before FastAPI JSON parsing.
    application.add_middleware(PreValidationStoreAuthMiddleware)
    # Reject unauthenticated admin approval POSTs (matching require_admin) before JSON parsing.
    application.add_middleware(PreValidationAdminAuthMiddleware)
    # Limit request body size before auth/JSON parsing.
    application.add_middleware(
        RequestBodySizeLimitMiddleware,
        max_bytes=max_request_body_bytes(cfg.cloud.max_request_body_bytes),
    )
    # Register CORSMiddleware outside body/auth guards so allowed origins keep CORS headers on 413 responses.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_allowed_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key", REQUEST_ID_HEADER],
        expose_headers=[REQUEST_ID_HEADER],
    )
    # Register RequestIDMiddleware outermost so every response (including 401/413/CORS) carries X-Request-ID.
    application.add_middleware(RequestIDMiddleware)

    @application.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        """Return HTTP 422 cleanly even when rejected input contains NaN/Infinity."""
        return JSONResponse(
            status_code=422,
            content={"detail": jsonable_encoder(_sanitize_non_finite(exc.errors()))},
        )

    @application.exception_handler(SQLAlchemyError)
    async def database_exception_handler(request: Request, exc: SQLAlchemyError):
        """Return HTTP 503 cleanly without leaking connection strings or SQL details."""
        logger.error(
            "Database error handling %s %s (%s)",
            request.method,
            request.url.path,
            type(exc).__name__,
            extra={
                "event": "database_error",
                "fields": {
                    "method": request.method,
                    "path": request.url.path,
                    "error_type": type(exc).__name__,
                },
            },
        )
        return JSONResponse(
            status_code=503,
            content={"detail": "Database temporarily unavailable"},
        )

    register_routes(application)
    return application


# --------------------------------------------------------------------------- #
# Core logic
# --------------------------------------------------------------------------- #
def validate_store_update(update: StoreStateUpdate) -> None:
    """Validate store ID, sim_day bounds, and product IDs before mutating state."""
    if update.store_id not in store_agents:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown store '{update.store_id}'. Configured: {cfg.store_ids}",
        )
    if update.sim_day > cfg.cloud.max_sim_day:
        raise HTTPException(
            status_code=422,
            detail=(
                f"sim_day {update.sim_day} exceeds configured maximum "
                f"{cfg.cloud.max_sim_day}"
            ),
        )
    known_products = set(cfg.product_ids)
    unknown_products = sorted({p.product_id for p in update.products if p.product_id not in known_products})
    if unknown_products:
        raise HTTPException(
            status_code=422,
            detail=f"Unknown product_id(s): {unknown_products}. Configured: {cfg.product_ids}",
        )


def evaluate_store(update: StoreStateUpdate) -> List[ProductMetrics]:
    """Run this store's Store Agent over the state it just reported."""
    validate_store_update(update)
    agent = store_agents[update.store_id]
    return agent.evaluate_all(update.products, update.as_of_date)


def _derive_reconciliation_entry(
    transfer: TransferRecommendation,
    direction: str,
) -> StoreReconciliationEntry:
    """Derive reconciliation fields deterministically from existing transfer columns."""
    is_out = direction == "OUT"
    counterparty_id = transfer.to_store_id if is_out else transfer.from_store_id
    counterparty_name = transfer.to_store_name if is_out else transfer.from_store_name

    shortfall_qty: Optional[int] = None
    discrepancy_qty: Optional[int] = None
    reconciliation_discrepancy = False
    status = transfer.status

    if transfer.shipped_qty is not None:
        shortfall_qty = max(0, int(transfer.quantity) - int(transfer.shipped_qty))
    if transfer.shipped_qty is not None and transfer.received_qty is not None:
        discrepancy_qty = int(transfer.received_qty) - int(transfer.shipped_qty)
        reconciliation_discrepancy = discrepancy_qty != 0

    if status == TransferStatus.PROPOSED:
        recon_status = "PROPOSED"
    elif status == TransferStatus.APPROVED:
        recon_status = "AWAITING_DISPATCH"
    elif status == TransferStatus.REJECTED:
        recon_status = "REJECTED"
    elif status == TransferStatus.EXPIRED:
        recon_status = "EXPIRED"
    elif status == TransferStatus.CANCELLED:
        recon_status = "CANCELLED"
    elif status == TransferStatus.DISPATCHED:
        recon_status = "IN_TRANSIT" if transfer.shipped_qty is not None and transfer.shipped_qty > 0 else "LEGACY"
    elif status == TransferStatus.RECEIVED:
        if transfer.shipped_qty is None and transfer.received_qty is None:
            recon_status = "LEGACY"
        elif discrepancy_qty == 0:
            recon_status = "EXACT"
        elif discrepancy_qty is not None and discrepancy_qty < 0:
            recon_status = "SHORT"
        elif discrepancy_qty is not None and discrepancy_qty > 0:
            recon_status = "OVER"
        else:
            recon_status = "LEGACY"
    else:
        recon_status = status.value

    return StoreReconciliationEntry(
        transfer_id=transfer.transfer_id,
        sim_day=transfer.sim_day,
        direction=direction,
        counterparty_store_id=counterparty_id,
        counterparty_store_name=counterparty_name,
        product_id=transfer.product_id,
        product_name=transfer.product_name,
        status=status,
        recommended_qty=transfer.quantity,
        shipped_qty=transfer.shipped_qty,
        received_qty=transfer.received_qty,
        shortfall_qty=shortfall_qty,
        discrepancy_qty=discrepancy_qty,
        reconciliation_discrepancy=reconciliation_discrepancy,
        reconciliation_status=recon_status,
        dispatched_at=transfer.dispatched_at,
        received_at=transfer.received_at,
    )


def _compute_store_kpis(
    metrics: List[ProductMetrics],
    transfer_kpis: dict,
) -> dict:
    """Combine store inventory metrics with complete limit-independent transfer KPIs."""
    on_hand = sum(m.on_hand for m in metrics)
    in_transit = sum(m.in_transit for m in metrics)
    shortages = sum(1 for m in metrics if m.status.value == "SHORTAGE")
    lows = sum(1 for m in metrics if m.status.value == "LOW")
    excesses = sum(1 for m in metrics if m.status.value == "EXCESS")
    covers = [m.days_of_cover for m in metrics if m.days_of_cover < 900]

    result = {
        "total_units_on_hand": float(on_hand),
        "total_units_in_transit": float(in_transit),
        "shortage_lines": float(shortages),
        "low_lines": float(lows),
        "excess_lines": float(excesses),
        "avg_days_of_cover": round(sum(covers) / len(covers), 2) if covers else 0.0,
    }
    result.update(transfer_kpis)
    return result


def _apply_approval_policy(result: CoordinationResult, sim_day: int) -> CoordinationResult:
    """Stamp initial transfer status and optional expiry from policy.require_approval."""
    if cfg.policy.require_approval:
        expiry = sim_day + cfg.policy.approval_expiry_days
        for transfer in result.transfers:
            transfer.status = TransferStatus.PROPOSED
            transfer.expires_after_day = expiry
    else:
        for transfer in result.transfers:
            transfer.status = TransferStatus.APPROVED
            transfer.expires_after_day = None
    return result


def maybe_coordinate(sim_day: int) -> Optional[CoordinationResult]:
    """
    Run the Coordinator once per simulated day, after every store has reported.

    Waiting for all stores matters: the coordinator can only balance the
    network if it can see the whole network. Running it once per day also
    prevents the same shortage being 'fixed' several times before the first
    shipment arrives. Executed atomically via ``state.coordinate_once`` so
    concurrent heartbeats cannot persist duplicate transfers.
    """
    result = state.coordinate_once(
        sim_day=sim_day,
        expected_stores=cfg.store_ids,
        coordinate_fn=lambda metrics: _apply_approval_policy(
            coordinator.coordinate(metrics, sim_day=sim_day), sim_day
        ),
    )
    if result is not None:
        logger.info(
            "Coordination completed for day %d: %d transfer(s), %d alert(s)",
            sim_day,
            len(result.transfers),
            len(result.alerts),
            extra={
                "event": "coordination_completed",
                "fields": {
                    "sim_day": sim_day,
                    "transfers": len(result.transfers),
                    "alerts": len(result.alerts),
                    "require_approval": cfg.policy.require_approval,
                },
            },
        )
    return result


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
def register_routes(application: FastAPI) -> None:
    """Attach all HTTP routes to the given FastAPI application instance."""

    @application.get("/", tags=["meta"])
    def root():
        return {
            "service": cfg.meta.get("project_name"),
            "status": "running",
            "forecaster": forecaster.describe(),
            "stores": cfg.store_ids,
            "products": len(cfg.products),
            "docs": "/docs",
        }

    @application.get("/health", tags=["meta"])
    def health():
        return {
            "status": "ok",
            "uptime_seconds": round((utc_now() - state.started_at).total_seconds(), 1),
            "sim_day": state.sim_day,
            "stores_reporting": state.stores_reporting(),
            "forecaster_trained": forecaster.is_trained,
        }

    @application.get(
        "/api/v1/health/detailed",
        response_model=DetailedHealthResponse,
        tags=["meta"],
        summary="Detailed per-store freshness and operational health",
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            503: {"description": "ADMIN_API_KEY is not configured in production"},
        },
    )
    def detailed_health(_: None = Depends(require_admin_read)):
        """Report per-store heartbeat freshness, coordination lag, DB status, and approval backlog."""
        now = utc_now()
        threshold = stale_store_seconds(cfg.cloud.stale_store_seconds)
        db_backend, db_ok = state.database_health()
        last_seen: dict = {}
        pending_count = 0
        sim_day = 0
        last_coord_day = -1
        stores_reporting: List[str] = []

        if db_ok:
            try:
                last_seen = state.store_last_seen()
                pending_count = state.pending_approvals_count()
                sim_day = state.sim_day
                last_coord_day = state.last_coordinated_day
                stores_reporting = sorted(last_seen.keys())
            except Exception as exc:
                logger.error(
                    "Failed collecting detailed health state (%s)",
                    type(exc).__name__,
                    extra={"event": "health_state_error", "fields": {"error_type": type(exc).__name__}},
                )
                last_seen = {}
                pending_count = 0
                sim_day = 0
                last_coord_day = -1
                stores_reporting = []
                db_ok = False

        entries: List[StoreHealthEntry] = []
        for store in cfg.stores:
            if store.id not in last_seen:
                entries.append(
                    StoreHealthEntry(
                        store_id=store.id,
                        store_name=store.name,
                        status=StoreHealthStatus.MISSING,
                    )
                )
                continue
            store_day, seen_at = last_seen[store.id]
            age_seconds = round(max(0.0, (now - seen_at).total_seconds()), 1)
            store_status = (
                StoreHealthStatus.STALE if age_seconds > threshold else StoreHealthStatus.OK
            )
            entries.append(
                StoreHealthEntry(
                    store_id=store.id,
                    store_name=store.name,
                    status=store_status,
                    sim_day=store_day,
                    last_seen_at=seen_at,
                    last_seen_seconds_ago=age_seconds,
                )
            )

        return DetailedHealthResponse(
            status="ok" if db_ok else "degraded",
            uptime_seconds=round((now - state.started_at).total_seconds(), 1),
            sim_day=sim_day,
            last_coordination_day=last_coord_day,
            stale_threshold_seconds=threshold,
            database_backend=db_backend,
            database_ok=db_ok,
            forecaster_trained=forecaster.is_trained,
            pending_approvals_count=pending_count,
            stores_reporting=stores_reporting,
            stores=entries,
        )

    @application.get("/api/v1/config", tags=["meta"])
    def get_config(_: None = Depends(require_admin_read)):
        """Config the dashboard needs to render thresholds and labels."""
        return {
            "stores": [{"id": s.id, "name": s.name} for s in cfg.stores],
            "products": [{"id": p.id, "name": p.name, "category": p.category} for p in cfg.products],
            "policy": cfg.policy.__dict__,
            "costs": cfg.costs.__dict__,
            "currency": cfg.meta.get("currency", "INR"),
            "forecaster": forecaster.describe(),
        }

    @application.post(
        "/api/v1/state",
        response_model=StateUpdateResponse,
        tags=["edge"],
        dependencies=[Depends(require_store_for_body)],
    )
    def post_state(update: StoreStateUpdate):
        """
        Edge -> Cloud heartbeat.

        The edge node posts its inventory and recent sales; the cloud replies with
        this store's metrics and any transfers it must ship out or expect to
        receive. One round trip per tick keeps the protocol simple.
        """
        validate_store_update(update)
        state.record_state(update)
        state.expire_stale_transfers(update.sim_day)
        metrics = evaluate_store(update)
        state.record_metrics(update.store_id, metrics, sim_day=update.sim_day)

        maybe_coordinate(update.sim_day)

        pending = state.issue_deliveries_for(update.store_id)
        outgoing = [t for t, stage, _did in pending if stage == DeliveryStage.DONOR_OUT]
        incoming = [t for t, stage, _did in pending if stage == DeliveryStage.RECEIVER_IN]
        pending_meta = [
            PendingDelivery(transfer_id=t.transfer_id, stage=stage, delivery_id=did)
            for t, stage, did in pending
        ]

        return StateUpdateResponse(
            store_id=update.store_id,
            sim_day=update.sim_day,
            metrics=metrics,
            transfers_out=outgoing,
            transfers_in=incoming,
            pending_deliveries=pending_meta,
            message=(
                f"{len(outgoing)} outgoing / {len(incoming)} incoming transfer(s); "
                f"forecaster={forecaster.backend}"
            ),
        )

    @application.post(
        "/api/v1/sales",
        response_model=SalesIngestResponse,
        tags=["edge"],
        summary="Ingest daily sales events (idempotent upsert)",
        dependencies=[Depends(require_store_for_body)],
        responses={
            400: {"description": "Unknown store_id"},
            401: {"description": "Invalid or missing X-API-Key header"},
            413: {"description": "Request body too large"},
            422: {"description": "Validation error or unknown product_id"},
            503: {"description": "Database temporarily unavailable"},
        },
    )
    def post_sales(req: SalesIngestRequest):
        """
        Discrete daily sales-event ingestion endpoint (FR1.4 / D2).

        Upserts each event keyed by ``(store_id, product_id, date)`` so retries
        are safe and never duplicate historical observations.
        """
        if req.store_id not in store_agents:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown store '{req.store_id}'. Configured: {cfg.store_ids}",
            )
        known_products = set(cfg.product_ids)
        unknown_products = sorted(
            {ev.product_id for ev in req.events if ev.product_id not in known_products}
        )
        if unknown_products:
            raise HTTPException(
                status_code=422,
                detail=f"Unknown product_id(s): {unknown_products}. Configured: {cfg.product_ids}",
            )

        upserted = state.upsert_sales(req.store_id, req.events)
        return SalesIngestResponse(
            store_id=req.store_id,
            upserted=upserted,
            message=f"Upserted {upserted} sales event(s) for {req.store_id}",
        )

    @application.post(
        "/api/v1/coordinate",
        response_model=CoordinationResult,
        tags=["cloud"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            503: {"description": "ADMIN_API_KEY is not configured"},
        },
    )
    def force_coordinate(_: None = Depends(require_admin)):
        """Force a coordination round now (useful for a live demo button)."""
        metrics = state.all_metrics()
        if not metrics:
            raise HTTPException(status_code=409, detail="No store has reported yet")
        result = _apply_approval_policy(
            coordinator.coordinate(metrics, sim_day=state.sim_day), state.sim_day
        )
        state.register_result(result)
        return result

    @application.get("/api/v1/inventory", tags=["dashboard"])
    def get_inventory(_: None = Depends(require_admin_read)):
        """Current inventory per store and product."""
        return [
            {
                "store_id": m.store_id,
                "store_name": m.store_name,
                "product_id": m.product_id,
                "product_name": m.product_name,
                "on_hand": m.on_hand,
                "in_transit": m.in_transit,
                "days_of_cover": m.days_of_cover,
                "status": m.status.value,
            }
            for m in state.all_metrics()
        ]

    @application.get("/api/v1/metrics", response_model=List[ProductMetrics], tags=["dashboard"])
    def get_metrics(_: None = Depends(require_admin_read)):
        return state.all_metrics()

    @application.post(
        "/api/v1/forecast",
        response_model=ForecastResponse,
        tags=["forecast"],
        summary="Generate demand forecast from recent sales",
        dependencies=[Depends(require_store_or_admin_for_forecast)],
        responses={
            400: {"description": "Unknown store_id"},
            401: {"description": "Invalid or missing X-API-Key header"},
            413: {"description": "Request body too large"},
            422: {"description": "Validation error or unknown product_id"},
        },
    )
    def post_forecast(req: ForecastRequest):
        """
        Stateless demand inference endpoint (FR2.4).

        Reuses the Store Agent's exact censoring and DemandForecaster path so
        identical inputs always return identical forecast values.
        """
        agent = store_agents.get(req.store_id)
        if agent is None:
            raise HTTPException(
                status_code=400,
                detail=f"Unknown store '{req.store_id}'. Configured: {cfg.store_ids}",
            )
        if req.product_id not in set(cfg.product_ids):
            raise HTTPException(
                status_code=422,
                detail=f"Unknown product_id '{req.product_id}'. Configured: {cfg.product_ids}",
            )

        values, corrected = agent.forecast_sales(
            product_id=req.product_id,
            recent_sales=req.recent_sales,
            as_of=req.last_date,
            horizon=req.horizon,
            censored_days=req.censored_days,
        )
        forecast_dates = [req.last_date + timedelta(days=i + 1) for i in range(len(values))]
        decensor_applied = any(
            corrected_val != observed_val
            for corrected_val, observed_val in zip(corrected, req.recent_sales)
        )

        return ForecastResponse(
            store_id=req.store_id,
            product_id=req.product_id,
            last_date=req.last_date,
            horizon=req.horizon,
            dates=forecast_dates,
            forecast=values,
            backend=forecaster.backend,
            decensor_applied=decensor_applied,
        )

    @application.get("/api/v1/forecasts", tags=["dashboard"])
    def get_forecasts(
        store_id: Optional[str] = None,
        product_id: Optional[str] = None,
        _: None = Depends(require_admin_read),
    ):
        """Forecast curves, optionally filtered, with real dates attached."""
        out = []
        for m in state.all_metrics():
            if store_id and m.store_id != store_id:
                continue
            if product_id and m.product_id != product_id:
                continue
            update = state.get_state(m.store_id)
            base = update.as_of_date if update else cfg.history_end_date
            out.append(
                {
                    "store_id": m.store_id,
                    "product_id": m.product_id,
                    "product_name": m.product_name,
                    "dates": [str(base + timedelta(days=i + 1)) for i in range(len(m.forecast_daily))],
                    "forecast": m.forecast_daily,
                    "total": m.forecast_horizon_total,
                }
            )
        return out

    @application.get("/api/v1/alerts", response_model=List[Alert], tags=["dashboard"])
    def get_alerts(_: None = Depends(require_admin_read)):
        return state.current_alerts()

    @application.get("/api/v1/recommendations", response_model=List[TransferRecommendation], tags=["dashboard"])
    def get_recommendations(_: None = Depends(require_admin_read)):
        """Transfers from the most recent coordination round."""
        return state.last_result.transfers if state.last_result else []

    @application.get("/api/v1/transfers", response_model=List[TransferRecommendation], tags=["dashboard"])
    def get_transfer_log(
        limit: int = 50,
        status: Optional[TransferStatus] = None,
        _: None = Depends(require_admin_read),
    ):
        """Full transfer history, newest first, optionally filtered by status."""
        return state.recent_transfers(limit, status=status.value if status else None)

    @application.post(
        "/api/v1/transfers/{transfer_id}/approve",
        response_model=DecisionResponse,
        tags=["approval"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            404: {"description": "Unknown transfer"},
            409: {"description": "Transfer is not PROPOSED or has expired"},
            422: {"description": "Validation error"},
            503: {"description": "ADMIN_API_KEY is not configured"},
        },
    )
    def approve_transfer(
        transfer_id: str,
        decision: DecisionRequest,
        _: None = Depends(require_admin),
    ):
        """Approve a PROPOSED transfer so donor and receiver edges may execute it."""
        outcome, transfer = state.record_decision(
            transfer_id,
            TransferStatus.APPROVED,
            approver=decision.approver,
            note=decision.note,
            current_sim_day=state.sim_day,
        )
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome == "expired":
            raise HTTPException(
                status_code=409,
                detail="Recommendation has expired; wait for a fresh coordination round",
            )
        if outcome != "ok" or transfer is None:
            current = transfer.status.value if transfer else "UNKNOWN"
            raise HTTPException(
                status_code=409,
                detail=f"Cannot approve transfer in state {current}",
            )
        logger.info(
            "Transfer %s %s by %s",
            transfer.transfer_id,
            transfer.status.value.lower(),
            transfer.decided_by,
            extra={
                "event": "transfer_decision",
                "fields": {
                    "transfer_id": transfer.transfer_id,
                    "status": transfer.status.value,
                    "decided_by": transfer.decided_by,
                },
            },
        )
        return DecisionResponse(
            transfer_id=transfer.transfer_id,
            status=transfer.status,
            decided_by=transfer.decided_by,
            decided_at=transfer.decided_at,
            decision_note=transfer.decision_note,
        )

    @application.post(
        "/api/v1/transfers/{transfer_id}/reject",
        response_model=DecisionResponse,
        tags=["approval"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            404: {"description": "Unknown transfer"},
            409: {"description": "Transfer is not PROPOSED"},
            422: {"description": "Validation error"},
            503: {"description": "ADMIN_API_KEY is not configured"},
        },
    )
    def reject_transfer(
        transfer_id: str,
        decision: DecisionRequest,
        _: None = Depends(require_admin),
    ):
        """Reject a PROPOSED transfer; it will never be delivered to any edge."""
        outcome, transfer = state.record_decision(
            transfer_id,
            TransferStatus.REJECTED,
            approver=decision.approver,
            note=decision.note,
            current_sim_day=state.sim_day,
        )
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome != "ok" or transfer is None:
            current = transfer.status.value if transfer else "UNKNOWN"
            raise HTTPException(
                status_code=409,
                detail=f"Cannot reject transfer in state {current}",
            )
        logger.info(
            "Transfer %s %s by %s",
            transfer.transfer_id,
            transfer.status.value.lower(),
            transfer.decided_by,
            extra={
                "event": "transfer_decision",
                "fields": {
                    "transfer_id": transfer.transfer_id,
                    "status": transfer.status.value,
                    "decided_by": transfer.decided_by,
                },
            },
        )
        return DecisionResponse(
            transfer_id=transfer.transfer_id,
            status=transfer.status,
            decided_by=transfer.decided_by,
            decided_at=transfer.decided_at,
            decision_note=transfer.decision_note,
        )

    @application.post(
        "/api/v1/transfers/{transfer_id}/ack",
        response_model=DeliveryAckResponse,
        tags=["edge"],
        dependencies=[Depends(require_store_for_body)],
        responses={
            401: {"description": "Invalid or missing X-API-Key header or wrong store"},
            404: {"description": "Unknown transfer"},
            409: {"description": "Invalid state or conflicting delivery_id"},
            422: {"description": "Validation error"},
        },
    )
    def acknowledge_delivery(transfer_id: str, req: DeliveryAckRequest):
        """Record idempotent edge acknowledgement after durable local transfer application."""
        outcome, ack = state.acknowledge_delivery(
            transfer_id=transfer_id,
            store_id=req.store_id,
            stage=req.stage,
            delivery_id=req.delivery_id,
        )
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome == "unauthorized":
            raise HTTPException(status_code=401, detail="Invalid credential for this store")
        if outcome == "conflict":
            raise HTTPException(
                status_code=409,
                detail=f"Conflicting delivery_id for transfer '{transfer_id}' stage {req.stage.value}",
            )
        if outcome != "ok" or ack is None:
            raise HTTPException(
                status_code=409,
                detail=f"Transfer '{transfer_id}' delivery stage {req.stage.value} is not eligible for acknowledgement",
            )
        logger.info(
            "Transfer %s delivery acknowledged by %s (%s)",
            ack.transfer_id,
            ack.store_id,
            ack.stage.value,
            extra={
                "event": "delivery_acknowledged",
                "fields": {
                    "transfer_id": ack.transfer_id,
                    "store_id": ack.store_id,
                    "stage": ack.stage.value,
                    "delivery_id": ack.delivery_id,
                },
            },
        )
        return ack

    @application.post(
        "/api/v1/transfers/{transfer_id}/dispatched",
        response_model=DispatchResponse,
        tags=["edge"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            404: {"description": "Unknown transfer"},
            409: {"description": "Invalid state or conflicting shipped_qty replay"},
            422: {"description": "Validation error or shipped_qty exceeds recommended quantity"},
        },
    )
    def mark_dispatched(
        transfer_id: str,
        req: DispatchRequest,
        _: None = Depends(require_transfer_donor),
    ):
        """Record authoritative donor physical dispatch quantity (idempotent on exact replay)."""
        outcome, transfer = state.record_dispatch(transfer_id, req.shipped_qty)
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome == "exceeds_recommended":
            rec_qty = transfer.quantity if transfer else 0
            raise HTTPException(
                status_code=422,
                detail=f"shipped_qty ({req.shipped_qty}) exceeds recommended quantity ({rec_qty})",
            )
        if outcome == "conflict":
            existing = transfer.shipped_qty if transfer else None
            raise HTTPException(
                status_code=409,
                detail=f"Conflicting shipped_qty for transfer '{transfer_id}' (already {existing})",
            )
        if outcome != "ok" or transfer is None or transfer.dispatched_at is None or transfer.shipped_qty is None:
            current = transfer.status.value if transfer else "UNKNOWN"
            raise HTTPException(
                status_code=409,
                detail=f"Transfer '{transfer_id}' cannot be dispatched from state {current}",
            )
        logger.info(
            "Transfer %s %s with shipped_qty=%d",
            transfer.transfer_id,
            transfer.status.value.lower(),
            transfer.shipped_qty,
            extra={
                "event": "transfer_dispatched",
                "fields": {
                    "transfer_id": transfer.transfer_id,
                    "status": transfer.status.value,
                    "shipped_qty": transfer.shipped_qty,
                },
            },
        )
        return DispatchResponse(
            transfer_id=transfer.transfer_id,
            status=transfer.status,
            shipped_qty=transfer.shipped_qty,
            dispatched_at=transfer.dispatched_at,
        )

    @application.post(
        "/api/v1/transfers/{transfer_id}/received",
        response_model=ReceiptResponse,
        tags=["edge"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            404: {"description": "Unknown transfer"},
            409: {"description": "Invalid state or conflicting received_qty replay"},
            422: {"description": "Validation error or missing received_qty"},
        },
    )
    def mark_received(
        transfer_id: str,
        req: Optional[ReceiptRequest] = None,
        _: None = Depends(require_transfer_receiver),
    ):
        received_qty = req.received_qty if req is not None else None
        outcome, transfer = state.record_receipt(transfer_id, received_qty=received_qty)
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome == "missing_received_qty":
            raise HTTPException(
                status_code=422,
                detail="received_qty is required for transfers with recorded shipped_qty",
            )
        if outcome == "invalid_received_qty":
            raise HTTPException(
                status_code=422,
                detail=f"received_qty ({received_qty}) must be >= 0",
            )
        if outcome == "conflict":
            existing = transfer.received_qty if transfer else None
            raise HTTPException(
                status_code=409,
                detail=f"Conflicting received_qty for transfer '{transfer_id}' (already {existing})",
            )
        if outcome != "ok" or transfer is None:
            current = transfer.status.value if transfer else "UNKNOWN"
            raise HTTPException(
                status_code=409,
                detail=f"Transfer '{transfer_id}' cannot be marked RECEIVED from state {current}",
            )
        if transfer.shipped_qty is not None and transfer.received_qty is not None:
            discrepancy_qty = transfer.received_qty - transfer.shipped_qty
            discrepancy = discrepancy_qty != 0
        else:
            discrepancy_qty = None
            discrepancy = False
        if discrepancy:
            logger.warning(
                "Transfer %s receipt discrepancy: received=%d shipped=%d",
                transfer.transfer_id,
                transfer.received_qty,
                transfer.shipped_qty,
                extra={
                    "event": "transfer_receipt_discrepancy",
                    "fields": {
                        "transfer_id": transfer.transfer_id,
                        "shipped_qty": transfer.shipped_qty,
                        "received_qty": transfer.received_qty,
                        "discrepancy_qty": discrepancy_qty,
                    },
                },
            )
        return ReceiptResponse(
            transfer_id=transfer.transfer_id,
            status=transfer.status,
            shipped_qty=transfer.shipped_qty,
            received_qty=transfer.received_qty,
            received_at=transfer.received_at,
            reconciliation_discrepancy=discrepancy,
            discrepancy_qty=discrepancy_qty,
        )

    @application.get("/api/v1/rejected", tags=["dashboard"])
    def get_rejected(_: None = Depends(require_admin_read)):
        """Transfers the coordinator considered but did not recommend, and why."""
        return state.last_result.rejected if state.last_result else []

    @application.get("/api/v1/snapshot", response_model=Snapshot, tags=["dashboard"])
    def get_snapshot(_: None = Depends(require_admin_read)):
        """Everything the dashboard needs, in one request."""
        return Snapshot(
            sim_day=state.sim_day,
            stores_reporting=state.stores_reporting(),
            forecaster=forecaster.describe(),
            metrics=state.all_metrics(),
            transfers=state.last_result.transfers if state.last_result else [],
            alerts=state.current_alerts(),
            kpis=state.kpis(),
            transfer_log=state.recent_transfers(25),
            pending_transfers=state.recent_transfers(100, status=TransferStatus.PROPOSED.value),
        )

    @application.get(
        "/api/v1/stores/{store_id}/snapshot",
        response_model=StoreSnapshot,
        tags=["store"],
        summary="Strictly store-scoped read-only operations snapshot",
        responses={
            401: {"description": "Invalid or missing X-API-Key header or wrong store"},
            404: {"description": "Unknown store_id"},
            422: {"description": "Validation error"},
            503: {"description": "STORE_KEY_* credentials are not configured"},
        },
    )
    def get_store_snapshot(
        store_id: str,
        limit: int = Query(default=50, ge=1, le=500),
        authenticated_store_id: str = Depends(require_store_for_path),
    ):
        """Return read-only inventory, alerts, transfers, delivery states, and reconciliation for one store."""
        if authenticated_store_id != store_id:
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key header")
        if store_id not in store_agents:
            raise HTTPException(status_code=404, detail=f"Unknown store '{store_id}'")

        now = utc_now()
        threshold = stale_store_seconds(cfg.cloud.stale_store_seconds)
        last_seen = state.store_last_seen()
        store_day: Optional[int] = None
        seen_at = None
        store_status = StoreHealthStatus.MISSING
        if store_id in last_seen:
            store_day, seen_at = last_seen[store_id]
            age_seconds = max(0.0, (now - seen_at).total_seconds())
            store_status = (
                StoreHealthStatus.STALE if age_seconds > threshold else StoreHealthStatus.OK
            )

        metrics = state.metrics_for_store(store_id)
        alerts = state.alerts_for_store(store_id)
        outgoing = state.transfers_for_store(store_id, direction="OUT", limit=limit)
        incoming = state.transfers_for_store(store_id, direction="IN", limit=limit)
        delivery_states = state.delivery_states_for_store(store_id)
        transfer_kpis = state.store_transfer_kpis(store_id)

        reconciliation = [
            _derive_reconciliation_entry(t, "OUT") for t in outgoing
        ] + [
            _derive_reconciliation_entry(t, "IN") for t in incoming
        ]
        reconciliation.sort(key=lambda e: (e.sim_day, e.transfer_id, e.direction), reverse=True)

        return StoreSnapshot(
            generated_at=now,
            store_id=store_id,
            store_name=cfg.store(store_id).name,
            sim_day=state.sim_day,
            store_sim_day=store_day,
            last_seen_at=seen_at,
            status=store_status,
            currency=cfg.meta.get("currency", "INR"),
            metrics=metrics,
            alerts=alerts,
            outgoing_transfers=outgoing,
            incoming_transfers=incoming,
            delivery_states=delivery_states,
            reconciliation=reconciliation,
            kpis=_compute_store_kpis(metrics, transfer_kpis),
        )

    @application.post(
        "/api/v1/reset",
        tags=["cloud"],
        responses={
            401: {"description": "Invalid or missing X-API-Key header"},
            503: {"description": "ADMIN_API_KEY is not configured"},
        },
    )
    def reset(_: None = Depends(require_admin)):
        """Wipe cloud state - handy between demo runs."""
        state.reset()
        logger.warning("Cloud state reset requested by admin", extra={"event": "state_reset"})
        return {"status": "reset"}


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=cfg.cloud.host, port=cfg.cloud.port)
