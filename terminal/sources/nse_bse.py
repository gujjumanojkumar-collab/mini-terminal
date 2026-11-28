"""NSE / BSE corporate actions, board meetings and filings.

These are the JSON endpoints the exchange websites call themselves. They are
unofficial: they change without notice and the sites' terms restrict automated
use. Keep requests slow (default: one every 2 s), cached, and for personal use.
If an endpoint breaks, open the matching exchange page in a browser, look at
DevTools -> Network, and update the URL/params below.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
AMOUNT_RE = re.compile(r"(?:Rs\.?|Re\.?|INR|₹)\s*(\d+(?:\.\d+)?)", re.I)
PCT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*%")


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


# ---------------------------------------------------------------- base client
class _Client:
    def __init__(self, cache_dir: str = "data/cache", min_interval: float = 2.0, cache_ttl: int = 3600):
        self.s = requests.Session()
        self.s.headers.update(
            {"User-Agent": UA, "Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9"}
        )
        self.cache = Path(cache_dir)
        self.cache.mkdir(parents=True, exist_ok=True)
        self.min_interval, self.cache_ttl, self._last = min_interval, cache_ttl, 0.0

    def _throttle(self) -> None:
        wait = self.min_interval - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()

    def refresh_cookies(self) -> None:  # overridden by NSE
        pass

    def get_json(self, url: str, params: dict | None = None, retries: int = 3):
        key = hashlib.sha1((url + json.dumps(params or {}, sort_keys=True)).encode()).hexdigest()
        f = self.cache / f"{key}.json"
        if f.exists() and time.time() - f.stat().st_mtime < self.cache_ttl:
            return json.loads(f.read_text())
        last_err: Exception | None = None
        for attempt in range(retries):
            self._throttle()
            try:
                r = self.s.get(url, params=params, timeout=25)
                if r.status_code == 200:
                    data = r.json()
                    f.write_text(json.dumps(data))
                    return data
                last_err = requests.HTTPError(f"{r.status_code} for {r.url}")
                if r.status_code in (401, 403):
                    self.refresh_cookies()
            except (requests.RequestException, ValueError) as e:  # ValueError = HTML instead of JSON
                last_err = e
            time.sleep(2 ** attempt * 2)
        raise RuntimeError(f"Failed to fetch {url}: {last_err}")

    def download(self, url: str, dest: Path) -> Path:
        if dest.exists() and dest.stat().st_size > 0:
            return dest
        self._throttle()
        r = self.s.get(url, timeout=60)
        r.raise_for_status()
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(r.content)
        return dest


# ---------------------------------------------------------------- NSE
class NSEClient(_Client):
    BASE = "https://www.nseindia.com"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.s.headers["Referer"] = self.BASE + "/"
        self._warm = False

    def refresh_cookies(self) -> None:
        """NSE sets anti-bot cookies on its HTML pages; the API refuses calls without them."""
        self._throttle()
        self.s.get(self.BASE, timeout=25)
        self._throttle()
        self.s.get(self.BASE + "/companies-listing/corporate-filings-actions", timeout=25)
        self._warm = True

    def get_json(self, url, params=None, retries=3):
        if not self._warm:
            try:
                self.refresh_cookies()
            except requests.RequestException:
                pass
        return super().get_json(url, params, retries)

    @staticmethod
    def _range(frm: date, to: date) -> dict:
        return {"index": "equities", "from_date": frm.strftime("%d-%m-%Y"), "to_date": to.strftime("%d-%m-%Y")}

    def corporate_actions(self, frm: date, to: date) -> list[CorpEvent]:
        data = self.get_json(f"{self.BASE}/api/corporates-corporateActions", self._range(frm, to)) or []
        return [parse_nse_action(r) for r in data]

    def board_meetings(self, frm: date, to: date) -> list[CorpEvent]:
        data = self.get_json(f"{self.BASE}/api/corporate-board-meetings", self._range(frm, to)) or []
        return [parse_nse_board_meeting(r) for r in data]

    def announcements(self, frm: date, to: date, symbol: str | None = None) -> list[FilingRef]:
        params = self._range(frm, to)
        if symbol:
            params["symbol"] = symbol
        data = self.get_json(f"{self.BASE}/api/corporate-announcements", params) or []
        return [f for f in (parse_nse_announcement(r) for r in data) if f]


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


# ---------------------------------------------------------------- BSE
class BSEClient(_Client):
    API = "https://api.bseindia.com/BseIndiaAPI/api"
    ATTACH = "https://www.bseindia.com/xml-data/corpfiling/AttachLive/"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.s.headers.update({"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com"})

    def announcements(self, frm: date, to: date, category: str = "Result", scrip_code: str = "") -> list[FilingRef]:
        """category: 'Result', 'Board Meeting', 'Company Update', 'Corp. Action', or '-1' for all."""
        out: list[FilingRef] = []
        for page in range(1, 6):
            data = self.get_json(
                f"{self.API}/AnnSubCategoryGetData/w",
                {
                    "pageno": page,
                    "strCat": category,
                    "strPrevDate": frm.strftime("%Y%m%d"),
                    "strToDate": to.strftime("%Y%m%d"),
                    "strScrip": scrip_code,
                    "strSearch": "P",
                    "strType": "C",
                    "subcategory": "-1",
                },
            )
            table = (data or {}).get("Table", [])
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
        pdf_url=BSEClient.ATTACH + att,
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
