"""CLI tests.

The CLI is part of the public interface: `check` is designed to be used as a
shell gate, so its exit codes are a contract, not a detail.
"""

from __future__ import annotations

import json

import pytest

from risk_monitor.cli import main


def test_limits_prints_firm_and_guard_side_by_side(capsys):
    assert main(["limits", "--preset", "ftmo", "--balance", "50000"]) == 0
    out = capsys.readouterr().out
    assert "FTMO" in out
    assert "5.0%" in out    # firm daily limit
    assert "4.0%" in out    # guard daily limit
    assert "46,000 floor" in out


@pytest.mark.parametrize(
    "equity,expected_code",
    [
        (50_000, 0),   # clear
        (48_400, 1),   # soft stop: no new positions
        (47_900, 2),   # hard stop: flatten
    ],
)
def test_check_exit_codes_are_a_shell_contract(equity, expected_code, capsys):
    code = main(["check", "--preset", "ftmo", "--balance", "50000",
                 "--equity", str(equity)])
    capsys.readouterr()
    assert code == expected_code


def test_check_json_output_is_parseable(capsys):
    main(["check", "--preset", "ftmo", "--balance", "50000",
          "--equity", "47900", "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert payload["severity"] == "hard"
    assert payload["must_flatten"] is True
    assert any(v["rule"] == "daily_loss" for v in payload["violations"])


def test_check_honours_an_explicit_day_start_balance(capsys):
    """Loss is measured from the start of the day, not from the initial deposit."""
    code = main(["check", "--preset", "ftmo", "--balance", "48000",
                 "--equity", "47900", "--day-start-balance", "48000"])
    capsys.readouterr()
    assert code == 0


def test_simulate_reports_all_three_rates(capsys):
    assert main(["simulate", "--preset", "ftmo", "--runs", "150",
                 "--days", "10", "--seed", "1"]) == 0
    out = capsys.readouterr().out
    assert "Guard stopped the session" in out
    assert "Firm limit breached" in out
    assert "Profit target reached" in out


def test_simulate_is_deterministic_for_a_given_seed(capsys):
    args = ["simulate", "--preset", "ftmo", "--runs", "120", "--days", "8", "--seed", "42"]
    main(args)
    first = capsys.readouterr().out
    main(args)
    assert capsys.readouterr().out == first


def test_trailing_preset_breaches_more_often_than_static(capsys):
    """The headline comparison in the README, asserted rather than asserted-at.

    Trailing floors ratchet with the equity peak, so the same return path
    breaches far more often. If this ever inverts, the README is wrong.
    """
    def breach_rate(preset: str) -> float:
        main(["simulate", "--preset", preset, "--runs", "400",
              "--days", "30", "--seed", "11"])
        for line in capsys.readouterr().out.splitlines():
            if "Firm limit breached" in line:
                return float(line.split(":")[1].strip().rstrip("%"))
        raise AssertionError("breach rate not found in output")

    assert breach_rate("trailing") > breach_rate("ftmo")


def test_unknown_preset_is_rejected_by_the_parser():
    with pytest.raises(SystemExit):
        main(["limits", "--preset", "not-a-firm"])
