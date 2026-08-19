"""Rule implementations.

Each rule is a pure function `(AccountState, RuleConfig) -> Violation | None`.
No I/O, no shared state, no ordering dependency between rules. Adding a rule
means adding a function and listing it in `ALL_RULES`.
"""

from __future__ import annotations

from .models import (
    AccountState,
    DailyAnchor,
    DrawdownMode,
    RuleConfig,
    Severity,
    Violation,
)


def _severity_from_usage(usage: float, cfg: RuleConfig, hard: Severity) -> Severity:
    """Escalate WARN -> hard as usage approaches 1.0."""
    if usage >= 1.0:
        return hard
    if usage >= cfg.warn_at_pct_of_limit / 100:
        return Severity.WARN
    return Severity.OK


def daily_loss_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """Loss since the daily reset, measured on equity.

    Two traps this avoids:

    1. Measuring on balance. Balance only moves when a position closes, so a
       floating loss deep enough to breach the firm's daily limit leaves a
       balance-based guard reporting zero loss.
    2. Anchoring to the wrong reference. FTMO uses the previous day's closing
       balance; The5ers uses max(closing balance, closing equity).

       The max() anchor is *stricter*, not looser, and this catches people
       out. Carry +1,000 of floating profit overnight on a 50,000 account and
       the anchor becomes 51,000: the 4% budget grows by only 40, while every
       point of that 1,000 given back the next morning is now counted as
       daily loss. Unrealised overnight profit is effectively locked in as
       the new reference, so giving it back costs daily-loss budget.
    """
    anchor = state.day_start_balance
    if cfg.daily_anchor is DailyAnchor.MAX_BALANCE_EQUITY:
        candidates = [v for v in (state.day_start_balance, state.day_start_equity) if v is not None]
        anchor = max(candidates) if candidates else None
    if anchor is None:
        # First observation of the day: anchor to now, so loss is zero.
        anchor = state.balance

    loss = anchor - state.equity
    if loss <= 0:
        return Violation(
            rule="daily_loss",
            severity=Severity.OK,
            message="No loss since the daily reset.",
            usage=0.0,
            limit_value=anchor * cfg.daily_loss_hard_pct / 100,
            current_value=0.0,
        )

    hard_limit = anchor * cfg.daily_loss_hard_pct / 100
    soft_limit = anchor * cfg.daily_loss_soft_pct / 100
    usage = loss / hard_limit if hard_limit > 0 else 0.0

    # The warning band sits below the SOFT stop, not below HARD. Measuring it
    # against HARD would make it unreachable whenever soft/hard >= warn_at
    # (the default 3%/4% split is exactly 75%), so the ladder would silently
    # skip WARN and jump straight from OK to SOFT.
    warn_limit = soft_limit * cfg.warn_at_pct_of_limit / 100

    if loss >= hard_limit:
        severity = Severity.HARD
        message = (
            f"Daily loss {loss:,.2f} reached the hard limit "
            f"{hard_limit:,.2f} ({cfg.daily_loss_hard_pct}% of {anchor:,.2f}). "
            "Flatten and lock for the session."
        )
    elif loss >= soft_limit:
        severity = Severity.SOFT
        message = (
            f"Daily loss {loss:,.2f} passed the soft limit {soft_limit:,.2f} "
            f"({cfg.daily_loss_soft_pct}%). No new positions."
        )
    elif loss >= warn_limit:
        severity = Severity.WARN
        message = (
            f"Daily loss {loss:,.2f} is approaching the soft limit "
            f"{soft_limit:,.2f}."
        )
    else:
        severity = Severity.OK
        message = f"Daily loss {loss:,.2f} of {hard_limit:,.2f} allowed."

    return Violation(
        rule="daily_loss",
        severity=severity,
        message=message,
        usage=usage,
        limit_value=hard_limit,
        current_value=loss,
    )


def max_drawdown_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """Distance to the drawdown floor.

    STATIC   floor = initial_balance * (1 - limit). Never moves, so profit is
             a permanent cushion.
    TRAILING floor = high_water_mark * (1 - limit). The floor ratchets up with
             every new equity peak and never comes back down, which is why a
             trailing account can breach while still up on the day: the peak
             was set on unrealised profit that has since been given back.
    """
    if cfg.drawdown_mode is DrawdownMode.TRAILING:
        reference = state.hwm
        label = "trailing (high-water mark)"
    else:
        reference = state.initial_balance
        label = "static (initial balance)"

    floor = reference * (1 - cfg.max_drawdown_pct / 100)
    allowed = reference - floor
    used = reference - state.equity
    usage = used / allowed if allowed > 0 else 0.0

    if state.equity <= floor:
        severity = Severity.HARD
        message = (
            f"Equity {state.equity:,.2f} is at or below the {label} floor "
            f"{floor:,.2f}. Account is in breach territory."
        )
    else:
        severity = _severity_from_usage(usage, cfg, Severity.HARD)
        message = (
            f"Equity {state.equity:,.2f}, {label} floor {floor:,.2f}, "
            f"{max(state.equity - floor, 0):,.2f} of headroom left."
        )

    return Violation(
        rule="max_drawdown",
        severity=severity,
        message=message,
        usage=max(usage, 0.0),
        limit_value=floor,
        current_value=state.equity,
    )


def consistency_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """No single day may account for more than X% of cumulative profit.

    Firms apply this at payout time, not during the challenge, so a breach
    here is not fatal -- it means the payout is deferred until later days
    dilute the outlier. Reported as WARN/SOFT, never HARD.
    """
    if not cfg.use_consistency:
        return None

    profitable = [d for d in state.daily_results if d.profit > 0]
    total_profit = sum(d.profit for d in profitable)
    if total_profit <= 0 or not profitable:
        return None

    best = max(profitable, key=lambda d: d.profit)
    share = best.profit / total_profit
    limit = cfg.consistency_pct / 100
    usage = share / limit if limit > 0 else 0.0

    if share > limit:
        severity = Severity.SOFT
        message = (
            f"Best day {best.day} contributed {share * 100:.1f}% of total profit, "
            f"above the {cfg.consistency_pct}% threshold. Payout will be held "
            "until further profitable days dilute it."
        )
    else:
        severity = _severity_from_usage(usage, cfg, Severity.SOFT)
        message = (
            f"Best day {best.day} is {share * 100:.1f}% of total profit "
            f"(threshold {cfg.consistency_pct}%)."
        )

    return Violation(
        rule="consistency",
        severity=severity,
        message=message,
        usage=usage,
        limit_value=limit,
        current_value=share,
    )


def open_positions_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    count = len(state.positions)
    usage = count / cfg.max_open_positions if cfg.max_open_positions > 0 else 0.0
    severity = Severity.SOFT if count >= cfg.max_open_positions else _severity_from_usage(
        usage, cfg, Severity.SOFT
    )
    return Violation(
        rule="open_positions",
        severity=severity,
        message=f"{count} open positions, limit {cfg.max_open_positions}.",
        usage=usage,
        limit_value=float(cfg.max_open_positions),
        current_value=float(count),
    )


def total_volume_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    volume = state.total_volume
    usage = volume / cfg.max_total_volume if cfg.max_total_volume > 0 else 0.0
    severity = Severity.SOFT if volume >= cfg.max_total_volume else _severity_from_usage(
        usage, cfg, Severity.SOFT
    )
    return Violation(
        rule="total_volume",
        severity=severity,
        message=f"{volume:.2f} lots open, limit {cfg.max_total_volume:.2f}.",
        usage=usage,
        limit_value=cfg.max_total_volume,
        current_value=volume,
    )


def aggregate_risk_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """Total money at risk if every open stop is hit simultaneously.

    Five positions each risking 1% is a 5% cluster, not five independent 1%
    bets -- correlated instruments (XAUUSD and silver, or a basket of USD
    pairs) routinely stop out together.
    """
    limit = state.initial_balance * cfg.max_aggregate_risk_pct / 100
    committed = state.committed_risk
    usage = committed / limit if limit > 0 else 0.0
    severity = Severity.SOFT if committed >= limit else _severity_from_usage(
        usage, cfg, Severity.SOFT
    )
    return Violation(
        rule="aggregate_risk",
        severity=severity,
        message=(
            f"{committed:,.2f} at risk across open positions, "
            f"limit {limit:,.2f} ({cfg.max_aggregate_risk_pct}%)."
        ),
        usage=usage,
        limit_value=limit,
        current_value=committed,
    )


def stop_loss_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """Flag positions carrying no stop.

    Deliberately SOFT rather than HARD: the fix is to attach a stop, and
    force-closing a position that is merely missing one can realise a loss
    the trader was about to manage out.
    """
    if not cfg.require_stop_loss:
        return None
    naked = state.positions_without_stop
    if not naked:
        return Violation(
            rule="stop_loss",
            severity=Severity.OK,
            message="Every open position has a stop.",
            usage=0.0,
        )
    symbols = ", ".join(sorted({p.symbol for p in naked}))
    return Violation(
        rule="stop_loss",
        severity=Severity.SOFT,
        message=f"{len(naked)} position(s) without a stop loss: {symbols}.",
        usage=1.0,
        current_value=float(len(naked)),
    )


def loss_streak_rule(state: AccountState, cfg: RuleConfig) -> Violation | None:
    """Consecutive losing trades, most recent first.

    A streak is evidence the current regime disagrees with the strategy. The
    engine pauses rather than kills: the account is still healthy, the edge
    is what is in question.
    """
    if cfg.loss_streak_limit <= 0:
        return None

    streak = 0
    for trade in sorted(state.closed_trades, key=lambda t: t.closed_at, reverse=True):
        if trade.is_win:
            break
        streak += 1

    usage = streak / cfg.loss_streak_limit
    severity = Severity.SOFT if streak >= cfg.loss_streak_limit else _severity_from_usage(
        usage, cfg, Severity.SOFT
    )
    return Violation(
        rule="loss_streak",
        severity=severity,
        message=f"{streak} consecutive losing trades, limit {cfg.loss_streak_limit}.",
        usage=usage,
        limit_value=float(cfg.loss_streak_limit),
        current_value=float(streak),
    )


ALL_RULES = (
    daily_loss_rule,
    max_drawdown_rule,
    consistency_rule,
    open_positions_rule,
    total_volume_rule,
    aggregate_risk_rule,
    stop_loss_rule,
    loss_streak_rule,
)
