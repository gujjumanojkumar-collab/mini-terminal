import pytest

from terminal.execution.risk import RateLimiter, RiskError, position_size, round_tick, trailing_stop
from terminal.strategy.costs import charges, round_trip_cost_pct


def test_delivery_round_trip_on_one_lakh():
    c = charges(100_000, 100_000, "CNC")
    assert c.brokerage == 0
    assert c.stt == pytest.approx(200.0)  # 0.1% each side
    assert c.stamp == pytest.approx(15.0)  # 0.015% on buy
    assert c.dp == pytest.approx(15.93)
    assert 235 < c.total < 240
    assert 0.23 < round_trip_cost_pct(100_000) < 0.24


def test_intraday_brokerage_capped_at_20():
    c = charges(500_000, 500_000, "MIS")
    assert c.brokerage == pytest.approx(40.0)  # 2 legs x Rs 20
    assert c.stt == pytest.approx(125.0)  # 0.025% sell only
    assert c.dp == 0


def test_position_size_risk_and_cap():
    # 1% of 5L = 5000 risk; 14/share -> 357 shares; 20% cap = 1L/452 = 221 shares -> cap wins
    assert position_size(500_000, 452, 438, 1.0, 20) == 221
    # tighter cap removed -> risk rule
    assert position_size(500_000, 452, 438, 1.0, 100) == 357


def test_position_size_rejects_bad_stop():
    with pytest.raises(RiskError):
        position_size(500_000, 100, 101, 1, 20)


def test_trailing_stop_only_moves_up():
    assert trailing_stop(438.0, 470.0, 6.5, 3.0) == 450.5
    assert trailing_stop(455.0, 470.0, 6.5, 3.0) == 455.0


def test_round_tick():
    assert round_tick(452.03) == 452.0
    assert round_tick(452.03, up=True) == 452.05


def test_rate_limiter_hard_cap():
    assert RateLimiter(50).interval == pytest.approx(1 / 8)
