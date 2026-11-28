"""Event-driven daily backtester for long-only delivery (CNC) trades.

Realism choices (all conservative):
* Signal on day t's close -> buy at day t+1's OPEN, plus slippage.
* If a day's bar touches both stop and target, assume the STOP hit first.
* A gap below the stop exits at the open (worse than the stop), not at the stop.
* Full Indian charges on every leg (STT, stamp, exchange, SEBI, GST, DP).
* Position size = min(risk budget / stop distance, max % of capital, available cash).
"""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

import numpy as np
import pandas as pd

from ..execution.risk import position_size
from .costs import charges


@dataclass
class BacktestConfig:
    capital: float = 500_000.0
    risk_per_trade_pct: float = 1.0
    max_position_pct: float = 20.0
    max_positions: int = 5
    slippage_bps: float = 10.0
    atr_stop_mult: float = 2.0
    atr_trail_mult: float = 3.0
    target_r: float | None = None  # e.g. 3.0 = take profit at 3x initial risk; None = trail only
    max_hold_days: int | None = 60
    max_daily_loss_pct: float = 2.0  # no new entries the day after a loss this big
    product: str = "CNC"
    risk_free_pct: float = 6.5  # for Sharpe (approx. Indian T-bill)


@dataclass
class Trade:
    symbol: str
    entry_date: pd.Timestamp
    entry: float
    qty: int
    stop: float
    initial_stop: float
    target: float | None
    highest_close: float
    entry_charges: float
    exit_date: pd.Timestamp | None = None
    exit: float | None = None
    exit_reason: str | None = None
    exit_charges: float = 0.0

    @property
    def pnl(self) -> float:
        if self.exit is None:
            return 0.0
        return (self.exit - self.entry) * self.qty - self.entry_charges - self.exit_charges

    @property
    def r_multiple(self) -> float:
        risk = (self.entry - self.initial_stop) * self.qty
        return self.pnl / risk if risk > 0 else 0.0


@dataclass
class BacktestResult:
    equity: pd.Series
    trades: pd.DataFrame
    metrics: dict = field(default_factory=dict)


def run_backtest(
    prices: dict[str, pd.DataFrame],
    strategy,
    cfg: BacktestConfig | None = None,
    filings: pd.DataFrame | None = None,
    start: str | None = None,
    end: str | None = None,
) -> BacktestResult:
    cfg = cfg or BacktestConfig()
    slip = cfg.slippage_bps / 10_000

    # signals use full history (indicators need warm-up), trading is limited to [start, end]
    sig = {s: strategy.generate(s, df, filings) for s, df in prices.items() if len(df)}
    dates = sorted(set().union(*[df.index for df in prices.values()]))
    dates = [d for d in dates if (start is None or d >= pd.Timestamp(start)) and (end is None or d <= pd.Timestamp(end))]

    cash = cfg.capital
    open_pos: dict[str, Trade] = {}
    closed: list[Trade] = []
    pending: list[str] = []
    equity = []
    prev_equity = cfg.capital
    halt_next_day = False

    def close_trade(t: Trade, d, px: float, reason: str):
        nonlocal cash
        px = round(px * (1 - slip), 2)
        t.exit_date, t.exit, t.exit_reason = d, px, reason
        t.exit_charges = charges(0, px * t.qty, cfg.product).total
        cash += px * t.qty - t.exit_charges
        closed.append(t)

    for d in dates:
        # 1) manage open positions
        for sym in list(open_pos):
            df = prices[sym]
            if d not in df.index:
                continue
            bar = df.loc[d]
            t = open_pos[sym]
            if bar.open <= t.stop:
                close_trade(t, d, bar.open, "gap_stop")
            elif bar.low <= t.stop:
                close_trade(t, d, t.stop, "stop")
            elif t.target and bar.high >= t.target:
                close_trade(t, d, t.target, "target")
            elif cfg.max_hold_days and (d - t.entry_date).days >= cfg.max_hold_days:
                close_trade(t, d, bar.close, "time")
            else:
                t.highest_close = max(t.highest_close, bar.close)
                a = sig[sym].loc[d, "atr"]
                if not math.isnan(a):
                    t.stop = max(t.stop, round(t.highest_close - cfg.atr_trail_mult * a, 2))
                continue
            del open_pos[sym]

        # 2) fill yesterday's signals at today's open
        for sym in pending:
            if halt_next_day or len(open_pos) >= cfg.max_positions or sym in open_pos:
                continue
            df = prices[sym]
            if d not in df.index:
                continue
            i = df.index.get_loc(d)
            a = sig[sym]["atr"].iloc[i - 1] if i > 0 else float("nan")
            if math.isnan(a) or a <= 0:
                continue
            entry = round(df.loc[d, "open"] * (1 + slip), 2)
            stop = round(entry - cfg.atr_stop_mult * a, 2)
            qty = position_size(prev_equity, entry, stop, cfg.risk_per_trade_pct, cfg.max_position_pct)
            while qty > 0 and qty * entry + charges(qty * entry, 0, cfg.product).total > cash:
                qty -= 1
            if qty <= 0:
                continue
            ch = charges(qty * entry, 0, cfg.product).total
            cash -= qty * entry + ch
            target = round(entry + cfg.target_r * (entry - stop), 2) if cfg.target_r else None
            t = Trade(sym, d, entry, qty, stop, stop, target, entry, ch)
            if df.loc[d, "low"] <= stop:  # stopped out on the entry day itself
                close_trade(t, d, stop, "stop")
            else:
                t.highest_close = max(entry, df.loc[d, "close"])
                open_pos[sym] = t
        pending = []

        # 3) mark to market
        mtm = cash + sum(
            t.qty * (prices[s].loc[d, "close"] if d in prices[s].index else t.entry) for s, t in open_pos.items()
        )
        equity.append((d, mtm))
        halt_next_day = (mtm - prev_equity) / prev_equity * 100 <= -cfg.max_daily_loss_pct
        prev_equity = mtm

        # 4) today's signals -> tomorrow's orders
        for sym, s in sig.items():
            if sym not in open_pos and d in s.index and bool(s.loc[d, "signal"]):
                pending.append(sym)

    # close anything still open at the last price (marked, not a real exit)
    for sym, t in open_pos.items():
        last = prices[sym].loc[: dates[-1]].iloc[-1] if dates else None
        if last is not None:
            close_trade(t, last.name, last.close, "end_of_test")

    eq = pd.Series(dict(equity), name="equity", dtype=float)
    tdf = pd.DataFrame(
        [{**{k: v for k, v in asdict(t).items()}, "pnl": round(t.pnl, 2), "r": round(t.r_multiple, 2)} for t in closed]
    )
    return BacktestResult(eq, tdf, metrics(eq, tdf, cfg))


def metrics(eq: pd.Series, trades: pd.DataFrame, cfg: BacktestConfig) -> dict:
    if eq.empty:
        return {"trades": 0}
    years = max((eq.index[-1] - eq.index[0]).days / 365.25, 1 / 365.25)
    total = eq.iloc[-1] / cfg.capital - 1
    rets = eq.pct_change().dropna()
    excess = rets - cfg.risk_free_pct / 100 / 252
    dd = eq / eq.cummax() - 1
    out = {
        "start": str(eq.index[0].date()),
        "end": str(eq.index[-1].date()),
        "final_equity": round(float(eq.iloc[-1]), 2),
        "total_return_pct": round(100 * total, 2),
        "cagr_pct": round(100 * ((1 + total) ** (1 / years) - 1), 2) if total > -1 else -100.0,
        "max_drawdown_pct": round(100 * float(dd.min()), 2),
        "sharpe": round(float(np.sqrt(252) * excess.mean() / rets.std()), 2) if rets.std() > 0 else 0.0,
        "trades": int(len(trades)),
    }
    if len(trades):
        wins = trades[trades.pnl > 0]
        losses = trades[trades.pnl <= 0]
        out.update(
            win_rate_pct=round(100 * len(wins) / len(trades), 1),
            avg_r=round(float(trades.r.mean()), 2),
            profit_factor=round(float(wins.pnl.sum() / -losses.pnl.sum()), 2) if losses.pnl.sum() < 0 else None,
            total_charges=round(float(trades.entry_charges.sum() + trades.exit_charges.sum()), 2),
            avg_hold_days=round(float((trades.exit_date - trades.entry_date).dt.days.mean()), 1),
        )
    return out


def in_out_of_sample(prices, strategy, split: str, cfg: BacktestConfig | None = None, filings=None):
    """Tune on the in-sample part only; judge the strategy on out-of-sample."""
    return (
        run_backtest(prices, strategy, cfg, filings, end=split),
        run_backtest(prices, strategy, cfg, filings, start=split),
    )
