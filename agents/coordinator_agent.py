"""
Coordinator Agent - one for the whole chain, runs in the cloud.

It receives the summaries produced by every Store Agent and decides which
store-to-store transfers to recommend. The algorithm is deliberately simple
and inspectable, because a viva examiner (and a real store manager) must be
able to follow it line by line.

Algorithm, per product
----------------------
1. Split stores into RECEIVERS (status SHORTAGE) and DONORS (status EXCESS).
2. Sort receivers by urgency  - lowest days of cover first.
   Sort donors    by capacity - largest excess first.
3. Greedily match: for each receiver, take units from the best donor until the
   receiver reaches its target stock or donors run out.
4. Size the transfer:
       qty = min(receiver shortage, donor excess, max_transfer_qty)
   and drop it if it is smaller than min_transfer_qty.
5. Cost/benefit test - only recommend if it pays for itself:
       benefit = P(stockout) x stockout_penalty x units that actually get used
       cost    = fixed dispatch cost + per-unit cost x qty
       recommend only if benefit > cost
6. Ask the Explainer to attach reason codes and plain-English sentences.

Anything rejected is kept in `rejected` so the dashboard can show what the
system considered and chose *not* to do - that transparency is part of the
contribution.

Why greedy and not a linear program? Both are implemented - pass matcher="lp" -
and the difference is measured rather than assumed by
simulation/run_matcher_comparison.py: on an 8-store chain the LP saves about
0.9% of total cost, on a 14-store chain about 1.1%, at 1.5x to 3x the runtime.
On the 3-store demo chain they produce identical output, because with one donor
and one receiver per product greedy is optimal by construction.

Greedy stays the default because a store manager can re-derive any decision by
hand, which is worth more than 1% when the goal is a system people will trust.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple

from common.config import AppConfig
from common.schemas import (
    Alert,
    CoordinationResult,
    ProductMetrics,
    ReasonCode,
    RiskLevel,
    StockStatus,
    TransferRecommendation,
)
from agents.explainer import Explainer

# Probability that a shortage actually turns into lost sales, by risk level.
# Used to convert a risk flag into an expected rupee value.
STOCKOUT_PROBABILITY: Dict[RiskLevel, float] = {
    RiskLevel.HIGH: 0.85,
    RiskLevel.MEDIUM: 0.45,
    RiskLevel.LOW: 0.10,
}


class CoordinatorAgent:
    """Turns a set of store summaries into a ranked list of transfers."""

    def __init__(
        self,
        cfg: AppConfig,
        explainer: Optional[Explainer] = None,
        matcher: str = "greedy",
    ):
        if matcher not in ("greedy", "lp"):
            raise ValueError(f"matcher must be 'greedy' or 'lp', got {matcher!r}")
        self.matcher = matcher
        self.cfg = cfg
        self.policy = cfg.policy
        self.costs = cfg.costs
        self.currency = cfg.meta.get("currency", "INR")
        self.explainer = explainer or Explainer(self.policy.forecast_horizon_days)

    # ------------------------------------------------------------- utilities
    def _cover_after(self, m: ProductMetrics, delta: int) -> float:
        if m.avg_daily_demand <= 1e-6:
            return 999.0
        return round(max(0.0, m.available + delta) / m.avg_daily_demand, 2)

    def _risk_after(self, m: ProductMetrics, delta: int) -> RiskLevel:
        """Recompute risk with `delta` extra units, same formula as StoreAgent."""
        window = self.policy.transfer_lead_time_days + self.policy.min_days_of_cover
        required = m.avg_daily_demand * window + m.safety_stock
        if required <= 0:
            return RiskLevel.LOW
        ratio = max(0.0, m.available + delta) / required
        if ratio < 0.6:
            return RiskLevel.HIGH
        if ratio < 1.0:
            return RiskLevel.MEDIUM
        return RiskLevel.LOW

    def _transfer_cost(self, qty: int) -> float:
        return self.costs.transfer_fixed_cost + self.costs.transfer_cost_per_unit * qty

    def _expected_benefit(self, receiver: ProductMetrics, qty: int) -> float:
        """
        Value of the units that would otherwise have been lost sales.

        Units that merely rebuild the safety buffer are worth less than units
        that plug a forecast stockout, which is why we take the maximum of the
        two components rather than adding them.
        """
        prob = STOCKOUT_PROBABILITY[receiver.stockout_risk]
        units_saving_a_stockout = min(qty, max(receiver.expected_lost_units, 0.0))
        units_rebuilding_buffer = min(qty, max(receiver.shortage_qty, 0.0))

        direct = units_saving_a_stockout * self.costs.stockout_penalty_per_unit
        buffered = units_rebuilding_buffer * self.costs.stockout_penalty_per_unit * prob
        return max(direct, buffered)

    # ---------------------------------------------------------------- ranking
    @staticmethod
    def _split_roles(
        metrics: Sequence[ProductMetrics],
    ) -> Tuple[List[ProductMetrics], List[ProductMetrics]]:
        receivers = [m for m in metrics if m.status == StockStatus.SHORTAGE and m.shortage_qty > 0]
        donors = [m for m in metrics if m.status == StockStatus.EXCESS and m.excess_qty > 0]
        receivers.sort(key=lambda m: (m.days_of_cover, -m.expected_lost_units))
        donors.sort(key=lambda m: -m.excess_qty)
        return receivers, donors

    # ------------------------------------------------------------- candidates
    def _candidate_pairs(
        self,
        receivers: Sequence[ProductMetrics],
        donors: Sequence[ProductMetrics],
    ) -> List[Tuple[ProductMetrics, ProductMetrics, Optional[float]]]:
        """
        Propose (donor, receiver, cap) triples for one product, in the order they
        should be considered. `cap` is an optional upper bound on the quantity;
        None means "as much as the live budget allows".

        Everything downstream - the minimum size rule, the cost/benefit gate, the
        explanation - is identical whichever matcher produced the pairs, so the two
        strategies are compared on their allocation decisions alone.
        """
        if self.matcher == "lp":
            return self._plan_lp(receivers, donors)
        # Greedy: most urgent receiver first, largest donor first.
        return [(d, r, None) for r in receivers for d in donors]

    def _plan_lp(
        self,
        receivers: Sequence[ProductMetrics],
        donors: Sequence[ProductMetrics],
    ) -> List[Tuple[ProductMetrics, ProductMetrics, Optional[float]]]:
        """
        Solve the allocation as a transportation linear program.

        Variables : x[i][j] = units shipped from donor i to receiver j
        Objective : minimise   sum_ij (unit_cost - penalty * P_j) * x_ij
                    i.e. maximise the expected value of the units moved
        Subject to: sum_j x_ij <= donor i's spare stock
                    sum_i x_ij <= receiver j's shortage
                    0 <= x_ij <= max_transfer_qty

        This is an LP *relaxation* of the true problem. The real objective includes
        a fixed cost per dispatched lane, which is binary and would make it a mixed
        integer program. Rather than pretend otherwise, the fixed cost is applied
        afterwards by the same cost/benefit gate the greedy matcher uses, so lanes
        that cannot pay their dispatch cost are dropped either way. The LP therefore
        gives an upper bound on achievable value, which is exactly what we want when
        the question is "how much is the greedy heuristic leaving on the table?".
        """
        if not receivers or not donors:
            return []

        try:
            from scipy.optimize import linprog
        except ImportError:
            logging.getLogger("agents.coordinator").warning(
                "scipy not installed - falling back to greedy matching",
                extra={"event": "coordinator_lp_fallback"},
            )
            return [(d, r, None) for r in receivers for d in donors]

        n_d, n_r = len(donors), len(receivers)

        # Objective coefficients, flattened row-major over (donor, receiver).
        costs = []
        for donor in donors:
            for receiver in receivers:
                if donor.store_id == receiver.store_id:
                    costs.append(1e6)  # forbid self-transfer
                    continue
                value_per_unit = (
                    self.costs.stockout_penalty_per_unit
                    * STOCKOUT_PROBABILITY[receiver.stockout_risk]
                )
                costs.append(self.costs.transfer_cost_per_unit - value_per_unit)

        # Inequality constraints A_ub @ x <= b_ub
        rows, bounds = [], []
        for i in range(n_d):                                   # donor capacity
            row = [0.0] * (n_d * n_r)
            for j in range(n_r):
                row[i * n_r + j] = 1.0
            rows.append(row)
            bounds.append(float(donors[i].excess_qty))
        for j in range(n_r):                                   # receiver need
            row = [0.0] * (n_d * n_r)
            for i in range(n_d):
                row[i * n_r + j] = 1.0
            rows.append(row)
            bounds.append(float(receivers[j].shortage_qty))

        result = linprog(
            c=costs,
            A_ub=rows,
            b_ub=bounds,
            bounds=(0, float(self.policy.max_transfer_qty)),
            method="highs",
        )
        if not result.success:
            logging.getLogger("agents.coordinator").warning(
                "LP did not solve (%s) - using greedy matching",
                result.message,
                extra={"event": "coordinator_lp_fallback"},
            )
            return [(d, r, None) for r in receivers for d in donors]

        plan = []
        for i, donor in enumerate(donors):
            for j, receiver in enumerate(receivers):
                qty = float(result.x[i * n_r + j])
                if qty >= 1.0:
                    plan.append((donor, receiver, qty))
        plan.sort(key=lambda triple: -(triple[2] or 0))
        return plan

    # ------------------------------------------------------------------- main
    def coordinate(
        self,
        metrics: Sequence[ProductMetrics],
        sim_day: int = 0,
        as_of: Optional[date] = None,
    ) -> CoordinationResult:
        """Run one full coordination round over all stores and products."""
        transfers: List[TransferRecommendation] = []
        alerts: List[Alert] = []
        rejected: List[Dict[str, object]] = []

        by_product: Dict[str, List[ProductMetrics]] = {}
        for m in metrics:
            by_product.setdefault(m.product_id, []).append(m)

        for product_id, product_metrics in by_product.items():
            receivers, donors = self._split_roles(product_metrics)

            # Mutable budget of what each donor can still give away this round.
            budget: Dict[str, float] = {d.store_id: d.excess_qty for d in donors}
            donor_by_store = {d.store_id: d for d in donors}
            need: Dict[str, float] = {r.store_id: r.shortage_qty for r in receivers}
            served: Dict[str, int] = {r.store_id: 0 for r in receivers}

            for donor, receiver, cap in self._candidate_pairs(receivers, donors):
                if need[receiver.store_id] < 1 or budget[donor.store_id] < 1:
                    continue
                if donor.store_id == receiver.store_id:
                    continue

                requested = min(need[receiver.store_id], budget[donor.store_id])
                if cap is not None:
                    requested = min(requested, cap)
                qty = int(min(requested, self.policy.max_transfer_qty))

                codes: List[ReasonCode] = [
                    ReasonCode.RECEIVER_BELOW_MIN_COVER,
                    ReasonCode.DONOR_EXCESS_COVER,
                ]
                if qty < requested:
                    codes.append(ReasonCode.QTY_CAPPED_BY_POLICY)
                if receiver.projected_stockout_day is not None:
                    codes.append(ReasonCode.RECEIVER_PROJECTED_STOCKOUT)

                if qty < self.policy.min_transfer_qty:
                    rejected.append(
                        {
                            "product_id": product_id,
                            "from": donor.store_id,
                            "to": receiver.store_id,
                            "quantity": qty,
                            "reason": ReasonCode.BENEFIT_BELOW_COST.value,
                            "detail": (
                                f"Only {qty} units could be moved, below the minimum "
                                f"transfer size of {self.policy.min_transfer_qty}."
                            ),
                        }
                    )
                    continue

                # ---- cost / benefit gate --------------------------------
                benefit = self._expected_benefit(receiver, qty)
                cost = self._transfer_cost(qty)
                if benefit <= cost:
                    rejected.append(
                        {
                            "product_id": product_id,
                            "from": donor.store_id,
                            "to": receiver.store_id,
                            "quantity": qty,
                            "reason": ReasonCode.BENEFIT_BELOW_COST.value,
                            "detail": (
                                f"Expected saving {benefit:.0f} {self.currency} does not cover "
                                f"the transfer cost {cost:.0f} {self.currency}."
                            ),
                        }
                    )
                    continue

                codes.append(ReasonCode.TRANSFER_NET_BENEFIT_POSITIVE)

                # ---- what the move does to both sides -------------------
                already = served[receiver.store_id]
                risk_before = receiver.stockout_risk
                risk_after = self._risk_after(receiver, already + qty)
                receiver_cover_after = self._cover_after(receiver, already + qty)
                donor_cover_after = self._cover_after(donor, -int(d_given(donor, budget) + qty))

                if risk_after != risk_before:
                    codes.append(ReasonCode.RISK_REDUCED)
                if donor_cover_after >= self.policy.donor_keep_days_of_cover - 0.5:
                    codes.append(ReasonCode.DONOR_SAFE_AFTER_TRANSFER)

                explanation = self.explainer.explain_transfer(
                    donor=donor,
                    receiver=receiver,
                    qty=qty,
                    reason_codes=codes,
                    benefit=benefit,
                    cost=cost,
                    risk_before=risk_before,
                    risk_after=risk_after,
                    donor_cover_after=donor_cover_after,
                    receiver_cover_after=receiver_cover_after,
                    requested_qty=requested,
                    max_transfer_qty=self.policy.max_transfer_qty,
                    currency=self.currency,
                )

                transfers.append(
                    TransferRecommendation(
                        transfer_id=uuid.uuid4().hex[:10],
                        sim_day=sim_day,
                        from_store_id=donor.store_id,
                        from_store_name=donor.store_name,
                        to_store_id=receiver.store_id,
                        to_store_name=receiver.store_name,
                        product_id=product_id,
                        product_name=receiver.product_name,
                        quantity=qty,
                        reason_codes=codes,
                        explanation=explanation,
                        headline=self.explainer.headline(donor, receiver, qty),
                        expected_benefit=round(benefit, 2),
                        transfer_cost=round(cost, 2),
                        net_benefit=round(benefit - cost, 2),
                        risk_before=risk_before,
                        risk_after=risk_after,
                        donor_cover_before=donor.days_of_cover,
                        donor_cover_after=donor_cover_after,
                        receiver_cover_before=receiver.days_of_cover,
                        receiver_cover_after=receiver_cover_after,
                    )
                )

                budget[donor.store_id] -= qty
                need[receiver.store_id] -= qty
                served[receiver.store_id] += qty

            # Shortages we could not fix from within the network.
            for receiver in receivers:
                if need[receiver.store_id] >= self.policy.min_transfer_qty:
                    alerts.append(
                        Alert(
                            level="CRITICAL" if receiver.stockout_risk == RiskLevel.HIGH else "WARNING",
                            kind="UNRESOLVED_SHORTAGE",
                            store_id=receiver.store_id,
                            product_id=product_id,
                            message=self.explainer.unresolved_shortage(receiver),
                            days_of_cover=receiver.days_of_cover,
                        )
                    )

        alerts.extend(self._status_alerts(metrics))

        # Best value first - this is the order the dashboard shows.
        transfers.sort(key=lambda t: -t.net_benefit)

        return CoordinationResult(
            sim_day=sim_day,
            metrics=list(metrics),
            transfers=transfers,
            alerts=alerts,
            rejected=rejected,
        )

    # ------------------------------------------------------------- alerting
    def _status_alerts(self, metrics: Sequence[ProductMetrics]) -> List[Alert]:
        out: List[Alert] = []
        for m in metrics:
            if m.status == StockStatus.SHORTAGE:
                out.append(
                    Alert(
                        level="CRITICAL" if m.stockout_risk == RiskLevel.HIGH else "WARNING",
                        kind="SHORTAGE",
                        store_id=m.store_id,
                        product_id=m.product_id,
                        message=(
                            f"{m.product_name} at {m.store_name}: {m.available} units left, "
                            f"{m.days_of_cover:.1f} days of cover "
                            f"(forecast {m.avg_daily_demand:.1f} units/day)."
                        ),
                        days_of_cover=m.days_of_cover,
                    )
                )
            elif m.status == StockStatus.EXCESS:
                out.append(
                    Alert(
                        level="INFO",
                        kind="OVERSTOCK",
                        store_id=m.store_id,
                        product_id=m.product_id,
                        message=(
                            f"{m.product_name} at {m.store_name}: {m.available} units, "
                            f"{m.days_of_cover:.1f} days of cover, "
                            f"{m.excess_qty:.0f} units spare."
                        ),
                        days_of_cover=m.days_of_cover,
                    )
                )
        return out


def d_given(donor: ProductMetrics, budget: Dict[str, float]) -> float:
    """Units this donor has already committed in the current round."""
    return max(0.0, donor.excess_qty - budget.get(donor.store_id, donor.excess_qty))
