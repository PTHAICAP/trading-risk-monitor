"""Command-line interface.

    risk-monitor check --preset ftmo --balance 50000 --equity 47900
    risk-monitor limits --preset ftmo --balance 50000
    risk-monitor simulate --preset ftmo --days 30 --runs 2000
"""

from __future__ import annotations

import argparse
import json
import random
import sys
from datetime import datetime, timedelta, timezone

from .alerts import format_verdict
from .engine import RiskMonitor
from .firms import PRESETS, get_preset
from .models import RuleConfig


def _config_from_args(args) -> RuleConfig:
    overrides = {}
    if args.risk_per_trade is not None:
        overrides["risk_per_trade_pct"] = args.risk_per_trade
    return get_preset(args.preset).to_config(**overrides)


def cmd_check(args) -> int:
    """Evaluate a single snapshot."""
    config = _config_from_args(args)
    monitor = RiskMonitor(args.balance, config)

    day_start = args.day_start_balance if args.day_start_balance is not None else args.balance
    now = datetime.now(timezone.utc)

    # Seed the anchor with the supplied start-of-day figure, then evaluate.
    monitor.check(balance=day_start, equity=day_start, server_time=now - timedelta(hours=1))
    verdict = monitor.check(balance=args.balance, equity=args.equity, server_time=now)

    if args.json:
        print(json.dumps({
            "severity": verdict.severity.value,
            "can_open_new": verdict.can_open_new,
            "must_flatten": verdict.must_flatten,
            "violations": [
                {
                    "rule": v.rule,
                    "severity": v.severity.value,
                    "usage_pct": v.usage_pct,
                    "limit": v.limit_value,
                    "current": v.current_value,
                    "message": v.message,
                }
                for v in verdict.violations
            ],
        }, indent=2))
    else:
        print(format_verdict(verdict, f"{get_preset(args.preset).name} {args.balance:,.0f}"))

    return 2 if verdict.must_flatten else (1 if not verdict.can_open_new else 0)


def cmd_limits(args) -> int:
    """Print the firm limits next to the guard thresholds."""
    firm = get_preset(args.preset)
    config = firm.to_config()
    balance = args.balance

    rows = [
        ("Daily loss", f"{firm.daily_loss_pct}%", f"{config.daily_loss_hard_pct}%",
         f"{balance * config.daily_loss_hard_pct / 100:,.0f}"),
        ("Max drawdown", f"{firm.max_drawdown_pct}%", f"{config.max_drawdown_pct}%",
         f"{balance * (1 - config.max_drawdown_pct / 100):,.0f} floor"),
        ("Drawdown mode", firm.drawdown_mode.value, config.drawdown_mode.value, ""),
        ("Daily anchor", firm.daily_anchor.value, config.daily_anchor.value, ""),
        ("Consistency", f"{firm.consistency_pct or '-'}",
         f"{config.consistency_pct if config.use_consistency else '-'}", ""),
        ("Min trading days", str(firm.min_trading_days), "-", ""),
    ]

    print(f"{firm.name} -- account {balance:,.0f}\n")
    print(f"{'Rule':<18}{'Firm':<12}{'Guard':<12}{'Amount':<16}")
    print("-" * 58)
    for name, firm_value, guard_value, amount in rows:
        print(f"{name:<18}{firm_value:<12}{guard_value:<12}{amount:<16}")
    if firm.notes:
        print(f"\nNote: {firm.notes}")
    return 0


def cmd_simulate(args) -> int:
    """Monte Carlo: how often does the guard stop the account before the firm does?

    Deliberately simple -- i.i.d. daily returns, no autocorrelation, no fat
    tails. Real drawdowns cluster, so treat the survival rate here as an
    optimistic bound, not a forecast.
    """
    config = _config_from_args(args)
    firm = get_preset(args.preset)
    rng = random.Random(args.seed)

    guard_stops = 0
    firm_breaches = 0
    targets_hit = 0
    target = firm.profit_target_phase1_pct or 10.0

    for _ in range(args.runs):
        equity = args.balance
        monitor = RiskMonitor(args.balance, config)
        start = datetime(2026, 1, 5, tzinfo=timezone.utc)
        guard_stopped = False
        firm_breached = False

        for day in range(args.days):
            moment = start + timedelta(days=day)
            day_open = equity
            monitor.check(balance=day_open, equity=day_open, server_time=moment)
            hard_floor = args.balance * (1 - firm.max_drawdown_pct / 100)
            daily_floor = day_open * (1 - firm.daily_loss_pct / 100)
            locked_today = False

            # Intraday path in four steps so the guard sees the excursion, not
            # just the close. Checking only end-of-day would miss the exact
            # scenario the guard exists for.
            for step in range(4):
                if locked_today:
                    break  # session flattened and locked; equity is frozen

                equity *= 1 + rng.gauss(args.mu / 100 / 4, args.sigma / 100 / 2)

                # The firm evaluates the excursion itself. Once equity touches
                # the floor the account is gone, whatever the guard does next
                # -- so this check must come FIRST. Running it after the guard
                # would credit the guard with saves it never made.
                if equity <= hard_floor or equity <= daily_floor:
                    firm_breached = True
                    break

                verdict = monitor.check(
                    balance=day_open,
                    equity=equity,
                    server_time=moment + timedelta(hours=6 * step),
                )
                if verdict.must_flatten:
                    guard_stopped = True
                    locked_today = True  # flat for the rest of the session

            if firm_breached:
                break
            if equity >= args.balance * (1 + target / 100):
                targets_hit += 1
                break

        guard_stops += guard_stopped
        firm_breaches += firm_breached

    runs = args.runs
    print(f"{firm.name} -- {args.balance:,.0f}, {args.days} days, {runs:,} runs")
    print(f"daily drift {args.mu:+.2f}%, daily volatility {args.sigma:.2f}%\n")
    print(f"  Guard stopped the session : {guard_stops / runs * 100:6.2f}%")
    print(f"  Firm limit breached       : {firm_breaches / runs * 100:6.2f}%")
    print(f"  Profit target reached     : {targets_hit / runs * 100:6.2f}%")
    print(
        "\nThe guard is meant to stop far more often than the firm breaches. "
        "\nA breach rate near the guard rate means the buffer is too thin."
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="risk-monitor",
        description="Drawdown and prop-firm rule monitoring.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_common(p):
        p.add_argument("--preset", default="ftmo", choices=sorted(PRESETS))
        p.add_argument("--balance", type=float, default=50_000.0)
        p.add_argument("--risk-per-trade", type=float, default=None)

    check = sub.add_parser("check", help="evaluate one account snapshot")
    add_common(check)
    check.add_argument("--equity", type=float, required=True)
    check.add_argument("--day-start-balance", type=float, default=None)
    check.add_argument("--json", action="store_true")
    check.set_defaults(func=cmd_check)

    limits = sub.add_parser("limits", help="show firm limits vs guard thresholds")
    add_common(limits)
    limits.set_defaults(func=cmd_limits)

    sim = sub.add_parser("simulate", help="Monte Carlo the guard against the firm limits")
    add_common(sim)
    sim.add_argument("--days", type=int, default=30)
    sim.add_argument("--runs", type=int, default=2_000)
    sim.add_argument("--mu", type=float, default=0.10, help="daily drift, percent")
    sim.add_argument("--sigma", type=float, default=1.20, help="daily volatility, percent")
    sim.add_argument("--seed", type=int, default=7)
    sim.set_defaults(func=cmd_simulate)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
