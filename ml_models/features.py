"""
Feature engineering for demand forecasting.

The single most common bug in an ML project is *training/serving skew*: the
features you compute during training are not exactly the features you compute
at prediction time, so the model silently gets worse. To avoid it, both paths
live in this one file and share the same FEATURE_COLUMNS list:

    build_training_frame(df, ...)   -> the full training table (vectorised)
    build_feature_row(recent, ...)  -> one row for a single prediction

What the model sees
-------------------
  lag_1 ... lag_7, lag_14   units sold 1..7 and 14 days ago
  roll_mean_7 / roll_mean_14 average of the last 7 / 14 days
  roll_std_7                volatility of the last 7 days
  roll_max_7                recent peak (helps with spiky products)
  dow, is_weekend, day_of_month, month, week_of_year   calendar features
  store_idx, product_idx    which store / product (treated as categories)
"""

from __future__ import annotations

from datetime import date
from typing import Dict, List, Sequence

import numpy as np
import pandas as pd

LAGS: List[int] = [1, 2, 3, 4, 5, 6, 7, 14]

FEATURE_COLUMNS: List[str] = (
    [f"lag_{k}" for k in LAGS]
    + [
        "roll_mean_7",
        "roll_mean_14",
        "roll_std_7",
        "roll_max_7",
        "dow",
        "is_weekend",
        "day_of_month",
        "month",
        "week_of_year",
        "store_idx",
        "product_idx",
    ]
)

CATEGORICAL_COLUMNS: List[str] = ["dow", "store_idx", "product_idx"]

# The longest look-back we need before we can compute a feature row.
MIN_HISTORY = max(LAGS)


# --------------------------------------------------------------------------- #
# Encoders
# --------------------------------------------------------------------------- #
def build_index_maps(store_ids: Sequence[str], product_ids: Sequence[str]):
    """Map 'S1' -> 0, 'P03' -> 2 ... Saved with the model so inference matches."""
    store_map = {sid: i for i, sid in enumerate(sorted(store_ids))}
    product_map = {pid: i for i, pid in enumerate(sorted(product_ids))}
    return store_map, product_map


# --------------------------------------------------------------------------- #
# Training path (vectorised with pandas)
# --------------------------------------------------------------------------- #
def build_training_frame(
    df: pd.DataFrame,
    store_map: Dict[str, int],
    product_map: Dict[str, int],
) -> pd.DataFrame:
    """
    Turn the long sales table into a supervised learning table.

    Input columns : date, store_id, product_id, units_sold
    Output columns: FEATURE_COLUMNS + ['target', 'date', 'store_id', 'product_id']

    Every feature uses .shift(1) first, so a row describing day t only ever
    contains information available at the END of day t-1. No leakage.
    """
    df = df.copy()
    df["date"] = pd.to_datetime(df["date"])
    # Real datasets often carry integer store/product ids while the config holds
    # strings. Without this cast the .map() below yields NaN for every row and the
    # failure surfaces far away, as an unrelated integer-cast error.
    df["store_id"] = df["store_id"].astype(str)
    df["product_id"] = df["product_id"].astype(str)
    df = df.sort_values(["store_id", "product_id", "date"])

    grouped = df.groupby(["store_id", "product_id"], observed=True)["units_sold"]

    for k in LAGS:
        df[f"lag_{k}"] = grouped.shift(k)

    # Rolling windows must never span two different store-product series, so we
    # roll *inside* each group with transform().
    df["_prev"] = grouped.shift(1)  # yesterday and earlier only
    prev_grouped = df.groupby(["store_id", "product_id"], observed=True)["_prev"]
    df["roll_mean_7"] = prev_grouped.transform(lambda s: s.rolling(7, min_periods=7).mean())
    df["roll_mean_14"] = prev_grouped.transform(lambda s: s.rolling(14, min_periods=14).mean())
    df["roll_std_7"] = prev_grouped.transform(lambda s: s.rolling(7, min_periods=7).std())
    df["roll_max_7"] = prev_grouped.transform(lambda s: s.rolling(7, min_periods=7).max())
    df = df.drop(columns=["_prev"])

    df["dow"] = df["date"].dt.dayofweek
    df["is_weekend"] = (df["dow"] >= 5).astype(int)
    df["day_of_month"] = df["date"].dt.day
    df["month"] = df["date"].dt.month
    df["week_of_year"] = df["date"].dt.isocalendar().week.astype(int)

    df["store_idx"] = df["store_id"].map(store_map)
    df["product_idx"] = df["product_id"].map(product_map)
    unmapped = df["store_idx"].isna() | df["product_idx"].isna()
    if unmapped.any():
        missing_stores = sorted(set(df.loc[df["store_idx"].isna(), "store_id"]))[:5]
        missing_products = sorted(set(df.loc[df["product_idx"].isna(), "product_id"]))[:5]
        raise ValueError(
            f"{int(unmapped.sum()):,} rows reference ids that are not in the config. "
            f"Unknown stores: {missing_stores}; unknown products: {missing_products}. "
            f"Config has stores {sorted(store_map)[:5]} and products {sorted(product_map)[:5]}. "
            f"If you ingested a real dataset, use the config that adapt_dataset wrote."
        )
    df["store_idx"] = df["store_idx"].astype("int64")
    df["product_idx"] = df["product_idx"].astype("int64")

    df["target"] = df["units_sold"].astype(float)

    keep = FEATURE_COLUMNS + ["target", "date", "store_id", "product_id"]
    return df[keep].dropna().reset_index(drop=True)


# --------------------------------------------------------------------------- #
# Inference path (one row at a time)
# --------------------------------------------------------------------------- #
def build_feature_row(
    recent_sales: Sequence[float],
    target_date: date,
    store_idx: int,
    product_idx: int,
) -> np.ndarray:
    """
    Build the feature vector for `target_date`.

    `recent_sales` is ordered oldest -> newest and must contain the sales of the
    days *immediately before* target_date. recent_sales[-1] is therefore
    yesterday, which becomes lag_1. If the list is shorter than MIN_HISTORY it
    is left-padded with its own mean so the system still runs on day one.
    """
    hist = list(float(x) for x in recent_sales)
    if not hist:
        hist = [0.0]
    if len(hist) < MIN_HISTORY:
        pad_value = float(np.mean(hist))
        hist = [pad_value] * (MIN_HISTORY - len(hist)) + hist

    arr = np.asarray(hist, dtype=float)
    values: List[float] = [arr[-k] for k in LAGS]

    last7 = arr[-7:]
    last14 = arr[-14:]
    values.extend(
        [
            float(np.mean(last7)),
            float(np.mean(last14)),
            float(np.std(last7, ddof=1)) if len(last7) > 1 else 0.0,
            float(np.max(last7)),
            float(target_date.weekday()),
            1.0 if target_date.weekday() >= 5 else 0.0,
            float(target_date.day),
            float(target_date.month),
            float(target_date.isocalendar()[1]),
            float(store_idx),
            float(product_idx),
        ]
    )
    return np.asarray(values, dtype=float).reshape(1, -1)
