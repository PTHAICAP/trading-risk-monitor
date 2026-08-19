"""Rule-level tests.

Each rule is tested at three points: comfortably inside the limit, exactly at
it, and past it. Boundary behaviour is the whole product here -- a guard that
fires one tick late is a guard that does not work.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from risk_monitor import (
    AccountState,
    ClosedTrade,
    DailyAnchor,
    DailyResult,
    DrawdownMode,
    Position,
    RuleConfig,
    Severity,
    Side,
)
from risk_monitor.rules import (
    aggregate_risk_rule,
    consistency_rule,
    daily_loss_rule,
    loss_streak_rule,
    max_drawdown_rule,
    open_positions_rule,
    stop_loss_rule,
    total_volume_rule,
)

NOON = datetime(2026, 3, 10, 12, 0, tzinfo=timezone.utc)


def make_state(**kwargs) -> AccountState:
    defaults = dict(
        initial_balance=50_000.0,
        balance=50_000.0,
        equity=50_000.0,
        server_time=NOON,
    )
    defaults.update(kwargs)
    return AccountState(**defaults)


# --------------------------------------------------------------- daily loss


def test_daily_loss_is_measured_on_equity_not_balance():
    """A floating loss must register even though balance has not moved.

    This is the single most common way a home-made guard fails: it watches
    balance, sees no change, and reports a healthy account while the open
    position is already past the firm's daily limit.
    """
    cfg = RuleConfig(daily_loss_soft_pct=3.0, daily_loss_hard_pct=4.0)
    state = make_state(
        balance=50_000.0,
        equity=47_900.0,  # -4.2% floating, balance untouched
        day_start_balance=50_000.0,
    )
    result = daily_loss_rule(state, cfg)
    assert result.severity is Severity.HARD
    assert result.current_value == pytest.approx(2_100.0)


@pytest.mark.parametrize(
    "equity,expected",
    [
        (50_000.0, Severity.OK),
        (49_000.0, Severity.OK),      # -1,000, under 75% of the 1,500 soft limit
        (48_800.0, Severity.WARN),    # -1,200, past 75% of soft, short of soft
        (48_500.0, Severity.SOFT),    # -1,500, exactly the soft limit
        (48_000.0, Severity.HARD),    # -2,000, exactly the hard limit
        (47_000.0, Severity.HARD),
    ],
)
def test_daily_loss_escalation_ladder(equity, expected):
    cfg = RuleConfig(daily_loss_soft_pct=3.0, daily_loss_hard_pct=4.0)
    state = make_state(equity=equity, day_start_balance=50_000.0)
    assert daily_loss_rule(state, cfg).severity is expected


def test_daily_loss_fires_exactly_at_the_limit_not_after():
    """>= not >. One cent of tolerance is one breach."""
    cfg = RuleConfig(daily_loss_soft_pct=3.0, daily_loss_hard_pct=4.0)
    at_limit = make_state(equity=48_000.0, day_start_balance=50_000.0)
    just_inside = make_state(equity=48_000.01, day_start_balance=50_000.0)

    assert daily_loss_rule(at_limit, cfg).severity is Severity.HARD
    assert daily_loss_rule(just_inside, cfg).severity is not Severity.HARD


def test_max_balance_equity_anchor_is_stricter_not_looser():
    """The counter-intuitive consequence of The5ers' daily anchor.

    Carrying +1,000 of floating profit overnight lifts the anchor from 50,000
    to 51,000. The 4% budget grows by only 40 (2,000 -> 2,040), but the
    measured loss grows by the full 1,000. Same equity, same firm limit
    percentage, and the account is at 99% of its daily budget under The5ers
    versus 51% under FTMO.

    Traders read "max(balance, equity)" as generosity and size up accordingly.
    It is the opposite: unrealised overnight profit becomes the new reference
    and giving it back is charged as daily loss.
    """
    ftmo = RuleConfig(daily_loss_hard_pct=4.0, daily_anchor=DailyAnchor.BALANCE)
    the5ers = RuleConfig(
        daily_loss_hard_pct=4.0, daily_anchor=DailyAnchor.MAX_BALANCE_EQUITY
    )
    state = make_state(
        equity=48_990.0,
        day_start_balance=50_000.0,
        day_start_equity=51_000.0,
    )

    ftmo_result = daily_loss_rule(state, ftmo)
    the5ers_result = daily_loss_rule(state, the5ers)

    assert ftmo_result.limit_value == pytest.approx(2_000.0)
    assert the5ers_result.limit_value == pytest.approx(2_040.0)
    # The loss measured against the higher anchor is far larger.
    assert ftmo_result.current_value == pytest.approx(1_010.0)
    assert the5ers_result.current_value == pytest.approx(2_010.0)
    assert the5ers_result.usage > ftmo_result.usage
    assert the5ers_result.severity is Severity.SOFT
    assert ftmo_result.severity is Severity.OK


def test_daily_loss_anchors_to_now_on_first_observation():
    """With no stored anchor the day's loss is zero, not the whole balance."""
    cfg = RuleConfig()
    state = make_state(balance=48_000.0, equity=48_000.0, day_start_balance=None)
    assert daily_loss_rule(state, cfg).severity is Severity.OK


# ----------------------------------------------------------- max drawdown


def test_static_drawdown_floor_never_moves_with_profit():
    """Profit is a permanent cushion under a static floor."""
    cfg = RuleConfig(max_drawdown_pct=8.0, drawdown_mode=DrawdownMode.STATIC)
    state = make_state(equity=60_000.0, equity_high_water_mark=65_000.0)
    result = max_drawdown_rule(state, cfg)
    assert result.limit_value == pytest.approx(46_000.0)  # 50k * 0.92
    assert result.severity is Severity.OK


def test_trailing_drawdown_can_breach_while_still_in_profit():
    """The behaviour that surprises traders moving to a trailing firm.

    Equity peaked at 60,000, so the floor ratcheted to 55,200. Giving back to
    55,000 is still +10% on the initial balance -- and still a breach.
    """
    cfg = RuleConfig(max_drawdown_pct=8.0, drawdown_mode=DrawdownMode.TRAILING)
    state = make_state(equity=55_000.0, equity_high_water_mark=60_000.0)
    result = max_drawdown_rule(state, cfg)

    assert result.limit_value == pytest.approx(55_200.0)
    assert result.severity is Severity.HARD
    assert state.equity > state.initial_balance  # in profit, yet breached


def test_trailing_floor_ratchets_up_and_never_down():
    cfg = RuleConfig(max_drawdown_pct=8.0, drawdown_mode=DrawdownMode.TRAILING)
    peak = make_state(equity=58_000.0, equity_high_water_mark=58_000.0)
    after_giveback = make_state(equity=54_000.0, equity_high_water_mark=58_000.0)

    assert max_drawdown_rule(peak, cfg).limit_value == pytest.approx(53_360.0)
    assert max_drawdown_rule(after_giveback, cfg).limit_value == pytest.approx(53_360.0)


def test_high_water_mark_is_floored_at_initial_balance():
    """An account that only ever loses still measures against its start."""
    state = make_state(equity=40_000.0, equity_high_water_mark=None)
    assert state.hwm == 50_000.0


# ------------------------------------------------------------- consistency


def test_consistency_rule_is_disabled_by_default():
    assert consistency_rule(make_state(), RuleConfig()) is None


def test_consistency_flags_an_outlier_day():
    cfg = RuleConfig(use_consistency=True, consistency_pct=35.0)
    state = make_state(
        daily_results=(
            DailyResult(date(2026, 3, 2), 200.0),
            DailyResult(date(2026, 3, 3), 150.0),
            DailyResult(date(2026, 3, 4), 1_400.0),  # 80% of the total
        )
    )
    result = consistency_rule(state, cfg)
    assert result.severity is Severity.SOFT
    assert result.current_value == pytest.approx(0.8, abs=0.01)


def test_consistency_never_escalates_to_hard():
    """It defers a payout; it does not fail the account."""
    cfg = RuleConfig(use_consistency=True, consistency_pct=10.0)
    state = make_state(daily_results=(DailyResult(date(2026, 3, 4), 5_000.0),))
    assert consistency_rule(state, cfg).severity is not Severity.HARD


def test_consistency_ignores_losing_days_in_the_denominator():
    """Firms measure the best day against total *profit*, not net P&L."""
    cfg = RuleConfig(use_consistency=True, consistency_pct=50.0)
    state = make_state(
        daily_results=(
            DailyResult(date(2026, 3, 2), 600.0),
            DailyResult(date(2026, 3, 3), -400.0),
            DailyResult(date(2026, 3, 4), 400.0),
        )
    )
    result = consistency_rule(state, cfg)
    assert result.current_value == pytest.approx(0.6)  # 600 / 1000, not 600/600


# ---------------------------------------------------------------- exposure


def make_position(**kwargs) -> Position:
    defaults = dict(
        symbol="XAUUSD",
        side=Side.BUY,
        volume=0.5,
        entry_price=2_400.0,
        current_price=2_400.0,
        stop_loss=2_380.0,
        risk_amount=250.0,
    )
    defaults.update(kwargs)
    return Position(**defaults)


def test_open_positions_limit():
    cfg = RuleConfig(max_open_positions=3)
    state = make_state(positions=tuple(make_position() for _ in range(3)))
    assert open_positions_rule(state, cfg).severity is Severity.SOFT


def test_total_volume_limit():
    cfg = RuleConfig(max_total_volume=1.0)
    state = make_state(positions=(make_position(volume=0.6), make_position(volume=0.5)))
    assert total_volume_rule(state, cfg).severity is Severity.SOFT


def test_aggregate_risk_treats_correlated_positions_as_one_cluster():
    """Four 1% positions are a 4% cluster, not four independent bets."""
    cfg = RuleConfig(max_aggregate_risk_pct=3.0)
    state = make_state(positions=tuple(make_position(risk_amount=500.0) for _ in range(4)))
    result = aggregate_risk_rule(state, cfg)
    assert result.current_value == pytest.approx(2_000.0)
    assert result.limit_value == pytest.approx(1_500.0)
    assert result.severity is Severity.SOFT


def test_unknown_risk_is_not_counted_as_zero():
    """A position with no computable risk must not look free.

    It contributes nothing to the aggregate (we cannot invent a number) but
    the stop-loss rule flags it, so it can never pass silently.
    """
    cfg = RuleConfig()
    state = make_state(positions=(make_position(risk_amount=None, stop_loss=None),))
    assert aggregate_risk_rule(state, cfg).current_value == 0.0
    assert stop_loss_rule(state, cfg).severity is Severity.SOFT


def test_zero_stop_loss_counts_as_no_stop():
    """MetaTrader reports 'no stop' as 0.0, not None."""
    cfg = RuleConfig()
    state = make_state(positions=(make_position(stop_loss=0.0),))
    assert stop_loss_rule(state, cfg).severity is Severity.SOFT


# ------------------------------------------------------------- loss streak


def test_loss_streak_counts_backwards_from_the_most_recent_trade():
    cfg = RuleConfig(loss_streak_limit=3)
    base = datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)
    state = make_state(
        closed_trades=(
            ClosedTrade("XAUUSD", base, -100.0),
            ClosedTrade("XAUUSD", base + timedelta(hours=1), -80.0),
            ClosedTrade("XAUUSD", base + timedelta(hours=2), -60.0),
        )
    )
    assert loss_streak_rule(state, cfg).severity is Severity.SOFT


def test_a_win_resets_the_streak():
    cfg = RuleConfig(loss_streak_limit=3)
    base = datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc)
    state = make_state(
        closed_trades=(
            ClosedTrade("XAUUSD", base, -100.0),
            ClosedTrade("XAUUSD", base + timedelta(hours=1), -80.0),
            ClosedTrade("XAUUSD", base + timedelta(hours=2), 50.0),
            ClosedTrade("XAUUSD", base + timedelta(hours=3), -60.0),
        )
    )
    result = loss_streak_rule(state, cfg)
    assert result.current_value == 1.0
    assert result.severity is Severity.OK
