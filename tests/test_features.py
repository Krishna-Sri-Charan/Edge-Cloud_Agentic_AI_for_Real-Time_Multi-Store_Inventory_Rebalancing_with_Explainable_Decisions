"""Tests for feature engineering shared between training and inference."""

from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from ml_models.features import (
    FEATURE_COLUMNS,
    MIN_HISTORY,
    build_feature_row,
    build_index_maps,
    build_training_frame,
)


def test_feature_row_width_matches_training() -> None:
    row = build_feature_row([5.0] * 20, date(2025, 3, 5), 0, 1)
    assert row.shape == (1, len(FEATURE_COLUMNS))


def test_feature_row_short_history_is_left_padded() -> None:
    row_short = build_feature_row([8.0], date(2025, 3, 5), 0, 0)
    row_full = build_feature_row([8.0] * MIN_HISTORY, date(2025, 3, 5), 0, 0)
    assert (row_short == row_full).all()


def test_feature_row_empty_history_defaults_to_zero() -> None:
    row = build_feature_row([], date(2025, 3, 5), 0, 0)
    assert row.shape == (1, len(FEATURE_COLUMNS))
    assert row[0, 0] == 0.0


def test_build_training_frame_no_leakage_and_matches_inference_row() -> None:
    start = date(2025, 1, 1)
    rows = [
        {
            "date": start + timedelta(days=i),
            "store_id": "S1",
            "product_id": "P01",
            "units_sold": float(i + 1),
        }
        for i in range(20)
    ]
    df = pd.DataFrame(rows)
    smap, pmap = build_index_maps(["S1"], ["P01"])
    table = build_training_frame(df, smap, pmap)

    assert not table.empty
    last_row = table.iloc[-1]
    target_day = last_row["date"].date()
    prior_sales = [float(i + 1) for i in range(19)]
    inf_row = build_feature_row(prior_sales, target_day, smap["S1"], pmap["P01"])

    train_vals = last_row[FEATURE_COLUMNS].to_numpy(dtype=float)
    assert pytest.approx(train_vals, rel=1e-6) == inf_row[0]


def test_build_training_frame_rejects_unknown_ids() -> None:
    df = pd.DataFrame(
        [
            {"date": date(2025, 1, i + 1), "store_id": "UNKNOWN", "product_id": "P01", "units_sold": 5}
            for i in range(16)
        ]
    )
    smap, pmap = build_index_maps(["S1"], ["P01"])
    with pytest.raises(ValueError, match="Unknown stores"):
        build_training_frame(df, smap, pmap)
