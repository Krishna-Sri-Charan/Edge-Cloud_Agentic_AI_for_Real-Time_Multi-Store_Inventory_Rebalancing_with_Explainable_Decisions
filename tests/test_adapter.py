"""Tests for the real-data CSV adapter (load_and_map, quality_report, clean_frame)."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from simulation.adapt_dataset import clean_frame, load_and_map, quality_report


def test_real_data_adapter_quality_and_cleaning(tmp_path: Path) -> None:
    messy = pd.DataFrame(
        {
            "D": ["01/02/2024", "01/02/2024", "01/04/2024", "bad-date"],
            "St": [1, 1, 1, 1],
            "It": [9, 9, 9, 9],
            "U": [5, 3, -2, 7],
        }
    )
    csv_path = tmp_path / "external.csv"
    messy.to_csv(csv_path, index=False)

    mapped = load_and_map(csv_path, "D", "St", "It", "U")
    report = quality_report(mapped)
    assert report["unparseable_dates"] == 1
    assert report["duplicate_rows"] == 1
    assert report["negative_units"] == 1

    cleaned = clean_frame(mapped)
    assert int(cleaned.loc[cleaned["date"] == "2024-01-02", "units_sold"].sum()) == 8
    assert (cleaned["units_sold"] >= 0).all()
    assert len(cleaned) == 3
    assert isinstance(cleaned["store_id"].iloc[0], str)
    assert isinstance(cleaned["product_id"].iloc[0], str)
