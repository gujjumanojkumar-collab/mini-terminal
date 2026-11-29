"""EOD prices + Delivery % from NSE's public archives (no login, no cookies needed).

Primary : sec_bhavdata_full_DDMMYYYY.csv  -> OHLCV + DELIV_QTY + DELIV_PER (all equities)
Fallback: UDiFF bhavcopy (zip)            -> OHLCV only (no delivery data)
Fallback: jugaad-data (if installed)      -> same sec_bhavdata_full file via its own client

Reliability notes
* Files appear ~18:00–20:00 IST. Before that you get 404 -> treated as "not yet".
* Holidays/weekends: usually 404. Sometimes a stale copy of the previous day is
  served; the DATE1 column check below catches that and the file is NOT stored
  as the requested day.
* Raw CSVs are cached forever (a past day never changes), so re-runs never hit NSE.
"""
from __future__ import annotations

import io
import zipfile
from datetime import date, timedelta

import pandas as pd

from .base import AdapterError, BaseAdapter, NotAvailable

ARCHIVES = "https://nsearchives.nseindia.com"
FULL_URL = ARCHIVES + "/products/content/sec_bhavdata_full_{d:%d%m%Y}.csv"
UDIFF_URL = ARCHIVES + "/content/cm/BhavCopy_NSE_CM_0_0_0_{d:%Y%m%d}_F_0000.csv.zip"

EOD_COLUMNS = ["symbol", "series", "date", "open", "high", "low", "close", "prev_close",
               "volume", "deliv_qty", "deliv_pct", "source"]
EQUITY_SERIES = ("EQ", "BE", "BZ", "SM", "ST")


class StaleFileError(NotAvailable):
    """NSE served a file whose DATE1 is not the date we asked for (holiday / not yet published)."""


def parse_full_bhavdata(raw: bytes | str, expected: date | None = None, series=EQUITY_SERIES) -> pd.DataFrame:
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    df = pd.read_csv(io.StringIO(text), skipinitialspace=True)
    df.columns = [c.strip().upper() for c in df.columns]
    for c in df.columns:
        if not pd.api.types.is_numeric_dtype(df[c]):
            df[c] = df[c].astype(str).str.strip()
    dates = pd.to_datetime(df["DATE1"], format="%d-%b-%Y", errors="coerce").dt.date
    file_dates = set(dates.dropna())
    if expected is not None and file_dates != {expected}:
        raise StaleFileError(f"asked for {expected}, file contains {sorted(file_dates)[:3]}")
    df = df[df["SERIES"].isin(series)]
    num = lambda c: pd.to_numeric(df[c].replace({"-": None, "": None}), errors="coerce")  # noqa: E731
    out = pd.DataFrame({
        "symbol": df["SYMBOL"],
        "series": df["SERIES"],
        "date": dates.loc[df.index],
        "open": num("OPEN_PRICE"),
        "high": num("HIGH_PRICE"),
        "low": num("LOW_PRICE"),
        "close": num("CLOSE_PRICE"),
        "prev_close": num("PREV_CLOSE"),
        "volume": num("TTL_TRD_QNTY"),
        "value": num("TURNOVER_LACS") * 1e5,  # rupees
        "deliv_qty": num("DELIV_QTY"),
        "deliv_pct": num("DELIV_PER"),
        "source": "nse_full_bhavdata",
    })
    return out.dropna(subset=["close"]).reset_index(drop=True)


def parse_udiff(raw: bytes | str, expected: date | None = None, series=EQUITY_SERIES) -> pd.DataFrame:
    text = raw.decode() if isinstance(raw, bytes) else raw
    df = pd.read_csv(io.StringIO(text))
    df.columns = [c.strip() for c in df.columns]
    dates = pd.to_datetime(df["TradDt"]).dt.date
    if expected is not None and set(dates.dropna()) != {expected}:
        raise StaleFileError(f"asked for {expected}, UDiFF file contains {sorted(set(dates))[:3]}")
    df = df[df["SctySrs"].astype(str).str.strip().isin(series)]
    out = pd.DataFrame({
        "symbol": df["TckrSymb"].astype(str).str.strip(),
        "series": df["SctySrs"].astype(str).str.strip(),
        "date": dates.loc[df.index],
        "open": df["OpnPric"], "high": df["HghPric"], "low": df["LwPric"], "close": df["ClsPric"],
        "prev_close": df.get("PrvsClsgPric"),
        "volume": df["TtlTradgVol"],
        "value": df.get("TtlTrfVal"),
        "deliv_qty": None, "deliv_pct": None,
        "source": "nse_udiff",
    })
    return out.reset_index(drop=True)


IND_CLOSE_URL = ARCHIVES + "/content/indices/ind_close_all_{d:%d%m%Y}.csv"


def _num_or_none(v) -> float | None:
    t = str(v if v is not None else "").replace(",", "").strip()
    if t in ("", "-", "nan", "NaN", "NA"):
        return None
    try:
        return float(t)
    except ValueError:
        return None


def parse_ind_close_all(raw: bytes | str, expected: date | None = None) -> list[dict]:
    """NSE's daily all-indices file: close, change, turnover and P/E, P/B, dividend yield for ~100 indices."""
    text = raw.decode("utf-8-sig", "replace") if isinstance(raw, bytes) else raw
    df = pd.read_csv(io.StringIO(text), dtype=str)
    df.columns = [c.strip() for c in df.columns]
    need = {"Index Name", "Index Date", "Closing Index Value"}
    if not need <= set(df.columns):
        raise AdapterError(f"unexpected ind_close_all columns: {list(df.columns)[:6]}")
    out = []
    for r in df.to_dict("records"):
        d = pd.to_datetime(str(r["Index Date"]).strip(), dayfirst=True, errors="coerce")
        if pd.isna(d):
            continue
        if expected is not None and d.date() != expected:
            raise StaleFileError(f"asked for {expected}, index file is for {d.date()}")
        g = lambda k: _num_or_none(r.get(k))  # noqa: E731
        out.append({"index_name": str(r["Index Name"]).strip().upper(), "trade_date": d.date().isoformat(),
                    "open": g("Open Index Value"), "high": g("High Index Value"), "low": g("Low Index Value"),
                    "close": g("Closing Index Value"), "pts_change": g("Points Change"), "pct_change": g("Change(%)"),
                    "volume": g("Volume"), "turnover_cr": g("Turnover (Rs. Cr.)"), "pe": g("P/E"), "pb": g("P/B"),
                    "div_yield": g("Div Yield")})
    return out


class NSEArchivesAdapter(BaseAdapter):
    name = "nse_archives"
    capabilities = ("eod_prices", "delivery", "index_close")

    def eod(self, d: date) -> pd.DataFrame:
        """All equities for one trading day. Raises NotAvailable on holidays / before publication."""
        if d.weekday() >= 5:
            raise NotAvailable(f"{d} is a weekend")
        key = f"{d:%Y%m%d}"
        if self.cache.status(self.name, key) == "missing" and d < date.today() - timedelta(days=3):
            raise NotAvailable(f"{d}: known holiday / no file")
        errors = []
        for fetch in (self._full, self._jugaad, self._udiff):
            try:
                return fetch(d, key)
            except StaleFileError as e:
                self.cache.log(self.name, key, "missing", error=str(e))
                raise
            except NotAvailable as e:
                errors.append(str(e))
                continue
            except AdapterError as e:
                errors.append(str(e))
                continue
        if all("404" in e or "not installed" in e for e in errors):
            self.cache.log(self.name, key, "missing", error="; ".join(errors))
            raise NotAvailable(f"{d}: no bhavcopy ({'; '.join(errors)})")
        self.cache.log(self.name, key, "error", error="; ".join(errors))
        raise AdapterError(f"{d}: all NSE archive sources failed: {errors}")

    def _full(self, d: date, key: str) -> pd.DataFrame:
        raw = self.cache.get(self.name, key, suffix=".csv")
        if raw is None:
            url = FULL_URL.format(d=d)
            raw = self.http.get(url).content
            df = parse_full_bhavdata(raw, expected=d)  # validate BEFORE caching
            self.cache.put(self.name, key, raw, url=url, rows=len(df), suffix=".csv")
            return df
        return parse_full_bhavdata(raw, expected=d)

    def _jugaad(self, d: date, key: str) -> pd.DataFrame:
        try:
            from jugaad_data.nse import full_bhavcopy_raw
        except ImportError as e:
            raise NotAvailable("jugaad-data not installed") from e
        try:
            raw = full_bhavcopy_raw(d)
        except Exception as e:  # noqa: BLE001
            raise AdapterError(f"jugaad-data: {e}") from e
        df = parse_full_bhavdata(raw, expected=d)
        self.cache.put(self.name, key, raw.encode(), url="jugaad-data", rows=len(df), suffix=".csv")
        return df

    def _udiff(self, d: date, key: str) -> pd.DataFrame:
        raw = self.cache.get(self.name + "_udiff", key, suffix=".csv")
        if raw is None:
            url = UDIFF_URL.format(d=d)
            z = self.http.get(url).content
            with zipfile.ZipFile(io.BytesIO(z)) as zf:
                raw = zf.read(next(n for n in zf.namelist() if n.lower().endswith(".csv")))
            df = parse_udiff(raw, expected=d)
            self.cache.put(self.name + "_udiff", key, raw, url=url, rows=len(df), suffix=".csv")
            return df
        return parse_udiff(raw, expected=d)

    def index_close(self, d: date) -> list[dict]:
        """All NSE indices for one day (cached forever; validated against the requested date)."""
        if d.weekday() >= 5:
            raise NotAvailable(f"{d} is a weekend")
        key = f"ind_{d:%Y%m%d}"
        raw = self.cache.get(self.name, key, suffix=".csv")
        if raw is None:
            url = IND_CLOSE_URL.format(d=d)
            raw = self.http.get(url).content
            rows = parse_ind_close_all(raw, expected=d)
            self.cache.put(self.name, key, raw, url=url, rows=len(rows), suffix=".csv")
            return rows
        return parse_ind_close_all(raw, expected=d)

    def eod_range(self, start: date, end: date, symbols: set[str] | None = None, on_day=None) -> pd.DataFrame:
        frames, d = [], start
        while d <= end:
            try:
                df = self.eod(d)
                if symbols:
                    df = df[df["symbol"].isin(symbols)]
                frames.append(df)
                if on_day:
                    on_day(d, len(df))
            except NotAvailable:
                pass
            d += timedelta(days=1)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=EOD_COLUMNS)
