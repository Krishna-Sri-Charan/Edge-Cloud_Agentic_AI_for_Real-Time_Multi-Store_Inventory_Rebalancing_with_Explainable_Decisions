"""
Store Agent - one per store.

Responsibility: look at what this store has, look at what it is forecast to
sell, and turn that into a small, honest summary of its own situation. It does
NOT decide transfers; it only reports. The Coordinator decides.

The summary it produces (ProductMetrics) is the vocabulary the whole system
reasons in:

    available        on_hand + already in transit to this store
    avg_daily_demand mean of the forecast over the planning horizon
    days_of_cover    available / avg_daily_demand   <- the headline number
    safety_stock     z * sigma * sqrt(review+lead)  <- buffer for uncertainty
    target_stock     demand over target cover days + safety stock
    shortage_qty     max(0, target_stock - available)
    excess_qty       units above the "keep" level, i.e. giveable
    status           SHORTAGE / LOW / HEALTHY / EXCESS
    stockout_risk    HIGH / MEDIUM / LOW
"""

from __future__ import annotations

import math
from datetime import date
from typing import List, Optional, Sequence

import numpy as np

from common.config import AppConfig
from common.schemas import ProductMetrics, ProductState, RiskLevel, StockStatus
from ml_models.censoring import censoring_rate, decensor_sales
from ml_models.forecaster import DemandForecaster


class StoreAgent:
    """Evaluates the health of every product line at a single store."""

    def __init__(self, cfg: AppConfig, store_id: str, forecaster: DemandForecaster):
        self.cfg = cfg
        self.policy = cfg.policy
        self.store_id = store_id
        self.store_name = cfg.store(store_id).name
        self.forecaster = forecaster
        self.fc_cfg = cfg.forecasting

    # ---------------------------------------------------------------- helpers
    def _demand_over(self, forecast: Sequence[float], days: float) -> float:
        """
        Total demand over `days`, using the forecast where we have it and the
        forecast's own average beyond it.
        """
        forecast = list(forecast)
        if not forecast:
            return 0.0
        whole = int(days)
        total = float(np.sum(forecast[:whole]))
        if whole > len(forecast):  # asked beyond the horizon -> extrapolate
            avg = float(np.mean(forecast))
            total = float(np.sum(forecast)) + avg * (whole - len(forecast))
        frac = days - whole
        if frac > 0:
            nxt = forecast[whole] if whole < len(forecast) else float(np.mean(forecast))
            total += nxt * frac
        return total

    @staticmethod
    def _projected_stockout_day(available: float, forecast: Sequence[float]) -> Optional[int]:
        """First day (1-indexed) on which cumulative demand exceeds stock."""
        running = 0.0
        for i, value in enumerate(forecast, start=1):
            running += value
            if running > available:
                return i
        return None

    def _risk(self, available: float, forecast: Sequence[float], safety: float) -> RiskLevel:
        """
        Risk is the ratio of what we have to what we need before the next
        realistic replenishment (transfer lead time + minimum cover) plus the
        safety buffer.
        """
        window = self.policy.transfer_lead_time_days + self.policy.min_days_of_cover
        required = self._demand_over(forecast, window) + safety
        if required <= 0:
            return RiskLevel.LOW
        ratio = available / required
        if ratio < 0.6:
            return RiskLevel.HIGH
        if ratio < 1.0:
            return RiskLevel.MEDIUM
        return RiskLevel.LOW

    def _correct_sales(
        self,
        recent_sales: Sequence[float],
        as_of: date,
        censored_days: Optional[Sequence[bool]] = None,
    ) -> List[float]:
        """Apply censored-demand correction when enabled and flags are provided."""
        observed_sales = list(recent_sales)
        if self.fc_cfg.decensor_enabled and censored_days:
            return decensor_sales(
                observed_sales,
                censored_days,
                uplift=self.fc_cfg.decensor_uplift,
                window=self.fc_cfg.decensor_window,
                weekday_of_last=as_of.weekday(),
            )
        return observed_sales

    def forecast_sales(
        self,
        product_id: str,
        recent_sales: Sequence[float],
        as_of: date,
        horizon: Optional[int] = None,
        censored_days: Optional[Sequence[bool]] = None,
    ) -> tuple[List[float], List[float]]:
        """
        Decensor (when enabled) and forecast `horizon` days of demand.

        Returns `(forecast, corrected_sales)`. Shared by the Store Agent's
        evaluation flow and POST /api/v1/forecast so both return identical output.
        """
        self.cfg.product(product_id)
        corrected_sales = self._correct_sales(recent_sales, as_of, censored_days)
        target_horizon = self.policy.forecast_horizon_days if horizon is None else horizon
        forecast = self.forecaster.forecast(
            self.store_id, product_id, corrected_sales, as_of, target_horizon
        )
        return [float(x) for x in forecast], corrected_sales

    # ------------------------------------------------------------------ main
    def evaluate_product(
        self,
        state: ProductState,
        as_of: date,
        forecast: Optional[Sequence[float]] = None,
    ) -> ProductMetrics:
        """Turn one raw ProductState into a full ProductMetrics summary."""
        product_name = self.cfg.product(state.product_id).name
        p = self.policy
        horizon = p.forecast_horizon_days

        # Correct the history BEFORE forecasting. Days on which the shelf ran empty
        # recorded sales, not demand; feeding those raw into the model makes it
        # forecast a fall exactly where demand actually rose.
        observed_sales = list(state.recent_sales)
        if forecast is None:
            forecast, corrected_sales = self.forecast_sales(
                product_id=state.product_id,
                recent_sales=observed_sales,
                as_of=as_of,
                horizon=horizon,
                censored_days=state.censored_days,
            )
        else:
            corrected_sales = self._correct_sales(observed_sales, as_of, state.censored_days)
            forecast = [float(x) for x in forecast]

        correction = 0.0
        if observed_sales:
            correction = (sum(corrected_sales) - sum(observed_sales)) / len(observed_sales)

        available = state.on_hand + state.in_transit
        avg_daily = float(np.mean(forecast)) if forecast else 0.0

        # Demand volatility from observed history (fall back to Poisson sigma).
        recent = np.asarray(corrected_sales[-28:], dtype=float)
        if recent.size >= 5:
            demand_std = float(np.std(recent, ddof=1))
        else:
            demand_std = math.sqrt(max(avg_daily, 0.0))

        # Safety stock protects against demand variability during the time it
        # takes to react (transfer lead time + minimum cover).
        protect_days = p.transfer_lead_time_days + p.min_days_of_cover
        safety_stock = p.service_level_z * demand_std * math.sqrt(max(protect_days, 1.0))

        days_of_cover = available / avg_daily if avg_daily > 1e-6 else float("inf")
        target_stock = self._demand_over(forecast, p.target_days_of_cover) + safety_stock
        keep_stock = self._demand_over(forecast, p.donor_keep_days_of_cover) + safety_stock

        shortage_qty = max(0.0, target_stock - available)
        excess_qty = max(0.0, available - keep_stock)

        horizon_demand = float(np.sum(forecast))
        expected_lost = max(0.0, horizon_demand - available)

        # ---- classify -------------------------------------------------------
        if days_of_cover < p.min_days_of_cover:
            status = StockStatus.SHORTAGE
        elif days_of_cover > p.excess_days_of_cover and excess_qty >= p.min_transfer_qty:
            status = StockStatus.EXCESS
        elif days_of_cover < p.target_days_of_cover:
            status = StockStatus.LOW
        else:
            status = StockStatus.HEALTHY

        return ProductMetrics(
            store_id=self.store_id,
            store_name=self.store_name,
            product_id=state.product_id,
            product_name=product_name,
            on_hand=state.on_hand,
            in_transit=state.in_transit,
            available=int(available),
            forecast_daily=[round(v, 2) for v in forecast],
            forecast_horizon_total=round(horizon_demand, 2),
            avg_daily_demand=round(avg_daily, 2),
            demand_std=round(demand_std, 2),
            days_of_cover=round(days_of_cover, 2) if math.isfinite(days_of_cover) else 999.0,
            safety_stock=round(safety_stock, 1),
            target_stock=round(target_stock, 1),
            shortage_qty=round(shortage_qty, 1),
            excess_qty=round(excess_qty, 1),
            projected_stockout_day=self._projected_stockout_day(available, forecast),
            expected_lost_units=round(expected_lost, 1),
            status=status,
            stockout_risk=self._risk(available, forecast, safety_stock),
            censoring_rate=censoring_rate(state.censored_days),
            demand_correction=round(correction, 2),
        )

    def evaluate_all(self, states: Sequence[ProductState], as_of: date) -> List[ProductMetrics]:
        return [self.evaluate_product(s, as_of) for s in states]

    # ------------------------------------------------- what-if for the report
    def cover_if(self, metrics: ProductMetrics, delta_units: int) -> float:
        """Days of cover this product would have after adding delta_units."""
        if metrics.avg_daily_demand <= 1e-6:
            return 999.0
        return round((metrics.available + delta_units) / metrics.avg_daily_demand, 2)

    def risk_if(self, metrics: ProductMetrics, delta_units: int) -> RiskLevel:
        """Risk level this product would have after adding delta_units."""
        return self._risk(
            metrics.available + delta_units, metrics.forecast_daily, metrics.safety_stock
        )
