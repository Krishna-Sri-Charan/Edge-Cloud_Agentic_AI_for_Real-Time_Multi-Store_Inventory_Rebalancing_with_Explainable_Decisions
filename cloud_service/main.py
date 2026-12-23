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

import math
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from agents.coordinator_agent import CoordinatorAgent
from agents.explainer import Explainer
from agents.store_agent import StoreAgent
from cloud_service.security import (
    PreValidationStoreAuthMiddleware,
    RequestBodySizeLimitMiddleware,
    require_admin,
    require_admin_read,
    require_store_for_body,
    require_store_or_admin_for_forecast,
    validate_security_config,
    verify_transfer_receiver,
)
from cloud_service.state_store import StateStoreProtocol, build_state_store
from common.config import (
    cors_allowed_origins,
    database_url,
    db_auto_migrate,
    db_connect_timeout,
    load_config,
    max_request_body_bytes,
)
from common.schemas import (
    Alert,
    CoordinationResult,
    DecisionRequest,
    DecisionResponse,
    ForecastRequest,
    ForecastResponse,
    ProductMetrics,
    SalesIngestRequest,
    SalesIngestResponse,
    Snapshot,
    StateUpdateResponse,
    StoreStateUpdate,
    TransferRecommendation,
    TransferStatus,
    utc_now,
)
from ml_models.forecaster import DemandForecaster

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


def require_transfer_receiver(
    transfer_id: str,
    x_api_key: Optional[str] = Header(default=None),
) -> None:
    """Authorize transfer receipt confirmation against current state store."""
    verify_transfer_receiver(transfer_id, state.get_transfer, x_api_key)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    validate_security_config(
        cfg.store_ids,
        max_body_default=cfg.cloud.max_request_body_bytes,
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
    # Limit request body size before auth/JSON parsing.
    application.add_middleware(
        RequestBodySizeLimitMiddleware,
        max_bytes=max_request_body_bytes(cfg.cloud.max_request_body_bytes),
    )
    # Register CORSMiddleware outermost so allowed origins keep CORS headers on 413 responses.
    application.add_middleware(
        CORSMiddleware,
        allow_origins=cors_allowed_origins(),
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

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
    return state.coordinate_once(
        sim_day=sim_day,
        expected_stores=cfg.store_ids,
        coordinate_fn=lambda metrics: _apply_approval_policy(
            coordinator.coordinate(metrics, sim_day=sim_day), sim_day
        ),
    )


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
        state.record_metrics(update.store_id, metrics)

        maybe_coordinate(update.sim_day)

        pending = state.pop_transfers_for(update.store_id)
        outgoing = [t for t in pending if t.from_store_id == update.store_id]
        incoming = [t for t in pending if t.to_store_id == update.store_id]

        return StateUpdateResponse(
            store_id=update.store_id,
            sim_day=update.sim_day,
            metrics=metrics,
            transfers_out=outgoing,
            transfers_in=incoming,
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
        return DecisionResponse(
            transfer_id=transfer.transfer_id,
            status=transfer.status,
            decided_by=transfer.decided_by,
            decided_at=transfer.decided_at,
            decision_note=transfer.decision_note,
        )

    @application.post("/api/v1/transfers/{transfer_id}/received", tags=["edge"])
    def mark_received(transfer_id: str, _: None = Depends(require_transfer_receiver)):
        outcome = state.mark_received_status(transfer_id)
        if outcome == "not_found":
            raise HTTPException(status_code=404, detail=f"Unknown transfer '{transfer_id}'")
        if outcome == "invalid_state":
            raise HTTPException(
                status_code=409,
                detail=f"Transfer '{transfer_id}' cannot be marked RECEIVED from its current state",
            )
        return {"transfer_id": transfer_id, "status": TransferStatus.RECEIVED.value}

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
        return {"status": "reset"}


app = create_app()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=cfg.cloud.host, port=cfg.cloud.port)
