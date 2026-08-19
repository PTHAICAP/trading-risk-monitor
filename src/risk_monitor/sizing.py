"""Position sizing.

Sizing and the rule engine are separate on purpose: the engine answers "may I
trade at all", this module answers "how large". Conflating them produces a
guard that quietly shrinks size instead of stopping, which is how accounts
bleed to death rather than stopping cleanly.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class SymbolSpec:
    """Contract specification, as reported by the terminal.

    `value_per_point_per_lot` is the money change per one point of price move
    per one lot, in account currency. For XAUUSD on a USD account with a
    0.01 point size this is typically 1.0; for EURUSD, 10.0 per pip.
    """

    symbol: str
    value_per_point_per_lot: float
    point: float
    min_volume: float = 0.01
    max_volume: float = 100.0
    volume_step: float = 0.01

    def normalise_volume(self, volume: float) -> float:
        """Round DOWN to the broker's volume step and clamp to the range.

        Rounding down matters: rounding to nearest can push the position one
        step above the intended risk, and the broker rejects anything that is
        not an exact multiple of the step.
        """
        if volume <= 0:
            return 0.0
        steps = math.floor(volume / self.volume_step + 1e-9)
        candidate = steps * self.volume_step
        candidate = round(candidate, 8)
        if candidate < self.min_volume:
            return 0.0
        return min(candidate, self.max_volume)


def risk_amount(equity: float, risk_pct: float) -> float:
    """Money to put at risk for a given percentage of equity."""
    if equity <= 0 or risk_pct <= 0:
        return 0.0
    return equity * risk_pct / 100


def position_size(
    *,
    equity: float,
    risk_pct: float,
    stop_distance_price: float,
    spec: SymbolSpec,
    available_risk: float | None = None,
) -> float:
    """Volume such that hitting the stop costs `risk_pct` of equity.

    `available_risk` caps the result by whatever headroom the aggregate-risk
    rule has left. Passing it in is what stops the fifth position from being
    sized as if it were the first.

    Returns 0.0 when the stop is too tight to express at the broker's minimum
    volume without exceeding the risk budget -- callers must treat 0.0 as
    "do not trade", never as "use the minimum".
    """
    if stop_distance_price <= 0 or spec.point <= 0:
        return 0.0

    budget = risk_amount(equity, risk_pct)
    if available_risk is not None:
        budget = min(budget, max(available_risk, 0.0))
    if budget <= 0:
        return 0.0

    stop_points = stop_distance_price / spec.point
    loss_per_lot = stop_points * spec.value_per_point_per_lot
    if loss_per_lot <= 0:
        return 0.0

    return spec.normalise_volume(budget / loss_per_lot)


def kelly_fraction(win_rate: float, reward_risk: float) -> float:
    """Full Kelly for a binary payoff.

        f* = W - (1 - W) / R

    Returns 0.0 for a non-positive edge. Full Kelly is far too aggressive for
    a drawdown-limited account -- its optimal path routinely includes 50%+
    drawdowns, which breaches every prop firm long before the edge pays off.
    Use `fractional_kelly`.
    """
    if not 0 < win_rate < 1 or reward_risk <= 0:
        return 0.0
    edge = win_rate - (1 - win_rate) / reward_risk
    return max(edge, 0.0)


def fractional_kelly(
    win_rate: float,
    reward_risk: float,
    fraction: float = 0.25,
    cap_pct: float = 2.0,
) -> float:
    """Kelly scaled down and capped, expressed as a percentage of equity.

    Two safeguards, both load-bearing:

    * `fraction` (quarter-Kelly by default) because Kelly assumes the win rate
      and payoff are known exactly. They are estimates from a finite sample,
      and overestimating either overbets in a way full Kelly cannot recover
      from.
    * `cap_pct` because a small sample can produce an absurd Kelly value --
      eight wins out of ten implies betting a third of the account.
    """
    return min(kelly_fraction(win_rate, reward_risk) * fraction * 100, cap_pct)


def volatility_target_size(
    *,
    equity: float,
    target_volatility_pct: float,
    realised_volatility_pct: float,
    spec: SymbolSpec,
    price: float,
    max_leverage: float = 10.0,
) -> float:
    """Size so the position's expected volatility matches a target.

    Used to keep risk stable when the instrument's own volatility changes:
    the same lot size on XAUUSD carries very different risk at 0.8% daily
    volatility than at 2.5%.
    """
    if realised_volatility_pct <= 0 or price <= 0 or equity <= 0:
        return 0.0
    scale = target_volatility_pct / realised_volatility_pct
    notional = min(equity * scale, equity * max_leverage)
    contract_value = price * spec.value_per_point_per_lot / spec.point
    if contract_value <= 0:
        return 0.0
    return spec.normalise_volume(notional / contract_value)
