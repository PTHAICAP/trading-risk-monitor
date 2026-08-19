# trading-risk-monitor

Real-time drawdown tracking and prop-firm rule enforcement for trading accounts.

A funded-account guard that sits between a strategy and the broker: it answers
*may I open this position*, *should I stop for the day*, and *am I about to
breach* — before the firm answers those questions for you.

[![CI](https://github.com/pthaicapital/trading-risk-monitor/actions/workflows/ci.yml/badge.svg)](https://github.com/pthaicapital/trading-risk-monitor/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

**[Live demo →](https://pthaicapital.github.io/trading-risk-monitor/)** (replays a
simulated 30-day challenge; no login, no account required)

---

## Why this exists

Roughly **14%** of prop-firm challenge accounts pass, and about **7%** ever
reach a payout.<sup>[1]</sup> Most failures are not bad strategies — they are
risk-accounting mistakes that a deterministic guard catches:

| Failure mode | What the account owner saw | What actually happened |
|---|---|---|
| Guard watches **balance** | "Daily loss: 0" | Floating loss was already past the firm's 5% daily limit. Balance only moves on close. |
| Guard restarts mid-session | Fresh loss budget | Anchor re-derived from the already-reduced equity, handing back a full day's allowance. |
| Guard set **at** the firm limit | "Stopped exactly at 5%" | Slippage on the flattening fill landed the account past the line. |
| Trailing floor misread as static | "+10% on the account" | Floor had ratcheted to the equity peak; the give-back breached it while still in profit. |
| Five 1% positions | "1% risk each" | Correlated instruments stopped out together: a single 5% cluster. |

Every row above is a test in this repository.

<sup>[1]</sup> <sub>Industry pass/payout rates as reported by FPFX Technologies
across 300k+ accounts and 10 firms. Cited for context only.</sub>

---

## What it does

- **Equity-based accounting.** Every loss rule is evaluated on equity
  including floating P&L, because that is what firms breach accounts on.
- **Static and trailing drawdown**, with the high-water mark ratchet modelled
  explicitly.
- **Correct daily reset.** Server-time boundary, configurable reset hour, and
  a trading day that is not the calendar day.
- **Crash-safe continuity.** The daily anchor, high-water mark and session
  lock serialise to a dict; a restart mid-session does not reset the budget.
- **Session lock.** Once a hard breach fires, recovery does not unlock the
  account — the firm evaluates the low-water point, not the close.
- **Firm presets** (FTMO, The5ers, FundedNext, generic trailing) with safety
  buffers applied automatically.
- **Position sizing** — fixed-fractional, fractional Kelly, volatility
  targeting — with broker lot-step and minimum-volume handling.
- **Alerting** with de-duplication, and sinks that can never raise into the
  trading loop.
- **Zero runtime dependencies.** Standard library only.

---

## Install

```bash
pip install git+https://github.com/pthaicapital/trading-risk-monitor.git
```

Or clone for development:

```bash
git clone https://github.com/pthaicapital/trading-risk-monitor.git
cd trading-risk-monitor
pip install -e ".[dev]"
pytest
```

---

## Usage

```python
from datetime import datetime, timezone
from risk_monitor import RiskMonitor, Position, Side, get_preset

config = get_preset("ftmo").to_config(risk_per_trade_pct=0.75)
monitor = RiskMonitor(initial_balance=50_000, config=config)

verdict = monitor.check(
    balance=50_000,
    equity=48_400,
    server_time=datetime.now(timezone.utc),
    positions=[
        Position(
            symbol="XAUUSD", side=Side.BUY, volume=0.5,
            entry_price=2_400.0, current_price=2_388.0,
            stop_loss=2_380.0, risk_amount=500.0,
        )
    ],
)

if verdict.must_flatten:
    close_all_positions()
elif not verdict.can_open_new:
    skip_new_entries()

print(verdict.severity)                 # Severity.SOFT
print(verdict.worst().message)
```

Position sizing against remaining headroom:

```python
from risk_monitor import SymbolSpec, position_size

xauusd = SymbolSpec("XAUUSD", value_per_point_per_lot=1.0, point=0.01)

volume = position_size(
    equity=50_000,
    risk_pct=0.75,
    stop_distance_price=18.0,
    spec=xauusd,
    available_risk=900.0,   # what the aggregate-risk rule has left
)
# 0.0 means DO NOT TRADE - never "use the minimum lot"
```

### CLI

```bash
risk-monitor limits   --preset ftmo --balance 50000
risk-monitor check    --preset ftmo --balance 50000 --equity 47900 --json
risk-monitor simulate --preset ftmo --runs 5000 --days 30
```

`check` exits `0` clear, `1` no new positions, `2` flatten now — usable
directly as a shell gate in a cron-driven bot.

---

## What the buffer buys you

`simulate` runs a Monte Carlo of the guard against the firm's actual limits.
Same strategy parameters (+0.10% daily drift, 1.20% daily volatility, 30
days, 5,000 runs), two firms:

| | FTMO (10% static) | Generic (6% trailing) |
|---|---|---|
| Guard stopped the session | 10.4% | 68.2% |
| **Firm limit breached** | **2.4%** | **10.5%** |
| Profit target reached | 22.0% | 30.3% |

Two things this shows:

1. **A trailing floor is a different game.** Identical strategy, 4× the
   breach rate, and the guard has to intervene on two sessions in three.
   Sizing that is comfortable at a static firm is reckless at a trailing one.
2. **The guard is not a guarantee.** Residual breaches are gap-throughs — a
   single step that jumps past both the guard threshold and the firm floor
   before any check can run. No client-side guard can prevent those; only
   smaller size can.

Reproduce with `risk-monitor simulate --preset trailing --runs 5000`.

The model is deliberately simple — i.i.d. Gaussian daily returns, no
autocorrelation, no fat tails. Real drawdowns cluster, so these survival
rates are an **optimistic bound, not a forecast**.

---

## Firm presets

| Preset | Daily loss | Max drawdown | Mode | Daily anchor | Consistency |
|---|---|---|---|---|---|
| `ftmo` | 5% | 10% | static | previous balance | — |
| `the5ers` | 5% | 10% | static | max(balance, equity) | funded stage |
| `fundednext` | 5% | 10% | static | previous balance | 50% |
| `trailing` | 5% | 6% | trailing | previous balance | 40% |

Guard thresholds are placed **below** the published limits — 1pp under the
daily limit, 2pp under the drawdown limit — so the gap absorbs slippage,
spread widening and the delay between deciding to flatten and the broker
confirming it.

> Published rules as of 2026-08. Firms change terms without notice; re-read
> the current rulebook before funding an account.

### The `max(balance, equity)` anchor is stricter, not looser

The single least intuitive rule in the set, and it has its own test.

Carry +1,000 of floating profit overnight on a 50,000 account:

| | FTMO (balance anchor) | The5ers (max anchor) |
|---|---|---|
| Anchor | 50,000 | 51,000 |
| 4% budget | 2,000 | 2,040 |
| Loss measured at equity 48,990 | 1,010 | 2,010 |
| **Budget used** | **51%** | **99%** |

The budget grows by 40; the measured loss grows by 1,000. Unrealised
overnight profit becomes the new reference, and giving it back is charged as
daily loss.

---

## Testing

```bash
pytest --cov=src/risk_monitor --cov-report=term-missing
```

**92 tests, 91% branch coverage**, no network and no broker required.

Rules are pure functions of `(AccountState, RuleConfig)`, so every boundary is
tested at three points: inside the limit, exactly on it, and past it. A guard
that fires one tick late is a guard that does not work.

```
tests/test_rules.py             rule boundaries, anchors, drawdown modes
tests/test_engine.py            day rollover, restart persistence, session lock
tests/test_sizing.py            lot rounding, risk budget, Kelly caps
tests/test_firms_and_alerts.py  preset buffers, alert throttling, sink failure
tests/test_cli.py               exit-code contract, determinism, README claims
```

The trailing-vs-static comparison quoted above is itself asserted in
`test_cli.py::test_trailing_preset_breaches_more_often_than_static`, so the
README cannot silently drift away from what the code does.

---

## Design notes

**Rules are pure; state is explicit.** `RiskEngine.evaluate()` has no I/O and
no memory. Continuity lives in `SessionTracker`, which serialises to a dict.
That split is what makes it possible to replay five years of equity through
the same code path that runs live.

**Severity is a ladder, not a boolean.** `OK → WARN → SOFT → HARD`. `SOFT`
stops new entries but lets existing positions run, because force-closing a
managed position to satisfy a position-count limit realises a loss for no
risk reason.

**Zero-volume means do not trade.** `position_size()` returns `0.0` when the
stop is too tight to express at the broker's minimum lot without exceeding
the risk budget. Callers must never read that as "use the minimum".

**Unknown risk is never zero risk.** A position whose stop distance cannot be
resolved contributes nothing to the aggregate-risk total — and is flagged
separately by the stop-loss rule, so it can never pass silently.

**Alert sinks cannot raise.** A dead webhook must not turn a risk breach into
an unhandled exception inside the trading loop.

---

## Scope

This is a **risk layer**, not a trading system. It contains no signal
generation, no entry logic and no broker connection. Feed it account state
from wherever you get it — [mt5-python-bridge](https://github.com/pthaicapital/mt5-python-bridge)
does that for MetaTrader 5.

Not affiliated with, endorsed by, or connected to any proprietary trading
firm. Firm rules are reproduced from public documentation for interoperability
and may be out of date.

---

## License

MIT — see [LICENSE](LICENSE).
