"""IPOs from NSE (free JSON API, cookie session): open now, opening soon, and recently listed.

Endpoints (verified from GitHub Actions on 29 Nov 2026 with scripts/probe_nse.py):
  /api/ipo-current-issue                 open now, with live subscription (times subscribed)
  /api/all-upcoming-issues?category=ipo  forthcoming (dates + price band)
  /api/public-past-issues?from_date&to_date&security_type=all   closed / listed (final price, listing date)
Prices come as text like "Rs.181 to Rs.191" or "Rs.99"; numbers like "1.0474048E7".
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .base import BaseAdapter, json_bytes
from .nse_session import NSESession

PRICE_RE = re.compile(r"(\d+(?:\.\d+)?)")


def _d(s) -> str | None:
    if not s:
        return None
    s = str(s).strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(s.title() if "%b" in fmt else s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _f(v) -> float | None:
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def price_band(text) -> tuple[float | None, float | None]:
    nums = [float(x) for x in PRICE_RE.findall(str(text or ""))]
    if not nums:
        return None, None
    return min(nums), max(nums)


def board(series, segment) -> str:
    return "SME" if "SME" in f"{series} {segment}".upper() else "Mainboard"


def parse_issue(r: dict, status_default: str) -> dict | None:
    sym = str(r.get("symbol") or "").strip().upper()
    if not sym:
        return None
    lo, hi = price_band(r.get("priceRange") or r.get("issuePrice"))  # listed issues: band in priceRange, final in issuePrice
    final = _f(str(r.get("issuePrice") or "").strip()) if r.get("listingDate") else None
    return {
        "symbol": sym,
        "company": (r.get("companyName") or r.get("company") or "").strip(),
        "board": board(r.get("series") or r.get("securityType"), r.get("segment")),
        "status": (r.get("status") or status_default).strip(),
        "open_date": _d(r.get("issueStartDate") or r.get("ipoStartDate")),
        "close_date": _d(r.get("issueEndDate") or r.get("ipoEndDate")),
        "price_low": lo, "price_high": hi,
        "issue_price": final or (hi if r.get("listingDate") else None),
        "shares_offered": _f(r.get("noOfSharesOffered") or r.get("issueSize")),
        "subscribed_times": _f(r.get("noOfTime")),
        "listing_date": _d(r.get("listingDate")),
    }


class NSEIpoAdapter(BaseAdapter):
    name = "nse_ipo"
    capabilities = ("ipos",)

    def __init__(self, cache, nse: NSESession | None = None, http=None):
        super().__init__(cache, http)
        self.nse = nse or NSESession()

    def _get(self, key, path, params=None):
        data = self.nse.get_json(path, params)
        self.cache.put(self.name, f"{key}_{datetime.now():%Y%m%d_%H}", json_bytes(data), url=path, suffix=".json")
        return data if isinstance(data, list) else (data or {}).get("data", [])

    def ipos(self, past_days: int = 21) -> list[dict]:
        out: dict[str, dict] = {}
        today = date.today()
        for key, path, params, default in (
            ("past", "/api/public-past-issues", {"from_date": (today - timedelta(days=past_days)).strftime("%d-%m-%Y"),
                                                 "to_date": today.strftime("%d-%m-%Y"), "security_type": "all"}, "Closed"),
            ("upcoming", "/api/all-upcoming-issues", {"category": "ipo"}, "Forthcoming"),
            ("current", "/api/ipo-current-issue", None, "Active"),  # last: live status wins
        ):
            for r in self._get(key, path, params) or []:
                p = parse_issue(r, default)
                if p:
                    out[p["symbol"]] = {**out.get(p["symbol"], {}), **{k: v for k, v in p.items() if v is not None}}
        return list(out.values())
