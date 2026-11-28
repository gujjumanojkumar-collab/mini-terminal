import numpy as np
import pandas as pd
import pytest

from terminal.strategy.backtest import BacktestConfig, run_backtest
from terminal.strategy.rules import FilingMomentum, TechnicalBreakout


def bars(closes, vol=None):
    idx = pd.bdate_range("2024-01-01", periods=len(closes))
    c = np.asarray(closes, dtype=float)
    return pd.DataFrame({"open": c, "high": c * 1.005, "low": c * 0.995, "close": c,
                         "volume": vol if vol is not None else np.full(len(c), 1e5)}, index=idx)


class AlwaysOnce:
    """Signals once on a chosen bar, with a fixed ATR."""

    id = "test"

    def __init__(self, day, atr=2.0):
        self.day, self.atr = day, atr

    def generate(self, symbol, df, filings=None):
        sig = pd.Series(False, index=df.index)
        sig.iloc[self.day] = True
        return pd.DataFrame({"signal": sig, "atr": self.atr}, index=df.index)


def test_entry_next_open_and_stop_exit_with_costs():
    closes = [100.0] * 10 + [101, 102, 90, 90, 90]
    df = bars(closes)
    cfg = BacktestConfig(capital=100_000, slippage_bps=0, atr_stop_mult=2, atr_trail_mult=50, max_hold_days=None)
    res = run_backtest({"X": df}, AlwaysOnce(day=9), cfg)
    t = res.trades.iloc[0]
    assert t.entry_date == df.index[10] and t.entry == 101.0  # next bar's open
    assert t.initial_stop == 97.0
    assert t.exit_reason == "gap_stop" and t.exit == 90.0  # gapped below stop: exit at open, not 97
    assert t.pnl < (90 - 101) * t.qty  # charges make it worse
    assert res.metrics["trades"] == 1


def test_no_lookahead_in_breakout():
    rng = np.random.default_rng(1)
    c = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.01, 400)))
    df = bars(c, vol=rng.lognormal(11, 0.3, 400))
    s1 = TechnicalBreakout().generate("X", df)["signal"]
    s2 = TechnicalBreakout().generate("X", df.iloc[:300])["signal"]
    assert (s1.iloc[:300] == s2).all()  # future bars never change past signals


def test_filing_momentum_gates_on_fundamentals():
    rng = np.random.default_rng(2)
    c = 100 * np.exp(np.cumsum(rng.normal(0.002, 0.012, 500)))
    df = bars(c, vol=rng.lognormal(11, 0.6, 500))
    tech = TechnicalBreakout().generate("X", df)["signal"]
    assert tech.sum() > 0
    good = pd.DataFrame([{"symbol": "X", "category": "RESULTS", "filed_at": str(d.date()),
                          "revenue_yoy_pct": 30, "pat_yoy_pct": 40, "red_flags": []}
                         for d in df.index[200::40]])
    bad = good.assign(red_flags=[[{"flag": "Auditor: qualified opinion"}]] * len(good))
    sg = FilingMomentum().generate("X", df, good)["signal"]
    sb = FilingMomentum().generate("X", df, bad)["signal"]
    assert sg.sum() <= tech.sum() and sb.sum() == 0


def test_runs_end_to_end_and_respects_max_positions():
    rng = np.random.default_rng(3)
    prices = {f"S{i}": bars(100 * np.exp(np.cumsum(rng.normal(0.0015, 0.015, 600))), rng.lognormal(11, 0.5, 600))
              for i in range(6)}
    res = run_backtest(prices, TechnicalBreakout(), BacktestConfig(max_positions=2))
    assert res.metrics["trades"] > 0
    assert res.equity.iloc[0] == pytest.approx(500_000, rel=0.05)
    # never more than 2 trades open on any day
    tr = res.trades
    for d in res.equity.index[::10]:
        assert ((tr.entry_date <= d) & (tr.exit_date > d)).sum() <= 2
