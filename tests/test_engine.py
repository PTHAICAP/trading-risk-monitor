"""Engine, session tracking and daily-boundary tests.

The rules are pure; the interesting failures live in the state that has to
survive between calls -- day rollover, restart, and the session lock.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from risk_monitor import (
    AccountState,
    DrawdownMode,
    RiskEngine,
    RiskMonitor,
    RuleConfig,
    SessionTracker,
    Severity,
    trading_day,
)

UTC = timezone.utc


def test_verdict_takes_the_worst_severity_across_rules():
    cfg = RuleConfig(daily_loss_hard_pct=4.0, max_open_positions=10)
    engine = RiskEngine(cfg)
    state = AccountState(
        initial_balance=50_000.0,
        balance=50_000.0,
        equity=47_000.0,
        server_time=datetime(2026, 3, 10, 12, tzinfo=UTC),
        day_start_balance=50_000.0,
    )
    verdict = engine.evaluate(state)
    assert verdict.severity is Severity.HARD
    assert verdict.must_flatten
    assert not verdict.can_open_new
    assert verdict.worst().rule == "daily_loss"


def test_can_open_new_is_false_at_soft_but_flatten_is_not():
    """Soft stop means stop adding, not liquidate."""
    cfg = RuleConfig(daily_loss_soft_pct=3.0, daily_loss_hard_pct=4.0)
    engine = RiskEngine(cfg)
    state = AccountState(
        initial_balance=50_000.0,
        balance=50_000.0,
        equity=48_400.0,  # -3.2%: past soft, short of hard
        server_time=datetime(2026, 3, 10, 12, tzinfo=UTC),
        day_start_balance=50_000.0,
    )
    verdict = engine.evaluate(state)
    assert verdict.severity is Severity.SOFT
    assert not verdict.can_open_new
    assert not verdict.must_flatten


# --------------------------------------------------------- daily boundary


@pytest.mark.parametrize(
    "moment,reset_hour,expected",
    [
        (datetime(2026, 3, 10, 23, 59, tzinfo=UTC), 0, date(2026, 3, 10)),
        (datetime(2026, 3, 11, 0, 1, tzinfo=UTC), 0, date(2026, 3, 11)),
        # With a 22:00 reset, 23:00 already belongs to the next trading day.
        (datetime(2026, 3, 10, 21, 59, tzinfo=UTC), 22, date(2026, 3, 9)),
        (datetime(2026, 3, 10, 22, 0, tzinfo=UTC), 22, date(2026, 3, 10)),
    ],
)
def test_trading_day_mapping(moment, reset_hour, expected):
    assert trading_day(moment, reset_hour) == expected


def test_daily_anchor_resets_at_the_configured_hour_not_at_midnight():
    """On a 22:00-reset account the trading day and the calendar day diverge.

    A guard that re-anchors at local midnight hands back a full loss budget
    two hours into a session that is already losing.
    """
    cfg = RuleConfig(daily_reset_hour=22)
    tracker = SessionTracker(cfg)

    # 21:00 on the 10th is still the session that opened at 22:00 on the 9th.
    tracker.observe(balance=50_000, equity=50_000,
                    server_time=datetime(2026, 3, 10, 21, 0, tzinfo=UTC))
    assert tracker.day == date(2026, 3, 9)
    assert tracker.day_start_balance == 50_000

    # One minute before the reset: same session, anchor must not move.
    tracker.observe(balance=48_000, equity=48_000,
                    server_time=datetime(2026, 3, 10, 21, 59, tzinfo=UTC))
    assert tracker.day == date(2026, 3, 9)
    assert tracker.day_start_balance == 50_000

    # Crossing 22:00 opens the next trading day and re-anchors.
    tracker.observe(balance=48_000, equity=48_000,
                    server_time=datetime(2026, 3, 10, 22, 5, tzinfo=UTC))
    assert tracker.day == date(2026, 3, 10)
    assert tracker.day_start_balance == 48_000

    # 00:30 the following calendar day is the SAME trading session.
    tracker.observe(balance=47_000, equity=47_000,
                    server_time=datetime(2026, 3, 11, 0, 30, tzinfo=UTC))
    assert tracker.day == date(2026, 3, 10)
    assert tracker.day_start_balance == 48_000


def test_naive_timestamps_are_rejected():
    """Without a timezone the reset boundary is guesswork."""
    with pytest.raises(ValueError, match="timezone-aware"):
        AccountState(
            initial_balance=50_000.0,
            balance=50_000.0,
            equity=50_000.0,
            server_time=datetime(2026, 3, 10, 12),
        )


# ------------------------------------------------------------ persistence


def test_tracker_round_trips_through_a_dict():
    """Restart mid-session must not hand back a fresh loss budget."""
    cfg = RuleConfig()
    tracker = SessionTracker(cfg)
    tracker.observe(balance=50_000, equity=50_000,
                    server_time=datetime(2026, 3, 10, 8, tzinfo=UTC))
    tracker.observe(balance=50_000, equity=48_500,
                    server_time=datetime(2026, 3, 10, 14, tzinfo=UTC))

    restored = SessionTracker.from_dict(cfg, tracker.to_dict())

    assert restored.day_start_balance == 50_000
    assert restored.equity_high_water_mark == 50_000
    assert restored.day == date(2026, 3, 10)


def test_restart_without_persistence_would_reset_the_anchor():
    """Documents the failure mode the persistence exists to prevent."""
    cfg = RuleConfig()
    fresh = SessionTracker(cfg)
    fresh.observe(balance=50_000, equity=48_500,
                  server_time=datetime(2026, 3, 10, 14, tzinfo=UTC))
    # A brand-new tracker anchors to the already-reduced equity: the day now
    # looks flat and the full loss budget is available again.
    assert fresh.day_start_equity == 48_500


def test_high_water_mark_survives_a_restart():
    cfg = RuleConfig(drawdown_mode=DrawdownMode.TRAILING)
    tracker = SessionTracker(cfg)
    tracker.observe(balance=50_000, equity=58_000,
                    server_time=datetime(2026, 3, 10, 8, tzinfo=UTC))
    restored = SessionTracker.from_dict(cfg, tracker.to_dict())
    restored.observe(balance=50_000, equity=54_000,
                     server_time=datetime(2026, 3, 10, 9, tzinfo=UTC))
    assert restored.equity_high_water_mark == 58_000


# ----------------------------------------------------------- session lock


def test_hard_breach_locks_the_session_even_if_equity_recovers():
    """Recovering after a breach does not un-breach the account.

    The firm evaluates the low-water point, not the closing figure. A guard
    that unlocks on recovery lets the bot keep trading an account that is
    already failed.
    """
    monitor = RiskMonitor(50_000.0, RuleConfig(daily_loss_hard_pct=4.0))

    monitor.check(balance=50_000, equity=50_000,
                  server_time=datetime(2026, 3, 10, 8, tzinfo=UTC))
    breach = monitor.check(balance=50_000, equity=47_900,
                           server_time=datetime(2026, 3, 10, 12, tzinfo=UTC))
    assert breach.must_flatten

    recovered = monitor.check(balance=50_000, equity=49_800,
                              server_time=datetime(2026, 3, 10, 15, tzinfo=UTC))
    assert recovered.must_flatten
    assert any(v.rule == "session_lock" for v in recovered.violations)


def test_lock_clears_on_the_next_trading_day():
    monitor = RiskMonitor(50_000.0, RuleConfig(daily_loss_hard_pct=4.0))
    monitor.check(balance=50_000, equity=50_000,
                  server_time=datetime(2026, 3, 10, 8, tzinfo=UTC))
    monitor.check(balance=50_000, equity=47_900,
                  server_time=datetime(2026, 3, 10, 12, tzinfo=UTC))

    next_day = monitor.check(balance=47_900, equity=47_900,
                             server_time=datetime(2026, 3, 11, 8, tzinfo=UTC))
    assert not next_day.must_flatten
    assert next_day.can_open_new


def test_monitor_end_to_end_stays_ok_on_a_quiet_account():
    monitor = RiskMonitor(50_000.0)
    verdict = monitor.check(
        balance=50_000, equity=50_120,
        server_time=datetime(2026, 3, 10, 10, tzinfo=UTC),
    )
    assert verdict.severity is Severity.OK
    assert verdict.can_open_new
