"""Core value objects for the risk engine.

Everything here is immutable and free of I/O. The engine is a pure function of
`AccountState` plus `RuleConfig`, which is what makes the whole rule set
exhaustively unit-testable without a broker connection.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from enum import Enum


class Side(str, Enum):
    BUY = "buy"
    SELL = "sell"


class Severity(str, Enum):
    """How the engine wants the caller to react.

    OK       nothing to do
    WARN     approaching a limit; surface it but keep trading
    SOFT     stop opening new positions, let existing ones run
    HARD     close everything and lock the account for the session
    """

    OK = "ok"
    WARN = "warn"
    SOFT = "soft"
    HARD = "hard"

    @property
    def rank(self) -> int:
        return {"ok": 0, "warn": 1, "soft": 2, "hard": 3}[self.value]


class DrawdownMode(str, Enum):
    """How a firm anchors the maximum-drawdown floor.

    STATIC   floor is fixed at `initial_balance * (1 - limit)` and never moves.
             Used by FTMO and The5ers.
    TRAILING floor follows the equity high-water mark up, never down. Much
             tighter in practice: an unrealised spike raises the floor and the
             give-back that follows can breach it even while still in profit.
    """

    STATIC = "static"
    TRAILING = "trailing"


class DailyAnchor(str, Enum):
    """What yesterday's reference point is for the daily-loss rule.

    BALANCE       previous day's closing balance (FTMO).
    MAX_BAL_EQ    max(previous closing balance, previous closing equity)
                  (The5ers). Counter-intuitively this is the *stricter* of
                  the two: overnight floating profit raises the anchor, so
                  giving that profit back the next morning is charged against
                  the daily-loss budget.
    """

    BALANCE = "balance"
    MAX_BALANCE_EQUITY = "max_balance_equity"


@dataclass(frozen=True, slots=True)
class Position:
    """An open position as reported by the terminal."""

    symbol: str
    side: Side
    volume: float
    entry_price: float
    current_price: float
    stop_loss: float | None = None
    take_profit: float | None = None
    # Money risked if the stop is hit, in account currency. None means the
    # caller could not compute it -- treated as "unknown", never as zero.
    risk_amount: float | None = None
    unrealised_pnl: float = 0.0
    ticket: int | None = None

    @property
    def has_stop(self) -> bool:
        """A stop at 0.0 is MetaTrader's way of saying 'no stop'."""
        return self.stop_loss is not None and self.stop_loss > 0.0


@dataclass(frozen=True, slots=True)
class ClosedTrade:
    """A finished trade, used for streak, consistency and win-rate stats."""

    symbol: str
    closed_at: datetime
    profit: float
    # Result expressed in R multiples (profit / initial risk). Optional because
    # it needs the original stop distance, which some brokers do not retain.
    r_multiple: float | None = None

    @property
    def is_win(self) -> bool:
        return self.profit > 0


@dataclass(frozen=True, slots=True)
class DailyResult:
    """One trading day's realised outcome, needed by the consistency rule."""

    day: date
    profit: float


@dataclass(frozen=True, slots=True)
class AccountState:
    """A snapshot of the account at one instant.

    `equity` includes floating P&L. Every loss rule in this package is
    evaluated on equity, not balance -- prop firms breach accounts on
    intraday equity, so a balance-based guard reports "fine" right up until
    the account is already dead.
    """

    initial_balance: float
    balance: float
    equity: float
    server_time: datetime
    positions: tuple[Position, ...] = ()
    # Equity/balance at the previous daily reset, carried by the caller across
    # restarts. None on the very first run, in which case the engine anchors
    # to the current values.
    day_start_balance: float | None = None
    day_start_equity: float | None = None
    # Highest equity ever seen, needed for trailing drawdown.
    equity_high_water_mark: float | None = None
    closed_trades: tuple[ClosedTrade, ...] = ()
    daily_results: tuple[DailyResult, ...] = ()
    trading_days: int = 0

    def __post_init__(self) -> None:
        if self.initial_balance <= 0:
            raise ValueError("initial_balance must be positive")
        if self.server_time.tzinfo is None:
            raise ValueError(
                "server_time must be timezone-aware; a naive timestamp makes "
                "the daily reset boundary ambiguous"
            )

    @property
    def hwm(self) -> float:
        """Equity high-water mark, floored at the initial balance."""
        if self.equity_high_water_mark is None:
            return max(self.initial_balance, self.equity)
        return max(self.equity_high_water_mark, self.equity, self.initial_balance)

    @property
    def floating_pnl(self) -> float:
        return self.equity - self.balance

    @property
    def total_volume(self) -> float:
        return sum(p.volume for p in self.positions)

    @property
    def committed_risk(self) -> float:
        """Sum of money at risk across open positions.

        Positions with an unknown or missing stop contribute nothing here and
        are flagged separately by `StopLossRule`. Silently treating them as
        zero risk is exactly how an account dies with the dashboard green.
        """
        return sum(p.risk_amount for p in self.positions if p.risk_amount is not None)

    @property
    def positions_without_stop(self) -> tuple[Position, ...]:
        return tuple(p for p in self.positions if not p.has_stop)

    def with_equity(self, equity: float) -> AccountState:
        """Return a copy at a different equity -- convenient for simulation."""
        return replace(self, equity=equity)


@dataclass(frozen=True, slots=True)
class RuleConfig:
    """Guard thresholds.

    Set these BELOW the firm's published limits. The gap absorbs slippage, a
    gap through a stop, swap charges and the delay between the engine deciding
    to flatten and the broker confirming it. A guard set exactly at the firm
    limit provides no protection at all: by the time it triggers, the breach
    has already happened.
    """

    # --- per trade ---
    risk_per_trade_pct: float = 1.0

    # --- daily loss, measured on equity ---
    daily_loss_soft_pct: float = 3.0
    daily_loss_hard_pct: float = 4.0
    daily_anchor: DailyAnchor = DailyAnchor.BALANCE

    # --- maximum drawdown ---
    max_drawdown_pct: float = 8.0
    drawdown_mode: DrawdownMode = DrawdownMode.STATIC

    # --- consistency: no single day may exceed X% of cumulative profit ---
    use_consistency: bool = False
    consistency_pct: float = 35.0

    # --- exposure ---
    max_open_positions: int = 5
    max_total_volume: float = 5.0
    max_aggregate_risk_pct: float = 3.0

    # --- hygiene ---
    require_stop_loss: bool = True
    loss_streak_limit: int = 3

    # --- session ---
    # Hour of the server day at which the daily loss counter resets. Firms
    # publish this in their own server timezone, not the trader's.
    daily_reset_hour: int = 0
    warn_at_pct_of_limit: float = 75.0

    def __post_init__(self) -> None:
        if not 0 < self.daily_loss_soft_pct <= self.daily_loss_hard_pct:
            raise ValueError("daily_loss_soft_pct must be >0 and <= hard limit")
        if self.max_drawdown_pct <= 0:
            raise ValueError("max_drawdown_pct must be positive")
        if not 0 <= self.daily_reset_hour <= 23:
            raise ValueError("daily_reset_hour must be 0..23")
        if not 0 < self.warn_at_pct_of_limit < 100:
            raise ValueError("warn_at_pct_of_limit must be between 0 and 100")


@dataclass(frozen=True, slots=True)
class Violation:
    """One rule's finding."""

    rule: str
    severity: Severity
    message: str
    # 0.0 = untouched, 1.0 = exactly at the limit, >1.0 = breached.
    usage: float = 0.0
    limit_value: float | None = None
    current_value: float | None = None

    @property
    def usage_pct(self) -> float:
        return round(self.usage * 100, 2)


@dataclass(frozen=True, slots=True)
class Verdict:
    """Aggregate decision returned by the engine."""

    severity: Severity
    violations: tuple[Violation, ...]
    checked_at: datetime

    @property
    def can_open_new(self) -> bool:
        return self.severity.rank < Severity.SOFT.rank

    @property
    def must_flatten(self) -> bool:
        return self.severity is Severity.HARD

    @property
    def blocking(self) -> tuple[Violation, ...]:
        return tuple(v for v in self.violations if v.severity.rank >= Severity.SOFT.rank)

    def worst(self) -> Violation | None:
        if not self.violations:
            return None
        return max(self.violations, key=lambda v: (v.severity.rank, v.usage))


def trading_day(moment: datetime, reset_hour: int) -> date:
    """Map a server timestamp onto its trading day.

    With reset_hour=0 this is just the calendar date. With a non-zero reset
    hour, everything before the reset still belongs to the previous trading
    day -- getting this wrong resets the daily-loss counter early and hands
    back a full loss budget in the middle of a losing session.
    """
    if reset_hour == 0:
        return moment.date()
    return (moment - timedelta(hours=reset_hour)).date()


def next_reset(moment: datetime, reset_hour: int) -> datetime:
    """The next daily reset at or after `moment`, in the same timezone."""
    candidate = datetime.combine(
        moment.date(), time(hour=reset_hour), tzinfo=moment.tzinfo
    )
    if candidate <= moment:
        candidate += timedelta(days=1)
    return candidate
