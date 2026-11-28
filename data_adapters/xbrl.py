"""Exact quarterly financials from NSE XBRL filings (preferred over PDF parsing).

Listed companies file results in XBRL (machine-readable XML, Ind-AS "in-capmkt"
taxonomy). Numbers come straight from tagged elements, so there is no table-layout
guessing as with PDFs. PDFs are still used for board-meeting outcomes and
management commentary (see terminal/parsing/filing_parser.py).

Flow: NSE results list (JSON) -> each item's `xbrl` URL -> parse -> figures in ₹ crore.

Reliability notes
* The list endpoint is a cookie-protected NSE JSON API (see nse_session.py).
* The XBRL files themselves are on nsearchives.nseindia.com (no cookies).
* Older filings (before ~2019) and some banks/NBFCs/insurers use different
  element names (e.g. "InterestEarned" for banks). Unknown layouts give empty
  metrics, and the job falls back to the PDF parser.
* Values in XBRL are in plain rupees (the `decimals` attribute only says how they
  were rounded), so ÷ 1e7 gives ₹ crore.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import date, datetime

from .base import AdapterError, BaseAdapter, NotAvailable, json_bytes
from .nse_session import NSESession

ELEMENTS: dict[str, tuple[str, ...]] = {
    "revenue": ("RevenueFromOperations", "RevenueFromOperationsNet", "InterestEarned"),
    "other_income": ("OtherIncome",),
    "total_income": ("Income", "TotalIncome"),
    "total_exp": ("Expenses", "TotalExpenses", "ExpenditureExcludingProvisionsAndContingencies"),
    "depreciation": ("DepreciationDepletionAndAmortisationExpense", "DepreciationAndAmortisationExpense"),
    "finance_cost": ("FinanceCosts", "InterestExpended"),
    "exceptional": ("ExceptionalItemsBeforeTax", "ExceptionalItems"),
    "pbt": ("ProfitBeforeTax", "ProfitLossBeforeTax"),
    "pat": ("ProfitLossForPeriod", "ProfitLossForThePeriod", "ProfitLossForPeriodFromContinuingOperations"),
    "eps": ("BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
            "BasicEarningsLossPerShareFromContinuingOperations", "BasicEarningsPerShareAfterExtraordinaryItems"),
}
TEXT_ELEMENTS = {
    "symbol": ("Symbol", "NSESymbol"),
    "nature": ("NatureOfReportStandaloneConsolidated",),
    "period_start": ("DateOfStartOfReportingPeriod",),
    "period_end": ("DateOfEndOfReportingPeriod",),
    "audited": ("WhetherResultsAreAuditedOrUnaudited",),
}


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


@dataclass
class XbrlResult:
    symbol: str | None = None
    consolidated: bool | None = None
    audited: str | None = None
    period_start: date | None = None
    period_end: date | None = None
    metrics_cr: dict = field(default_factory=dict)  # current period, ₹ crore (eps in ₹)
    by_period: dict = field(default_factory=dict)  # (start, end) -> metrics, for any other periods in the file
    opm_pct: float | None = None

    @property
    def ok(self) -> bool:
        return {"revenue", "pat"} <= self.metrics_cr.keys()


def parse_xbrl(xml: bytes | str) -> XbrlResult:
    root = ET.fromstring(xml)
    # 1) contexts: id -> (start, end) for plain duration contexts (no dimensions/segments)
    ctx: dict[str, tuple[date, date]] = {}
    for c in root.iter():
        if _local(c.tag) != "context":
            continue
        if any(_local(x.tag) in ("segment", "scenario") for x in c.iter()):
            continue
        start = end = None
        for x in c.iter():
            n = _local(x.tag)
            if n == "startDate":
                start = date.fromisoformat(x.text.strip()[:10])
            elif n == "endDate":
                end = date.fromisoformat(x.text.strip()[:10])
        if start and end:
            ctx[c.get("id")] = (start, end)

    res = XbrlResult()
    values: dict[tuple[date, date], dict] = {}
    for el in root.iter():
        n = _local(el.tag)
        txt = (el.text or "").strip()
        for key, names in TEXT_ELEMENTS.items():
            if n in names and txt and getattr(res, key, None) is None:
                setattr(res, key, txt)
        ref = el.get("contextRef")
        if not ref or ref not in ctx or not txt:
            continue
        for key, names in ELEMENTS.items():
            if n in names:
                try:
                    v = float(txt)
                except ValueError:
                    continue
                values.setdefault(ctx[ref], {}).setdefault(key, v if key == "eps" else round(v / 1e7, 2))

    res.consolidated = (str(res.nature).lower().startswith("consol")) if isinstance(res.nature, str) else None
    for k in ("period_start", "period_end"):
        v = getattr(res, k)
        if isinstance(v, str):
            setattr(res, k, _parse_date(v))
    if not values:
        return res
    # 2) current period = the declared reporting period, else the latest-ending ~quarter
    current = None
    if res.period_end:
        cands = [p for p in values if p[1] == res.period_end]
        current = min(cands, key=lambda p: (p[1] - p[0]).days) if cands else None
    if current is None:
        current = max(values, key=lambda p: (p[1], -(p[1] - p[0]).days))
    res.period_start, res.period_end = current
    res.metrics_cr = values[current]
    res.by_period = {p: m for p, m in values.items() if p != current}
    m = res.metrics_cr
    if {"revenue", "total_exp"} <= m.keys() and m["revenue"]:
        ebitda = m["revenue"] - (m["total_exp"] - m.get("depreciation", 0) - m.get("finance_cost", 0))
        m["ebitda"] = round(ebitda, 2)
        res.opm_pct = round(100 * ebitda / m["revenue"], 2)
    return res


def _parse_date(s: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d-%b-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.strip()[:11], fmt).date()
        except ValueError:
            continue
    return None


@dataclass
class ResultListing:
    symbol: str
    period_end: date | None
    consolidated: bool | None
    filed_at: datetime | None
    xbrl_url: str
    raw: dict


def parse_results_list(data) -> list[ResultListing]:
    rows = data.get("data", data) if isinstance(data, dict) else (data or [])
    out = []
    for r in rows:
        url = r.get("xbrl") or r.get("xbrlFile") or ""
        if not url or not url.lower().endswith(".xml"):
            continue
        cons = str(r.get("consolidated", "")).lower()
        out.append(ResultListing(
            symbol=(r.get("symbol") or "").strip(),
            period_end=_parse_date(str(r.get("toDate") or r.get("period_end") or "")),
            consolidated=True if cons.startswith("consol") else False if cons.startswith(("non", "stand")) else None,
            filed_at=_parse_dt(r.get("filingDate") or r.get("broadCastDate") or ""),
            xbrl_url=url,
            raw=r,
        ))
    return out


def _parse_dt(s: str) -> datetime | None:
    for fmt in ("%d-%b-%Y %H:%M", "%d-%b-%Y %H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(str(s).strip(), fmt)
        except ValueError:
            continue
    return None


class NSEXbrlAdapter(BaseAdapter):
    name = "nse_xbrl"
    capabilities = ("financials",)

    def __init__(self, cache, nse: NSESession | None = None, http=None):
        super().__init__(cache, http)
        self.nse = nse or NSESession()

    def list_results(self, symbol: str | None = None, period: str = "Quarterly",
                     frm: date | None = None, to: date | None = None) -> list[ResultListing]:
        params = {"index": "equities", "period": period}
        if symbol:
            params["symbol"] = symbol
        if frm and to:
            params |= {"from_date": frm.strftime("%d-%m-%Y"), "to_date": to.strftime("%d-%m-%Y")}
        key = f"list_{symbol or 'all'}_{period}_{frm}_{to}"
        import json

        raw = self.cache.get(self.name, key, ttl=900, suffix=".json")
        data = json.loads(raw) if raw else self.nse.get_json("/api/corporates-financial-results", params)
        if raw is None:
            self.cache.put(self.name, key, json_bytes(data), url="/api/corporates-financial-results", suffix=".json")
        return parse_results_list(data)

    def fetch(self, listing: ResultListing) -> XbrlResult:
        key = listing.xbrl_url.rsplit("/", 1)[-1]
        raw = self.cache.get(self.name, key)  # filed XBRL never changes
        if raw is None:
            try:
                raw = self.http.get(listing.xbrl_url).content
            except NotAvailable:
                raise
            except AdapterError as e:
                raise AdapterError(f"XBRL download failed: {e}") from e
            self.cache.put(self.name, key, raw, url=listing.xbrl_url)
        res = parse_xbrl(raw)
        res.symbol = res.symbol or listing.symbol
        if res.consolidated is None:
            res.consolidated = listing.consolidated
        return res
