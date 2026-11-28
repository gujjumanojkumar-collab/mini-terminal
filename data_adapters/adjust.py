"""Fallback price adjustment for splits and bonuses, from NSE corporate-action text.

Used when yfinance is unavailable: take unadjusted NSE bhavcopy prices and divide
every bar BEFORE the ex-date by the split/bonus factor (and multiply volume).
Dividends are not adjusted here (they move price by ~1-3%; stops are rarely hit
by them). yfinance's adjusted data covers dividends too.
"""
from __future__ import annotations

import re
from datetime import date

import pandas as pd

SPLIT_RE = re.compile(r"(?:split|sub-?division).*?(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?).*?(?:to|into)\s*(?:rs\.?|re\.?|₹)\s*(\d+(?:\.\d+)?)", re.I)
BONUS_RE = re.compile(r"bonus\s*(\d+)\s*:\s*(\d+)", re.I)


def action_factor(purpose: str) -> float | None:
    """Price divisor for an action. 'Face Value Split From Rs 10 To Rs 2' -> 5.0;
    'Bonus 1:1' -> 2.0; 'Bonus 1:2' (1 new per 2 held) -> 1.5."""
    m = SPLIT_RE.search(purpose)
    if m:
        old, new = float(m.group(1)), float(m.group(2))
        return old / new if new else None
    m = BONUS_RE.search(purpose)
    if m:
        new, held = float(m.group(1)), float(m.group(2))
        return (held + new) / held if held else None
    return None


def adjust_prices(bars: pd.DataFrame, actions: list[tuple[date, float]]) -> pd.DataFrame:
    """bars: index = dates (or column 'date'), columns open/high/low/close/volume.
    actions: (ex_date, factor). Returns a copy with pre-ex-date prices divided by factor."""
    df = bars.copy()
    idx = pd.to_datetime(df.index if "date" not in df else df["date"])
    for ex, factor in actions:
        if not factor or factor == 1:
            continue
        before = (idx < pd.Timestamp(ex))
        before = before.to_numpy() if hasattr(before, "to_numpy") else before
        for c in ("open", "high", "low", "close"):
            df.loc[before, c] = (df.loc[before, c] / factor).round(2)
        if "volume" in df:
            df.loc[before, "volume"] = df.loc[before, "volume"] * factor
    return df
