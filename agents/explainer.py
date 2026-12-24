"""
Explainability layer (XAI).

Every recommendation this system makes must be defensible to a store manager
who has never heard of gradient boosting. We produce explanations in three
complementary ways:

1. Reason codes      - a fixed vocabulary (ReasonCode enum) that says *why*
                       the rule fired. Machine-readable, auditable, testable.
2. Template sentences - each reason code is rendered into plain English using
                       the actual numbers that triggered it. No numbers are
                       invented: every value in the text comes from
                       ProductMetrics or the cost calculation.
3. Model attribution  - the forecaster's global feature importance is
                       summarised in one sentence so the manager knows what the
                       demand prediction is mostly driven by.

This is deliberately rule-based rather than LLM-generated: it is deterministic,
free to run, and cannot hallucinate a number that the system did not compute.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from common.schemas import ProductMetrics, ReasonCode, RiskLevel

# Human-friendly names for the model's internal feature names.
FEATURE_LABELS: Dict[str, str] = {
    "lag_1": "yesterday's sales",
    "lag_2": "sales two days ago",
    "lag_3": "sales three days ago",
    "lag_7": "sales on the same weekday last week",
    "lag_14": "sales two weeks ago",
    "roll_mean_7": "the 7-day average of sales",
    "roll_mean_14": "the 14-day average of sales",
    "roll_std_7": "how volatile recent sales have been",
    "roll_max_7": "the highest sales day in the last week",
    "dow": "the day of the week",
    "is_weekend": "whether it is a weekend",
    "day_of_month": "the day of the month",
    "month": "the month",
    "week_of_year": "the week of the year",
    "store_idx": "which store it is",
    "product_idx": "which product it is",
}

RISK_WORDS = {RiskLevel.HIGH: "high", RiskLevel.MEDIUM: "medium", RiskLevel.LOW: "low"}
RISK_RANK = {RiskLevel.LOW: 0, RiskLevel.MEDIUM: 1, RiskLevel.HIGH: 2}


class Explainer:
    """Builds the reason codes and English sentences attached to a decision."""

    def __init__(self, horizon_days: int, top_features: Optional[List[str]] = None):
        self.horizon = horizon_days
        self.top_features = top_features or []

    # ------------------------------------------------------------------ text
    def model_attribution_sentence(self) -> Optional[str]:
        """One sentence naming what the forecasting model relies on most."""
        if not self.top_features:
            return None
        labels = [FEATURE_LABELS.get(f, f) for f in self.top_features[:3]]
        if len(labels) == 1:
            joined = labels[0]
        else:
            joined = ", ".join(labels[:-1]) + " and " + labels[-1]
        return f"The demand forecast for this product is driven mainly by {joined}."

    def receiver_sentence(self, m: ProductMetrics) -> str:
        return (
            f"{m.store_name} is forecast to sell {m.forecast_horizon_total:.0f} units of "
            f"{m.product_name} in the next {self.horizon} days but holds only "
            f"{m.available} units ({m.days_of_cover:.1f} days of cover)."
        )

    def stockout_sentence(self, m: ProductMetrics) -> Optional[str]:
        if m.projected_stockout_day is None:
            return None
        return (
            f"At the current forecast it runs out on day {m.projected_stockout_day}, "
            f"losing about {m.expected_lost_units:.0f} units of demand over the horizon."
        )

    def donor_sentence(self, m: ProductMetrics) -> str:
        return (
            f"{m.store_name} holds {m.available} units against a forecast of "
            f"{m.forecast_horizon_total:.0f} units ({m.days_of_cover:.1f} days of cover), "
            f"which is {m.excess_qty:.0f} units more than it needs to stay safe."
        )

    def benefit_sentence(self, benefit: float, cost: float, currency: str = "INR") -> str:
        return (
            f"Expected saving from avoided stockouts is about {benefit:.0f} {currency} "
            f"against a transfer cost of {cost:.0f} {currency}, "
            f"a net gain of {benefit - cost:.0f} {currency}."
        )

    def risk_sentence(
        self,
        qty: int,
        receiver: ProductMetrics,
        risk_before: RiskLevel,
        risk_after: RiskLevel,
        cover_after: float,
    ) -> str:
        prefix = (
            f"Moving {qty} units raises cover at {receiver.store_name} from "
            f"{receiver.days_of_cover:.1f} to {cover_after:.1f} days"
        )
        before_rank = RISK_RANK[risk_before]
        after_rank = RISK_RANK[risk_after]
        if after_rank < before_rank:
            return (
                f"{prefix} and reduces stockout risk "
                f"from {RISK_WORDS[risk_before]} to {RISK_WORDS[risk_after]}."
            )
        if after_rank == before_rank:
            return f"{prefix}; stockout risk remains {RISK_WORDS[risk_after]}."
        return (
            f"{prefix}; stockout risk changes "
            f"from {RISK_WORDS[risk_before]} to {RISK_WORDS[risk_after]}."
        )

    def donor_safety_sentence(self, donor: ProductMetrics, cover_after: float) -> str:
        return (
            f"After the transfer {donor.store_name} still has {cover_after:.1f} days of cover, "
            f"so it is not put at risk."
        )

    def cap_sentence(self, requested: float, granted: int, cap: int) -> str:
        return (
            f"The requested {requested:.0f} units were capped at {granted} by the "
            f"per-transfer limit of {cap} units."
        )

    # ------------------------------------------------------------- assembly
    def explain_transfer(
        self,
        donor: ProductMetrics,
        receiver: ProductMetrics,
        qty: int,
        reason_codes: List[ReasonCode],
        benefit: float,
        cost: float,
        risk_before: RiskLevel,
        risk_after: RiskLevel,
        donor_cover_after: float,
        receiver_cover_after: float,
        requested_qty: Optional[float] = None,
        max_transfer_qty: Optional[int] = None,
        currency: str = "INR",
    ) -> List[str]:
        """Full explanation for one transfer, in reading order."""
        lines: List[str] = [self.receiver_sentence(receiver)]

        stockout = self.stockout_sentence(receiver)
        if stockout:
            lines.append(stockout)

        lines.append(self.donor_sentence(donor))
        lines.append(self.risk_sentence(qty, receiver, risk_before, risk_after, receiver_cover_after))
        lines.append(self.donor_safety_sentence(donor, donor_cover_after))
        lines.append(self.benefit_sentence(benefit, cost, currency))

        if (
            ReasonCode.QTY_CAPPED_BY_POLICY in reason_codes
            and requested_qty is not None
            and max_transfer_qty is not None
        ):
            lines.append(self.cap_sentence(requested_qty, qty, max_transfer_qty))

        attribution = self.model_attribution_sentence()
        if attribution:
            lines.append(attribution)

        return lines

    def headline(self, donor: ProductMetrics, receiver: ProductMetrics, qty: int) -> str:
        return (
            f"Move {qty} x {receiver.product_name} from {donor.store_name} "
            f"to {receiver.store_name}"
        )

    def unresolved_shortage(self, m: ProductMetrics) -> str:
        return (
            f"{m.product_name} at {m.store_name} is short by about {m.shortage_qty:.0f} units "
            f"({m.days_of_cover:.1f} days of cover) but no other store has spare stock - "
            f"raise a supplier order instead."
        )
