"""Free daily EOD prices from NSE's official bhavcopy archive (UDiFF format, July 2024 onward).

URL: https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_YYYYMMDD_F_0000.csv.zip
Use these files to build your backtest history without paying for Kite Connect data.
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, timedelta

import pandas as pd
import requests

URL = "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"
HEADERS = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.nseindia.com/"}
COLS = {
    "TckrSymb": "symbol",
    "TradDt": "date",
    "OpnPric": "open",
    "HghPric": "high",
    "LwPric": "low",
    "ClsPric": "close",
    "TtlTradgVol": "volume",
}


def parse_bhavcopy_csv(raw: bytes | str, series: tuple[str, ...] = ("EQ", "BE")) -> pd.DataFrame:
    df = pd.read_csv(io.StringIO(raw.decode() if isinstance(raw, bytes) else raw))
    df.columns = [c.strip() for c in df.columns]
    if "SctySrs" in df.columns:
        df = df[df["SctySrs"].astype(str).str.strip().isin(series)]
    df = df[list(COLS)].rename(columns=COLS)
    df["symbol"] = df["symbol"].astype(str).str.strip()
    df["date"] = pd.to_datetime(df["date"]).dt.date
    return df.reset_index(drop=True)


def fetch_bhavcopy(d: date, session: requests.Session | None = None) -> pd.DataFrame:
    """Returns empty DataFrame for holidays/weekends (404)."""
    s = session or requests.Session()
    r = s.get(URL.format(d=d), headers=HEADERS, timeout=30)
    if r.status_code == 404:
        return pd.DataFrame(columns=list(COLS.values()))
    r.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        return parse_bhavcopy_csv(z.read(name))


def fetch_range(start: date, end: date, symbols: set[str] | None = None, sleep: float = 1.0) -> pd.DataFrame:
    import time

    s = requests.Session()
    frames, d = [], start
    while d <= end:
        if d.weekday() < 5:
            df = fetch_bhavcopy(d, s)
            if symbols:
                df = df[df["symbol"].isin(symbols)]
            frames.append(df)
            time.sleep(sleep)
        d += timedelta(days=1)
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=list(COLS.values()))
