"""
Sales source abstraction for the edge runtime (Phase 7 / Q11).

Decouples the live ``EdgeNode`` from always constructing a synthetic
``DemandModel`` so the edge can either run simulated demand or replay a CSV
dataset via the existing ``ReplayDemandModel``.

Real POS integration (``PosApiSource``) is intentionally out of scope.
"""

from __future__ import annotations

import logging
from datetime import date
from pathlib import Path
from typing import Optional, Protocol, Tuple, runtime_checkable

import pandas as pd

from common.config import AppConfig, DATA_DIR, ROOT_DIR
from simulation.demand_model import DemandModel
from simulation.replay_model import ReplayDemandModel, load_replay_model

logger = logging.getLogger("edge_service.sources")


@runtime_checkable
class SalesSource(Protocol):
    """Minimal demand/sales interface consumed by ``LocalInventory``."""

    def initial_stock(self, store_id: str, product_id: str) -> int: ...
    def realised_demand(self, store_id: str, product_id: str, day: date) -> int: ...
    def describe(self) -> str: ...


class SimulatedSource:
    """Wraps ``DemandModel`` so default simulated behavior stays identical."""

    def __init__(self, cfg: AppConfig) -> None:
        self._model = DemandModel(cfg)

    def initial_stock(self, store_id: str, product_id: str) -> int:
        return self._model.initial_stock(store_id, product_id)

    def realised_demand(self, store_id: str, product_id: str, day: date) -> int:
        return self._model.realised_demand(store_id, product_id, day)

    def describe(self) -> str:
        return "simulated"


class CsvReplaySource:
    """Wraps ``ReplayDemandModel`` for live CSV replay (clipping returns at 0)."""

    def __init__(self, model: ReplayDemandModel, csv_path: Path) -> None:
        self._model = model
        self._csv_path = csv_path
        self._clipped_negatives = 0

    def initial_stock(self, store_id: str, product_id: str) -> int:
        return max(0, int(self._model.initial_stock(store_id, product_id)))

    def realised_demand(self, store_id: str, product_id: str, day: date) -> int:
        value = int(self._model.realised_demand(store_id, product_id, day))
        if value < 0:
            self._clipped_negatives += 1
            return 0
        return value

    @property
    def clipped_negatives(self) -> int:
        return self._clipped_negatives

    def describe(self) -> str:
        return f"csv_replay({self._csv_path.name})"


def _resolve_path(raw: str | Path) -> Path:
    path = Path(raw)
    if not path.is_absolute():
        path = ROOT_DIR / path
    return path


def _load_simulated_history(store_id: str) -> Optional[pd.DataFrame]:
    path = Path(DATA_DIR / "sales_history.csv")
    if not path.exists():
        logger.warning(
            "[%s] %s missing - starting with no sales history. Run: python -m simulation.generate_data",
            store_id,
            path,
            extra={"event": "sales_history_missing", "fields": {"store_id": store_id, "path": str(path)}},
        )
        return None
    df = pd.read_csv(path, parse_dates=["date"])
    return df[df["store_id"] == store_id]


def build_sales_source(
    cfg: AppConfig,
    store_id: str,
    *,
    source_kind: Optional[str] = None,
    csv_path: Optional[str | Path] = None,
) -> Tuple[SalesSource, Optional[pd.DataFrame]]:
    """Build the configured ``SalesSource`` and optional warm-start history slice."""
    resolved_kind = (source_kind or ("csv_replay" if csv_path else cfg.edge.sales_source)).strip().lower()

    if resolved_kind == "simulated":
        return SimulatedSource(cfg), _load_simulated_history(store_id)

    if resolved_kind == "csv_replay":
        target_raw = csv_path or cfg.edge.replay_csv_path
        if not target_raw:
            raise ValueError(
                "sales_source='csv_replay' requires --replay-csv or edge.replay_csv_path"
            )
        target = _resolve_path(target_raw)
        if not target.exists():
            raise FileNotFoundError(f"Replay CSV file not found: {target}")
        model, history = load_replay_model(cfg, target)
        store_history = history[history["store_id"] == store_id] if not history.empty else None
        return CsvReplaySource(model, target), store_history

    raise ValueError(
        f"Unsupported edge.sales_source '{resolved_kind}'. Expected 'simulated' or 'csv_replay'."
    )
