"""
Demand unconstraining (censored demand correction).

The problem
-----------
A store records *sales*, not *demand*. On a day when the shelf ran empty, the two
are not the same: ten customers wanted the product, four bought it, six left. The
books show 4.

That single fact quietly breaks the forecast in the worst possible way. A stockout
depresses the recorded number, the model reads the low number as falling demand,
it forecasts even lower, the store looks well covered, no stock is sent, and it
stocks out again. The error is self-reinforcing and it fires exactly where accuracy
matters most - on the busiest lines at the busiest store.

The correction
--------------
Days on which the shelf ended empty are flagged as *censored*. On those days the
recorded figure is treated as a lower bound rather than the truth, and it is
replaced with an estimate:

    corrected = max(recorded, typical_demand x uplift)

where `typical_demand` is the mean of the *uncensored* days in the recent window,
adjusted for the day of the week, and `uplift` (>= 1.0) reflects that a day which
sold out was probably a busier-than-typical day to begin with.

This is the simple, defensible version of a technique retailers call demand
unconstraining. More elaborate methods exist - EM on a censored likelihood, or
survival models such as Kaplan-Meier - and are listed as future work. What matters
for this project is that the direction of the correction is always upward and
never applied to a day that did not run out, so it cannot invent demand on a
normal day.

Turn it off with `forecasting.decensor_enabled: false` in configs/config.yaml to
reproduce the uncorrected behaviour and see the difference for yourself.
"""

from __future__ import annotations

from typing import List, Optional, Sequence

import numpy as np


def decensor_sales(
    sales: Sequence[float],
    censored: Optional[Sequence[bool]] = None,
    uplift: float = 1.15,
    window: int = 28,
    weekday_of_last: Optional[int] = None,
) -> List[float]:
    """
    Return a corrected copy of `sales` with stockout days adjusted upward.

    Parameters
    ----------
    sales
        Units sold per day, oldest first, most recent last.
    censored
        Same length as `sales`; True where the shelf ended the day empty, so the
        recorded figure understates real demand. If None or all False the input
        is returned unchanged.
    uplift
        Multiplier applied to typical demand on a censored day. 1.0 assumes a
        stockout day was merely average; values slightly above 1 assume it was
        busier than average, which is usually why it sold out.
    window
        How many recent days to look at when working out "typical".
    weekday_of_last
        Weekday index (Monday = 0) of the LAST entry in `sales`. When supplied,
        the correction is adjusted by that day's weekday factor, so a censored
        Saturday is not filled in with a quiet Tuesday's level.

    Returns
    -------
    A new list. The input is never modified.
    """
    values = [float(x) for x in sales]
    if not values or censored is None:
        return values

    flags = [bool(c) for c in censored]
    if len(flags) < len(values):  # pad older, unknown days as uncensored
        flags = [False] * (len(values) - len(flags)) + flags
    flags = flags[-len(values):]

    if not any(flags):
        return values

    recent_idx = range(max(0, len(values) - window), len(values))
    clean = [values[i] for i in recent_idx if not flags[i]]
    if not clean:
        # Everything in the window is censored - we have no clean signal to lean
        # on, so leave the data alone rather than guess.
        return values

    typical = float(np.mean(clean))
    weekday_factors = _weekday_factors(values, flags, weekday_of_last, typical)

    corrected = list(values)
    for i in range(len(values)):
        if not flags[i]:
            continue
        factor = weekday_factors.get(_weekday_of(i, len(values), weekday_of_last), 1.0)
        estimate = typical * factor * uplift
        corrected[i] = round(max(values[i], estimate), 2)
    return corrected


def _weekday_of(index: int, length: int, weekday_of_last: Optional[int]) -> Optional[int]:
    if weekday_of_last is None:
        return None
    days_before_last = (length - 1) - index
    return (weekday_of_last - days_before_last) % 7


def _weekday_factors(
    values: Sequence[float],
    flags: Sequence[bool],
    weekday_of_last: Optional[int],
    typical: float,
) -> dict:
    """Average sales per weekday, relative to the overall mean, from clean days only."""
    if weekday_of_last is None or typical <= 0:
        return {}

    buckets: dict = {}
    for i, value in enumerate(values):
        if flags[i]:
            continue
        weekday = _weekday_of(i, len(values), weekday_of_last)
        buckets.setdefault(weekday, []).append(float(value))

    factors = {}
    for weekday, observations in buckets.items():
        if len(observations) >= 2:  # one observation is noise, not a pattern
            factors[weekday] = float(np.clip(np.mean(observations) / typical, 0.5, 2.0))
    return factors


def censoring_rate(censored: Optional[Sequence[bool]]) -> float:
    """Share of recent days that were censored - shown on the dashboard."""
    if not censored:
        return 0.0
    flags = list(censored)
    return round(sum(1 for c in flags if c) / len(flags), 3)
