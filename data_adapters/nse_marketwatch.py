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
