"""Real-time drawdown and prop-firm rule monitoring for trading accounts.

    from datetime import datetime, timezone
    from risk_monitor import RiskMonitor, get_preset

    config = get_preset("ftmo").to_config()
    monitor = RiskMonitor(initial_balance=50_000, config=config)

    verdict = monitor.check(
        balance=50_000, equity=48_400,
        server_time=datetime.now(timezone.utc),
    )
    if verdict.must_flatten:
        ...
"""

from .alerts import AlertDispatcher, ConsoleSink, LoggingSink, WebhookSink, format_verdict
from .engine import RiskEngine, RiskMonitor, SessionTracker
from .firms import PRESETS, FirmRules, get_preset
from .models import (
    AccountState,
    ClosedTrade,
    DailyAnchor,
    DailyResult,
    DrawdownMode,
    Position,
    RuleConfig,
    Severity,
    Side,
    Verdict,
    Violation,
    trading_day,
)
from .sizing import (
    SymbolSpec,
    fractional_kelly,
    kelly_fraction,
    position_size,
    risk_amount,
    volatility_target_size,
)

__version__ = "0.1.0"

__all__ = [
    "PRESETS",
    "AccountState",
    "AlertDispatcher",
    "ClosedTrade",
    "ConsoleSink",
    "DailyAnchor",
    "DailyResult",
    "DrawdownMode",
    "FirmRules",
    "LoggingSink",
    "Position",
    "RiskEngine",
    "RiskMonitor",
    "RuleConfig",
    "SessionTracker",
    "Severity",
    "Side",
    "SymbolSpec",
    "Verdict",
    "Violation",
    "WebhookSink",
    "format_verdict",
    "fractional_kelly",
    "get_preset",
    "kelly_fraction",
    "position_size",
    "risk_amount",
    "trading_day",
    "volatility_target_size",
]
