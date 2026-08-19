"""The risk engine and the daily-reset bookkeeping around it."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime

from .models import (
    AccountState,
    RuleConfig,
    Severity,
    Verdict,
    Violation,
    trading_day,
)
from .rules import ALL_RULES


class RiskEngine:
    """Evaluates every rule against a snapshot and aggregates the result.

    Stateless by design. All continuity -- the daily anchor, the high-water
    mark, the session lock -- lives in `SessionTracker`, so the engine itself
    can be called from anywhere, including a backtest replaying five years of
    equity in a loop.
    """

    def __init__(self, config: RuleConfig | None = None, rules=ALL_RULES) -> None:
        self.config = config or RuleConfig()
        self._rules = rules

    def evaluate(self, state: AccountState) -> Verdict:
        violations: list[Violation] = []
        for rule in self._rules:
            result = rule(state, self.config)
            if result is not None:
                violations.append(result)

        severity = Severity.OK
        for violation in violations:
            if violation.severity.rank > severity.rank:
                severity = violation.severity

        return Verdict(
            severity=severity,
            violations=tuple(violations),
            checked_at=state.server_time,
        )


@dataclass
class SessionTracker:
    """Carries state across snapshots and across process restarts.

    Two things must survive a restart or the guard silently loses its teeth:

    * the daily anchor -- restart mid-session and a naive engine re-anchors to
      the current, already-reduced equity, handing back a fresh loss budget;
    * the equity high-water mark -- without it a trailing-drawdown floor
      collapses back to the initial balance and stops protecting anything.

    `to_dict`/`from_dict` exist so the caller can persist this next to its own
    state file.
    """

    config: RuleConfig
    day: date | None = None
    day_start_balance: float | None = None
    day_start_equity: float | None = None
    equity_high_water_mark: float | None = None
    locked_until_day: date | None = None

    def observe(
        self,
        *,
        balance: float,
        equity: float,
        server_time: datetime,
    ) -> None:
        """Advance the tracker with a fresh reading from the terminal."""
        today = trading_day(server_time, self.config.daily_reset_hour)

        if self.day != today:
            self.day = today
            self.day_start_balance = balance
            self.day_start_equity = equity

        if self.equity_high_water_mark is None:
            self.equity_high_water_mark = equity
        else:
            self.equity_high_water_mark = max(self.equity_high_water_mark, equity)

    def lock_for_session(self, server_time: datetime) -> None:
        """Block trading until the next daily reset."""
        self.locked_until_day = trading_day(server_time, self.config.daily_reset_hour)

    def is_locked(self, server_time: datetime) -> bool:
        if self.locked_until_day is None:
            return False
        return trading_day(server_time, self.config.daily_reset_hour) <= self.locked_until_day

    def apply(self, state: AccountState) -> AccountState:
        """Attach the tracked continuity fields to a raw snapshot."""
        return replace(
            state,
            day_start_balance=self.day_start_balance,
            day_start_equity=self.day_start_equity,
            equity_high_water_mark=self.equity_high_water_mark,
        )

    def to_dict(self) -> dict:
        return {
            "day": self.day.isoformat() if self.day else None,
            "day_start_balance": self.day_start_balance,
            "day_start_equity": self.day_start_equity,
            "equity_high_water_mark": self.equity_high_water_mark,
            "locked_until_day": self.locked_until_day.isoformat()
            if self.locked_until_day
            else None,
        }

    @classmethod
    def from_dict(cls, config: RuleConfig, data: dict) -> SessionTracker:
        parse = lambda v: date.fromisoformat(v) if v else None  # noqa: E731
        return cls(
            config=config,
            day=parse(data.get("day")),
            day_start_balance=data.get("day_start_balance"),
            day_start_equity=data.get("day_start_equity"),
            equity_high_water_mark=data.get("equity_high_water_mark"),
            locked_until_day=parse(data.get("locked_until_day")),
        )


class RiskMonitor:
    """Convenience wrapper tying the tracker and the engine together.

    This is the object an execution bot holds. One call per tick:

        verdict = monitor.check(balance=..., equity=..., server_time=...,
                                positions=..., closed_trades=...)
        if verdict.must_flatten:
            close_everything()
        elif not verdict.can_open_new:
            skip_new_entries()
    """

    def __init__(self, initial_balance: float, config: RuleConfig | None = None) -> None:
        self.config = config or RuleConfig()
        self.initial_balance = initial_balance
        self.engine = RiskEngine(self.config)
        self.tracker = SessionTracker(self.config)

    def check(
        self,
        *,
        balance: float,
        equity: float,
        server_time: datetime,
        positions=(),
        closed_trades=(),
        daily_results=(),
        trading_days: int = 0,
    ) -> Verdict:
        self.tracker.observe(balance=balance, equity=equity, server_time=server_time)

        state = AccountState(
            initial_balance=self.initial_balance,
            balance=balance,
            equity=equity,
            server_time=server_time,
            positions=tuple(positions),
            closed_trades=tuple(closed_trades),
            daily_results=tuple(daily_results),
            trading_days=trading_days,
        )
        verdict = self.engine.evaluate(self.tracker.apply(state))

        if verdict.must_flatten:
            self.tracker.lock_for_session(server_time)
        elif self.tracker.is_locked(server_time):
            # A hard stop earlier in the session outranks a currently clean
            # snapshot: equity recovering after the breach does not un-breach
            # the account.
            locked = Violation(
                rule="session_lock",
                severity=Severity.HARD,
                message="Session locked by an earlier hard breach; resets at the next daily rollover.",
                usage=1.0,
            )
            verdict = Verdict(
                severity=Severity.HARD,
                violations=(*verdict.violations, locked),
                checked_at=verdict.checked_at,
            )

        return verdict
