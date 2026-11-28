"""Example PAID adapter (disabled in Phase 1-2). Shows how a paid feed plugs in later.

Kite Connect's historical-candle API needs the ₹500/month "Connect" plan. The
Personal (free) plan has orders/GTT only, no market data. This class is skipped by
the registry unless ALLOW_PAID_FEEDS=1, so the dashboard never depends on it.
"""
from __future__ import annotations

from datetime import date

import pandas as pd

from .base import AdapterError, BaseAdapter


class KiteHistoricalAdapter(BaseAdapter):
    name = "kite_historical"
    paid = True
    capabilities = ("adjusted_prices",)

    def adjusted_daily(self, symbol: str, start: date, end: date | None = None, exchange: str = "NSE") -> pd.DataFrame:
        raise AdapterError(
            "kite_historical is a paid feed (Kite Connect plan). Implement it with "
            "kite.instruments() -> instrument_token, then kite.historical_data(token, start, end, 'day'), "
            "and return the same columns as YFinanceAdapter.adjusted_daily."
        )
