#!/usr/bin/env python3
"""Generate the data behind the GitHub Pages demo.

The page is a player, not a second implementation: every frame it displays is
produced here by the real `RiskMonitor`. Re-implementing the rules in
JavaScript would let the demo drift from the library, and a demo that
disagrees with the code is worse than no demo.

    python docs/generate_demo.py
"""

from __future__ import annotations

import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from risk_monitor import (
    ClosedTrade,
    DailyResult,
    Position,
    RiskMonitor,
    Side,
    SymbolSpec,
    get_preset,
    position_size,
)

SEED = 20260319          # fixed so the demo is identical for every visitor
DAYS = 30
STEPS_PER_DAY = 8        # intraday marks, so the guard sees excursions
ACCOUNT = 50_000.0
SYMBOL = "XAUUSD"

XAUUSD = SymbolSpec(SYMBOL, value_per_point_per_lot=1.0, point=0.01)


def build_scenario(preset: str) -> dict:
    """Replay one challenge attempt through the real engine."""
    firm = get_preset(preset)
    config = firm.to_config(risk_per_trade_pct=0.75)
    monitor = RiskMonitor(ACCOUNT, config)
    rng = random.Random(SEED)

    equity = ACCOUNT
    balance = ACCOUNT
    start = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)

    frames: list[dict] = []
    closed: list[ClosedTrade] = []
    daily_results = []
    events: list[dict] = []
    locked_today = False
    day_open = equity

    for day in range(DAYS):
        day_start = start + timedelta(days=day)
        if day_start.weekday() >= 5:      # gold does not trade at the weekend
            continue

        day_open = equity
        balance = equity
        locked_today = False
        monitor.check(balance=balance, equity=equity, server_time=day_start,
                      closed_trades=tuple(closed), daily_results=tuple(daily_results))

        for step in range(STEPS_PER_DAY):
            moment = day_start + timedelta(hours=step * 3)

            if not locked_today:
                # A trending stretch mid-run, then a sharp drawdown, so the
                # demo shows the guard actually firing rather than a flat line.
                if day < 12:
                    drift, vol = 0.0016, 0.0045
                elif day < 18:
                    drift, vol = -0.0034, 0.0075
                else:
                    drift, vol = 0.0011, 0.0050
                equity *= 1 + rng.gauss(drift, vol)

            open_position = None
            if not locked_today and rng.random() < 0.35:
                stop_distance = rng.uniform(12.0, 24.0)
                volume = position_size(
                    equity=equity,
                    risk_pct=config.risk_per_trade_pct,
                    stop_distance_price=stop_distance,
                    spec=XAUUSD,
                )
                if volume > 0:
                    price = 2_400 + rng.uniform(-60, 60)
                    open_position = Position(
                        symbol=SYMBOL,
                        side=Side.BUY if rng.random() < 0.5 else Side.SELL,
                        volume=volume,
                        entry_price=round(price, 2),
                        current_price=round(price, 2),
                        stop_loss=round(price - stop_distance, 2),
                        risk_amount=round(volume * stop_distance / XAUUSD.point, 2),
                    )

            positions = (open_position,) if open_position else ()
            verdict = monitor.check(
                balance=balance,
                equity=round(equity, 2),
                server_time=moment,
                positions=positions,
                closed_trades=tuple(closed),
                daily_results=tuple(daily_results),
            )

            if verdict.must_flatten and not locked_today:
                locked_today = True
                events.append({
                    "t": len(frames),
                    "severity": "hard",
                    "text": verdict.worst().message if verdict.worst() else "Hard stop",
                })
            elif not verdict.can_open_new and verdict.severity.value == "soft":
                if not events or events[-1].get("t") != len(frames):
                    events.append({
                        "t": len(frames),
                        "severity": "soft",
                        "text": verdict.worst().message if verdict.worst() else "Soft stop",
                    })

            frames.append({
                "day": day + 1,
                "time": moment.strftime("%Y-%m-%d %H:%M"),
                "equity": round(equity, 2),
                "dayOpen": round(day_open, 2),
                "severity": verdict.severity.value,
                "canOpen": verdict.can_open_new,
                "mustFlatten": verdict.must_flatten,
                "positions": len(positions),
                "rules": [
                    {
                        "rule": v.rule,
                        "severity": v.severity.value,
                        "usage": round(min(v.usage, 1.5), 4),
                        "message": v.message,
                    }
                    for v in verdict.violations
                ],
            })

        realised = equity - day_open
        daily_results = [*daily_results,
                         DailyResult(day_start.date(), round(realised, 2))]
        closed.append(ClosedTrade(SYMBOL, day_start + timedelta(hours=20), round(realised, 2)))
        closed = closed[-20:]

    return {
        "preset": preset,
        "firmName": firm.name,
        "initialBalance": ACCOUNT,
        "firmDailyLossPct": firm.daily_loss_pct,
        "firmMaxDrawdownPct": firm.max_drawdown_pct,
        "guardDailyLossPct": config.daily_loss_hard_pct,
        "guardDailySoftPct": config.daily_loss_soft_pct,
        "guardMaxDrawdownPct": config.max_drawdown_pct,
        "drawdownMode": config.drawdown_mode.value,
        "staticFloor": round(ACCOUNT * (1 - config.max_drawdown_pct / 100), 2),
        "firmFloor": round(ACCOUNT * (1 - firm.max_drawdown_pct / 100), 2),
        "frames": frames,
        "events": events,
    }


def main() -> int:
    out = {
        "generatedBy": "docs/generate_demo.py",
        "seed": SEED,
        "note": "Simulated data. No live account, no broker connection, no real money.",
        "scenarios": {name: build_scenario(name) for name in ("ftmo", "trailing")},
    }
    target = Path(__file__).resolve().parent / "demo_data.json"
    target.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")

    for name, scenario in out["scenarios"].items():
        hard = sum(1 for e in scenario["events"] if e["severity"] == "hard")
        print(f"{name:9s} {len(scenario['frames']):4d} frames, "
              f"{len(scenario['events']):2d} events ({hard} hard stops)")
    print(f"-> {target} ({target.stat().st_size / 1024:.0f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
