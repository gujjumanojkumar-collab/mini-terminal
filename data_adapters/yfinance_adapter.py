"""Split- and dividend-adjusted daily candles from Yahoo Finance via `yfinance`.

Why: a 1:1 bonus halves the raw price overnight. On unadjusted data a backtest
sees a -50% "crash" and fires a false stop-loss. Adjusted data removes that.

Reliability notes
* Unofficial API. Yahoo rate-limits (HTTP 429 / "YFRateLimitError") and changes
  formats; pin and update yfinance regularly.
* Intraday history caps: 1m = last 7 days per request and ~30 days in total;
  2m–30m and 90m = last 60 days; 60m/1h = last 730 days. Daily/weekly = full history.
* Small caps and SME stocks are sometimes missing or have gaps; BSE (.BO) tickers
  are a fallback for NSE (.NS) ones.
* Yahoo occasionally has bad prints. `repair=True` asks yfinance to fix obvious ones.
"""
from __future__ import annotations

import io
import time
from datetime import date, timedelta

import pandas as pd

from .base import AdapterError, BaseAdapter, NotAvailable

INTRADAY_LIMIT_DAYS = {"1m": 30, "2m": 60, "5m": 60, "15m": 60, "30m": 60, "60m": 730, "90m": 60, "1h": 730}


def yahoo_ticker(symbol: str, exchange: str = "NSE") -> str:
    s = symbol.strip().upper()
    if s.endswith((".NS", ".BO")):
        return s
    return f"{s}.{'BO' if exchange.upper() == 'BSE' else 'NS'}"


def check_interval(interval: str, start: date) -> None:
    lim = INTRADAY_LIMIT_DAYS.get(interval)
    if lim and (date.today() - start).days > lim:
        raise ValueError(f"yfinance only serves {interval} candles for the last {lim} days")


def normalise(df: pd.DataFrame, symbol: str) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame(columns=["symbol", "date", "open", "high", "low", "close", "volume", "source"])
    if isinstance(df.columns, pd.MultiIndex):  # yfinance returns (field, ticker) columns
        df = df.copy()
        df.columns = df.columns.get_level_values(0)
    df = df.rename(columns=str.lower).reset_index()
    first = df.columns[0]
    out = pd.DataFrame({
        "symbol": symbol,
        "date": pd.to_datetime(df[first]).dt.tz_localize(None).dt.date,
        "open": df["open"], "high": df["high"], "low": df["low"], "close": df["close"],
        "volume": df.get("volume", 0),
        "source": "yfinance_adj",
    })
    return out.dropna(subset=["close"]).reset_index(drop=True)


class YFinanceAdapter(BaseAdapter):
    name = "yfinance"
    capabilities = ("adjusted_prices",)
    cache_ttl = 6 * 3600  # re-download at most every 6 h

    def __init__(self, cache, http=None, attempts: int = 3, backoff: float = 10.0, sleep=time.sleep):
        super().__init__(cache, http)
        self.attempts, self.backoff, self.sleep = attempts, backoff, sleep

    def adjusted_daily(self, symbol: str, start: date, end: date | None = None, exchange: str = "NSE") -> pd.DataFrame:
        end = end or date.today()
        key = f"{symbol}_{exchange}_{start}_{end}"
        raw = self.cache.get(self.name, key, ttl=self.cache_ttl, suffix=".csv")
        if raw is not None:
            df = pd.read_csv(io.BytesIO(raw), parse_dates=["date"])
            df["date"] = df["date"].dt.date
            return df
        tickers = [yahoo_ticker(symbol, exchange)]
        if exchange.upper() == "NSE":
            tickers.append(yahoo_ticker(symbol, "BSE"))  # fallback: same company on BSE
        last_err = None
        for t in tickers:
            try:
                df = normalise(self._download(t, start, end), symbol)
            except AdapterError as e:
                last_err = e
                continue
            if len(df):
                df["source"] = f"yfinance_adj:{t}"
                self.cache.put(self.name, key, df.to_csv(index=False).encode(), url=t, rows=len(df), suffix=".csv")
                return df
        if last_err:
            raise last_err
        raise NotAvailable(f"yfinance has no data for {symbol} ({', '.join(tickers)})")

    def _download(self, ticker: str, start: date, end: date, interval: str = "1d") -> pd.DataFrame:
        check_interval(interval, start)
        import yfinance as yf

        err = None
        for i in range(self.attempts):
            try:
                return yf.download(
                    ticker, start=start, end=end + timedelta(days=1), interval=interval,
                    auto_adjust=True, repair=True, progress=False, threads=False, multi_level_index=False,
                )
            except Exception as e:  # noqa: BLE001 - yfinance raises many types incl. YFRateLimitError
                err = e
                self.sleep(self.backoff * (2**i))
        raise AdapterError(f"yfinance {ticker}: {err}")
