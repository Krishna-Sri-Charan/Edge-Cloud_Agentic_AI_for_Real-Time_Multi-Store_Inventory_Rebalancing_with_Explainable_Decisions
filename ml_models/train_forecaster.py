"""
Step 2 of the pipeline: train the demand-forecasting model.

    python -m ml_models.train_forecaster

Approach
--------
We frame forecasting as *tabular regression*: given features describing the
recent past (lags, rolling statistics, calendar), predict the units sold on the
next day. A gradient-boosted tree model is used because on small tabular
retail data it beats a small neural network, trains in seconds on a CPU, and
gives feature importances we reuse for explainability.

LightGBM is used if installed; otherwise the script transparently falls back to
scikit-learn's HistGradientBoostingRegressor (same algorithm family, no extra
dependency). Multi-day forecasts are produced *recursively*: predict day 1,
append that prediction to the history, predict day 2, and so on.

Validation is a time-based holdout (never a random split - that would let the
model peek at the future).
"""

from __future__ import annotations

import argparse
import json
from datetime import timedelta
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from common.config import ARTIFACT_DIR, DATA_DIR, load_config
from ml_models.features import (
    CATEGORICAL_COLUMNS,
    FEATURE_COLUMNS,
    build_index_maps,
    build_training_frame,
)

MODEL_PATH = ARTIFACT_DIR / "forecaster.joblib"
META_PATH = ARTIFACT_DIR / "forecaster_meta.json"


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
def mae(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    return float(np.mean(np.abs(y_true - y_pred)))


def rmse(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    return float(np.sqrt(np.mean((y_true - y_pred) ** 2)))


def smape(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Symmetric MAPE - safe when the true value is zero (common in retail)."""
    denom = (np.abs(y_true) + np.abs(y_pred)) / 2.0
    ratio = np.where(denom == 0, 0.0, np.abs(y_true - y_pred) / np.where(denom == 0, 1, denom))
    return float(np.mean(ratio) * 100.0)


# --------------------------------------------------------------------------- #
# Model factory
# --------------------------------------------------------------------------- #
def make_model():
    """Return (model, backend_name). Prefer LightGBM, fall back to scikit-learn."""
    try:
        from lightgbm import LGBMRegressor  # type: ignore

        model = LGBMRegressor(
            n_estimators=600,
            learning_rate=0.05,
            num_leaves=31,
            min_child_samples=20,
            subsample=0.9,
            subsample_freq=1,
            colsample_bytree=0.9,
            random_state=42,
            importance_type="gain",  # gain is far more meaningful than split count
            verbose=-1,
        )
        return model, "lightgbm"
    except ImportError:
        from sklearn.ensemble import HistGradientBoostingRegressor

        model = HistGradientBoostingRegressor(
            max_iter=500,
            learning_rate=0.06,
            max_leaf_nodes=31,
            min_samples_leaf=20,
            l2_regularization=1.0,
            random_state=42,
        )
        return model, "sklearn-hgb"


def feature_importances(model, backend: str) -> dict:
    """Normalised feature importance, used later to explain the forecast."""
    if backend == "lightgbm":
        raw = np.asarray(model.feature_importances_, dtype=float)
    else:
        # HistGradientBoosting has no native importances; use permutation-free
        # proxy of 1/len as a neutral default and let the caller override.
        raw = np.ones(len(FEATURE_COLUMNS), dtype=float)
    total = raw.sum() or 1.0
    return {name: round(float(v / total), 4) for name, v in zip(FEATURE_COLUMNS, raw)}


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    parser = argparse.ArgumentParser(description="Train the demand forecaster")
    parser.add_argument("--config", default=None)
    parser.add_argument("--data", default=str(DATA_DIR / "sales_history.csv"))
    parser.add_argument("--valid-days", type=int, default=21, help="length of the holdout window")
    parser.add_argument("--out", default=str(MODEL_PATH),
                        help="where to save the model; metadata is written beside it")
    args = parser.parse_args()

    model_path = Path(args.out)
    meta_path = model_path.with_name(model_path.stem + "_meta.json")

    cfg = load_config(args.config)
    data_path = Path(args.data)
    if not data_path.exists():
        raise SystemExit(
            f"{data_path} not found. Run:  python -m simulation.generate_data"
        )

    df = pd.read_csv(data_path, parse_dates=["date"])
    print(f"Loaded {len(df):,} sales rows from {data_path}")

    # The ingested file for a real dataset contains the evaluation window as well as
    # the history. Training on it would leak the very days the system is judged on,
    # and the leak is silent - the model would simply look better than it is. Clip to
    # the history window the config defines.
    cutoff = pd.Timestamp(cfg.history_end_date)
    held_out = int((df["date"] > cutoff).sum())
    if held_out:
        df = df[df["date"] <= cutoff]
        print(f"Excluded {held_out:,} rows after {cutoff.date()} (held out for evaluation)")

    store_map, product_map = build_index_maps(cfg.store_ids, cfg.product_ids)
    table = build_training_frame(df, store_map, product_map)
    print(f"Built {len(table):,} training rows with {len(FEATURE_COLUMNS)} features")

    # ---- time-based split --------------------------------------------------
    split_date = table["date"].max() - timedelta(days=args.valid_days)
    train = table[table["date"] <= split_date]
    valid = table[table["date"] > split_date]
    print(
        f"Train: {len(train):,} rows up to {split_date.date()} | "
        f"Validation: {len(valid):,} rows after it"
    )

    X_train = train[FEATURE_COLUMNS].to_numpy(dtype=float)
    y_train = train["target"].to_numpy(dtype=float)
    X_valid = valid[FEATURE_COLUMNS].to_numpy(dtype=float)
    y_valid = valid["target"].to_numpy(dtype=float)

    model, backend = make_model()
    print(f"Training backend: {backend}")
    model.fit(X_train, y_train)

    pred = np.clip(model.predict(X_valid), 0, None)

    # ---- baselines to prove the model is actually worth something ----------
    naive_last = valid["lag_1"].to_numpy(dtype=float)          # yesterday's sales
    naive_week = valid["lag_7"].to_numpy(dtype=float)          # same weekday last week
    mean_7 = valid["roll_mean_7"].to_numpy(dtype=float)        # 7-day moving average

    results = {
        "model": {"mae": mae(y_valid, pred), "rmse": rmse(y_valid, pred), "smape": smape(y_valid, pred)},
        "naive_yesterday": {"mae": mae(y_valid, naive_last), "rmse": rmse(y_valid, naive_last), "smape": smape(y_valid, naive_last)},
        "naive_last_week": {"mae": mae(y_valid, naive_week), "rmse": rmse(y_valid, naive_week), "smape": smape(y_valid, naive_week)},
        "moving_average_7": {"mae": mae(y_valid, mean_7), "rmse": rmse(y_valid, mean_7), "smape": smape(y_valid, mean_7)},
    }

    print("\nValidation results (lower is better)")
    print(f"{'method':<20}{'MAE':>10}{'RMSE':>10}{'sMAPE %':>10}")
    for name, m in results.items():
        print(f"{name:<20}{m['mae']:>10.3f}{m['rmse']:>10.3f}{m['smape']:>10.2f}")

    improvement = 100 * (1 - results["model"]["mae"] / results["moving_average_7"]["mae"])
    print(f"\nMAE improvement over the 7-day moving average: {improvement:.1f}%")

    # ---- persist -----------------------------------------------------------
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model": model,
            "backend": backend,
            "feature_columns": FEATURE_COLUMNS,
            "categorical_columns": CATEGORICAL_COLUMNS,
            "store_map": store_map,
            "product_map": product_map,
        },
        model_path,
    )

    meta = {
        "backend": backend,
        "trained_rows": int(len(train)),
        "validation_rows": int(len(valid)),
        "validation_split_date": str(split_date.date()),
        "metrics": results,
        "improvement_over_ma7_pct": round(improvement, 2),
        "feature_importance": feature_importances(model, backend),
        "feature_columns": FEATURE_COLUMNS,
    }
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    print(f"\nSaved model    -> {model_path}")
    print(f"Saved metadata -> {meta_path}")

    top = sorted(meta["feature_importance"].items(), key=lambda kv: kv[1], reverse=True)[:6]
    if backend == "lightgbm":
        print("\nTop features driving the forecast:")
        for name, value in top:
            print(f"  {name:<15}{value:.3f}")


if __name__ == "__main__":
    main()
