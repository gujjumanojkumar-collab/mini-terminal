"""Rule-based strategies. Each returns a DataFrame aligned to the price index with:
    signal (bool)  - enter at the NEXT bar's open
    atr    (float) - used for the initial stop and the trailing stop
All rules use only data available at the close of the signal bar (no look-ahead).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

import pandas as pd

from . import indicators as ind


@dataclass
class TechnicalBreakout:
    """Close above the 200-DMA and a breakout above the 20-day high on volume."""

    trend_len: int = 200
    breakout_len: int = 20
    vol_len: int = 20
    vol_mult: float = 1.5
    atr_len: int = 14
    id: str = "tech_breakout_v1"

    def technical(self, df: pd.DataFrame) -> pd.Series:
        trend = df["close"] > ind.sma(df["close"], self.trend_len)
        brk = df["close"] > ind.rolling_high(df["high"], self.breakout_len)
        vol = df["volume"] > self.vol_mult * ind.sma(df["volume"], self.vol_len).shift(1)
        return (trend & brk & vol).fillna(False)

    def generate(self, symbol: str, df: pd.DataFrame, filings: pd.DataFrame | None = None) -> pd.DataFrame:
        return pd.DataFrame({"signal": self.technical(df), "atr": ind.atr(df, self.atr_len)}, index=df.index)


@dataclass
class FilingMomentum(TechnicalBreakout):
    """Fundamental trigger from a results filing, confirmed by a technical breakout.

    Trigger: revenue YoY >= min_rev_yoy, PAT YoY >= min_pat_yoy, no red flags.
    Entry window: the technical signal must fire within `window` sessions after the filing.
    """

    min_rev_yoy: float = 15.0
    min_pat_yoy: float = 20.0
    require_opm_up: bool = False
    window: int = 10
    allowed_flags: set[str] = field(default_factory=set)
    id: str = "filing_momentum_v1"

    def fundamental_ok(self, f: dict) -> bool:
        flags = f.get("red_flags") or []
        if isinstance(flags, str):
            flags = json.loads(flags or "[]")
        flags = {x["flag"] if isinstance(x, dict) else x for x in flags}
        if flags - self.allowed_flags:
            return False
        if (f.get("revenue_yoy_pct") or -1e9) < self.min_rev_yoy:
            return False
        if (f.get("pat_yoy_pct") or -1e9) < self.min_pat_yoy:
            return False
        return True

    def generate(self, symbol: str, df: pd.DataFrame, filings: pd.DataFrame | None = None) -> pd.DataFrame:
        out = super().generate(symbol, df)
        armed = pd.Series(False, index=df.index)
        if filings is not None and not filings.empty:
            fs = filings[filings["symbol"] == symbol]
            fs = fs[fs["category"].isin(["RESULTS", "BOARD_OUTCOME"])] if "category" in fs else fs
            for f in fs.to_dict("records"):
                if not self.fundamental_ok(f):
                    continue
                filed = pd.Timestamp(f["filed_at"]).normalize()
                # first bar strictly after the filing day (results often come after market hours)
                pos = df.index.searchsorted(filed, side="right")
                armed.iloc[pos : pos + self.window] = True
        out["signal"] = out["signal"] & armed
        return out


STRATEGIES = {"tech_breakout_v1": TechnicalBreakout, "filing_momentum_v1": FilingMomentum}
