"""Institutional and insider activity from free NSE sources. Run after 18:00 IST.

* Bulk / block deals (today)  : nsearchives CSV files, no cookies   (primary)
* Bulk / block deals (history): NSE JSON API /api/historical/...    (fallback + backfill)
* FII / DII cash-market flows : NSE JSON API /api/fiidiiTradeReact  (provisional, latest day only)
* Insider trades (SEBI PIT)   : NSE JSON API /api/corporates-pit
* SAST (Reg 29, takeovers)    : NSE JSON API /api/corporate-sast-reg29

Reliability notes
* FII/DII figures are provisional and only the latest day is served: if you miss
  a day, it is gone from this endpoint. That is why the job runs every weekday.
* The archive CSVs are overwritten daily; a run before ~18:00 may still return
  yesterday's file. Rows are de-duplicated on (date, symbol, client, side, qty).
* Column names in these CSV/JSON files have changed before; parsers map several
  known spellings and keep the raw row as JSON for audit.
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime

import pandas as pd

from .base import AdapterError, BaseAdapter, NotAvailable, json_bytes
from .nse_session import NSESession

ARCHIVE_CSV = {
    "BULK": "https://nsearchives.nseindia.com/content/equities/bulk.csv",
    "BLOCK": "https://nsearchives.nseindia.com/content/equities/block.csv",
}
DEAL_COLUMNS = ["deal_date", "kind", "symbol", "security_name", "client_name", "side", "qty", "price", "remarks", "source"]


def _first(d: dict, *names, default=None):
    for n in names:
        if n in d and d[n] not in (None, "", "-"):
            return d[n]
    return default


def _num(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _d(v) -> date | None:
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d-%b-%Y %H:%M", "%d-%b-%Y %H:%M:%S"):
        try:
            return datetime.strptime(str(v).strip(), fmt).date()
        except ValueError:
            continue
    return None


def parse_deals_csv(raw: bytes | str, kind: str) -> pd.DataFrame:
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw
    df = pd.read_csv(io.StringIO(text), skipinitialspace=True, dtype=str)
    df.columns = [c.strip() for c in df.columns]
    recs = []
    for r in df.to_dict("records"):
        recs.append({
            "deal_date": _d(_first(r, "Date", "DATE", "Deal Date")),
            "kind": kind,
            "symbol": str(_first(r, "Symbol", "SYMBOL", default="")).strip(),
            "security_name": str(_first(r, "Security Name", "SECURITY NAME", default="")).strip(),
            "client_name": str(_first(r, "Client Name", "CLIENT NAME", default="")).strip(),
            "side": str(_first(r, "Buy/Sell", "BUY/SELL", "Buy / Sell", default="")).strip().upper(),
            "qty": _num(_first(r, "Quantity Traded", "QUANTITY TRADED", "Quantity")),
            "price": _num(_first(r, "Trade Price / Wght. Avg. Price", "Trade Price/Wght. Avg. Price", "Price", "TRADE PRICE")),
            "remarks": str(_first(r, "Remarks", default="")).strip(),
            "source": "nse_archive_csv",
        })
    out = pd.DataFrame(recs, columns=DEAL_COLUMNS)
    return out[out["symbol"] != ""].reset_index(drop=True)


def parse_deals_api(data, kind: str) -> pd.DataFrame:
    rows = data.get("data", []) if isinstance(data, dict) else (data or [])
    recs = [{
        "deal_date": _d(_first(r, "BD_DT_DATE", "date", "mTIMESTAMP")),
        "kind": kind,
        "symbol": str(_first(r, "BD_SYMBOL", "symbol", default="")).strip(),
        "security_name": str(_first(r, "BD_SCRIP_NAME", "name", default="")).strip(),
        "client_name": str(_first(r, "BD_CLIENT_NAME", "clientName", default="")).strip(),
        "side": str(_first(r, "BD_BUY_SELL", "buySell", default="")).strip().upper(),
        "qty": _num(_first(r, "BD_QTY_TRD", "qty")),
        "price": _num(_first(r, "BD_TP_WATP", "watp", "price")),
        "remarks": str(_first(r, "BD_REMARKS", "remarks", default="")).strip(),
        "source": "nse_api",
    } for r in rows]
    return pd.DataFrame(recs, columns=DEAL_COLUMNS)


def parse_fii_dii(data) -> list[dict]:
    rows = data if isinstance(data, list) else (data or {}).get("data", [])
    out = []
    for r in rows:
        cat = str(_first(r, "category", default="")).upper()
        who = "FII" if ("FII" in cat or "FPI" in cat) else "DII" if "DII" in cat else None
        if not who:
            continue
        out.append({
            "trade_date": _d(_first(r, "date")),
            "category": who,
            "buy_cr": _num(_first(r, "buyValue")),
            "sell_cr": _num(_first(r, "sellValue")),
            "net_cr": _num(_first(r, "netValue")),
            "source": "nse_fiidiiTradeReact",
        })
    return out


def parse_insider(data) -> list[dict]:
    rows = data.get("data", []) if isinstance(data, dict) else (data or [])
    out = []
    for r in rows:
        out.append({
            "symbol": str(_first(r, "symbol", default="")).strip(),
            "person": str(_first(r, "acqName", "personName", default="")).strip(),
            "category": str(_first(r, "personCategory", "category", default="")).strip(),
            "txn_type": str(_first(r, "tdpTransactionType", "acqMode", "transactionType", default="")).strip(),
            "security_type": str(_first(r, "secType", default="")).strip(),
            "qty": _num(_first(r, "secAcq", "noOfSecurities")),
            "value": _num(_first(r, "secVal", "value")),
            "mode": str(_first(r, "acqMode", default="")).strip(),
            "txn_from": _d(_first(r, "acqfromDt", "fromDate")),
            "txn_to": _d(_first(r, "acqtoDt", "toDate")),
            "disclosed_at": str(_first(r, "intimDt", "date", default="")).strip(),
            "regulation": "PIT",
            "raw": json.dumps(r, default=str)[:4000],
        })
    return out


def parse_sast(data) -> list[dict]:
    rows = data.get("data", []) if isinstance(data, dict) else (data or [])
    return [{
        "symbol": str(_first(r, "symbol", default="")).strip(),
        "person": str(_first(r, "acquirerName", "acqName", default="")).strip(),
        "category": str(_first(r, "promoterType", "acquirerType", default="")).strip(),
        "txn_type": str(_first(r, "acqSaleType", "transactionType", default="")).strip(),
        "security_type": "",
        "qty": _num(_first(r, "noOfShareAcq", "noOfShareSale")),
        "value": None,
        "mode": str(_first(r, "acquisitionMode", "acqMode", default="")).strip(),
        "txn_from": _d(_first(r, "acqFromDate", default="") or str(_first(r, "acquirerDate", default="")).split(" to ")[0].title()),
        "txn_to": _d(_first(r, "acqToDate", default="") or str(_first(r, "acquirerDate", default="")).split(" to ")[-1].title()),
        "disclosed_at": str(_first(r, "timestamp", "date", default="")).strip(),
        "regulation": "SAST29",
        "raw": json.dumps(r, default=str)[:4000],
    } for r in rows]


class NSEInstitutionalAdapter(BaseAdapter):
    name = "nse_institutional"
    capabilities = ("bulk_block_deals", "fii_dii", "insider_trades")

    def __init__(self, cache, nse: NSESession | None = None, http=None):
        super().__init__(cache, http)
        self.nse = nse or NSESession()

    def _json(self, key: str, path: str, params: dict | None = None, ttl: float = 1800):
        raw = self.cache.get(self.name, key, ttl=ttl, suffix=".json")
        if raw is not None:
            return json.loads(raw)
        data = self.nse.get_json(path, params)
        self.cache.put(self.name, key, json_bytes(data), url=path, suffix=".json")
        return data

    def deals_today(self) -> pd.DataFrame:
        frames = []
        for kind, url in ARCHIVE_CSV.items():
            try:
                raw = self.http.get(url).content
                self.cache.put(self.name, f"{kind.lower()}_{date.today():%Y%m%d}", raw, url=url, suffix=".csv")
                frames.append(parse_deals_csv(raw, kind))
            except (AdapterError, NotAvailable, pd.errors.ParserError):
                frames.append(self.deals_history(date.today(), date.today(), kind))  # fallback
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=DEAL_COLUMNS)

    def deals_history(self, frm: date, to: date, kind: str = "BULK") -> pd.DataFrame:
        path = "/api/historical/bulk-deals" if kind == "BULK" else "/api/historical/block-deals"
        params = {"from": frm.strftime("%d-%m-%Y"), "to": to.strftime("%d-%m-%Y")}
        try:
            data = self._json(f"{kind.lower()}_{frm}_{to}", path, params)
        except AdapterError:
            return pd.DataFrame(columns=DEAL_COLUMNS)
        return parse_deals_api(data, kind)

    def fii_dii(self) -> list[dict]:
        return parse_fii_dii(self._json(f"fiidii_{date.today()}", "/api/fiidiiTradeReact", ttl=900))

    def insider_trades(self, frm: date, to: date) -> list[dict]:
        p = {"index": "equities", "from_date": frm.strftime("%d-%m-%Y"), "to_date": to.strftime("%d-%m-%Y")}
        out = parse_insider(self._json(f"pit_{frm}_{to}", "/api/corporates-pit", p))
        try:
            out += parse_sast(self._json(f"sast_{frm}_{to}", "/api/corporate-sast-reg29", p))
        except AdapterError:
            pass  # SAST is a nice-to-have
        return out
