"""Corporate actions, board meetings and announcements from NSE and BSE (free JSON + RSS).

Primary  : NSE JSON API (www.nseindia.com/api/...) through NSESession (cookies, 2-3 s spacing)
Fallback : nsepython transport (curl_cffi browser fingerprint), then NSE RSS feeds
BSE      : api.bseindia.com JSON (needs Referer/Origin headers)

Reliability notes
* These endpoints are what the exchange websites call themselves; they are not a
  documented public API and change without notice. If one breaks, open the page in
  a browser, find the call in DevTools -> Network, and update the path below.
* Field names differ between NSE and BSE and drift over time: parsers use .get()
  with defaults and never crash on a missing field.
"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta

from .base import AdapterError, BaseAdapter, HttpClient, HostRateLimiter, json_bytes
from .nse_session import NSESession

AMOUNT_RE = re.compile(r"(?:Rs\.?|Re\.?|INR|₹)\s*(\d+(?:\.\d+)?)", re.I)
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")

NSE_RSS = {
    "announcements": "https://nsearchives.nseindia.com/content/RSS/Online_announcements.xml",
    "results": "https://nsearchives.nseindia.com/content/RSS/Financial_Results.xml",
    "board_meetings": "https://nsearchives.nseindia.com/content/RSS/Board_Meetings.xml",
}

@dataclass
class CorpEvent:
    symbol: str
    exchange: str
    event_type: str  # DIVIDEND / BOARD_MEETING / BONUS / SPLIT / BUYBACK / RIGHTS / OTHER
    purpose: str
    dividend_type: str | None = None  # INTERIM / FINAL / SPECIAL
    amount_per_share: float | None = None
    face_value: float | None = None
    ex_date: date | None = None
    record_date: date | None = None
    meeting_date: date | None = None

    def as_row(self) -> dict:
        d = asdict(self)
        for k in ("ex_date", "record_date", "meeting_date"):
            d[k] = d[k].isoformat() if d[k] else None
        return d


@dataclass
class FilingRef:
    symbol: str
    source: str  # NSE / BSE
    category: str  # RESULTS / BOARD_OUTCOME / PRESENTATION / OTHER
    subject: str
    filed_at: datetime
    pdf_url: str
    bse_code: str | None = None


# ---------------------------------------------------------------- helpers
def parse_date(s: str | None) -> date | None:
    if not s or str(s).strip() in ("-", "", "None"):
        return None
    s = str(s).strip()
    for fmt in ("%d-%b-%Y", "%d-%m-%Y", "%Y-%m-%d", "%d %b %Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s[:11].strip(), fmt).date()
        except ValueError:
            continue
    dt = parse_datetime(s)
    return dt.date() if dt else None


def parse_datetime(s: str | None) -> datetime | None:
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%d-%b-%Y %H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%d-%b-%Y"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def classify_action(purpose: str) -> str:
    p = purpose.lower()
    if "dividend" in p:
        return "DIVIDEND"
    if "bonus" in p:
        return "BONUS"
    if "split" in p or "sub-division" in p or "sub division" in p:
        return "SPLIT"
    if "buy back" in p or "buyback" in p:
        return "BUYBACK"
    if "rights" in p:
        return "RIGHTS"
    return "OTHER"


def dividend_type(purpose: str) -> str | None:
    p = purpose.lower()
    for t in ("special", "interim", "final"):
        if t in p:
            return t.upper()
    return None


def dividend_amount(purpose: str, face_value: float | None = None) -> float | None:
    """'Interim Dividend - Rs 6.50 Per Share' -> 6.5 ; '150% dividend' on FV 2 -> 3.0"""
    amounts = [float(x) for x in AMOUNT_RE.findall(purpose)]
    if amounts:
        return round(sum(amounts), 2) if "and" in purpose.lower() and len(amounts) > 1 else amounts[0]
    pct = PCT_RE.search(purpose)
    if pct and face_value:
        return round(float(pct.group(1)) / 100 * face_value, 2)
    return None


def classify_filing(subject: str) -> str:
    s = subject.lower()
    if "financial result" in s or "results" in s and "quarter" in s:
        return "RESULTS"
    if "outcome of board meeting" in s or "board meeting outcome" in s:
        return "BOARD_OUTCOME"
    if "investor presentation" in s or "analyst" in s or "earnings call" in s:
        return "PRESENTATION"
    return "OTHER"


def dividend_yield_pct(amount: float | None, prev_close: float | None) -> float | None:
    if not amount or not prev_close:
        return None
    return round(100 * amount / prev_close, 3)



def parse_nse_action(r: dict) -> CorpEvent:
    purpose = r.get("subject", "") or ""
    fv = _float(r.get("faceVal"))
    etype = classify_action(purpose)
    return CorpEvent(
        symbol=r.get("symbol", ""),
        exchange="NSE",
        event_type=etype,
        purpose=purpose,
        dividend_type=dividend_type(purpose) if etype == "DIVIDEND" else None,
        amount_per_share=dividend_amount(purpose, fv) if etype == "DIVIDEND" else None,
        face_value=fv,
        ex_date=parse_date(r.get("exDate")),
        record_date=parse_date(r.get("recDate")),
    )


def parse_nse_board_meeting(r: dict) -> CorpEvent:
    return CorpEvent(
        symbol=r.get("bm_symbol", ""),
        exchange="NSE",
        event_type="BOARD_MEETING",
        purpose=(r.get("bm_purpose") or r.get("bm_desc") or "").strip(),
        meeting_date=parse_date(r.get("bm_date")),
    )


def parse_nse_announcement(r: dict) -> FilingRef | None:
    url = r.get("attchmntFile") or ""
    if not url.lower().endswith(".pdf"):
        return None
    subject = (r.get("desc") or "") + (" - " + r["attchmntText"] if r.get("attchmntText") else "")
    return FilingRef(
        symbol=r.get("symbol", ""),
        source="NSE",
        category=classify_filing(subject),
        subject=subject[:500],
        filed_at=parse_datetime(r.get("an_dt") or r.get("sort_date")) or datetime.now(),
        pdf_url=url,
    )



# ---------------------------------------------------------------- NSE adapter
def _range(frm: date, to: date) -> dict:
    return {"index": "equities", "from_date": frm.strftime("%d-%m-%Y"), "to_date": to.strftime("%d-%m-%Y")}


class NSECorporateAdapter(BaseAdapter):
    name = "nse_corporate"
    capabilities = ("corporate_actions", "board_meetings", "announcements")
    ttl = 3600

    def __init__(self, cache, nse: NSESession | None = None, http: HttpClient | None = None):
        super().__init__(cache, http)
        self.nse = nse or NSESession()

    def _cached_json(self, key: str, path: str, params: dict, ttl: float | None = None):
        raw = self.cache.get(self.name, key, ttl=ttl or self.ttl, suffix=".json")
        if raw is not None:
            import json

            return json.loads(raw)
        data = self.nse.get_json(path, params)
        rows = len(data) if isinstance(data, list) else len((data or {}).get("data", []) or [])
        self.cache.put(self.name, key, json_bytes(data), url=path, rows=rows, suffix=".json")
        return data

    def corporate_actions(self, frm: date, to: date) -> list[CorpEvent]:
        data = self._cached_json(f"actions_{frm}_{to}", "/api/corporates-corporateActions", _range(frm, to)) or []
        return [parse_nse_action(r) for r in data]

    def board_meetings(self, frm: date, to: date) -> list[CorpEvent]:
        data = self._cached_json(f"bm_{frm}_{to}", "/api/corporate-board-meetings", _range(frm, to)) or []
        return [parse_nse_board_meeting(r) for r in data]

    def announcements(self, frm: date, to: date, symbol: str | None = None) -> list[FilingRef]:
        params = _range(frm, to) | ({"symbol": symbol} if symbol else {})
        try:
            data = self._cached_json(f"ann_{frm}_{to}_{symbol or 'all'}", "/api/corporate-announcements", params, ttl=600)
        except AdapterError:
            return self.announcements_rss()  # fallback: no cookies needed
        return [f for f in (parse_nse_announcement(r) for r in (data or [])) if f]

    def announcements_rss(self, feeds=("results", "announcements")) -> list[FilingRef]:
        out = []
        for feed in feeds:
            try:
                xml = self.http.get(NSE_RSS[feed]).content
            except AdapterError:
                continue
            out += parse_rss(xml)
        return out


def parse_rss(xml: bytes | str) -> list[FilingRef]:
    """NSE RSS items: <title>COMPANY - subject</title><link>pdf</link><pubDate>..."""
    out = []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return out
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        desc = (it.findtext("description") or "").strip()
        pub = (it.findtext("pubDate") or "").strip()
        if not link.lower().endswith(".pdf"):
            continue
        sym = title.split(" - ")[0].strip().upper()
        try:
            when = datetime.strptime(pub[:25].strip(), "%a, %d %b %Y %H:%M:%S")
        except ValueError:
            when = parse_datetime(pub) or datetime.now()
        subject = desc or title
        out.append(FilingRef(sym, "NSE", classify_filing(subject + " " + title), subject[:500], when, link))
    return out


# ---------------------------------------------------------------- BSE adapter
class BSEAdapter(BaseAdapter):
    name = "bse"
    capabilities = ("announcements",)
    API = "https://api.bseindia.com/BseIndiaAPI/api"
    ATTACH = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"

    def __init__(self, cache, http: HttpClient | None = None):
        super().__init__(
            cache,
            http or HttpClient(limiter=HostRateLimiter(2.0, 3.0),
                               headers={"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
                                        "Accept": "application/json, text/plain, */*"}),
        )

    def announcements(self, frm: date, to: date, category: str = "Result", scrip_code: str = "") -> list[FilingRef]:
        """category: 'Result', 'Board Meeting', 'Company Update', 'Corp. Action', or '-1' for all."""
        import json

        out: list[FilingRef] = []
        for page in range(1, 6):
            key = f"ann_{category}_{scrip_code}_{frm}_{to}_{page}"
            raw = self.cache.get(self.name, key, ttl=600, suffix=".json")
            if raw is None:
                r = self.http.get(f"{self.API}/AnnSubCategoryGetData/w", params={
                    "pageno": page, "strCat": category, "strPrevDate": frm.strftime("%Y%m%d"),
                    "strToDate": to.strftime("%Y%m%d"), "strScrip": scrip_code, "strSearch": "P",
                    "strType": "C", "subcategory": "-1"})
                raw = r.content
                self.cache.put(self.name, key, raw, url=r.url, suffix=".json")
            table = (json.loads(raw) or {}).get("Table", [])
            out += [f for f in (parse_bse_announcement(r) for r in table) if f]
            if len(table) < 50:
                break
        return out

def parse_bse_announcement(r: dict) -> FilingRef | None:
    att = r.get("ATTACHMENTNAME")
    if not att:
        return None
    subject = r.get("HEADLINE") or r.get("NEWSSUB") or ""
    return FilingRef(
        symbol=(r.get("SLONGNAME") or "").strip(),
        source="BSE",
        category=classify_filing(subject + " " + (r.get("CATEGORYNAME") or "")),
        subject=subject[:500],
        filed_at=parse_datetime(r.get("NEWS_DT") or r.get("DissemDT")) or datetime.now(),
        pdf_url=BSEAdapter.ATTACH + att,
        bse_code=str(r.get("SCRIP_CD") or "") or None,
    )


def _float(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- alerts
def upcoming_alerts(events: list[CorpEvent], watch: set[str], days: int = 5, today: date | None = None) -> list[str]:
    today = today or date.today()
    horizon = today + timedelta(days=days)
    msgs = []
    for e in events:
        if e.symbol not in watch:
            continue
        key = e.ex_date or e.meeting_date
        if key and today <= key <= horizon:
            amt = f" ₹{e.amount_per_share:g}/sh" if e.amount_per_share else ""
            label = "ex-date" if e.ex_date else "board meeting"
            msgs.append(f"{e.symbol}: {e.event_type}{amt} — {label} {key:%d-%b} (T-{(key - today).days}) · {e.purpose}")
    return sorted(msgs)
