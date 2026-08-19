"""Position sizing tests."""

from __future__ import annotations

import pytest

from risk_monitor import (
    SymbolSpec,
    fractional_kelly,
    kelly_fraction,
    position_size,
    risk_amount,
    volatility_target_size,
)

# XAUUSD on a USD account: 1 point = 0.01 of price, USD 1 per point per lot.
XAUUSD = SymbolSpec(
    symbol="XAUUSD",
    value_per_point_per_lot=1.0,
    point=0.01,
    min_volume=0.01,
    max_volume=50.0,
    volume_step=0.01,
)


def test_position_size_matches_the_intended_risk():
    """A 20.00 stop on XAUUSD risking 1% of 50,000 should cost ~500."""
    volume = position_size(
        equity=50_000.0, risk_pct=1.0, stop_distance_price=20.0, spec=XAUUSD
    )
    realised_loss = volume * (20.0 / XAUUSD.point) * XAUUSD.value_per_point_per_lot
    assert realised_loss <= risk_amount(50_000.0, 1.0)
    assert realised_loss == pytest.approx(500.0, rel=0.01)


def test_volume_is_rounded_down_never_up():
    """Rounding to nearest can exceed the risk budget and fail broker validation."""
    spec = SymbolSpec("X", value_per_point_per_lot=1.0, point=0.01, volume_step=0.1)
    volume = position_size(
        equity=10_000.0, risk_pct=1.0, stop_distance_price=1.75, spec=spec
    )
    assert volume == pytest.approx(0.5)  # exact value 0.571 -> floors to 0.5
    assert round(volume / spec.volume_step, 6) % 1 == 0


def test_returns_zero_when_the_minimum_lot_would_exceed_the_budget():
    """Zero means do not trade. It must never be read as 'use the minimum'."""
    spec = SymbolSpec("X", value_per_point_per_lot=1.0, point=0.01, min_volume=1.0)
    volume = position_size(
        equity=1_000.0, risk_pct=0.5, stop_distance_price=50.0, spec=spec
    )
    assert volume == 0.0


def test_available_risk_caps_the_size():
    """The fifth position must be sized against remaining headroom, not equity."""
    full = position_size(
        equity=50_000.0, risk_pct=1.0, stop_distance_price=20.0, spec=XAUUSD
    )
    capped = position_size(
        equity=50_000.0,
        risk_pct=1.0,
        stop_distance_price=20.0,
        spec=XAUUSD,
        available_risk=125.0,
    )
    assert capped < full
    assert capped * (20.0 / XAUUSD.point) <= 125.0


def test_exhausted_headroom_yields_no_trade():
    assert position_size(
        equity=50_000.0,
        risk_pct=1.0,
        stop_distance_price=20.0,
        spec=XAUUSD,
        available_risk=0.0,
    ) == 0.0


@pytest.mark.parametrize("stop", [0.0, -5.0])
def test_invalid_stop_distance_yields_no_trade(stop):
    assert position_size(
        equity=50_000.0, risk_pct=1.0, stop_distance_price=stop, spec=XAUUSD
    ) == 0.0


def test_volume_is_clamped_to_the_broker_maximum():
    spec = SymbolSpec("X", value_per_point_per_lot=1.0, point=0.01, max_volume=2.0)
    volume = position_size(
        equity=10_000_000.0, risk_pct=5.0, stop_distance_price=1.0, spec=spec
    )
    assert volume == 2.0


# ------------------------------------------------------------------ kelly


@pytest.mark.parametrize(
    "win_rate,rr,expected",
    [
        (0.6, 1.0, pytest.approx(0.2)),     # 0.6 - 0.4/1
        (0.5, 2.0, pytest.approx(0.25)),    # 0.5 - 0.5/2
        (0.4, 1.0, 0.0),                    # negative edge -> no bet
        (0.5, 1.0, 0.0),                    # break-even -> no bet
    ],
)
def test_kelly_fraction(win_rate, rr, expected):
    assert kelly_fraction(win_rate, rr) == expected


@pytest.mark.parametrize("win_rate", [0.0, 1.0, -0.1, 1.5])
def test_kelly_rejects_impossible_win_rates(win_rate):
    assert kelly_fraction(win_rate, 2.0) == 0.0


def test_fractional_kelly_is_capped():
    """A small sample can imply betting a third of the account. Cap it."""
    uncapped = kelly_fraction(0.8, 3.0) * 100
    assert uncapped > 20
    assert fractional_kelly(0.8, 3.0, fraction=0.25, cap_pct=2.0) == 2.0


def test_fractional_kelly_scales_down_full_kelly():
    full = kelly_fraction(0.6, 1.0) * 100          # 20%
    quarter = fractional_kelly(0.6, 1.0, fraction=0.25, cap_pct=100.0)
    assert quarter == pytest.approx(full * 0.25)


# ------------------------------------------------------ volatility target


def test_volatility_target_shrinks_size_as_volatility_rises():
    calm = volatility_target_size(
        equity=50_000.0,
        target_volatility_pct=1.0,
        realised_volatility_pct=0.8,
        spec=XAUUSD,
        price=2_400.0,
    )
    wild = volatility_target_size(
        equity=50_000.0,
        target_volatility_pct=1.0,
        realised_volatility_pct=2.5,
        spec=XAUUSD,
        price=2_400.0,
    )
    assert wild < calm


def test_volatility_target_respects_the_leverage_cap():
    unlimited = volatility_target_size(
        equity=50_000.0,
        target_volatility_pct=10.0,
        realised_volatility_pct=0.1,
        spec=XAUUSD,
        price=2_400.0,
        max_leverage=1.0,
    )
    contract_value = 2_400.0 * XAUUSD.value_per_point_per_lot / XAUUSD.point
    assert unlimited <= 50_000.0 / contract_value + 1e-9


@pytest.mark.parametrize("vol", [0.0, -1.0])
def test_zero_volatility_yields_no_trade(vol):
    assert volatility_target_size(
        equity=50_000.0,
        target_volatility_pct=1.0,
        realised_volatility_pct=vol,
        spec=XAUUSD,
        price=2_400.0,
    ) == 0.0
