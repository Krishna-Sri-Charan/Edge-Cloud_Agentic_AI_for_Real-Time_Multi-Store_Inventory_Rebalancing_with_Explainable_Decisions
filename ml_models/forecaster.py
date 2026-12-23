"""
Demand forecasting at inference time.

The cloud service and the offline simulator both talk to this one class:

    fc = DemandForecaster.load()
    fc.forecast(store_id="S1", product_id="P03",
                recent_sales=[12, 15, ...], last_date=date(2025,6,30), horizon=7)
    -> [14.2, 13.8, 16.9, 21.4, 20.1, 12.7, 12.0]

Multi-day forecasting is *recursive*: the model predicts one day ahead, that
prediction is appended to the history, and the process repeats. This keeps a
single trained model for any horizon.

If no trained artifact exists the class falls back to a seasonal moving
average, so the end-to-end system still runs before you train anything. That
fallback is intentional - a demo should never crash because a file is missing.
"""

from __future__ import annotations

import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import numpy as np

from common.config import ARTIFACT_DIR
from ml_models.features import build_feature_row, build_index_maps

MODEL_PATH = ARTIFACT_DIR / "forecaster.joblib"
META_PATH = ARTIFACT_DIR / "forecaster_meta.json"
logger = logging.getLogger("ml_models.forecaster")


class DemandForecaster:
    """Wraps the trained model (or the fallback heuristic)."""

    def __init__(
        self,
        model=None,
        backend: str = "moving-average-fallback",
        store_map: Optional[Dict[str, int]] = None,
        product_map: Optional[Dict[str, int]] = None,
        meta: Optional[dict] = None,
    ):
        self.model = model
        self.backend = backend
        self.store_map = store_map or {}
        self.product_map = product_map or {}
        self.meta = meta or {}

    # -- construction --------------------------------------------------------
    @classmethod
    def load(cls, path: Optional[Path] = None, store_ids=None, product_ids=None) -> "DemandForecaster":
        path = Path(path or MODEL_PATH)
        if not path.exists():
            logger.warning(
                "No model at %s - using moving-average fallback. "
                "Train one with: python -m ml_models.train_forecaster",
                path,
                extra={"event": "forecaster_fallback", "fields": {"model_path": str(path)}},
            )
            smap, pmap = build_index_maps(store_ids or [], product_ids or [])
            return cls(store_map=smap, product_map=pmap)

        import joblib

        bundle = joblib.load(path)
        # Metadata sits beside the model, so several models can coexist
        # (e.g. forecaster.joblib for the synthetic demo, forecaster_real.joblib
        # for a real dataset) without overwriting each other's metrics.
        meta_path = path.with_name(path.stem + "_meta.json")
        if not meta_path.exists():
            meta_path = META_PATH
        meta = {}
        if meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        return cls(
            model=bundle["model"],
            backend=bundle.get("backend", "unknown"),
            store_map=bundle.get("store_map", {}),
            product_map=bundle.get("product_map", {}),
            meta=meta,
        )

    @property
    def is_trained(self) -> bool:
        return self.model is not None

    # -- the fallback --------------------------------------------------------
    @staticmethod
    def _fallback(recent_sales: Sequence[float], target_date: date) -> float:
        """Seasonal moving average: 7-day mean adjusted by a weekend uplift."""
        arr = np.asarray(list(recent_sales) or [0.0], dtype=float)
        base = float(np.mean(arr[-7:])) if len(arr) >= 1 else 0.0
        same_weekday = arr[-28:][::-7]  # same weekday over the last 4 weeks
        if len(same_weekday) >= 2 and base > 0:
            seasonal = float(np.mean(same_weekday)) / base
            base *= float(np.clip(seasonal, 0.6, 1.6))
        return max(base, 0.0)

    # -- the public API ------------------------------------------------------
    def forecast(
        self,
        store_id: str,
        product_id: str,
        recent_sales: Sequence[float],
        last_date: date,
        horizon: int = 7,
    ) -> List[float]:
        """
        Predict the next `horizon` days of demand.

        `recent_sales` ends on `last_date`; the first predicted value is for
        `last_date + 1 day`.
        """
        history = [float(x) for x in recent_sales]
        predictions: List[float] = []

        store_idx = self.store_map.get(store_id, 0)
        product_idx = self.product_map.get(product_id, 0)

        for step in range(1, horizon + 1):
            target_date = last_date + timedelta(days=step)

            if self.is_trained:
                row = build_feature_row(history, target_date, store_idx, product_idx)
                value = float(self.model.predict(row)[0])
            else:
                value = self._fallback(history, target_date)

            value = max(0.0, round(value, 2))
            predictions.append(value)
            history.append(value)  # recursive: feed the prediction back in

        return predictions

    def forecast_batch(
        self,
        requests: Sequence[tuple],
        horizon: int = 7,
    ) -> Dict[tuple, List[float]]:
        """
        Forecast many store-product pairs at once.
        `requests` is a sequence of (store_id, product_id, recent_sales, last_date).
        """
        out: Dict[tuple, List[float]] = {}
        for store_id, product_id, recent, last_date in requests:
            out[(store_id, product_id)] = self.forecast(
                store_id, product_id, recent, last_date, horizon
            )
        return out

    def top_features(self, k: int = 3) -> List[str]:
        """Most influential features - reused by the Explainer for XAI text."""
        importance = self.meta.get("feature_importance") or {}
        if not importance:
            return []
        ordered = sorted(importance.items(), key=lambda kv: kv[1], reverse=True)
        return [name for name, _ in ordered[:k]]

    def describe(self) -> str:
        if not self.is_trained:
            return "moving-average fallback (no trained model found)"
        metrics = (self.meta.get("metrics") or {}).get("model", {})
        if metrics:
            return f"{self.backend} (validation MAE {metrics.get('mae', float('nan')):.2f})"
        return self.backend
