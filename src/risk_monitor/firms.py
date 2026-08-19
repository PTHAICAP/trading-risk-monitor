"""Prop-firm presets.

Published rules as of 2026-08. Firms change terms without notice -- treat
these as starting points and re-read the current rulebook before funding an
account. `FirmRules.to_config()` deliberately places guard thresholds *below*
the firm limits; see `DEFAULT_BUFFER`.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import DailyAnchor, DrawdownMode, RuleConfig

# How far under the firm's limit the guard sits, in percentage points.
# 1.0pp under a 5% daily limit means the guard hard-stops at 4%.
#
# Why a buffer at all: between the engine deciding to flatten and the broker
# confirming the last fill there is slippage, spread widening and possibly a
# requote. A guard set exactly at the firm's limit converts every one of those
# into a breach.
DEFAULT_BUFFER_DAILY = 1.0
DEFAULT_BUFFER_DRAWDOWN = 2.0


@dataclass(frozen=True, slots=True)
class FirmRules:
    """A firm's published limits, before any safety buffer."""

    name: str
    daily_loss_pct: float
    max_drawdown_pct: float
    drawdown_mode: DrawdownMode
    daily_anchor: DailyAnchor
    min_trading_days: int
    profit_target_phase1_pct: float | None = None
    profit_target_phase2_pct: float | None = None
    consistency_pct: float | None = None
    allows_expert_advisors: bool = True
    notes: str = ""

    def to_config(
        self,
        *,
        daily_buffer: float = DEFAULT_BUFFER_DAILY,
        drawdown_buffer: float = DEFAULT_BUFFER_DRAWDOWN,
        risk_per_trade_pct: float = 1.0,
        **overrides,
    ) -> RuleConfig:
        """Build a guard config that stops short of the firm's limits."""
        hard_daily = max(self.daily_loss_pct - daily_buffer, 0.5)
        settings = dict(
            risk_per_trade_pct=risk_per_trade_pct,
            daily_loss_soft_pct=round(hard_daily * 0.75, 2),
            daily_loss_hard_pct=hard_daily,
            daily_anchor=self.daily_anchor,
            max_drawdown_pct=max(self.max_drawdown_pct - drawdown_buffer, 1.0),
            drawdown_mode=self.drawdown_mode,
            use_consistency=self.consistency_pct is not None,
            # Sit under the firm's consistency threshold by 5pp for the same
            # reason as the other buffers.
            consistency_pct=(self.consistency_pct - 5.0) if self.consistency_pct else 35.0,
        )
        settings.update(overrides)
        return RuleConfig(**settings)


FTMO = FirmRules(
    name="FTMO",
    daily_loss_pct=5.0,
    max_drawdown_pct=10.0,
    drawdown_mode=DrawdownMode.STATIC,
    daily_anchor=DailyAnchor.BALANCE,
    min_trading_days=4,
    profit_target_phase1_pct=10.0,
    profit_target_phase2_pct=5.0,
    consistency_pct=None,
    allows_expert_advisors=True,
    notes=(
        "Static drawdown anchored to the initial balance, and no consistency "
        "rule, which together make position sizing straightforward to model."
    ),
)

THE5ERS_HIGH_STAKES = FirmRules(
    name="The5ers (High Stakes)",
    daily_loss_pct=5.0,
    max_drawdown_pct=10.0,
    drawdown_mode=DrawdownMode.STATIC,
    daily_anchor=DailyAnchor.MAX_BALANCE_EQUITY,
    min_trading_days=3,
    profit_target_phase1_pct=8.0,
    profit_target_phase2_pct=5.0,
    consistency_pct=None,
    allows_expert_advisors=True,
    notes=(
        "Daily anchor is max(previous close balance, previous close equity). "
        "This is stricter than a balance anchor, not looser: overnight "
        "floating profit raises the reference, so giving it back the next "
        "morning consumes daily-loss budget. A consistency requirement "
        "applies at the funded stage."
    ),
)

FUNDEDNEXT_STELLAR = FirmRules(
    name="FundedNext (Stellar 2-Step)",
    daily_loss_pct=5.0,
    max_drawdown_pct=10.0,
    drawdown_mode=DrawdownMode.STATIC,
    daily_anchor=DailyAnchor.BALANCE,
    min_trading_days=5,
    profit_target_phase1_pct=8.0,
    profit_target_phase2_pct=5.0,
    consistency_pct=50.0,
    allows_expert_advisors=True,
    notes="Consistency requirement applies before the first payout.",
)

TRAILING_GENERIC = FirmRules(
    name="Generic trailing-drawdown firm",
    daily_loss_pct=5.0,
    max_drawdown_pct=6.0,
    drawdown_mode=DrawdownMode.TRAILING,
    daily_anchor=DailyAnchor.BALANCE,
    min_trading_days=5,
    profit_target_phase1_pct=8.0,
    consistency_pct=40.0,
    notes=(
        "Trailing floor tracks the equity high-water mark. Materially tighter "
        "than a static floor: an unrealised spike ratchets the floor up and "
        "the give-back afterwards can breach it while still in profit."
    ),
)

PRESETS: dict[str, FirmRules] = {
    "ftmo": FTMO,
    "the5ers": THE5ERS_HIGH_STAKES,
    "fundednext": FUNDEDNEXT_STELLAR,
    "trailing": TRAILING_GENERIC,
}


def get_preset(name: str) -> FirmRules:
    key = name.strip().lower().replace(" ", "").replace("-", "")
    if key not in PRESETS:
        raise KeyError(f"Unknown preset {name!r}. Available: {', '.join(sorted(PRESETS))}")
    return PRESETS[key]
