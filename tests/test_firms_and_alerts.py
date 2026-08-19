"""Firm presets and alert delivery."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from risk_monitor import (
    AlertDispatcher,
    DailyAnchor,
    DrawdownMode,
    RiskMonitor,
    Severity,
    Verdict,
    Violation,
    format_verdict,
    get_preset,
)
from risk_monitor.alerts import AlertSink
from risk_monitor.firms import PRESETS

UTC = timezone.utc


@pytest.mark.parametrize("name", sorted(PRESETS))
def test_every_preset_builds_a_valid_config(name):
    config = get_preset(name).to_config()
    assert config.daily_loss_hard_pct > 0
    assert config.daily_loss_soft_pct <= config.daily_loss_hard_pct


@pytest.mark.parametrize("name", sorted(PRESETS))
def test_guard_thresholds_sit_below_the_firm_limits(name):
    """The buffer is the entire point of the preset layer.

    A guard set exactly at the published limit offers no protection: slippage
    on the closing fill lands the account past the line.
    """
    firm = get_preset(name)
    config = firm.to_config()
    assert config.daily_loss_hard_pct < firm.daily_loss_pct
    assert config.max_drawdown_pct < firm.max_drawdown_pct


def test_ftmo_preset_matches_published_rules():
    ftmo = get_preset("ftmo")
    assert ftmo.daily_loss_pct == 5.0
    assert ftmo.max_drawdown_pct == 10.0
    assert ftmo.drawdown_mode is DrawdownMode.STATIC
    assert ftmo.daily_anchor is DailyAnchor.BALANCE
    assert ftmo.consistency_pct is None

    config = ftmo.to_config()
    assert config.daily_loss_hard_pct == 4.0     # 5% - 1pp buffer
    assert config.max_drawdown_pct == 8.0        # 10% - 2pp buffer
    assert config.use_consistency is False


def test_the5ers_uses_the_more_generous_daily_anchor():
    assert get_preset("the5ers").daily_anchor is DailyAnchor.MAX_BALANCE_EQUITY


def test_fundednext_enables_the_consistency_rule():
    config = get_preset("fundednext").to_config()
    assert config.use_consistency is True
    assert config.consistency_pct == 45.0        # 50% - 5pp buffer


def test_trailing_preset_selects_trailing_mode():
    assert get_preset("trailing").to_config().drawdown_mode is DrawdownMode.TRAILING


def test_preset_lookup_is_forgiving_about_formatting():
    assert get_preset("FTMO") is get_preset("ftmo")
    assert get_preset("The5ers") is get_preset("the5ers")


def test_unknown_preset_names_the_available_ones():
    with pytest.raises(KeyError, match="ftmo"):
        get_preset("not-a-firm")


def test_overrides_reach_the_config():
    config = get_preset("ftmo").to_config(risk_per_trade_pct=0.5, max_open_positions=2)
    assert config.risk_per_trade_pct == 0.5
    assert config.max_open_positions == 2


# ----------------------------------------------------------------- alerts


class RecordingSink(AlertSink):
    def __init__(self) -> None:
        self.messages: list[str] = []

    def send(self, verdict, account_label="account"):
        self.messages.append(format_verdict(verdict, account_label))


class ExplodingSink(AlertSink):
    def send(self, verdict, account_label="account"):
        raise RuntimeError("transport is down")


def make_verdict(severity=Severity.HARD, rule="daily_loss") -> Verdict:
    return Verdict(
        severity=severity,
        violations=(Violation(rule=rule, severity=severity, message="test", usage=1.0),),
        checked_at=datetime(2026, 3, 10, 12, tzinfo=UTC),
    )


def test_hard_verdict_spells_out_the_action():
    text = format_verdict(make_verdict())
    assert "HARD-STOP" in text
    assert "close all positions" in text


def test_duplicate_alerts_are_throttled():
    """Per-tick loops would otherwise send the same alert every second."""
    sink = RecordingSink()
    dispatcher = AlertDispatcher([sink], repeat_after=timedelta(minutes=15))

    assert dispatcher.dispatch(make_verdict()) is True
    assert dispatcher.dispatch(make_verdict()) is False
    assert len(sink.messages) == 1


def test_a_different_rule_is_not_throttled():
    sink = RecordingSink()
    dispatcher = AlertDispatcher([sink])
    dispatcher.dispatch(make_verdict(rule="daily_loss"))
    assert dispatcher.dispatch(make_verdict(rule="max_drawdown")) is True
    assert len(sink.messages) == 2


def test_throttle_expires():
    sink = RecordingSink()
    dispatcher = AlertDispatcher([sink], repeat_after=timedelta(minutes=15))
    dispatcher.dispatch(make_verdict())

    later = Verdict(
        severity=Severity.HARD,
        violations=make_verdict().violations,
        checked_at=datetime(2026, 3, 10, 12, 30, tzinfo=UTC),
    )
    assert dispatcher.dispatch(later) is True


def test_a_failing_sink_cannot_break_the_loop():
    """A dead webhook must not turn a risk breach into a crash."""
    good = RecordingSink()
    dispatcher = AlertDispatcher([ExplodingSink(), good])
    dispatcher.dispatch(make_verdict())
    assert len(good.messages) == 1


def test_monitor_and_dispatcher_wire_together():
    monitor = RiskMonitor(50_000.0, get_preset("ftmo").to_config())
    sink = RecordingSink()
    dispatcher = AlertDispatcher([sink], account_label="FTMO-50k")

    monitor.check(balance=50_000, equity=50_000,
                  server_time=datetime(2026, 3, 10, 8, tzinfo=UTC))
    verdict = monitor.check(balance=50_000, equity=47_900,
                            server_time=datetime(2026, 3, 10, 12, tzinfo=UTC))
    dispatcher.dispatch(verdict)

    assert verdict.must_flatten
    assert "FTMO-50k" in sink.messages[0]
