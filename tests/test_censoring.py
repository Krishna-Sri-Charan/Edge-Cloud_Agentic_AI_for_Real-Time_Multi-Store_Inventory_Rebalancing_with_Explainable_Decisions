"""Tests for censored demand correction (demand unconstraining)."""

from __future__ import annotations

from ml_models.censoring import censoring_rate, decensor_sales


def test_uncensored_data_is_left_alone() -> None:
    clean = [10.0] * 20
    assert decensor_sales(clean, [False] * 20, uplift=1.15) == clean


def test_censored_days_are_raised_and_uncensored_unchanged() -> None:
    with_stockout = [10.0] * 18 + [2.0, 0.0]
    flags = [False] * 18 + [True, True]
    fixed = decensor_sales(with_stockout, flags, uplift=1.15)

    assert fixed[-1] > with_stockout[-1]
    assert fixed[-2] > with_stockout[-2]
    assert fixed[:18] == with_stockout[:18]
    assert all(f >= o for f, o in zip(fixed, with_stockout))


def test_all_censored_input_is_left_alone() -> None:
    assert decensor_sales([3.0, 4.0], [True, True]) == [3.0, 4.0]


def test_no_flags_means_no_change_and_input_not_mutated() -> None:
    original = [5.0, 6.0]
    result = decensor_sales(original, None)
    assert result == original
    assert result is not original


def test_censoring_rate() -> None:
    assert censoring_rate([True, False, False, False]) == 0.25
    assert censoring_rate(None) == 0.0
    assert censoring_rate([]) == 0.0


def test_weekday_adjustment_respects_weekday_of_last() -> None:
    # 14 clean days where weekends (sat/sun = 5, 6) sell 20 and weekdays sell 10,
    # followed by a censored Saturday (weekday=5).
    pattern = [10.0, 10.0, 10.0, 10.0, 10.0, 20.0, 20.0]
    sales = pattern * 2 + [10.0, 10.0, 10.0, 10.0, 10.0, 3.0]
    flags = [False] * 19 + [True]
    fixed = decensor_sales(sales, flags, uplift=1.15, window=28, weekday_of_last=5)
    assert fixed[-1] > 18.0
