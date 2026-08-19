"""Alert delivery.

Sinks are deliberately dumb: format a verdict, hand it to a transport, never
raise. An alert path that can throw will, at the worst possible moment, turn
a risk breach into an unhandled exception inside the trading loop.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import ClassVar

from .models import Severity, Verdict

logger = logging.getLogger("risk_monitor.alerts")

_ICONS = {
    Severity.OK: "OK",
    Severity.WARN: "WARN",
    Severity.SOFT: "SOFT-STOP",
    Severity.HARD: "HARD-STOP",
}


def format_verdict(verdict: Verdict, account_label: str = "account") -> str:
    """One-screen summary suitable for a chat message or a log line."""
    lines = [
        f"[{_ICONS[verdict.severity]}] {account_label} "
        f"@ {verdict.checked_at:%Y-%m-%d %H:%M:%S %Z}"
    ]
    for violation in sorted(
        verdict.violations, key=lambda v: (-v.severity.rank, -v.usage)
    ):
        if violation.severity is Severity.OK and violation.usage < 0.5:
            continue  # quiet rules stay quiet
        lines.append(
            f"  - {violation.rule}: {violation.usage_pct:.0f}% of limit "
            f"- {violation.message}"
        )
    if verdict.must_flatten:
        lines.append("  ACTION: close all positions and stop for the session.")
    elif not verdict.can_open_new:
        lines.append("  ACTION: no new positions; existing ones may run.")
    return "\n".join(lines)


class AlertSink(ABC):
    @abstractmethod
    def send(self, verdict: Verdict, account_label: str) -> None: ...


class ConsoleSink(AlertSink):
    def __init__(self, min_severity: Severity = Severity.WARN) -> None:
        self.min_severity = min_severity

    def send(self, verdict: Verdict, account_label: str = "account") -> None:
        if verdict.severity.rank < self.min_severity.rank:
            return
        print(format_verdict(verdict, account_label))


class LoggingSink(AlertSink):
    _LEVELS: ClassVar[dict[Severity, int]] = {
        Severity.OK: logging.DEBUG,
        Severity.WARN: logging.WARNING,
        Severity.SOFT: logging.WARNING,
        Severity.HARD: logging.ERROR,
    }

    def send(self, verdict: Verdict, account_label: str = "account") -> None:
        logger.log(
            self._LEVELS[verdict.severity], format_verdict(verdict, account_label)
        )


class WebhookSink(AlertSink):
    """POSTs a JSON body to a webhook (Telegram, Slack, Discord, anything).

    The URL is supplied by the caller and never read from this package -- no
    token belongs in source control.
    """

    def __init__(
        self,
        url: str,
        *,
        min_severity: Severity = Severity.SOFT,
        timeout: float = 10.0,
        field: str = "text",
    ) -> None:
        self.url = url
        self.min_severity = min_severity
        self.timeout = timeout
        self.field = field

    def send(self, verdict: Verdict, account_label: str = "account") -> None:
        if verdict.severity.rank < self.min_severity.rank:
            return
        payload = json.dumps({self.field: format_verdict(verdict, account_label)}).encode()
        request = urllib.request.Request(
            self.url, data=payload, headers={"Content-Type": "application/json"}
        )
        try:
            urllib.request.urlopen(request, timeout=self.timeout).close()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            # Never propagate: a dead webhook must not take the trading loop
            # down with it.
            logger.error("Alert delivery failed: %s", exc)


class AlertDispatcher:
    """Fans out to sinks, with de-duplication.

    Without throttling, a per-tick loop sends the same HARD-STOP message every
    second. Operators mute the channel, and the next real alert goes unread.
    """

    def __init__(
        self,
        sinks: list[AlertSink] | None = None,
        *,
        account_label: str = "account",
        repeat_after: timedelta = timedelta(minutes=15),
    ) -> None:
        self.sinks = sinks or [ConsoleSink()]
        self.account_label = account_label
        self.repeat_after = repeat_after
        self._last_sent: dict[tuple[str, str], datetime] = {}

    def dispatch(self, verdict: Verdict) -> bool:
        """Returns True if the alert was actually sent."""
        worst = verdict.worst()
        key = (verdict.severity.value, worst.rule if worst else "")
        now = verdict.checked_at

        previous = self._last_sent.get(key)
        if previous is not None and now - previous < self.repeat_after:
            return False

        self._last_sent[key] = now
        for sink in self.sinks:
            try:
                sink.send(verdict, self.account_label)
            except Exception as exc:
                logger.exception("Alert sink %s raised: %s", type(sink).__name__, exc)
        return True
