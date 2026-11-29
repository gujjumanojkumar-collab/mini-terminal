"""Index constituents snapshot ("Market Watch"): NIFTY 500 etc. One row per stock plus the index row.

Two free ways in, same output columns:
* Automatic: NSE JSON API /api/equity-stockIndices?index=NIFTY 500 (cookie session, 2-3 s spacing).
* Manual:    the CSV from nseindia.com -> Market Data -> Live Equity Market -> (index) -> Download (.csv),
             e.g. "MW-NIFTY-500-27-Nov-2026.csv". Drop it in imports/marketwatch/; the collector loads it.
             The trading date is taken from the file name, so name it as NSE does.

Reliability notes
* The API serves only the current/latest session. Missed days are not recoverable from it, which
  is why the collector stores every snapshot and the manual CSV path exists.
* During market hours LTP is live-ish (NSE delays the public page a little); after close it equals
  the closing price, and "INDICATIVE CLOSE" is "-".
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime
from pathlib import Path

from .base import BaseAdapter, json_bytes
from .nse_session import NSESession

CSV_COLUMNS = {
    "SYMBOL": "symbol", "OPEN": "open", "HIGH": "high", "LOW": "low", "PREV. CLOSE": "prev_close", "LTP": "ltp",
    "CHANGE": "change", "% CHANGE": "pct_change", "VOLUME": "volume", "VALUE": "value",
    "52 WEEK HIGH": "high_52w", "52 WEEK LOW": "low_52w", "30 D %CHNG": "chg_30d", "365 D %CHNG": "chg_365d",
}
API_COLUMNS = {
    "symbol": "symbol", "open": "open", "dayHigh": "high", "dayLow": "low", "previousClose": "prev_close",
    "lastPrice": "ltp", "change": "change", "pChange": "pct_change", "totalTradedVolume": "volume",
    "totalTradedValue": "value", "yearHigh": "high_52w", "yearLow": "low_52w", "perChange30d": "chg_30d",
    "perChange365d": "chg_365d",
}
FIELDS = list(dict.fromkeys(CSV_COLUMNS.values()))
FILE_DATE_RE = re.compile(r"MW-(.+?)-(\d{1,2}-[A-Za-z]{3}-\d{4})", re.I)


def _num(v) -> float | None:
    if v is None:
        return None
    s = str(v).replace(",", "").strip()
    if s in ("", "-", "--", "NA"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_filename(name: str) -> tuple[str | None, date | None]:
    """'MW-NIFTY-500-27-Nov-2026.csv' -> ('NIFTY 500', 2026-11-27)."""
    m = FILE_DATE_RE.search(Path(name).name)
    if not m:
        return None, None
    return m.group(1).replace("-", " ").upper(), datetime.strptime(m.group(2), "%d-%b-%Y").date()


def parse_csv(raw: bytes | str, index_name: str, trade_date: date) -> list[dict]:
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else raw.lstrip("﻿")
    rdr = csv.DictReader(io.StringIO(text))
    rdr.fieldnames = [f.strip().lstrip("﻿") for f in (rdr.fieldnames or [])]
    missing = {"SYMBOL", "LTP", "% CHANGE"} - set(rdr.fieldnames)
    if missing:
        raise ValueError(f"not an NSE Market Watch CSV (missing {sorted(missing)})")
    out = []
    for r in rdr:
        sym = (r.get("SYMBOL") or "").strip()
        if not sym:
            continue
        row = {"index_name": index_name, "trade_date": trade_date.isoformat(), "symbol": sym,
               "is_index": int(sym.upper() == index_name.upper()), "source": "nse_marketwatch_csv"}
        for col, key in CSV_COLUMNS.items():
            if key != "symbol":
                row[key] = _num(r.get(col))
        out.append(row)
    return out


def parse_api(data, index_name: str, trade_date: date | None = None) -> list[dict]:
    rows = (data or {}).get("data", []) if isinstance(data, dict) else (data or [])
    ts = (data or {}).get("timestamp") if isinstance(data, dict) else None
    if trade_date is None and ts:
        try:
            trade_date = datetime.strptime(ts.split(" ")[0], "%d-%b-%Y").date()
        except ValueError:
            trade_date = None
    trade_date = trade_date or date.today()
    out = []
    for r in rows:
        sym = str(r.get("symbol") or "").strip()
        if not sym:
            continue
        row = {"index_name": index_name, "trade_date": trade_date.isoformat(), "symbol": sym,
               "is_index": int(sym.upper() == index_name.upper() or r.get("priority") == 1), "source": "nse_api"}
        for col, key in API_COLUMNS.items():
            if key != "symbol":
                row[key] = _num(r.get(col))
        out.append(row)
    return out


class NSEMarketWatchAdapter(BaseAdapter):
    name = "nse_marketwatch"
    capabilities = ("index_snapshot",)

    def __init__(self, cache, nse: NSESession | None = None, http=None):
        super().__init__(cache, http)
        self.nse = nse or NSESession()

    def index_snapshot(self, index_name: str = "NIFTY 500") -> list[dict]:
        data = self.nse.get_json("/api/equity-stockIndices", {"index": index_name})
        self.cache.put(self.name, f"{index_name}_{datetime.now():%Y%m%d_%H%M}", json_bytes(data),
                       url="/api/equity-stockIndices", rows=len((data or {}).get("data", [])), suffix=".json")
        return parse_api(data, index_name)

    def load_file(self, path: str | Path) -> list[dict]:
        return load_file(path)


def load_file(path: str | Path) -> list[dict]:
    """Parse a Market Watch CSV saved with NSE's own file name (the name carries index + date)."""
    index_name, d = parse_filename(str(path))
    if not d:
        raise ValueError(f"can't read the date from '{Path(path).name}'; keep NSE's name, e.g. MW-NIFTY-500-27-Nov-2026.csv")
    return parse_csv(Path(path).read_bytes(), index_name, d)


def as_json(rows: list[dict]) -> str:
    return json.dumps(rows, default=str)


# ---------------------------------------------------------------------------------------------------------
# Fallback (NSE retired /api/equity-stockIndices in 2026: it returns 404 for everyone).
# Rebuild the same snapshot from free files we already download:
#   prices      <- full bhavcopy (sec_bhavdata_full, every listed equity)
#   index row   <- NSE archives ind_close_all_DDMMYYYY.csv
#   members     <- niftyindices.com constituent list (fallback: the last snapshot we stored)
#   52w / 30d / 365d <- carried forward from earlier snapshots and updated with today's high/low
# ---------------------------------------------------------------------------------------------------------
INDEX_LISTS = {"NIFTY 500": "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
               "NIFTY 50": "https://www.niftyindices.com/IndexConstituent/ind_nifty50list.csv"}
IND_CLOSE_URL = "https://nsearchives.nseindia.com/content/indices/ind_close_all_{d:%d%m%Y}.csv"


def parse_constituents(raw: bytes | str) -> list[str]:
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else raw
    rdr = csv.DictReader(io.StringIO(text))
    key = next((k for k in (rdr.fieldnames or []) if k.strip().lower() == "symbol"), None)
    if not key:
        raise ValueError("constituent list has no Symbol column")
    return [r[key].strip() for r in rdr if (r.get(key) or "").strip()]


def parse_ind_close(raw: bytes | str, index_name: str, trade_date: date) -> dict | None:
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else raw
    for r in csv.DictReader(io.StringIO(text)):
        r = {k.strip(): (v or "").strip() for k, v in r.items() if k}
        if r.get("Index Name", "").upper() == index_name.upper():
            close, chg = _num(r.get("Closing Index Value")), _num(r.get("Points Change"))
            return {"index_name": index_name, "trade_date": trade_date.isoformat(), "symbol": index_name, "is_index": 1,
                    "open": _num(r.get("Open Index Value")), "high": _num(r.get("High Index Value")),
                    "low": _num(r.get("Low Index Value")), "prev_close": (close - chg) if close is not None and chg is not None else None,
                    "ltp": close, "change": chg, "pct_change": _num(r.get("Change(%)")), "volume": _num(r.get("Volume")),
                    "value": (_num(r.get("Turnover (Rs. Cr.)")) or 0) * 1e7 or None,
                    "high_52w": None, "low_52w": None, "chg_30d": None, "chg_365d": None, "source": "nse_ind_close"}
    return None


def build_from_bhavcopy(eod_rows: list[dict], members: list[str], index_name: str, trade_date: date,
                        history: dict[str, list[dict]], index_row: dict | None = None) -> list[dict]:
    """eod_rows: full-bhavcopy rows (symbol, open, high, low, close, prev_close, volume, ...) for `trade_date`.
    history: symbol -> earlier snapshot rows (newest first) for 52-week and 30/365-day figures."""
    by_sym = {r["symbol"]: r for r in eod_rows if r.get("series", "EQ") in ("EQ", "BE", "BZ")}
    out = []
    for sym in members:
        b = by_sym.get(sym)
        if not b or b.get("close") is None:
            continue
        prev = history.get(sym, [])
        last = prev[0] if prev else {}
        hi = max(x for x in (b.get("high"), last.get("high_52w")) if x is not None)
        lo = min(x for x in (b.get("low"), last.get("low_52w")) if x is not None)

        def chg(days: int):
            target = (trade_date.toordinal() - days)
            old = next((p for p in prev if date.fromisoformat(p["trade_date"]).toordinal() <= target and p.get("ltp")), None)
            if old:
                return round(100 * (b["close"] / old["ltp"] - 1), 2)
            # no stored price that old: roll the last known figure forward by today's move
            if last.get(f"chg_{days}d") is not None and last.get("ltp"):
                return round(100 * ((1 + last[f"chg_{days}d"] / 100) * b["close"] / last["ltp"] - 1), 2)
            return None

        pc = b.get("prev_close")
        out.append({"index_name": index_name, "trade_date": trade_date.isoformat(), "symbol": sym, "is_index": 0,
                    "open": b.get("open"), "high": b.get("high"), "low": b.get("low"), "prev_close": pc, "ltp": b["close"],
                    "change": round(b["close"] - pc, 2) if pc else None,
                    "pct_change": round(100 * (b["close"] / pc - 1), 2) if pc else None,
                    "volume": b.get("volume"), "value": (b.get("value") if b.get("value") is not None else
                                                         (b["close"] * b["volume"] if b.get("volume") else None)),
                    "high_52w": hi, "low_52w": lo, "chg_30d": chg(30), "chg_365d": chg(365), "source": "nse_bhavcopy"})
    if index_row:
        last = (history.get(index_name) or [{}])[0]
        index_row = dict(index_row)
        index_row["high_52w"] = max(x for x in (index_row.get("high"), last.get("high_52w")) if x is not None) if index_row.get("high") else last.get("high_52w")
        index_row["low_52w"] = min(x for x in (index_row.get("low"), last.get("low_52w")) if x is not None) if index_row.get("low") else last.get("low_52w")
        out.insert(0, index_row)
    return out
